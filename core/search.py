"""Appearance-based person indexing & semantic search using OpenCLIP + FAISS.

Strictly description-based (no face recognition). Crops tracked pedestrians ~1x/sec per track,
persists cropped JPEG thumbnails under `DATA_DIR/thumbnails`, computes normalized 512-d vectors,
stores vectors in a persisted FAISS IndexFlatIP (with pure-NumPy cosine fallback when `faiss`
is unavailable locally), and persists metadata in SQLite `people_index` scoped by `company_id`.

Lazy-loading guarantees CLIP is not loaded into VRAM/RAM until real indexing or search runs,
and `--mock` mode uses a fast lightweight appearance-color histogram embedder so the entire
Person Search workflow functions cleanly without a GPU.
"""

from __future__ import annotations

import datetime
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np

from core.config import FAISS_DIR, THUMBNAILS_DIR
from core.db import db_get_people_for_company, db_insert_person_entry

EMBED_DIM = 512

# Lightweight color keyword table so `--mock` / lightweight local dev also matches appearance queries realistically
_COLOR_PROTOS = {
    "red": (175, 220, 180),      # OpenCV HSV H: 0..180
    "crimson": (175, 220, 160),
    "orange": (12, 220, 210),
    "yellow": (28, 220, 220),
    "green": (58, 190, 160),
    "blue": (110, 200, 180),
    "navy": (112, 190, 100),
    "purple": (140, 180, 160),
    "pink": (165, 150, 210),
    "white": (0, 25, 230),
    "grey": (0, 25, 130),
    "gray": (0, 25, 130),
    "black": (0, 35, 35),
    "dark": (0, 35, 45),
}


def _mock_image_embedding(crop_bgr: np.ndarray) -> Tuple[np.ndarray, str]:
    """Build deterministic 512-d unit vector from upper/lower garment HSV histogram + readable mock tags."""
    vec = np.zeros(EMBED_DIM, dtype=np.float32)
    if crop_bgr is None or crop_bgr.size == 0:
        vec[0] = 1.0
        return vec, ""

    small = cv2.resize(crop_bgr, (32, 64), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)

    # Upper torso region (head/shirt/hoodie) + lower region (pants/skirt)
    upper = hsv[8:34, 4:28]
    lower = hsv[34:60, 4:28]

    h_u = cv2.calcHist([upper], [0, 1], None, [16, 8], [0, 180, 0, 256]).ravel()
    h_l = cv2.calcHist([lower], [0, 1], None, [16, 8], [0, 180, 0, 256]).ravel()
    vec[:128] = h_u / (np.linalg.norm(h_u) + 1e-6)
    vec[128:256] = h_l / (np.linalg.norm(h_l) + 1e-6)

    # Brightness buckets for dark/light/backpack appearance signals
    v_hist = cv2.calcHist([hsv], [2], None, [32], [0, 256]).ravel()
    vec[256:288] = v_hist / (np.linalg.norm(v_hist) + 1e-6)

    # Dominant upper color tag
    mean_u = upper.mean(axis=(0, 1))
    best_color = "dark"
    best_d = 1e9
    for cname, (ch, cs, cv_val) in _COLOR_PROTOS.items():
        dh = min(abs(mean_u[0] - ch), 180 - abs(mean_u[0] - ch)) * 2.0
        d = math_dist3(dh, abs(mean_u[1] - cs) * 0.4, abs(mean_u[2] - cv_val) * 0.5)
        if d < best_d:
            best_d = d
            best_color = cname

    norm = np.linalg.norm(vec)
    if norm > 1e-6:
        vec /= norm
    return vec.astype(np.float32), f"{best_color} clothing"


def math_dist3(a: float, b: float, c: float) -> float:
    return float((a * a + b * b + c * c) ** 0.5)


def _mock_text_embedding(query: str) -> np.ndarray:
    """Create compatible 512-d unit vector matching HSV appearance buckets for `--mock` queries."""
    vec = np.zeros(EMBED_DIM, dtype=np.float32)
    tokens = (query or "").lower().split()
    for tok in tokens:
        if tok in _COLOR_PROTOS:
            ch, cs, cv_val = _COLOR_PROTOS[tok]
            h_bin = min(int(ch / 180.0 * 16), 15)
            s_bin = min(int(cs / 256.0 * 8), 7)
            v_bin = min(int(cv_val / 256.0 * 32), 31)
            vec[h_bin * 8 + s_bin] += 1.0
            vec[128 + h_bin * 8 + s_bin] += 0.5
            vec[256 + v_bin] += 0.8
        else:
            # Deterministic hash projection into dims 288..511
            slot = 288 + (abs(hash(tok)) % (EMBED_DIM - 288))
            vec[slot] += 0.35
    norm = np.linalg.norm(vec)
    if norm < 1e-6:
        vec[0] = 1.0
    else:
        vec /= norm
    return vec.astype(np.float32)


