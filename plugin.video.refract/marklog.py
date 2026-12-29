# -*- coding: utf-8 -*-
"""Protokoll der Gesehen-Markierungen (fuer 'Rueckgaengig'). Nur Dateizugriff, kein Netz.

action: watched = erstmals eingetragen, rewatch = Wiederholung eingetragen, again = war schon gesehen
(nichts geaendert), unwatched = auf ungesehen gesetzt, skipped = nicht eingetragen (verdaechtiges Ende).
"""
import json
import os
import threading
import time
import uuid

NAME = "mark_log.json"
KEEP = 60
_LOCK = threading.Lock()

def _path(folder):
    return os.path.join(folder, NAME)

def load(folder):
    """Neueste zuerst."""
    try:
        with open(_path(folder), "r", encoding="utf-8") as f:
            data = json.load(f)
        return [e for e in data if isinstance(e, dict) and e.get("id")]
    except Exception:
        return []

def _save(folder, entries):
    try:
        os.makedirs(folder, exist_ok=True)
        tmp = _path(folder) + ".%d.tmp" % threading.get_ident()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(entries[:KEEP], f)
        os.replace(tmp, _path(folder))
    except Exception:
        pass

def add(folder, **fields):
    entry = {"id": uuid.uuid4().hex[:12], "ts": time.time()}
    entry.update({k: v for k, v in fields.items() if v is not None})
    with _LOCK:
        _save(folder, [entry] + load(folder))
    return entry["id"]

def get(folder, entry_id):
    for e in load(folder):
        if e.get("id") == entry_id:
            return e
    return None

def update(folder, entry_id, **fields):
    with _LOCK:
        entries = load(folder)
        for e in entries:
            if e.get("id") == entry_id:
                e.update(fields)
                _save(folder, entries)
                return True
    return False
