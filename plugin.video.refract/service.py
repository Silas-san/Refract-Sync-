# -*- coding: utf-8 -*-
"""Hintergrunddienst: periodischer Sync (Refract -> Kodi) und Scrobble
(Kodi -> Refract, lokal und via TMDb Helper)."""
import json
import os
import threading
import time
import traceback

import xbmc
import xbmcaddon
import xbmcgui
from xbmcvfs import translatePath

from refract_api import RefractAPI, RefractError
from sync_engine import IDMap, SyncEngine, log, rpc
import secrets_store

ADDON = xbmcaddon.Addon()

def _api():
    key = secrets_store.get("api_key")   # frisch lesen (z. B. nach QR-Eingabe)
    if not key:
        return None
    return RefractAPI(key, log, max_wait=120)

def _run_pull():
    api = _api()
    if not api:
        return
    engine = SyncEngine(api, ADDON, log)
    engine.run_incremental(notify=False, unmark=ADDON.getSettingBool("pull_unmark"))
    log("Automatischer Sync abgeschlossen")

class _SkipAnime(Exception):
    pass


class RefractService(xbmc.Monitor):
    def __init__(self):
        super().__init__()
        profile = translatePath(ADDON.getAddonInfo("profile"))
        self.idmap = IDMap(profile + "idmap.json")
        self.playing = None
        self._session = 0
        self._lock = threading.Lock()
        self._rebuilding = False

    # ---------- Kodi -> Refract ----------

    def onNotification(self, sender, method, data):
        # Dieser Callback laeuft im Monitor-Thread und darf nicht blockieren:
        # JSON-RPC, sleep und Info-Labels gehoeren in einen eigenen Thread.
        if method == "Player.OnAVStart":
            with self._lock:
                self._session += 1
                session = self._session
            threading.Thread(target=self._start_tracking, args=(data, session), daemon=True).start()
        elif method == "Player.OnStop":
            with self._lock:
                self._session += 1          # noch laufende Erkennung verwerfen
                info = self.playing
                self.playing = None
            if info:
                threading.Thread(target=self._scrobble, args=(info, data), daemon=True).start()

    def _start_tracking(self, data, session):
        """Erkennt den laufenden Titel und verfolgt den Fortschritt (eigener Thread)."""
        info = self._playing_item(data)
        if not info:
            log("Scrobble: laufender Titel nicht erkannt (keine TMDB-ID von Kodi/TMDb Helper) - wird nicht eingetragen")
            return
        log("Scrobble: verfolge %s (%s)" % (info.get("label"), info.get("kind")))
        with self._lock:
            if session != self._session:   # inzwischen gestoppt oder neuer Titel gestartet
                return
            self.playing = info
        self._track_progress(info)

    def _track_progress(self, info):
        """Merkt sich laufend den hoechsten erreichten Fortschritt in Prozent."""
        player = xbmc.Player()
        while not self.abortRequested() and self.playing is info:
            try:
                if player.isPlayingVideo():
                    total = player.getTotalTime()
                    if total > 0:
                        pct = (player.getTime() / total) * 100.0
                        if pct > info.get("max_pct", 0):
                            info["max_pct"] = pct
            except Exception:
                pass
            self.waitForAbort(5)

    def _playing_item(self, data):
        """Merkt sich den gerade gestarteten Film/die Episode (lokal ODER via TMDb Helper)."""
        try:
            payload = json.loads(data) if isinstance(data, str) else (data or {})
            item = payload.get("item") or {}
            kind = item.get("type")

            # 1. Fall: Titel liegt in der lokalen Kodi-Bibliothek
            if kind in ("episode", "movie") and item.get("id") is not None:
                if kind == "movie":
                    movie = rpc("VideoLibrary.GetMovieDetails", movieid=int(item["id"]),
                                properties=["uniqueid", "title", "playcount"]
                                ).get("moviedetails") or {}
                    uid = movie.get("uniqueid") or {}
                    return {
                        "kind": "movie",
                        "tmdb": uid.get("tmdb"),
                        "imdb": uid.get("imdb"),
                        "playcount": movie.get("playcount") or 0,
                        "label": movie.get("title") or "Film",
                    }
                episode = rpc("VideoLibrary.GetEpisodeDetails",
                              episodeid=int(item["id"]),
                              properties=["season", "episode", "tvshowid", "playcount"]
                              ).get("episodedetails") or {}
                show = rpc("VideoLibrary.GetTVDetails", tvshowid=episode.get("tvshowid"),
                           properties=["uniqueid", "title"]).get("tvshowdetails") or {}
                uid = show.get("uniqueid") or {}
                return {
                    "kind": "episode",
                    "tmdb": uid.get("tmdb"),
                    "tvdb": uid.get("tvdb"),
                    "season": episode.get("season"),
                    "number": episode.get("episode"),
                    "playcount": episode.get("playcount") or 0,
                    "label": "%s S%02dE%02d" % (show.get("title") or "?",
                                                episode.get("season") or 0,
                                                episode.get("episode") or 0),
                }

            # 2. Fall: Stream ueber TMDb Helper / xVAULT / anderes Addon (keine lokale DB-ID)
            xbmc.sleep(1500)
            by_url = self._item_from_play_url()
            if by_url:
                return by_url
            win = xbmcgui.Window(10000)
            tmdb_id = (
                xbmc.getInfoLabel("VideoPlayer.UniqueID(tmdb)")
                or win.getProperty("TMDbHelper.Player.TMDb_ID")
            ).strip()
            if not tmdb_id:
                return self._item_from_infolabels(win)

            season_str = (
                xbmc.getInfoLabel("VideoPlayer.Season")
                or win.getProperty("TMDbHelper.Player.Season")
            ).strip()
            ep_str = (
                xbmc.getInfoLabel("VideoPlayer.Episode")
                or win.getProperty("TMDbHelper.Player.Episode")
            ).strip()

            if season_str.isdigit() and ep_str.isdigit():
                title = (
                    xbmc.getInfoLabel("VideoPlayer.TVShowTitle")
                    or xbmc.getInfoLabel("VideoPlayer.Title")
                    or "Serie"
                )
                return {
                    "kind": "episode",
                    "tmdb": tmdb_id,
                    "tvdb": None,
                    "season": int(season_str),
                    "number": int(ep_str),
                    "playcount": 0,
                    "label": "%s S%02dE%02d" % (title, int(season_str), int(ep_str)),
                }

            title = xbmc.getInfoLabel("VideoPlayer.Title") or "Film"
            return {
                "kind": "movie",
                "tmdb": tmdb_id,
                "imdb": None,
                "playcount": 0,
                "label": title,
            }
        except Exception as error:
            log("Scrobble-Vorbereitung fehlgeschlagen: %s" % error)
            return None

    def _item_from_infolabels(self, win):
        """Letzter Weg: Der Player spielt nur eine fertige Stream-Adresse (CDN) ohne IDs. Dann nehmen wir
        IMDb-Nummer oder Titel+Jahr/Staffel/Folge aus den Player-Infos und suchen die TMDB-Id."""
        def lab(name):
            try:
                return (xbmc.getInfoLabel(name) or "").strip()
            except Exception:
                return ""
        title = lab("VideoPlayer.TVShowTitle") or lab("VideoPlayer.Title")
        orig = lab("VideoPlayer.OriginalTitle")
        year = lab("VideoPlayer.Year")
        imdb = lab("VideoPlayer.IMDBNumber") or lab("VideoPlayer.UniqueID(imdb)")
        season, ep = lab("VideoPlayer.Season"), lab("VideoPlayer.Episode")
        mtype = lab("VideoPlayer.Content") or lab("VideoPlayer.DBType")
        try:
            tag = xbmc.Player().getVideoInfoTag()
            title = title or (tag.getTVShowTitle() or tag.getTitle() or "")
            year = year or (str(tag.getYear() or "") if tag.getYear() else "")
            imdb = imdb or (tag.getIMDBNumber() or "")
            tid = tag.getUniqueID("tmdb") if hasattr(tag, "getUniqueID") else ""
            if tid and str(tid).isdigit():
                imdb = imdb  # TMDB-Id direkt aus dem Tag
                if season.isdigit() and ep.isdigit():
                    return {"kind": "episode", "tmdb": str(tid), "tvdb": None, "season": int(season),
                            "number": int(ep), "playcount": 0, "label": "%s S%02dE%02d" % (title or "Serie", int(season), int(ep))}
                return {"kind": "movie", "tmdb": str(tid), "imdb": imdb or None, "playcount": 0, "label": title or "Film"}
        except Exception:
            pass
        import re
        # Hoster haengen Werbung/Jahr an den Titel ("The Nun II (2023) | vide0.net @ ...") -> bereinigen
        title = re.sub(r"\s*\(\d{4}\)\s*$", "", title.split("|")[0].strip()).strip()
        if orig:
            title = orig if not title or title.lower().startswith(orig.lower()) else title
        log("Scrobble: Player-Infos: Titel=%r Original=%r Jahr=%r IMDb=%r Staffel=%r Folge=%r Typ=%r"
            % (title, orig, year, imdb, season, ep, mtype))
        is_ep = season.isdigit() and ep.isdigit() and int(ep) > 0
        if not is_ep and imdb.startswith("tt"):
            return {"kind": "movie", "tmdb": None, "imdb": imdb, "playcount": 0, "label": title or "Film"}
        if not (title or orig):
            return None
        try:
            import urllib.parse
            import main as refract_main
            kind = "tv" if is_ep else "movie"
            names = set(self._norm_name(n) for n in (title, orig) if n)
            hits = []
            for q in [n for n in (title, orig) if n]:
                path = "search/%s?query=%s" % (kind, urllib.parse.quote(q))
                if year.isdigit() and not is_ep:
                    path += "&year=" + year
                for r in (refract_main.fetch_tmdb_json(path).get("results") or [])[:8]:
                    nm = set(self._norm_name(r.get(k) or "") for k in ("title", "original_title", "name", "original_name"))
                    if names & nm and r.get("id") not in [h.get("id") for h in hits]:
                        hits.append(r)
                if hits:
                    break
            if len(hits) != 1:
                log("Scrobble: Titelsuche nicht eindeutig (%d Treffer fuer %r) - wird nicht eingetragen" % (len(hits), title))
                return None
            tid = str(hits[0]["id"])
            if is_ep:
                return {"kind": "episode", "tmdb": tid, "tvdb": None, "season": int(season), "number": int(ep),
                        "playcount": 0, "label": "%s S%02dE%02d" % (title, int(season), int(ep))}
            return {"kind": "movie", "tmdb": tid, "imdb": None, "playcount": 0, "label": title or orig}
        except Exception as error:
            log("Scrobble: Titelsuche fehlgeschlagen: %s" % error)
            return None

    @staticmethod
    def _norm_name(text):
        import re
        return re.sub(r"[^0-9a-z\u00c0-\uffff]+", "", (text or "").lower())

    @staticmethod
    def _item_from_play_url():
        """Liest TMDB-Id, Staffel und Folge aus der Abspiel-Adresse des Addons (z. B. xVAULT/TMDb Helper):
        plugin://...?mediatype=tvshow&tmdb_id=299144&season=1&episode=20"""
        try:
            import urllib.parse
            url = xbmc.Player().getPlayingFile() or ""
        except Exception:
            return None
        if "?" not in url:
            return None
        q = {k: v[0] for k, v in urllib.parse.parse_qs(url.split("?", 1)[1]).items() if v}
        tmdb = (q.get("tmdb_id") or q.get("tmdb") or "").strip()
        if not tmdb.isdigit():
            return None
        title = q.get("title") or q.get("tvshowtitle") or xbmc.getInfoLabel("VideoPlayer.Title") or "?"
        season, ep = (q.get("season") or "").strip(), (q.get("episode") or "").strip()
        mtype = (q.get("mediatype") or q.get("type") or "").lower()
        if season.isdigit() and ep.isdigit() and mtype not in ("movie", "film"):
            return {"kind": "episode", "tmdb": tmdb, "tvdb": None, "season": int(season),
                    "number": int(ep), "playcount": 0,
                    "label": "%s S%02dE%02d" % (title, int(season), int(ep))}
        if mtype in ("movie", "film") or not (season or ep):
            imdb = (q.get("imdb_id") or q.get("imdb") or "").strip() or None
            return {"kind": "movie", "tmdb": tmdb, "imdb": imdb, "playcount": 0, "label": title}
        return None

    def _scrobble(self, info, stop_data):
        try:
            if not ADDON.getSettingBool("scrobble_enabled"):
                log("Scrobble: aus (Einstellung 'Automatisch als gesehen markieren' ist deaktiviert)")
                return
            payload = json.loads(stop_data) if isinstance(stop_data, str) else (stop_data or {})
            min_pct = ADDON.getSettingInt("scrobble_percent") or 85
            reached = info.get("max_pct", 0) >= min_pct
            if not payload.get("end") and not reached:
                log("Scrobble: %s nicht eingetragen - nur %d%% gesehen (Schwelle %d%%)"
                    % (info.get("label"), int(info.get("max_pct", 0)), min_pct))
                return
            if (info.get("playcount") or 0) > 0 and not ADDON.getSettingBool("scrobble_rewatches"):
                log("Scrobble: %s uebersprungen - schon gesehen (Wiederholungen aus)" % info.get("label"))
                return
            api = _api()
            if not api:
                log("Scrobble: kein API-Key")
                return
            log("Scrobble: trage %s bei Refract ein" % info.get("label"))
            if info.get("kind") == "movie":
                self._scrobble_movie(api, info)
            else:
                self._scrobble_episode(api, info)
        except RefractError as error:
            log("Scrobble fehlgeschlagen: %s" % error)
        except Exception as error:
            log("Scrobble-Fehler: %s" % error)

    def _scrobble_movie(self, api, info):
        refract_id = None
        for kind, value in (("tmdb", info.get("tmdb")), ("imdb", info.get("imdb"))):
            if not value:
                continue
            cache_kind = "movie_" + kind
            refract_id = self.idmap.get(cache_kind, value)
            if not refract_id:
                refract_id = api.resolve_refract_id(kind, value, title_type="movie")
                if refract_id:
                    self.idmap.put(cache_kind, value, refract_id)
            if refract_id:
                break
        if not refract_id:
            log("Keine Refract-Id gefunden fuer Film %s" % info.get("label"))
            return
        api.mark_movie_play(refract_id)
        xbmcgui.Dialog().notification("Refract Sync", "%s gesehen" % info.get("label"))

    def _scrobble_episode(self, api, info):
        refract_id = None
        for kind, value in (("tmdb", info.get("tmdb")), ("tvdb", info.get("tvdb"))):
            if not value:
                continue
            refract_id = self.idmap.get(kind, value)
            if not refract_id:
                refract_id = api.resolve_refract_id(kind, value)
                if refract_id:
                    self.idmap.put(kind, value, refract_id)
            if refract_id:
                break
        if not refract_id:
            log("Keine Refract-Id gefunden fuer %s" % info.get("label"))
            return
        api.mark_episode(refract_id, info["season"], info["number"], watched=True)
        try:
            cache_file = translatePath(ADDON.getAddonInfo("profile")) + "watched_cache.json"
            if os.path.exists(cache_file):
                with open(cache_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                target = data["sets"] if (isinstance(data, dict) and "sets" in data) else data
                ep_pair = [int(info["season"]), int(info["number"])]
                for k, v in (("refract", refract_id), ("tmdb", info.get("tmdb")), ("tvdb", info.get("tvdb"))):
                    if v:
                        key = "%s:%s" % (k, v)
                        eps = target.setdefault(key, [])
                        if ep_pair not in eps:
                            eps.append(ep_pair)
                tmp = cache_file + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f)
                os.replace(tmp, cache_file)
        except Exception:
            pass
        xbmcgui.Dialog().notification("Refract Sync", "%s gesehen" % info.get("label"))

    # ---------- Gesehen-Verlauf (Haekchen) im Hintergrund ----------

    WATCHED_REBUILD_AFTER = 6 * 3600     # Verlauf hoechstens alle 6 Stunden neu laden

    def _maybe_rebuild_watched(self):
        """Haelt den lokalen Verlauf aktuell. Das Plugin liest ihn nur noch, es laedt nichts."""
        import main as refract_main
        age = refract_main.watched_cache_age()
        wanted = os.path.exists(refract_main._WATCHED_REFRESH_FLAG)
        if not (age is None or age > self.WATCHED_REBUILD_AFTER or wanted):
            return False
        api = _api()
        if not api:
            return False
        api.max_wait = 120
        log("Gesehen-Verlauf wird im Hintergrund geladen")
        return refract_main.rebuild_watched_cache(api, self.waitForAbort)

    def _rebuild_watched_safe(self):
        self._rebuilding = True
        try:
            self._maybe_rebuild_watched()
        except Exception:
            log("Verlauf-Aufbau fehlgeschlagen:\n%s" % traceback.format_exc())
        finally:
            self._rebuilding = False

    # ---------- Sync-Schleife ----------

    def run(self):
        interval_hours = max(1, ADDON.getSettingInt("sync_interval") or 6)
        next_sync = time.time() + 60
        next_news = time.time() + 120
        next_watched = time.time() + 90
        next_genre = time.time() + 300
        while not self.abortRequested():
            if ADDON.getSettingBool("pull_enabled") and time.time() >= next_sync:
                next_sync = time.time() + interval_hours * 3600
                try:
                    _run_pull()
                except Exception as error:
                    log("Sync fehlgeschlagen: %s" % error)
                    xbmcgui.Dialog().notification(
                        "Refract Sync", "Sync fehlgeschlagen (siehe Log)",
                        xbmcgui.NOTIFICATION_ERROR)
            if time.time() >= next_watched:
                next_watched = time.time() + 600
                if not self._rebuilding:
                    # Eigener Thread: der Aufbau kann bei Rate-Limit Minuten warten
                    threading.Thread(target=self._rebuild_watched_safe, daemon=True).start()
            if time.time() >= next_news:
                next_news = time.time() + 12 * 3600
                try:
                    if not ADDON.getSettingBool("anime_features"):
                        raise _SkipAnime()
                    import main as refract_main
                    refract_main._sync_season_background()
                    log("Season-/News-Abgleich im Hintergrund fertig")
                except _SkipAnime:
                    pass
                except Exception:
                    # Nicht mehr verschlucken: sonst faellt ein kaputter Import nie auf
                    log("Season-/News-Abgleich fehlgeschlagen:\n%s" % traceback.format_exc())
            if time.time() >= next_genre:
                next_genre = time.time() + 3 * 3600
                if ADDON.getSettingBool("genre_sort_auto"):
                    try:
                        import main as refract_main
                        api = _api()
                        if api:
                            api.max_wait = 120
                            refract_main.run_genre_sort(api, max_lookups=200, max_adds=120,
                                                        cancelled_fn=self.abortRequested)
                    except Exception:
                        log("Genre-Sortierung fehlgeschlagen:\n%s" % traceback.format_exc())
            self.waitForAbort(30)


if __name__ == "__main__":
    RefractService().run()