class _VectorStore:
    """Thread-safe persistent FAISS index (with pure-NumPy `.npz` fallback if FAISS absent)."""

    def __init__(self, index_dir: Path = FAISS_DIR, dim: int = EMBED_DIM) -> None:
        self.index_dir = index_dir
        self.index_dir.mkdir(parents=True, exist_ok=True)
        self.dim = dim
        self._lock = threading.Lock()
        self._faiss_path = self.index_dir / "people.index"
        self._npy_path = self.index_dir / "people_vecs.npy"
        self._use_faiss = False
        self._index = None
        self._vecs = np.zeros((0, dim), dtype=np.float32)
        self._init_store()

    def _init_store(self) -> None:
        try:
            import faiss

            self._use_faiss = True
            if self._faiss_path.exists():
                self._index = faiss.read_index(str(self._faiss_path))
                if self._index.d != self.dim:
                    self._index = faiss.IndexFlatIP(self.dim)
            else:
                self._index = faiss.IndexFlatIP(self.dim)
        except Exception:
            self._use_faiss = False
            if self._npy_path.exists():
                try:
                    loaded = np.load(str(self._npy_path))
                    if loaded.ndim == 2 and loaded.shape[1] == self.dim:
                        self._vecs = loaded.astype(np.float32)
                except Exception:
                    self._vecs = np.zeros((0, self.dim), dtype=np.float32)

    def add(self, vec: np.ndarray) -> int:
        v = np.asarray(vec, dtype=np.float32).reshape(1, self.dim)
        norm = np.linalg.norm(v)
        if norm > 1e-6:
            v = v / norm
        with self._lock:
            if self._use_faiss and self._index is not None:
                import faiss

                vid = int(self._index.ntotal)
                self._index.add(v)
                faiss.write_index(self._index, str(self._faiss_path))
                return vid
            else:
                vid = int(len(self._vecs))
                self._vecs = np.vstack([self._vecs, v]) if len(self._vecs) else v
                np.save(str(self._npy_path), self._vecs)
                return vid

    def score_ids(self, query_vec: np.ndarray, candidate_vids: List[int]) -> Dict[int, float]:
        """Compute exact cosine similarity between `query_vec` and authorized `candidate_vids`."""
        q = np.asarray(query_vec, dtype=np.float32).reshape(self.dim)
        qn = np.linalg.norm(q)
        if qn > 1e-6:
            q = q / qn

        scores: Dict[int, float] = {}
        with self._lock:
            if self._use_faiss and self._index is not None and self._index.ntotal > 0:
                import faiss  # noqa: F401

                # Reconstruct directly for strictly company-filtered candidate IDs
                total = int(self._index.ntotal)
                for vid in candidate_vids:
                    if 0 <= vid < total:
                        try:
                            emb = self._index.reconstruct(int(vid))
                            scores[int(vid)] = float(np.dot(q, emb))
                        except Exception:
                            pass
            elif len(self._vecs) > 0:
                valid = [vid for vid in candidate_vids if 0 <= vid < len(self._vecs)]
                if valid:
                    sub = self._vecs[valid]
                    dots = sub @ q
                    for vid, sim in zip(valid, dots):
                        scores[int(vid)] = float(sim)
        return scores


