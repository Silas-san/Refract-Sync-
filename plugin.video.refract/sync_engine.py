# -*- coding: utf-8 -*-
"""Abgleich Refract -> Kodi: gesehenen Episoden-Status in die lokale
Kodi-Bibliothek schreiben (per JSON-RPC, gegen die Video-Datenbank)."""
import json
import os
import time

import xbmc
import xbmcaddon
import xbmcgui
from xbmcvfs import translatePath

from refract_api import RefractError


def log(msg):
    xbmc.log("[plugin.video.refract] %s" % msg, xbmc.LOGINFO)


def rpc(method, **params):
    request = {"jsonrpc": "2.0", "method": method, "params": params, "id": 1}
    response = json.loads(xbmc.executeJSONRPC(json.dumps(request)))
    if response.get("error"):
        raise RuntimeError("JSON-RPC %s: %s" % (method, response["error"]))
    return response.get("result") or {}


class KodiLibrary:
    """Lese-/Schreibzugriff auf die lokale Kodi-Videobibliothek."""

    def shows(self):
        return rpc("VideoLibrary.GetTVShows",
                   properties=["uniqueid", "title"]).get("tvshows") or []

    def episodes(self, tvshowid):
        return rpc("VideoLibrary.GetEpisodes", tvshowid=int(tvshowid),
                   properties=["season", "episode", "playcount"]).get("episodes") or []

    def set_watched(self, episodeid, watched):
        rpc("VideoLibrary.SetEpisodeDetails",
            episodeid=int(episodeid), playcount=1 if watched else 0)

    @staticmethod
    def external_ids(show):
        uid = show.get("uniqueid") or {}
        return {kind: uid.get(kind) for kind in ("tmdb", "tvdb") if uid.get(kind)}

    def movies(self):
        return rpc("VideoLibrary.GetMovies",
                   properties=["uniqueid", "title", "playcount"]).get("movies") or []

    def set_movie_watched(self, movieid, watched):
        rpc("VideoLibrary.SetMovieDetails",
            movieid=int(movieid), playcount=1 if watched else 0)

    @staticmethod
    def movie_external_ids(movie):
        uid = movie.get("uniqueid") or {}
        return {kind: uid.get(kind) for kind in ("tmdb", "imdb") if uid.get(kind)}


class IDMap:
    """Cache: externe Id (tmdb/tvdb) -> Refract-Id, fuer den Scrobble."""

    def __init__(self, path):
        self.path = path
        try:
            with open(path, "r", encoding="utf-8") as handle:
                self.data = json.load(handle)
        except Exception:
            self.data = {}

    def get(self, kind, external_id):
        return self.data.get(kind, {}).get(str(external_id))

    def put(self, kind, external_id, refract_id):
        self.data.setdefault(kind, {})[str(external_id)] = refract_id
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(self.data, handle)
            os.replace(tmp, self.path)
        except Exception as error:
            log("IDMap konnte nicht gespeichert werden: %s" % error)


class CursorStore:
    """Merkt sich die Sync-Position im Refract-Aenderungs-Feed."""

    def __init__(self, path):
        self.path = path
        self.cursor = None
        try:
            with open(path, "r", encoding="utf-8") as handle:
                self.cursor = json.load(handle).get("cursor")
        except Exception:
            self.cursor = None

    def set(self, cursor):
        self.cursor = cursor
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump({"cursor": cursor}, handle)
            os.replace(tmp, self.path)
        except Exception as error:
            log("Sync-Cursor konnte nicht gespeichert werden: %s" % error)

    def clear(self):
        self.set(None)


