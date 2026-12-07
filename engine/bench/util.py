"""Small shared helpers: canonical JSON, hashing, dotted lookup, timestamps, model names."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone


def canonical(value):
    """Strings pass through; everything else is sorted, non-ASCII-preserving JSON (as in v4)."""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def at(obj, path, default=None):
    for key in path.split("."):
        if not isinstance(obj, dict) or key not in obj:
            return default
        obj = obj[key]
    return obj


def version_key(version):
    """Sort key for versions like "1", "2", "10", "4.2": numeric parts compare as numbers."""
    return tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in str(version).split("."))


def now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def dotted_version(model):
    """OpenRouter's form of an Anthropic model id: claude-opus-5-5 -> claude-opus-5.5, claude-haiku-4-5-20251001 ->
    claude-haiku-4.5. Ids with one version number (claude-opus-5) and ids already dotted stay as they are."""
    return re.sub(r"-(\d+)-(\d+)(?:-\d{8})?$", r"-\1.\2", model or "")
