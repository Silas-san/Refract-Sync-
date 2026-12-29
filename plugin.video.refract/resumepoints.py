# -*- coding: utf-8 -*-
"""Eigene Fortsetzen-Positionen (Kodi merkt sie sich bei Streams oft nicht). Nur Dateizugriff."""
import json
import os
import threading
import time

NAME = "resume_points.json"
MIN_POS = 60                 # darunter lohnt sich Fortsetzen nicht
TAIL = 60                    # die letzte Minute gilt als fertig
MAX_AGE = 90 * 24 * 3600
KEEP = 200
KEEP_OLD = 5 * 60            # so lange bleibt ein weiterer Stand erhalten, wenn von vorn gestartet wurde
_LOCK = threading.Lock()

def _path(folder):
    return os.path.join(folder, NAME)

def key(kind, tmdb, season=None, number=None):
    if kind == "movie":
        return "movie:%s" % tmdb
    return "episode:%s:%d:%d" % (tmdb, int(season or 0), int(number or 0))

def key_of(info):
    """Schluessel aus der Wiedergabe-Info des Dienstes; None, wenn TMDB-ID (oder Folge) fehlt."""
    try:
        if not info.get("tmdb"):
            return None
        if info.get("kind") == "movie":
            return key("movie", info["tmdb"])
        if info.get("season") is None or info.get("number") is None:
            return None
        return key("episode", info["tmdb"], info["season"], info["number"])
    except Exception:
        return None

def load(folder):
    try:
        with open(_path(folder), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def _save(folder, data):
    try:
        os.makedirs(folder, exist_ok=True)
        now = time.time()
        items = sorted(((k, v) for k, v in data.items() if now - float(v.get("ts") or 0) < MAX_AGE),
                       key=lambda kv: kv[1].get("ts", 0), reverse=True)[:KEEP]
        tmp = _path(folder) + ".%d.tmp" % threading.get_ident()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(dict(items), f)
        os.replace(tmp, _path(folder))
    except Exception:
        pass

def get(folder, k):
    return load(folder).get(k) if k else None

def drop(folder, k):
    with _LOCK:
        data = load(folder)
        if data.pop(k, None) is None:
            return False
        _save(folder, data)
        return True

def worth_it(pos, total, min_pct):
    """Lohnt es sich, diese Stelle zu merken?"""
    return bool(total > 0 and MIN_POS <= pos < total - TAIL and pos / total * 100.0 < min_pct)

def save_position(folder, info, min_pct):
    """Aktuelle Stelle merken, wenn sie sich lohnt. Sonst bleibt ein frueherer Stand unveraendert."""
    k = key_of(info)
    pos, total = float(info.get("pos") or 0), float(info.get("total") or 0)
    if not k or not worth_it(pos, total, min_pct):
        return False
    with _LOCK:
        data = load(folder)
        old = data.get(k)
        if old and pos < float(old.get("pos") or 0) and time.time() < float(info.get("keep_old_until") or 0):
            return False
        data[k] = {"pos": int(pos), "total": int(total), "ts": time.time(),
                   "kind": info.get("kind"), "tmdb": str(info.get("tmdb")),
                   "season": info.get("season"), "number": info.get("number"),
                   "title": info.get("title") or "", "label": info.get("label") or ""}
        _save(folder, data)
    return True

def fmt(seconds):
    s = int(seconds or 0)
    h, m, s = s // 3600, (s % 3600) // 60, s % 60
    return "%d:%02d:%02d" % (h, m, s) if h else "%d:%02d" % (m, s)