class SharedCLIPEmbedder:
    """Lazy-loaded singleton OpenCLIP ViT-B-32 encoder shared across cameras & queries."""

    _lock = threading.Lock()
    _model = None
    _preprocess = None
    _tokenizer = None
    _device = "cpu"
    _loaded = False

    @classmethod
    def ensure_loaded(cls) -> bool:
        with cls._lock:
            if cls._loaded:
                return cls._model is not None
            cls._loaded = True
            try:
                import open_clip
                import torch

                cls._device = "cuda" if torch.cuda.is_available() else "cpu"
                model, _, preprocess = open_clip.create_model_and_transforms("ViT-B-32", pretrained="laion2b_s34b_b79k")
                model = model.to(cls._device).eval()
                cls._model = model
                cls._preprocess = preprocess
                cls._tokenizer = open_clip.get_tokenizer("ViT-B-32")
                print(f"[CLIP] OpenCLIP ViT-B-32 loaded on {cls._device}")
            except Exception as exc:
                print(f"[CLIP] OpenCLIP unavailable, using lightweight appearance embedder: {exc}")
                cls._model = None
            return cls._model is not None

    @classmethod
    def encode_image(cls, crop_bgr: np.ndarray, mock_mode: bool = False) -> Tuple[np.ndarray, str]:
        if mock_mode or not cls.ensure_loaded():
            return _mock_image_embedding(crop_bgr)
        try:
            import torch
            from PIL import Image

            rgb = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2RGB)
            pil_img = Image.fromarray(rgb)
            tensor = cls._preprocess(pil_img).unsqueeze(0).to(cls._device)
            with torch.no_grad():
                feat = cls._model.encode_image(tensor)
                feat = feat / feat.norm(dim=-1, keepdim=True)
                vec = feat.squeeze(0).cpu().numpy().astype(np.float32)
            return vec, ""
        except Exception:
            return _mock_image_embedding(crop_bgr)

    @classmethod
    def encode_text(cls, text_query: str, mock_mode: bool = False) -> Tuple[np.ndarray, bool]:
        """Returns `(embedding_512, used_real_clip)`."""
        if mock_mode or not cls.ensure_loaded():
            return _mock_text_embedding(text_query), False
        try:
            import torch

            tokens = cls._tokenizer([text_query]).to(cls._device)
            with torch.no_grad():
                feat = cls._model.encode_text(tokens)
                feat = feat / feat.norm(dim=-1, keepdim=True)
                vec = feat.squeeze(0).cpu().numpy().astype(np.float32)
            return vec, True
        except Exception:
            return _mock_text_embedding(text_query), False


class PersonIndexer:
    """Indexes ~1 crop/sec per track into persistent vector store + tenant-scoped SQLite metadata."""

    _shared_store: Optional[_VectorStore] = None
    _store_lock = threading.Lock()

    def __init__(
        self,
        *,
        source_type: str = "camera",
        source_name: str = "Camera",
        source_role: str = "",
        camera_id: Optional[str] = None,
        job_id: Optional[str] = None,
        interval_secs: float = 1.0,
        mock_mode: bool = False,
        db_path: Optional[Path] = None,
    ) -> None:
        self.source_type = source_type
        self.source_name = source_name
        self.source_role = source_role or ("gate" if "gate" in source_name.lower() else ("hall" if "hall" in source_name.lower() else ""))
        self.camera_id = camera_id
        self.job_id = job_id
        self.interval_secs = max(float(interval_secs), 0.25)
        self.mock_mode = mock_mode
        self.db_path = db_path
        self._last_indexed_s: Dict[int, float] = {}

    @classmethod
    def get_store(cls) -> _VectorStore:
        with cls._store_lock:
            if cls._shared_store is None:
                cls._shared_store = _VectorStore()
            return cls._shared_store

    def maybe_index(
        self,
        frame: np.ndarray,
        boxes: List[Dict[str, Any]],
        frame_no: int,
        fps: float,
        timestamp_s: float,
        camera_id: str,
        company_id: str,
    ) -> int:
        """Index up to a few newly-eligible tracks per frame (~1s cadence per track)."""
        indexed = 0
        h, w = frame.shape[:2]
        wall_now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        store = self.get_store()

        for b in boxes:
            tid = b.get("id")
            if tid is None:
                continue
            last_t = self._last_indexed_s.get(tid, -999.0)
            if (timestamp_s - last_t) < self.interval_secs:
                continue

            x1, y1, x2, y2 = b["bbox"]
            if (x2 - x1) < 20 or (y2 - y1) < 36:
                continue

            crop = frame[max(0, y1):min(h, y2), max(0, x1):min(w, x2)]
            if crop.size == 0:
                continue

            self._last_indexed_s[tid] = timestamp_s
            vec, mock_tags = SharedCLIPEmbedder.encode_image(crop, mock_mode=self.mock_mode)
            vid = store.add(vec)

            thumb_name = f"thumb_{company_id}_{uuid.uuid4().hex[:10]}.jpg"
            thumb_file = THUMBNAILS_DIR / thumb_name
            try:
                cv2.imwrite(str(thumb_file), cv2.resize(crop, (min(crop.shape[1], 192), min(crop.shape[0], 320))), [cv2.IMWRITE_JPEG_QUALITY, 82])
            except Exception:
                continue

            db_insert_person_entry(
                vector_id=vid,
                company_id=company_id,
                source_type=self.source_type,
                source_name=self.source_name,
                track_id=int(tid),
                timestamp_s=round(float(timestamp_s), 2),
                wall_time=wall_now,
                bbox=b.get("norm_bbox", [0, 0, 1, 1]),
                thumbnail_path=thumb_name,
                camera_id=self.camera_id or (camera_id if self.source_type == "camera" else None),
                job_id=self.job_id,
                source_role=self.source_role,
                mock_tags=mock_tags,
                db_path=self.db_path,
            )
            indexed += 1
        return indexed


