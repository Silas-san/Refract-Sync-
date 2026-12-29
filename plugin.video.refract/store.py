# -*- coding: utf-8 -*-
"""Sicheres Speichern: Dienst, Widgets und Listen schreiben in dieselben Dateien."""
import json
import os
import threading
import time


def write_json(path, data, **kw):
    """Erst in eine eigene Zwischendatei, dann austauschen (nie halb geschrieben)."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, **kw)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _lock(path):
    for _ in range(100):                              # hoechstens etwa 5 Sekunden
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            return True
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(path) > 30:
                    os.remove(path)                   # Rest eines abgebrochenen Laufs
                    continue
            except OSError:
                pass
            time.sleep(0.05)
    return False


def _ts(entry):
    return float(entry.get("ts") or 0) if isinstance(entry, dict) else 0.0


def merge_json(path, mine, trim=None):
    """Mischt 'mine' in die Datei: je Schluessel gewinnt der neuere Eintrag (Feld 'ts')."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    lock = path + ".lock"
    if not _lock(lock):
        return False
    try:
        try:
            with open(path, "r", encoding="utf-8") as f:
                disk = json.load(f)
        except Exception:
            disk = {}
        for key, entry in list(mine.items()):
            if key not in disk or _ts(entry) >= _ts(disk[key]):
                disk[key] = entry
        if trim:
            trim(disk)
        write_json(path, disk)
        return True
    finally:
        try:
            os.remove(lock)
        except OSError:
            pass
