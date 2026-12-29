# -*- coding: utf-8 -*-
"""Opening/Ending-Zeiten von AniSkip (api.aniskip.com, Community-Datenbank, nur Anime).
Die Zeiten gelten je MAL-Eintrag und Folge; 'episodeLength' muss zur echten Laufzeit passen
(sonst antwortet AniSkip mit 404) - das nutzen wir, um bei mehreren MAL-Eintraegen den richtigen zu finden."""
import json
import os
import time
import urllib.error
import urllib.request

BASE = "https://api.aniskip.com/v2/skip-times/%s/%s?types=op&types=ed&episodeLength=%d"
_TTL_FOUND = 30 * 86400
_TTL_MISS = 2 * 86400


def _http_json(url, user_agent, timeout=6):
    req = urllib.request.Request(url, headers={"User-Agent": user_agent, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse(payload):
    """{'op': (start, ende), 'ed': (start, ende)} aus der AniSkip-Antwort; leer, wenn nichts gefunden."""
    out = {}
    if not isinstance(payload, dict) or not payload.get("found"):
        return out
    for r in payload.get("results") or []:
        kind = r.get("skipType")
        iv = r.get("interval") or {}
        try:
            a, b = float(iv["startTime"]), float(iv["endTime"])
        except Exception:
            continue
        if kind in ("op", "ed") and b > a and kind not in out:
            out[kind] = (a, b)
    return out


class AniSkip(object):
    def __init__(self, cache_path, user_agent, log=None, fetch=None, now=None):
        self.cache_path, self.ua = cache_path, user_agent
        self.log = log or (lambda m: None)
        self._fetch = fetch or (lambda url: _http_json(url, self.ua))
        self._now = now or time.time
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                self.cache = json.load(f) or {}
        except Exception:
            self.cache = {}

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
            with open(self.cache_path, "w", encoding="utf-8") as f:
                json.dump(self.cache, f)
        except Exception:
            pass

    def _query(self, mal, episode, length):
        """Ergebnis fuer genau diese Kombination; None bei Netzfehler, {} wenn AniSkip nichts hat."""
        try:
            return parse(self._fetch(BASE % (mal, episode, int(round(length)))))
        except urllib.error.HTTPError as err:
            if err.code in (400, 404):
                return {}
            self.log("AniSkip: HTTP %s" % err.code)
            return None
        except Exception as err:
            self.log("AniSkip: nicht erreichbar (%s)" % err)
            return None

    def segments(self, mals, season, number, length, key):
        """Segmente fuer die laufende Folge. mals: MAL-IDs der Serie (Reihenfolge egal)."""
        if not mals or length < 60:
            return {}
        ck = "%s:%s:%s:%d" % (key, season, number, int(length) // 5)
        hit = self.cache.get(ck)
        if hit and self._now() - hit.get("ts", 0) < (_TTL_FOUND if hit.get("seg") else _TTL_MISS):
            return {k: tuple(v) for k, v in (hit.get("seg") or {}).items()}
        ordered = list(mals)
        try:
            pref = sorted(int(m) for m in mals)
            if 1 <= int(season) <= len(pref):
                first = str(pref[int(season) - 1])
                ordered = [first] + [str(m) for m in mals if str(m) != first]
        except Exception:
            pass
        seg, failed = {}, False
        for mal in ordered[:6]:
            got = self._query(mal, number, length)
            if got is None:
                failed = True
                break
            if got:
                seg = got
                break
        if not failed:
            self.cache[ck] = {"ts": self._now(), "seg": {k: list(v) for k, v in seg.items()}}
            self._save()
        return seg
