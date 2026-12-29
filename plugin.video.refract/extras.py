# -*- coding: utf-8 -*-
"""Status-Seite, Sicherung, Warteliste "Auf DUB warten", Wochenkalender und Rueckblick (ohne Kodi testbar)."""
import json
import os
import re
import time

import store

import state_merge

DAY = 86400
ERROR_WORDS = ("fehlgeschlagen", "Fehler", "uebersprungen", "Warnung", "nicht erreichbar", "nicht brauchbar")
USER_FIELDS = ("_manual", "_lang", "_conf", "_as_no", "_why", "_prev", "_pushed_lang", "_via")
SECRET = re.compile(r"(?i)((?:api_?key|token)=|bearer\s+)[^\s&'\"]+")
WEEKDAYS = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")


def load(profile, name, default):
    try:
        with open(os.path.join(profile, name), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, type(default)) else default
    except Exception:
        return default


def save(profile, name, data):
    store.write_json(os.path.join(profile, name), data)


# ---------- News-Drosselung ----------
NEWS_MIN_AGE = 150 * 60          # 2,5 Stunden


def news_is_recent(profile, now=None):
    return (now or time.time()) - float(load(profile, "news_fetch.json", {}).get("ts") or 0) < NEWS_MIN_AGE


def news_fetched(profile, now=None):
    save(profile, "news_fetch.json", {"ts": now or time.time()})


# ---------- Fehler merken und Status ----------
def note_error(profile, msg, now=None):
    if any(w in msg for w in ERROR_WORDS):
        errors = load(profile, "last_errors.json", [])
        errors.append([now or time.time(), SECRET.sub(r"\1***", msg)[:220]])
        save(profile, "last_errors.json", errors[-25:])


def when(ts):
    return time.strftime("%d.%m. %H:%M", time.localtime(ts)) if ts else "noch nie"


def status_text(profile, version="?"):
    try:
        full = os.path.getmtime(os.path.join(profile, "season_last_sync.txt"))
    except OSError:
        full = 0
    saved = load(profile, "local_dub_watchlist.json", [])
    season = [x for x in saved if "_s_idx" in x]
    count = lambda cond: sum(1 for x in season if cond(x))
    hints = load(profile, "list_dub_hints.json", {})
    amap = load(profile, "anime_map_cache.json", {})
    anisearch = load(profile, "anisearch_cache.json", {})
    changes = load(profile, "season_changes.json", {})
    last_seen = float(changes.get("last_seen") or 0)
    lines = ["Version %s" % version, "",
             "Voller Season-Abgleich zuletzt: %s" % when(full),
             "Naechster voller fruehestens: %s (beim 12-Stunden-Lauf danach, solange Kodi laeuft)"
             % (when(full + DAY) if full else "beim naechsten Lauf"),
             "News zuletzt geholt: %s" % when(load(profile, "news_fetch.json", {}).get("ts")),
             "AniSearch-Daten: %s" % when((anisearch.get("dubs") or {}).get("ts")),
             "Zuordnungsliste: %s (%s)" % (when(amap.get("ts")), amap.get("source") or "-"),
             "",
             "Season-Titel: %d" % len(season),
             "  DUB %d | SUB %d | offen %d | von dir festgelegt %d" % (
                 count(lambda x: x.get("_lang") == "dub"), count(lambda x: x.get("_lang") == "sub"),
                 count(lambda x: x.get("_lang") in (None, "other")), count(lambda x: x.get("_manual"))),
             "SUB-Liste mit deutscher Synchro: %d" % sum(
                 1 for h in (hints.get("hints") or {}).values() if h.get("status") == "dubbed" and not h.get("wait")),
             "Auf DUB wartend: %d" % len(wait_titles(profile)),
             "Ungelesene Aenderungen: %d" % sum(1 for e in changes.get("events") or [] if float(e.get("ts") or 0) > last_seen),
             "",
             "Letzte Fehler und Warnungen:"]
    errors = load(profile, "last_errors.json", [])
    lines += ["  %s  %s" % (when(ts), msg) for ts, msg in reversed(errors[-8:])] or ["  keine"]
    return "\n".join(lines)


# ---------- Auf DUB warten ----------
def wait_all(profile):
    return load(profile, "waitlist.json", {})


def wait_titles(profile):
    """Noch wartende Titel: {tmdb: {...}}"""
    return {t: v for t, v in wait_all(profile).items() if not v.get("done")}


def wait_add(profile, tmdb_id, title, title_type="show", year=None, now=None):
    data = wait_all(profile)
    data[str(tmdb_id)] = {"title": title, "type": title_type, "year": year, "added": now or time.time(), "done": 0}
    save(profile, "waitlist.json", data)


def wait_remove(profile, tmdb_id):
    data = wait_all(profile)
    if data.pop(str(tmdb_id), None) is not None:
        save(profile, "waitlist.json", data)