class SyncEngine:
    def __init__(self, api, addon, log_fn=None):
        self.api = api
        self.log = log_fn or log
        profile = translatePath(addon.getAddonInfo("profile"))
        self.idmap = IDMap(os.path.join(profile, "idmap.json"))
        self.cursor = CursorStore(os.path.join(profile, "sync_cursor.json"))
        self.lock_path = os.path.join(profile, "sync.lock")

    # ---------- Sperre gegen parallele Syncs (Plugin + Dienst) ----------

    LOCK_MAX_AGE = 20 * 60  # Sekunden; aeltere Sperren gelten als verwaist

    def _acquire_lock(self):
        try:
            os.makedirs(os.path.dirname(self.lock_path), exist_ok=True)
        except Exception:
            pass
        for _ in range(2):
            try:
                fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(int(time.time())).encode("ascii"))
                os.close(fd)
                return True
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(self.lock_path) > self.LOCK_MAX_AGE:
                        os.remove(self.lock_path)   # verwaist -> nochmal versuchen
                        continue
                except Exception:
                    pass
                return False
            except Exception as error:
                self.log("Sync-Sperre nicht moeglich (%s), fahre ohne fort" % error)
                return True
        return False

    def _release_lock(self):
        try:
            os.remove(self.lock_path)
        except Exception:
            pass

    # ---------- Refract -> Kodi ----------

    def sync_show_by_ids(self, refract=None, tmdb=None, tvdb=None):
        """Gleicht nur eine Serie ab (Kontextmenue im Plugin)."""
        lib = KodiLibrary()
        index = self._kodi_index(lib)
        show = self._find_in_index(index, {"tmdb": tmdb, "tvdb": tvdb})
        if not show:
            self.log("Serie nicht in der Kodi-Bibliothek gefunden")
            return 0
        want = self.api.watched_sets_for_show(refract=refract, tmdb=tmdb, tvdb=tvdb)
        return self._apply_watched(lib, show, want, unmark=True)

    def run(self, notify=True, unmark=True):
        """Vollstaendiger Abgleich: Serien und Filme."""
        lib = KodiLibrary()
        index = self._kodi_index(lib)
        movies = lib.movies()
        matched = 0
        changed = 0
        if index:
            # API nur anfragen, wenn es in Kodi ueberhaupt Serien abzugleichen gibt
            watched = self.api.watched_sets()
            for item in self.api.library(title_type="show"):
                if (item.get("type") or "show") != "show":
                    continue
                ids = item.get("ids") or {}
                show = self._find_in_index(index, ids)
                if not show:
                    continue
                matched += 1
                want = set()
                for kind in ("refract", "tmdb", "tvdb"):
                    value = ids.get(kind)
                    if value is not None:
                        want |= watched.get((kind, str(value)), set())
                changed += self._apply_watched(lib, show, want, unmark)
        if movies:
            changed += self.run_movies(unmark=unmark)
        self.log("Sync fertig: %d Serien abgeglichen, %d Eintraege aktualisiert" % (matched, changed))
        if notify:
            xbmcgui.Dialog().notification(
                "Refract Sync",
                "%d Serien abgeglichen, %d Eintraege aktualisiert" % (matched, changed))
        return changed

    # ---------- Inkrementeller Sync (nur Aenderungen) ----------

    def run_incremental(self, notify=True, unmark=True, force_full=False):
        """Sync mit Sperre: laeuft schon einer (Plugin oder Dienst), wird uebersprungen."""
        if not self._acquire_lock():
            self.log("Sync laeuft bereits (anderer Prozess), uebersprungen")
            if notify:
                xbmcgui.Dialog().notification("Refract Sync", "Ein Sync laeuft bereits")
            return 0
        try:
            return self._run_incremental(notify, unmark, force_full)
        finally:
            self._release_lock()

    def _run_incremental(self, notify=True, unmark=True, force_full=False):
        """Erster Sync: komplett (und Cursor merken). Danach nur Aenderungen.

        force_full=True holt alles noch einmal (Schalter in den Einstellungen
        oder verlorener Cursor). Bei SYNC_RESET_REQUIRED (410) startet der
        Komplett-Sync automatisch neu.
        """
        probe = KodiLibrary()
        if not probe.shows() and not probe.movies():
            # Z. B. reines Streaming ueber TMDb Helper: es gibt nichts abzugleichen
            self.log("Kodi-Bibliothek ist leer, Sync uebersprungen (keine API-Anfragen)")
            if notify:
                xbmcgui.Dialog().notification(
                    "Refract Sync", "Kodi-Bibliothek ist leer - nichts abzugleichen")
            return 0

        if force_full or self.cursor.cursor is None:
            # Head VOR dem Komplett-Sync merken, aber erst danach speichern:
            # Schlaegt der Sync fehl, geht keine Aenderung verloren.
            head = self.api.changes_head()
            changed = self.run(notify=False, unmark=unmark)
            self.cursor.set(head)
            self.log("Komplett-Sync fertig (%d Eintraege), Cursor gesetzt" % changed)
            if notify:
                xbmcgui.Dialog().notification(
                    "Refract Sync", "Komplett-Sync: %d Eintraege aktualisiert" % changed)
            return changed

        lib = KodiLibrary()
        ctx = {
            "lib": lib,
            "shows": self._kodi_index(lib),   # sofort noetig
            "movies": None,                   # lazy
            "episodes": {},                   # tvshowid -> {(s, e): episode}
            "watched_movies": None,           # lazy, einmal pro Lauf
        }
        changed = 0
        cursor = self.cursor.cursor
        while True:
            try:
                changes, next_cursor, has_more = self.api.changes(cursor)
            except RefractError as error:
                if error.code == "SYNC_RESET_REQUIRED":
                    self.log("Sync-Cursor ungueltig (%s), Komplett-Sync laeuft" % error.code)
                    self.cursor.clear()
                    return self._run_incremental(notify=notify, unmark=unmark, force_full=True)
                raise
            for change in changes or []:
                try:
                    changed += self._apply_change(ctx, change, unmark)
                except Exception as error:
                    # Eine kaputte Aenderung darf den Rest des Feeds nicht blockieren
                    self.log("Aenderung uebersprungen (%s): %s" % (change.get("type"), error))
            if next_cursor:
                self.cursor.set(next_cursor)
            if not has_more or not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
        self.log("Inkrementeller Sync fertig: %d Eintraege aktualisiert" % changed)
        if notify:
            xbmcgui.Dialog().notification(
                "Refract Sync", "%d Aenderungen uebernommen" % changed)
        return changed

    @staticmethod
    def _episode_map(ctx, tvshowid):
        """Episoden einer Serie, pro Lauf nur einmal per JSON-RPC geladen."""
        cache = ctx["episodes"]
        if tvshowid not in cache:
            cache[tvshowid] = {
                (int(e.get("season") or 0), int(e.get("episode") or 0)): e
                for e in ctx["lib"].episodes(tvshowid)}
        return cache[tvshowid]

    def _apply_change(self, ctx, change, unmark):
        """Wendet eine Aenderung aus dem Feed an (idempotent)."""
        lib = ctx["lib"]
        ctype = change.get("type")
        action = change.get("action")
        if ctype == "episode_watch":
            episode = change.get("episode") or {}
            season = episode.get("season")
            number = episode.get("number")
            if season is None or number is None:
                return 0
            show = self._find_in_index(ctx["shows"], change.get("show") or {})
            if not show:
                return 0
            watched = action != "delete"
            if not watched and not unmark:
                return 0
            item = self._episode_map(ctx, show["tvshowid"]).get((int(season), int(number)))
            if not item:
                return 0
            if ((item.get("playcount") or 0) > 0) == watched:
                return 0
            lib.set_watched(item["episodeid"], watched)
            item["playcount"] = 1 if watched else 0
            return 1
        if ctype == "movie_play":
            if ctx["movies"] is None:
                ctx["movies"] = self._kodi_movie_index(lib)
            ids = change.get("ids") or change.get("movie") or {}
            if isinstance(ids, dict) and isinstance(ids.get("ids"), dict):
                ids = ids["ids"]
            movie = self._find_movie_in_index(ctx["movies"], ids)
            if not movie:
                return 0
            watched = True
            if action == "delete":
                if not unmark:
                    return 0
                # Unsicher, ob es der letzte Aufruf war: einmal pro Lauf nachlesen
                if ctx["watched_movies"] is None:
                    ctx["watched_movies"] = self.api.watched_movie_ids()
                watched = any(
                    (kind, str(value)) in ctx["watched_movies"]
                    for kind, value in KodiLibrary.movie_external_ids(movie).items())
            if ((movie.get("playcount") or 0) > 0) == watched:
                return 0
            lib.set_movie_watched(movie["movieid"], watched)
            movie["playcount"] = 1 if watched else 0
            return 1
        if ctype == "library_item" and action == "delete" and unmark:
            # Titel aus der Refract-Bibliothek entfernt = History weg
            show = self._find_in_index(ctx["shows"], change.get("ids") or {})
            count = 0
            if show:
                for item in self._episode_map(ctx, show["tvshowid"]).values():
                    if (item.get("playcount") or 0) > 0:
                        lib.set_watched(item["episodeid"], False)
                        item["playcount"] = 0
                        count += 1
            return count
        return 0  # rating, show_rewatch, game_* und neue Typen: ueberspringen

    # ---------- Filme ----------

    def sync_movie_by_ids(self, refract=None, tmdb=None, imdb=None, watched=True):
        """Setzt genau einen Film in Kodi auf gesehen/nicht gesehen."""
        lib = KodiLibrary()
        index = self._kodi_movie_index(lib)
        movie = self._find_movie_in_index(index, {"tmdb": tmdb, "imdb": imdb})
        if not movie:
            self.log("Film nicht in der Kodi-Bibliothek gefunden")
            return 0
        is_watched = (movie.get("playcount") or 0) > 0
        if is_watched == watched:
            return 0
        lib.set_movie_watched(movie["movieid"], watched)
        return 1

    def run_movies(self, unmark=True):
        """Gesehen-Status aller Filme aus Refract in die Kodi-Bibliothek."""
        watched = self.api.watched_movie_ids()
        changed = 0
        for movie in KodiLibrary().movies():
            want = False
            for kind, value in KodiLibrary.movie_external_ids(movie).items():
                if (kind, str(value)) in watched:
                    want = True
                    break
            is_watched = (movie.get("playcount") or 0) > 0
            if want == is_watched or (not want and not unmark):
                continue
            KodiLibrary().set_movie_watched(movie["movieid"], want)
            changed += 1
        return changed

    @staticmethod
    def _kodi_movie_index(lib):
        index = {}
        for movie in lib.movies():
            for kind, value in KodiLibrary.movie_external_ids(movie).items():
                index.setdefault((kind, str(value)), movie)
        return index

    @staticmethod
    def _find_movie_in_index(index, ids):
        for kind in ("tmdb", "imdb"):
            value = ids.get(kind)
            if value is not None:
                movie = index.get((kind, str(value)))
                if movie:
                    return movie
        return None

    # ---------- Hilfsfunktionen ----------

    @staticmethod
    def _kodi_index(lib):
        index = {}
        for show in lib.shows():
            for kind, value in KodiLibrary.external_ids(show).items():
                index.setdefault((kind, str(value)), show)
        return index

    @staticmethod
    def _find_in_index(index, ids):
        for kind in ("tmdb", "tvdb"):
            value = ids.get(kind)
            if value is not None:
                show = index.get((kind, str(value)))
                if show:
                    return show
        return None

    @staticmethod
    def _apply_watched(lib, show, want, unmark):
        changed = 0
        for episode in lib.episodes(show["tvshowid"]):
            key = (int(episode.get("season") or 0), int(episode.get("episode") or 0))
            should_be_watched = key in want
            is_watched = (episode.get("playcount") or 0) > 0
            if should_be_watched == is_watched:
                continue
            if not should_be_watched and not unmark:
                continue
            lib.set_watched(episode["episodeid"], should_be_watched)
            changed += 1
        return changed