def cosine_to_match_score(similarity: float, is_real_clip: bool) -> int:
    """Normalize cosine similarity to intuitive 0..100 display 'match score' (not a calibrated probability)."""
    if is_real_clip:
        # OpenCLIP ViT-B-32 text-image cosine typically lies in [0.16 .. 0.34]
        scaled = (similarity - 0.16) / 0.18 * 100.0
    else:
        scaled = max(similarity, 0.0) * 100.0
    return int(round(max(0.0, min(100.0, scaled))))


def dedupe_search_hits(hits: List[Dict[str, Any]], window_s: float = 5.0) -> List[Dict[str, Any]]:
    """Collapse repeated hits of the same track on the same source within `window_s`, keeping highest score."""
    sorted_hits = sorted(hits, key=lambda r: r["match_score"], reverse=True)
    kept: List[Dict[str, Any]] = []
    seen_buckets: Dict[Tuple[str, str, int], List[float]] = {}

    for h in sorted_hits:
        src_key = str(h.get("camera_id") or h.get("job_id") or h.get("source_name") or "")
        key = (str(h.get("source_type", "")), src_key, int(h.get("track_id", -1)))
        ts = float(h.get("timestamp_s", 0.0))
        prev_times = seen_buckets.get(key, [])
        if any(abs(ts - pt) <= window_s for pt in prev_times):
            continue
        seen_buckets.setdefault(key, []).append(ts)
        kept.append(h)
    return kept


def search_people_by_description(
    company_id: str,
    query: str,
    *,
    source_filter: Optional[str] = None,
    top_k: int = 12,
    mock_mode: bool = False,
    custom_query_vec: Optional[np.ndarray] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Query indexed tracked persons for a single company, returning deduped match-scored results."""
    candidates = db_get_people_for_company(company_id, source_filter=source_filter, db_path=db_path)
    if not candidates:
        return {
            "query": query,
            "results": [],
            "privacy_notice": "Search uses appearance descriptions only, no face recognition.",
        }

    store = PersonIndexer.get_store()
    if custom_query_vec is not None:
        q_vec, is_real_clip = np.asarray(custom_query_vec, dtype=np.float32), False
    else:
        q_vec, is_real_clip = SharedCLIPEmbedder.encode_text(query, mock_mode=mock_mode)

    vids = [int(c["vector_id"]) for c in candidates]
    sim_map = store.score_ids(q_vec, vids)
    q_lower = (query or "").lower()

    scored: List[Dict[str, Any]] = []
    for row in candidates:
        vid = int(row["vector_id"])
        sim = sim_map.get(vid, 0.0)
        score = cosine_to_match_score(sim, is_real_clip)

        # Boost exact appearance mock-tag hits gently in zero-GPU mock mode so demo searches shine
        if not is_real_clip and row.get("mock_tags"):
            for tok in q_lower.split():
                if len(tok) >= 3 and tok in row["mock_tags"].lower():
                    score = min(98, max(score, 84))

        s_role = (row.get("source_role") or "").lower()
        if not s_role:
            sname_low = (row.get("source_name") or "").lower()
            if "gate" in sname_low:
                s_role = "gate"
            elif "hall" in sname_low:
                s_role = "hall"

        ts_val = float(row.get("timestamp_s") or 0.0)
        start_time = round(max(0.0, ts_val - 1.5), 2)
        if row.get("job_id"):
            v_url = f"/api/jobs/{row['job_id']}/video"
        elif s_role in ("gate", "hall"):
            v_url = f"/api/demo/video/{s_role}"
        elif row.get("camera_id"):
            v_url = f"/api/cameras/{row['camera_id']}/video"
        else:
            v_url = None

        scored.append({
            "id": row["id"],
            "vector_id": vid,
            "source_type": row["source_type"],
            "source_role": s_role,
            "camera_id": row["camera_id"],
            "job_id": row["job_id"],
            "source_name": row["source_name"],
            "track_id": row["track_id"],
            "timestamp_s": ts_val,
            "start_time": start_time,
            "wall_time": row["wall_time"],
            "bbox": row["bbox"],
            "match_score": score,
            "thumbnail_url": f"/api/snapshots/thumb/{Path(row['thumbnail_path']).name}",
            "video_url": v_url,
        })

    deduped = dedupe_search_hits(scored, window_s=5.0)[: max(1, int(top_k))]
    return {
        "query": query,
        "results": deduped,
        "privacy_notice": "Search uses appearance descriptions only, no face recognition.",
    }
