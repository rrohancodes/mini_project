"""JWT authentication, password hashing, throttling, and tenant guards."""

from __future__ import annotations

import datetime
import threading
import time
from collections import defaultdict, deque
from typing import Any, Dict, Optional

import bcrypt
import jwt
from fastapi import Depends, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from core.config import JWT_ALGORITHM, JWT_EXPIRE_HOURS, JWT_SECRET

_bearer = HTTPBearer(auto_error=False)

# Only initialize passlib CryptContext when bcrypt exposes legacy `__about__` metadata;
# newer bcrypt >= 4.1 works directly via native `bcrypt.hashpw`/`checkpw` without warnings.
try:
    if hasattr(bcrypt, "__about__"):
        from passlib.context import CryptContext

        _pwd_ctx = CryptContext(schemes=["bcrypt"], deprecated="auto")
    else:
        _pwd_ctx = None
except Exception:
    _pwd_ctx = None


def hash_password(password: str) -> str:
    """Hash user password using bcrypt (supports arbitrary password lengths safely via 72-byte utf-8 cap)."""
    pw_bytes = (password or "").encode("utf-8")[:72]
    if _pwd_ctx is not None:
        try:
            return _pwd_ctx.hash(pw_bytes.decode("utf-8", errors="ignore"))
        except Exception:
            pass
    return bcrypt.hashpw(pw_bytes, bcrypt.gensalt()).decode("utf-8")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify plaintext password against stored bcrypt hash."""
    if not hashed_password:
        return False
    pw_bytes = (plain_password or "").encode("utf-8")[:72]
    if _pwd_ctx is not None:
        try:
            return bool(_pwd_ctx.verify(pw_bytes.decode("utf-8", errors="ignore"), hashed_password))
        except Exception:
            pass
    try:
        return bool(bcrypt.checkpw(pw_bytes, hashed_password.encode("utf-8")))
    except Exception:
        return False


def create_access_token(user: Dict[str, Any], expires_hours: int = JWT_EXPIRE_HOURS) -> str:
    """Generate signed HS256 JWT containing user_id and company_id tenant claims."""
    now = datetime.datetime.now(datetime.timezone.utc)
    payload = {
        "sub": str(user["id"]),
        "company_id": str(user["company_id"]),
        "email": str(user["email"]),
        "full_name": str(user.get("full_name", "")),
        "role": str(user.get("role", "member")),
        "iat": int(now.timestamp()),
        "exp": int((now + datetime.timedelta(hours=expires_hours)).timestamp()),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def decode_token(token: str) -> Dict[str, Any]:
    """Decode and validate JWT token, raising HTTP 401 on invalid/expired tokens."""
    try:
        data = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        if not data.get("sub") or not data.get("company_id"):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Malformed authentication token.")
        return data
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session expired. Please sign in again.")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid authentication token.")


class LoginThrottle:
    """In-memory sliding-window rate limiter protecting `/api/auth/login` against brute force."""

    def __init__(self, max_failures: int = 8, window_secs: int = 60) -> None:
        self.max_failures = int(max_failures)
        self.window_secs = int(window_secs)
        self._lock = threading.Lock()
        self._failures: Dict[str, deque] = defaultdict(deque)

    def _prune(self, key: str, now: float) -> None:
        dq = self._failures[key]
        while dq and now - dq[0] > self.window_secs:
            dq.popleft()

    def check_allowed(self, client_key: str) -> None:
        now = time.time()
        with self._lock:
            self._prune(client_key, now)
            if len(self._failures[client_key]) >= self.max_failures:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Too many failed login attempts. Please wait a minute before retrying.",
                )

    def record_failure(self, client_key: str) -> None:
        now = time.time()
        with self._lock:
            self._prune(client_key, now)
            self._failures[client_key].append(now)

    def reset(self, client_key: str) -> None:
        with self._lock:
            self._failures.pop(client_key, None)


login_throttle = LoginThrottle(max_failures=8, window_secs=60)


def extract_bearer_or_query_token(
    request: Request,
    creds: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
    token: Optional[str] = Query(default=None),
) -> str:
    """Resolve JWT from `Authorization: Bearer ...` header or `?token=...` query parameter."""
    if creds and creds.credentials:
        return creds.credentials
    if token:
        return token
    auth_hdr = request.headers.get("authorization", "")
    if auth_hdr.lower().startswith("bearer "):
        return auth_hdr[7:].strip()
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")


def get_current_claims(raw_token: str = Depends(extract_bearer_or_query_token)) -> Dict[str, Any]:
    """FastAPI dependency returning verified JWT claims (`sub`, `company_id`, `email`, `role`)."""
    return decode_token(raw_token)