def wait_check(profile, dub_tmdb, saved, hints, now=None):
    """Markiert wartende Titel, die es jetzt auf Deutsch gibt. Rueckgabe: [(tmdb, titel, quelle)]."""
    data = wait_all(profile)
    season_dub = {str((x.get("ids") or {}).get("tmdb")) for x in saved
                  if x.get("_lang") == "dub" and x.get("_conf") == "ok"}
    found = []
    for tid, v in data.items():
        if v.get("done"):
            continue
        hint = hints.get(tid) or {}
        source = ("deine GER-DUB-Liste" if tid in dub_tmdb else "Season-Liste" if tid in season_dub
                  else (hint.get("src") or "AniSearch") if hint.get("status") == "dubbed" else None)
        if source:
            v["done"], v["via"] = now or time.time(), source
            found.append((tid, v.get("title") or "?", source))
    if found:
        save(profile, "waitlist.json", data)
    return found


# ---------- Diese Woche ----------
def week(entries, own_ids, now=None):
    """[(zeit, geschaetzt, eigen, eintrag)] der naechsten 7 Tage, nach Zeit sortiert."""
    now = now or time.time()
    out = []
    for x in entries:
        at = x.get("_next_at")
        if not at:
            continue
        estimated = False
        while at < now - 6 * 3600 and now - x["_next_at"] < 21 * DAY:      # Daten aelter: woechentlich weiterrechnen
            at, estimated = at + 7 * DAY, True
        if now - 6 * 3600 <= at <= now + 7 * DAY:
            tid = str((x.get("ids") or {}).get("tmdb"))
            out.append((at, estimated, bool(x.get("_owned")) or tid in own_ids, x))
    return sorted(out, key=lambda r: r[0])


def day_label(ts):
    t = time.localtime(ts)
    return "%s %02d:%02d" % (WEEKDAYS[t.tm_wday], t.tm_hour, t.tm_min)


# ---------- Wochenrueckblick ----------
def recap_text(events, now=None, days=7):
    now = now or time.time()
    recent = [e for e in events if now - float(e.get("ts") or 0) <= days * DAY]
    groups = (("Neu auf Deutsch", ("dub", "liste", "as", "wait")), ("Neue Staffeln und Titel", ("staffel", "neu")),
              ("DUB zurueckgenommen", ("undub",)))
    lines = []
    for heading, kinds in groups:
        rows, seen = [], set()
        for e in sorted(recent, key=lambda e: -float(e.get("ts") or 0)):
            if e.get("kind") in kinds and e.get("title") not in seen:
                seen.add(e.get("title"))
                rows.append("  %s - %s" % (e.get("title"), e.get("short") or ""))
        if rows:
            lines += ["%s (%d):" % (heading, len(rows))] + rows + [""]
    return "\n".join(lines).strip() or "In den letzten %d Tagen hat sich nichts geaendert." % days


# ---------- Sicherung ----------
def collect(profile, now=None):
    saved = load(profile, "local_dub_watchlist.json", [])
    return {"format": 1, "created": now or time.time(),
            "entries": [x for x in saved if x.get("_manual") or x.get("_as_no") or "_s_idx" not in x],
            "season_ignored": load(profile, "season_ignored.json", []),
            "list_ignored": load(profile, "list_dub_hints.json", {}).get("ignored") or [],
            "waitlist": wait_all(profile),
            "slugs": load(profile, "xstream_slugs.json", {}),
            "overrides": load(profile, "season_overrides.json", {}),   # TMDB-Zuordnungen von Hand
            "lang_pref": load(profile, "lang_pref.json", {}),          # Sprache pro Serie
            "conflict_ignore": load(profile, "conflict_ignore.json", []),
            "resume": load(profile, "resume_points.json", {})}


def restore(profile, data):
    """Fuegt eine Sicherung ein (ergaenzt und ueberschreibt nur deine eigenen Entscheidungen)."""
    if not isinstance(data, dict) or data.get("format") != 1:
        raise ValueError("Keine Refract-Sicherung")
    saved = load(profile, "local_dub_watchlist.json", [])
    index = {state_merge.key(x): x for x in saved}
    updated = added = 0
    for entry in data.get("entries") or []:
        old = index.get(state_merge.key(entry))
        if old is None:
            saved.append(entry)
            added += 1
        else:
            for f in USER_FIELDS:
                if f in entry:
                    old[f] = entry[f]
            updated += 1
    save(profile, "local_dub_watchlist.json", saved)
    ignored = sorted(set(map(str, load(profile, "season_ignored.json", []))) | set(map(str, data.get("season_ignored") or [])))
    save(profile, "season_ignored.json", ignored)
    hints = load(profile, "list_dub_hints.json", {})
    hints["ignored"] = sorted(set(hints.get("ignored") or []) | set(data.get("list_ignored") or []))
    save(profile, "list_dub_hints.json", hints)
    skip = sorted(set(load(profile, "conflict_ignore.json", [])) | set(data.get("conflict_ignore") or []))
    if skip:
        save(profile, "conflict_ignore.json", skip)
    points = load(profile, "resume_points.json", {})
    for k, v in (data.get("resume") or {}).items():          # die neuere Stelle gewinnt
        if float(v.get("ts") or 0) > float((points.get(k) or {}).get("ts") or 0):
            points[k] = v
    if points:
        save(profile, "resume_points.json", points)
    for name, part in (("waitlist.json", data.get("waitlist")), ("xstream_slugs.json", data.get("slugs")),
                       ("season_overrides.json", data.get("overrides")), ("lang_pref.json", data.get("lang_pref"))):
        if part:
            merged = load(profile, name, {})
            merged.update(part)
            save(profile, name, merged)
    return {"updated": updated, "added": added, "ignored": len(ignored)}
