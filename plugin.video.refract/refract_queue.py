# -*- coding: utf-8 -*-
"""Eigene Reihenfolge ("Als Naechstes"): Folgen, Serien und Filme nacheinander abspielen."""
import json
import os

MAX_ENTRIES = 50


def _path(profile):
    return os.path.join(profile, "queue.json")


def load(profile):
    try:
        with open(_path(profile), "r", encoding="utf-8") as f:
            data = json.load(f)
        return [e for e in data if isinstance(e, dict) and e.get("tmdb")]
    except Exception:
        return []


def save(profile, entries):
    try:
        os.makedirs(profile, exist_ok=True)
        tmp = _path(profile) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(entries[:MAX_ENTRIES], f)
        os.replace(tmp, _path(profile))
    except Exception:
        pass


def label(entry):
    if entry.get("kind") == "movie":
        return "%s  (Film)" % entry.get("title")
    return "%s  S%02dE%02d  (%s)" % (entry.get("title"), int(entry.get("season") or 0), int(entry.get("episode") or 0),
                                     "ab hier Rest der Staffel" if entry.get("mode") == "season" else "nur diese Folge")


def move(entries, index, step):
    other = index + step
    if 0 <= index < len(entries) and 0 <= other < len(entries):
        entries[index], entries[other] = entries[other], entries[index]
    return entries


def drop_if_head(profile, kind, tmdb, season=0, episode=0):
    """Wurde der erste Eintrag gerade angesehen (egal wie gestartet), faellt er raus."""
    entries = load(profile)
    if not entries:
        return
    head = entries[0]
    same = str(head.get("tmdb")) == str(tmdb) and head.get("kind") == kind
    if same and kind == "episode":
        same = (int(head.get("season") or 0), int(head.get("episode") or 0)) == (int(season or 0), int(episode or 0))
    if same:
        save(profile, entries[1:])
