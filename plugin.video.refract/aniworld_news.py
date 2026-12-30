# -*- coding: utf-8 -*-
"""AniWorld-Uebersichten lesen: neue Folgen, Kalender und Jahresliste.

Nur oeffentliche Seiten, die man ohne Anmeldung sieht, keine Streams. Hier wird nur
ausgelesen; was damit passiert, entscheidet main.py.
"""
import html
import json
import re
import time
import unicodedata

SITE = "https://" + "aniworld." + "to"
NEWS_URL = SITE + "/neue-episoden"
CAL_URL = SITE + "/api/calendar"

_LINK = re.compile(r"/anime/(?:stream/)?([^/?#\"'\s]+)"
                   r"(?:/(?:staffel-(\d+)(?:/episode-(\d+))?|filme(?:/film-(\d+))?))?")


def year_url(year, page=1):
    return "%s/jahr/%d?sort=release%s" % (SITE, int(year), "&page=%d" % page if page > 1 else "")


def _num(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _slug(text):
    t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "-", t.replace("'", "")).strip("-")


def _absolute(url):
    url = str(url or "")
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("/"):
        return SITE + url
    return url if url.startswith("http") else ""


def _place(url):
    """(name, staffel, folge) aus einem AniWorld-Link; Filme zaehlen als Staffel 0."""
    m = _LINK.search(str(url or ""))
    if not m:
        return "", None, None
    slug, season, episode, film = m.groups()
    if film is not None:
        return slug, 0, int(film)
    return slug, _num(season), _num(episode)


def _stamp(date, clock):
    """Zeitstempel aus '27.12.2026' bzw. '2026-12-27' und '11:05' (Ortszeit des Geraets)."""
    text = str(date or "")
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        year, month, day = (int(x) for x in m.groups())
    else:
        m = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", text)
        if not m:
            return None
        day, month, year = (int(x) for x in m.groups())
    t = re.search(r"(\d{1,2}):(\d{2})", str(clock or "") or text)
    hour, minute = (int(t.group(1)), int(t.group(2))) if t else (0, 0)
    try:
        return time.mktime((year, month, day, hour, minute, 0, 0, 0, -1))
    except (OverflowError, ValueError):
        return None


def parse_new_episodes(page):
    """Zeilen der Seite 'Neue Episoden'. lang: 'dub' (deutsch vertont), 'sub' (deutscher Untertitel), 'en'."""
    out = []
    for row in re.findall(r"<tr\b[^>]*\bdata-kind=[^>]*>(.*?)</tr>", page or "", re.S):
        link = re.search(r"<a\b[^>]*href=\"([^\"]*/anime/[^\"]+)\"[^>]*>(.*?)</a>", row, re.S)
        label = re.search(r"aria-label=\"([^\"]*(?:Synchron|Untertitel)[^\"]*)\"", row)
        if not (link and label):
            continue
        slug, season, episode = _place(link.group(1))
        if season is None or episode is None:
            badge = re.search(r">\s*S0*(\d+)\s*<.*?>\s*E0*(\d+)\s*<", row, re.S)
            if badge:
                season, episode = int(badge.group(1)), int(badge.group(2))
        if not slug or season is None or episode is None:
            continue
        name = html.unescape(label.group(1))
        lang = ("dub" if "Synchron" in name else "sub") if name.startswith("Deutsch") else "en"
        when = re.search(r"(\d{1,2}\.\d{1,2}\.\d{4})\s+(\d{1,2}:\d{2})", row)
        title = html.unescape(re.sub(r"<[^>]+>", "", link.group(2))).strip()
        out.append({"slug": slug, "s": season, "e": episode, "title": title or slug, "lang": lang,
                    "ts": _stamp(when.group(1), when.group(2)) if when else None})
        if "/filme/" in link.group(1):
            out[-1]["film"] = True             # /filme/film-N, sonst waere es nicht von Staffel 0 zu trennen
    return out


def _calendar_lang(entry):
    """'dub' / 'sub' (deutsch), 'en' oder '' - so wie die Kalenderseite selbst ihre Flaggen waehlt."""
    track = entry.get("track") if isinstance(entry.get("track"), dict) else {}
    flags = [f for f in track.get("flags") or [] if isinstance(f, dict)]
    if flags:
        dub = track.get("subtitle") is None
        flag = next((f for f in flags if f.get("role") == ("audio" if dub else "subtitle")), None)
        if flag:
            text = " ".join(str(flag.get(k) or "") for k in ("label", "code", "icon"))
            if re.search(r"(?i)deutsch|german|\bde\b", text):
                return "dub" if dub else "sub"
            return "en"
    old = {1: "dub", 2: "en", 3: "sub", 4: "en"}.get(_num(entry.get("language_id")))
    if old:
        return old
    text = str(entry.get("language") or "")
    if re.search(r"(?i)deutsch|german", text):
        return "sub" if re.search(r"(?i)unter|sub", text) else "dub"
    return "en" if text else ""


def parse_calendar(payload):
    """Eintraege des Kalenders; vertraegt {Datum: [..]} ebenso wie {'days': {Datum: [..]}}."""
    data = json.loads(payload) if isinstance(payload, str) else payload
    for key in ("days", "data"):
        if isinstance(data, dict) and isinstance(data.get(key), (dict, list)):
            data = data[key]
    if isinstance(data, dict):
        pairs = [(day, e) for day, items in data.items() if isinstance(items, list) for e in items]
    else:
        pairs = [(None, e) for e in data] if isinstance(data, list) else []
    out = []
    for day, entry in pairs:
        if not isinstance(entry, dict):
            continue
        slug, season, episode = _place(entry.get("url"))
        title = html.unescape(str(entry.get("title") or "")).strip()
        slug = slug or _slug(title)
        ts = _stamp(entry.get("date") or day, entry.get("time"))
        if not slug or ts is None:
            continue
        if _num(entry.get("season")) is not None:
            season = _num(entry.get("season"))
        if _num(entry.get("episode")) is not None:
            episode = _num(entry.get("episode"))
        out.append({"slug": slug, "s": season, "e": episode, "title": title or slug,
                    "lang": _calendar_lang(entry), "ts": ts,
                    "released": entry.get("released") in (True, 1, "1", "true"),
                    "cover": _absolute(entry.get("cover_url") or entry.get("poster"))})
    return out


def parse_year_page(page):
    """Eine Seite der Jahresliste: {'items': [{'slug','title','cover'}], 'pages': n, 'total': n}."""
    items, seen = [], set()
    for tag, body in re.findall(r"(<a\b[^>]*\bshow-card\b[^>]*>)(.*?)</a>", page or "", re.S):
        href = re.search(r"href=\"([^\"]+)\"", tag)
        slug = _place(href.group(1))[0] if href else ""
        if not slug or slug in seen:
            continue
        seen.add(slug)
        alt = re.search(r"\balt=\"([^\"]*)\"", body)
        img = re.search(r"<img\b[^>]*?\ssrc=\"([^\"]+)\"", body)
        title = html.unescape(alt.group(1)).strip() if alt else ""
        items.append({"slug": slug, "title": title or slug, "cover": _absolute(img.group(1)) if img else ""})
    text = html.unescape(re.sub(r"<[^>]+>", " ", page or ""))
    pager = re.search(r"Seite\s+\d+\s+von\s+(\d+)\s*\W\s*\d+\s*\W\s*\d+\s+von\s+(\d+)", text)
    return {"items": items,
            "pages": int(pager.group(1)) if pager else 1,
            "total": int(pager.group(2)) if pager else len(items)}
