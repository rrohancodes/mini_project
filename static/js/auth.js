/**
 * JWT session persistence helpers shared across Landing, Login, and App pages.
 */

const TOKEN_KEY = 'cw_jwt_token';
const SESSION_KEY = 'cw_session_meta';

export function getToken() {
  return localStorage.getItem(TOKEN_KEY) || '';
}

export function getSessionMeta() {
  try {
    return JSON.parse(localStorage.getItem(SESSION_KEY) || '{}');
  } catch {
    return {};
  }
}

export function saveSession(authResponse) {
  if (authResponse?.access_token) {
    localStorage.setItem(TOKEN_KEY, authResponse.access_token);
  }
  const meta = {
    user: authResponse?.user || {},
    company: authResponse?.company || {},
  };
  localStorage.setItem(SESSION_KEY, JSON.stringify(meta));
}

export function clearSession() {
  localStorage.removeItem(TOKEN_KEY);
  localStorage.removeItem(SESSION_KEY);
}

export function requireAuthOrRedirect() {
  const tok = getToken();
  if (!tok) {
    const dest = '/app' + (window.location.hash || '#dashboard');
    window.location.href = '/login?next=' + encodeURIComponent(dest);
    return false;
  }
  return true;
}
