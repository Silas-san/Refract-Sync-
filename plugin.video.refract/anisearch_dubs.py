# -*- coding: utf-8 -*-
"""AniSearch als Zweitmeinung: Gibt es eine deutsche Synchro?

Quelle der Daten: aniSearch (https://www.anisearch.com), Database API (api.anisearch.com).
Nur lesend. Zwei Abrufe pro Tag, jeder Endpunkt hoechstens einmal je 24 Stunden (ohne Token):
  - dubs:       aniSearch-ID  -> Status der deutschen Synchro (dubbed/planned/paused/canceled)
  - associated: MyAnimeList-ID -> aniSearch-ID(s)   (?source=myanimelist)

Das Modul kennt kein Kodi (kein xbmc-Import), damit es sich ausserhalb von Kodi testen laesst.
Faellt die API aus oder aendert sich ihr Format, bleiben die zuletzt gespeicherten Daten
unveraendert und es wird spaeter erneut versucht.
"""
import json
import os
import time
import urllib.error
import urllib.request

API_BASE = "https://api.anisearch.com/v1/anime/"

_TTL = 25 * 3600          # etwas ueber dem 24-Stunden-Limit der API
_BACKOFF = 6 * 3600       # nach einem Fehler so lange nicht erneut versuchen
_RANK = {"none": 0, "canceled": 1, "paused": 2, "planned": 3, "dubbed": 4}
_DE_STATES = ("dubbed", "planned", "paused", "canceled")


def parse_dubs(data):
    """{'7': {'dubbed': ['ja','en','de'], 'canceled': ['es']}, ...} -> {'7': 'dubbed'} (nur Deutsch)."""
    if not isinstance(data, dict):
        raise ValueError("dubs: unerwartetes Format")
    out = {}
    for aid, entry in data.items():
        if not isinstance(entry, dict):
            continue
        best = None
        for state in _DE_STATES:
            langs = entry.get(state)
            if isinstance(langs, list) and "de" in langs and (best is None or _RANK[state] > _RANK[best]):
                best = state
        if best:
            out[str(aid)] = best
    return out


def parse_associated(data):
    """{'5114': [5048], ...} (source=myanimelist) -> {'5114': [5048]} mit ganzzahligen IDs."""
    if not isinstance(data, dict):
        raise ValueError("associated: unerwartetes Format")
    out = {}
    for mal, ids in data.items():
        if isinstance(ids, list):
            good = [int(i) for i in ids if isinstance(i, int) or (isinstance(i, str) and i.isdigit())]
            if good:
                out[str(mal)] = good
    return out


def _get_json(path, user_agent, timeout=90):
    req = urllib.request.Request(API_BASE + path, headers={
        "User-Agent": user_agent, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class AniSearch:
    def __init__(self, cache_path, user_agent, log=None, now=None, fetch=None):
        self.cache_path = cache_path
        self.user_agent = user_agent
        self.log = log or (lambda msg: None)
        self._now = now or time.time
        self._fetch = fetch or _get_json
        self.cache = self._load()

    # ---------- Zwischenspeicher ----------
    def _load(self):
        try:
            if os.path.exists(self.cache_path):
                with open(self.cache_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
        return {}

    def _save(self):
        # Vor dem Schreiben den Stand auf der Platte einmischen: Dienst und Plugin koennen
        # gleichzeitig laufen, und ein veralteter Abschnitt darf einen frischen nie ueberschreiben.
        disk = self._load()
        for name in ("dubs", "assoc"):
            mine, theirs = self.cache.get(name) or {}, disk.get(name) or {}
            if theirs.get("data") and theirs.get("ts", 0) > mine.get("ts", 0):
                merged = dict(theirs)
                merged["next_try"] = max(mine.get("next_try", 0), theirs.get("next_try", 0))
                self.cache[name] = merged
        try:
            os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
            tmp = self.cache_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.cache, f)
            os.replace(tmp, self.cache_path)
        except Exception as err:
            self.log("AniSearch: Zwischenspeicher nicht schreibbar (%s)" % err)

    # ---------- Abruf ----------
    def _refresh_section(self, name, path, parser):
        """True, wenn sich am Zwischenspeicher etwas geaendert hat."""
        sec = self.cache.setdefault(name, {})
        now = self._now()
        if sec.get("data") and now - sec.get("ts", 0) < _TTL:
            return False
        if now < sec.get("next_try", 0):
            return False
        try:
            data = parser(self._fetch(path, self.user_agent))
            if not data:
                raise ValueError("leere Antwort")
        except urllib.error.HTTPError as err:
            wait = _BACKOFF
            if err.code == 429:
                try:
                    wait = max(int(err.headers.get("Retry-After") or 0), 300)
                except (TypeError, ValueError):
                    wait = 3600
            sec["next_try"] = now + wait
            self.log("AniSearch %s: HTTP %s, naechster Versuch in %d Min." % (name, err.code, wait // 60))
            return True
        except Exception as err:
            sec["next_try"] = now + _BACKOFF
            self.log("AniSearch %s: Abruf fehlgeschlagen (%s)" % (name, err))
            return True
        sec["data"], sec["ts"], sec["next_try"] = data, now, 0
        self.log("AniSearch %s: %d Eintraege geladen" % (name, len(data)))
        return True

    def refresh(self):
        """Laedt faellige Daten nach. True, wenn Synchro-Liste und Zuordnung vorhanden sind."""
        changed = self._refresh_section("dubs", "dubs", parse_dubs)
        changed = self._refresh_section("assoc", "associated?source=myanimelist", parse_associated) or changed
        if changed:
            self._save()
        return self.ready()

    def ready(self):
        return bool((self.cache.get("dubs") or {}).get("data") and (self.cache.get("assoc") or {}).get("data"))

    # ---------- Abfrage ----------
    def as_ids_for_mal(self, mal_id):
        """aniSearch-IDs zu einer MAL-ID (leer, wenn nicht zugeordnet)."""
        if not self.ready() or not mal_id:
            return []
        return list(self.cache["assoc"]["data"].get(str(mal_id)) or [])

    def status_for_as(self, as_id):
        """'dubbed' | 'planned' | 'paused' | 'canceled' | 'none' fuer eine aniSearch-ID (None, wenn keine Daten)."""
        if not self.ready():
            return None
        return self.cache["dubs"]["data"].get(str(as_id)) or "none"

    def status_for_mal(self, mal_id):
        """'dubbed' | 'planned' | 'paused' | 'canceled' | 'none' (AniSearch kennt keine deutsche Synchro)
        oder None (MAL-ID ist bei AniSearch nicht zugeordnet: unbekannt)."""
        ids = self.as_ids_for_mal(mal_id)
        if not ids:
            return None
        best = "none"
        for aid in ids:
            st = self.status_for_as(aid)
            if _RANK[st] > _RANK[best]:
                best = st
        return best
