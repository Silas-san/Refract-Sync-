# -*- coding: utf-8 -*-
"""Gesehen-Meldungen, die nicht durchgingen (Netz weg, Refract gestoert): merken und spaeter nachschicken."""
import json
import os
import threading
import time

MAX_AGE = 14 * 86400
_LOCK = threading.Lock()
_FIELDS = ("kind", "tmdb", "tvdb", "imdb", "season", "number", "label", "title", "watched_at", "was")


def _path(profile):
    return os.path.join(profile, "pending_scrobbles.json")


def load(profile):
    try:
        with open(_path(profile), "r", encoding="utf-8") as f:
            data = json.load(f)
        return [e for e in data if isinstance(e, dict) and time.time() - float(e.get("saved") or 0) < MAX_AGE]
    except Exception:
        return []


def _save(profile, entries):
    os.makedirs(profile, exist_ok=True)
    tmp = _path(profile) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(entries[-200:], f)
    os.replace(tmp, _path(profile))


def key(entry):
    return tuple(str(entry.get(k) or "") for k in ("kind", "tmdb", "imdb", "season", "number", "watched_at"))


def add(profile, info):
    entry = {k: info[k] for k in _FIELDS if info.get(k) is not None}
    entry["saved"] = time.time()
    with _LOCK:
        entries = [e for e in load(profile) if key(e) != key(entry)]
        _save(profile, entries + [entry])


def remove(profile, entry):
    with _LOCK:
        _save(profile, [e for e in load(profile) if key(e) != key(entry)])
