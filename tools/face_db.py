"""Face database — store and match face encodings."""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import NamedTuple

# numpy is imported lazily inside recognize() — it is the only function that
# actually evaluates it at runtime (the `np.ndarray` annotations are strings
# under `from __future__ import annotations`, and enroll() only calls
# `.tolist()` on the array it's handed). Keeping it off the module top means
# `import tools.face_db` — and transitively `import tools.vision`,
# `import server`, `import run` — works without the optional [vision] extras
# installed (the Linux CI runners). See tests/test_import_without_vision_extras.py.

DB_DIR = Path(__file__).parent.parent / ".faces"
DB_FILE = DB_DIR / "faces.json"
PHOTO_DIR = DB_DIR / "photos"

# Distance threshold for a match (lower = stricter)
# 0.6 is the standard recommendation from face_recognition library
# Lower values (0.4-0.5) are more strict but may fail in varying lighting
MATCH_THRESHOLD = 0.6


class FaceMatch(NamedTuple):
    name: str
    distance: float
    confidence: float  # 0-1, higher = more confident


def _ensure_dirs():
    DB_DIR.mkdir(exist_ok=True)
    PHOTO_DIR.mkdir(exist_ok=True)


def _load_db() -> dict:
    """Load face database. Format: {name: {encodings: [[...]], enrolled_at: ..., photo_count: N}}"""
    if DB_FILE.exists():
        return json.loads(DB_FILE.read_text())
    return {}


def _save_db(db: dict):
    _ensure_dirs()
    DB_FILE.write_text(json.dumps(db, ensure_ascii=False, indent=2))


def _safe_photo_stem(name: str) -> str:
    """Derive a traversal- and glob-safe filename stem for a person's name.

    Preserves readable characters when safe while hashing any untrusted or
    special characters so `../`, `*`, `?`, or prefix collisions (`bob` vs
    `bob_jr`) can never write outside PHOTO_DIR or delete another person's files.
    """
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]
    cleaned = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff_-]+", "_", name).strip("_")[:32]
    return f"{cleaned or 'face'}_{digest}"


def enroll(name: str, encoding: np.ndarray, photo_bytes: bytes | None = None) -> int:
    """Add a face encoding for a person. Returns total encodings for this person."""
    db = _load_db()

    if name not in db:
        db[name] = {
            "encodings": [],
            "enrolled_at": time.time(),
            "photo_count": 0,
            "photos": [],
        }

    db[name]["encodings"].append(encoding.tolist())
    db[name]["photo_count"] = len(db[name]["encodings"])

    # Save a reference photo safely under PHOTO_DIR
    if photo_bytes:
        _ensure_dirs()
        idx = db[name]["photo_count"]
        filename = f"{_safe_photo_stem(name)}_{idx}.jpg"
        target = (PHOTO_DIR / filename).resolve()
        if target.parent != PHOTO_DIR.resolve():
            raise ValueError("Invalid photo path")
        target.write_bytes(photo_bytes)
        photos = db[name].setdefault("photos", [])
        if filename not in photos:
            photos.append(filename)

    _save_db(db)
    return db[name]["photo_count"]


def recognize(encoding: np.ndarray, debug: bool = False) -> FaceMatch | None:
    """Find the closest match in the database. Returns None if no match within threshold."""
    import numpy as np

    db = _load_db()
    if not db:
        return None

    best_name = None
    best_distance = float("inf")

    for name, data in db.items():
        for stored in data["encodings"]:
            stored_enc = np.array(stored)
            dist = np.linalg.norm(encoding - stored_enc)
            if dist < best_distance:
                best_distance = dist
                best_name = name

    # Debug logging
    if debug:
        print(f"[face_db] Best match: {best_name}, distance: {best_distance:.3f}, threshold: {MATCH_THRESHOLD}")

    if best_distance > MATCH_THRESHOLD or best_name is None:
        return None

    confidence = max(0.0, min(1.0, 1.0 - best_distance / MATCH_THRESHOLD))
    return FaceMatch(name=best_name, distance=round(best_distance, 3), confidence=round(confidence, 2))


def list_known() -> list[str]:
    """Return names of all enrolled people."""
    return list(_load_db().keys())


def forget(name: str) -> bool:
    """Remove a person from the database."""
    db = _load_db()
    if name not in db:
        return False
    entry = db.pop(name)
    _save_db(db)
    # Clean up recorded photos safely without glob injection or prefix collision.
    photo_root = PHOTO_DIR.resolve()
    recorded = entry.get("photos") if isinstance(entry, dict) else None
    if isinstance(recorded, list) and recorded:
        for fname in recorded:
            if not isinstance(fname, str) or "/" in fname or "\\" in fname:
                continue
            target = (PHOTO_DIR / fname).resolve()
            if target.parent == photo_root:
                target.unlink(missing_ok=True)
    # Also clean up hashed-stem photos and exact legacy `{name}_<digits>.jpg` files.
    if PHOTO_DIR.exists():
        stem_prefix = f"{_safe_photo_stem(name)}_"
        legacy_re = re.compile(rf"^{re.escape(name)}_\d+\.[A-Za-z0-9]+$")
        for p in PHOTO_DIR.iterdir():
            if not p.is_file():
                continue
            if p.name.startswith(stem_prefix) or legacy_re.match(p.name):
                p.unlink(missing_ok=True)
    return True
