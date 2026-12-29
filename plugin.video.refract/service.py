# -*- coding: utf-8 -*-
"""Hintergrunddienst: periodischer Sync (Refract -> Kodi) und Scrobble
(Kodi -> Refract, lokal und via TMDb Helper)."""
import json
import os
import threading
import time
import traceback

import pending
import refract_queue
import xbmc
import xbmcaddon
import xbmcgui
from xbmcvfs import translatePath

from refract_api import RefractAPI, RefractError
from sync_engine import IDMap, SyncEngine, log as _log, rpc
import secrets_store

ADDON = xbmcaddon.Addon()

def log(msg):
    """Ins Kodi-Log; Fehler merkt sich zusaetzlich die Status-Seite."""
    try:
        import extras
        extras.note_error(translatePath(ADDON.getAddonInfo("profile")), str(msg))
    except Exception:
        pass
    _log(msg)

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
    _chain_lock = threading.Lock()      # nur ein Auto-Weiter-Ablauf gleichzeitig

    def __init__(self):
        super().__init__()
        profile = translatePath(ADDON.getAddonInfo("profile"))
        self.idmap = IDMap(profile + "idmap.json")
        self.playing = None
        self._session = 0
        self._lock = threading.Lock()
        self._rebuilding = False

    # ---------- Kodi -> Refract ----------

    @staticmethod
    def _publish_flags():
        """Setzt Schalter fuer das Kontextmenue (Kodi kennt Add-on-Einstellungen dort nicht)."""
        try:
            on = "1" if xbmcaddon.Addon("plugin.video.refract").getSettingBool("ratings_enabled") else "0"
        except Exception:
            on = "0"
        xbmcgui.Window(10000).setProperty("refract.ratings", on)

    def onSettingsChanged(self):
        self._publish_flags()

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
                self._settle_jump(info, data)
                threading.Thread(target=self._scrobble, args=(info, data), daemon=True).start()
            threading.Thread(target=self._chain_next, args=(info, data), daemon=True).start()
        elif method == "Player.OnSeek":
            info = self.playing
            if info:
                self._note_seek(info, data)

    # ---------- "Ab hier abspielen": naechste Folge automatisch ----------

    def _chain_next(self, info, stop_data):
        """Nach einer zu Ende gesehenen Folge der gemerkten Kette: Countdown, dann die naechste starten.
        Laeuft hoechstens einmal gleichzeitig: das eigene Stoppen vor dem Start loest sonst ein zweites OnStop aus."""
        if not self._chain_lock.acquire(blocking=False):
            log("Auto-Weiter: laeuft schon - doppeltes Stop-Signal ignoriert")
            return
        try:
            self._chain_next_locked(info, stop_data)
        except Exception as error:
            log("Auto-Weiter-Fehler: %s" % error)
        finally:
            self._chain_lock.release()

    def _chain_next_locked(self, info, stop_data):
        win = xbmcgui.Window(10000)
        profile = translatePath(ADDON.getAddonInfo("profile"))
        queued = refract_queue.load(profile)
        raw = win.getProperty("refract.chain")
        chain = json.loads(raw) if raw else None
        if chain and time.time() - float(chain.get("ts") or 0) > 6 * 3600:
            win.clearProperty("refract.chain")
            chain = None
        if not chain and not queued:
            return
        payload = json.loads(stop_data) if isinstance(stop_data, str) else (stop_data or {})
        finished = bool(payload.get("end")) or (info and info.get("max_pct", 0) >= 90)
        problem = self._stop_problem(info, payload, ADDON.getSettingInt("scrobble_percent") or 85) if info else None
        if not chain:
            # ohne Kette zaehlt nur ein erkannter, wirklich zu Ende gesehener Film / eine Folge (kein Trailer)
            if finished and not problem and info and info.get("kind") in ("episode", "movie"):
                self._queue_drop(profile, info, None)
                self._play_queue(profile)
            return
        if problem:
            log("Auto-Weiter: %s - Kette beendet" % problem)
            win.clearProperty("refract.chain")
            xbmcgui.Dialog().notification("Refract", "Wiedergabe brach ab - Auto-Weiter beendet",
                                          xbmcgui.NOTIFICATION_WARNING, 5000)
            return
        if not finished:
            log("Auto-Weiter: Wiedergabe vor dem Ende gestoppt - Kette beendet")
            win.clearProperty("refract.chain")
            return
        import main as refract_main
        self._queue_drop(profile, info, chain)
        queued = refract_queue.load(profile)
        nxt = refract_main.next_episode_after(chain["tmdb"], chain["season"], chain["number"])
        if nxt and chain.get("only_season") and int(nxt[0]) != int(chain["season"]):
            nxt = None
        if queued and queued[0].get("asap"):
            win.clearProperty("refract.chain")
            self._play_queue(profile)
            return
        if not nxt:
            win.clearProperty("refract.chain")
            if queued:
                self._play_queue(profile)
                return
            xbmcgui.Dialog().notification("Refract", "Keine weitere Folge" if int(chain.get("season") or 0) == 0 else
                                          "Staffel zu Ende - keine weitere Folge", xbmcgui.NOTIFICATION_INFO, 4000)
            return
        if queued and not chain.get("hold") and not queued[0].get("asap"):
            # nach Ablauf der Zeit gilt "Reihenfolge"
            keep = xbmcgui.Dialog().yesno(
                "Refract: was kommt jetzt?", "In deiner Reihenfolge: %s" % refract_queue.label(queued[0]),
                nolabel="Reihenfolge", yeslabel="Staffel weiter", autoclose=15000)
            if not keep:
                win.clearProperty("refract.chain")
                self._play_queue(profile)
                return
            chain.update({"hold": True, "only_season": True})
        seconds = ADDON.getSettingInt("autonext_seconds")
        if seconds < 0:
            win.clearProperty("refract.chain")
            return
        lang_note = refract_main.next_episode_lang_note(chain["tmdb"], nxt[0], nxt[1])
        if lang_note:
            log("Auto-Weiter: S%02dE%02d %s" % (nxt[0], nxt[1], lang_note))
        dlg = xbmcgui.DialogProgress()
        dlg.create("Refract: n\u00e4chste Folge", "S%02dE%02d startet gleich ..." % nxt)
        cancelled = False
        for i in range(seconds * 10):
            if dlg.iscanceled() or self.abortRequested():
                cancelled = True
                break
            dlg.update(int(100 * i / max(seconds * 10, 1)),
                       "S%02dE%02d startet in %d s - Abbrechen zum Beenden%s" % (
                           nxt[0], nxt[1], seconds - i // 10, ("\n[COLOR khaki]Hinweis: %s[/COLOR]" % lang_note) if lang_note else ""))
            xbmc.sleep(100)
        dlg.close()
        if cancelled:
            log("Auto-Weiter: abgebrochen")
            win.clearProperty("refract.chain")
            return
        chain.update({"season": nxt[0], "number": nxt[1], "ts": time.time()})
        win.setProperty("refract.chain", json.dumps(chain))
        log("Auto-Weiter: starte S%02dE%02d (%s)" % (nxt[0], nxt[1], chain.get("title")))
        self._clear_for_next()
        t0 = time.time()
        started = refract_main.start_episode(chain["tmdb"], nxt[0], nxt[1], chain.get("title") or "")
        # Pruefung: laeuft nach dem Start wirklich ein Video? Sonst Kette beenden und melden - kein blindes Wiederholen.
        try:
            playing = bool(xbmc.Player().isPlayingVideo())
        except Exception:
            playing = False
        if not playing:
            # TMDb Helper/xVAULT liefert kein "gestartet", und die Quellensuche kann dauern.
            # Solange eine Auswahl oder Suche offen ist, wird laenger gewartet.
            playing = refract_main._wait_for_video(90 if started else 10, dialog_max=300)
        if playing:
            log("Auto-Weiter: S%02dE%02d laeuft (nach %.0f s)" % (nxt[0], nxt[1], time.time() - t0))
        else:
            log("Auto-Weiter: S%02dE%02d startete nicht - Kette beendet, kein neuer Versuch" % nxt)
            win.clearProperty("refract.chain")
            xbmcgui.Dialog().notification(
                "Refract", "Folge %d startet nicht - Auto-Weiter beendet (von Hand starten)" % nxt[1],
                xbmcgui.NOTIFICATION_WARNING, 6000)

    @staticmethod
    def _queue_drop(profile, info, chain):
        """Steht das gerade Gesehene vorne in der Reihenfolge, faellt es raus."""
        try:
            if chain:
                refract_queue.drop_if_head(profile, "episode", chain["tmdb"], chain["season"], chain["number"])
            elif info:
                ids = info.get("ids") or {}
                refract_queue.drop_if_head(profile, info.get("kind"), info.get("tmdb") or ids.get("tmdb"),
                                           info.get("season"), info.get("number"))
        except Exception as error:
            log("Reihenfolge: %s" % error)

    def _play_queue(self, profile):
        """Countdown, dann den ersten Eintrag der eigenen Reihenfolge starten."""
        entries = refract_queue.load(profile)
        if not entries:
            return
        xbmc.sleep(500)
        if xbmc.Player().isPlayingVideo():          # es laeuft schon etwas anderes
            return
        import main as refract_main
        name = refract_queue.label(entries[0])
        seconds = ADDON.getSettingInt("autonext_seconds")
        seconds = seconds if seconds > 0 else 10
        dlg = xbmcgui.DialogProgress()
        dlg.create("Refract: als N\u00e4chstes", name)
        cancelled = False
        for i in range(seconds * 10):
            if dlg.iscanceled() or self.abortRequested():
                cancelled = True
                break
            dlg.update(int(100 * i / max(seconds * 10, 1)),
                       "%s\nstartet in %d s - Abbrechen beh\u00e4lt die Reihenfolge" % (name, seconds - i // 10))
            xbmc.sleep(100)
        dlg.close()
        if cancelled:
            log("Reihenfolge: abgebrochen")
            return
        self._clear_for_next()
        refract_main.queue_play(0)

    def _clear_for_next(self):
        """Vor dem Start der naechsten Folge: Wiedergabeliste leeren (xStream reiht die Folge selbst ein) und warten,
        bis der Player wirklich frei ist. Zwei gleichzeitige Starts liessen Kodi haengen."""
        try:
            player = xbmc.Player()
            for _ in range(50):                       # bis zu 5 s
                if not player.isPlaying():
                    break
                xbmc.sleep(100)
            if player.isPlaying():
                player.stop()
                xbmc.sleep(500)
            xbmc.PlayList(xbmc.PLAYLIST_VIDEO).clear()
            xbmc.sleep(800)
        except Exception as error:
            log("Auto-Weiter: Aufraeumen vor dem Start fehlgeschlagen: %s" % error)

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
        info["t0"] = time.time()
        entry = self._resume_entry(info)
        if entry:
            info["resume_pending"] = True     # Ueberspringen wartet, bis die Frage beantwortet ist
            threading.Thread(target=self._resume_offer, args=(info, session, entry), daemon=True).start()
        if info.get("kind") == "episode":
            threading.Thread(target=self._skip_watch, args=(info, session), daemon=True).start()
        self._track_progress(info)

    def _skip_watch(self, info, session):
        """Opening/Ending ueberspringen (AniSkip): automatisch oder per Ja/Nein-Dialog (Fernbedienung: OK)."""
        try:
            mode = ADDON.getSettingInt("skip_mode")        # 0 aus, 1 fragen, 2 automatisch
            if mode <= 0 or not ADDON.getSettingBool("anime_features"):
                return
            import main as refract_main
            from aniskip import AniSkip
            from anime_map import AnimeMap
            player = xbmc.Player()
            total = 0
            for _ in range(60):
                if self.abortRequested() or session != self._session:
                    return
                try:
                    total = player.getTotalTime()
                except Exception:
                    total = 0
                if total > 60:
                    break
                self.waitForAbort(1)
            if total <= 60:
                return
            while info.get("resume_pending") and session == self._session and not self.abortRequested():
                self.waitForAbort(1)
            amap = AnimeMap(refract_main._ANIME_MAP_PATH, refract_main._user_agent(), log=log)
            if not amap.cache.get("data"):
                amap.refresh()
            mals = amap.mals_for("show", info.get("tmdb"))
            if not mals:                                    # Fribb kennt Serien oft nur ueber die TVDB-ID
                try:
                    cache, _n = refract_main._resolve_tvdb_ids([str(info.get("tmdb"))], 1)
                    tvdb = cache.get(str(info.get("tmdb")))
                    mals = amap.mals_for("show", info.get("tmdb"), tvdb) if tvdb else []
                except Exception:
                    mals = []
            if not mals:
                log("Ueberspringen: keine MAL-Zuordnung fuer TMDB %s (kein Anime?)" % info.get("tmdb"))
                return
            client = AniSkip(os.path.join(refract_main._PROFILE_DIR, "aniskip_cache.json"),
                             refract_main._user_agent(), log=log)
            seg = client.segments(mals, info.get("season") or 1, info.get("number") or 1, total, info.get("tmdb"))
            if not seg:
                log("Ueberspringen: AniSkip kennt fuer %s keine Zeiten" % info.get("label"))
                return
            log("Ueberspringen: %s -> %s" % (info.get("label"), seg))
            done = set()
            names = {"op": "Opening", "ed": "Ending"}
            while not self.abortRequested() and session == self._session and self.playing is info:
                try:
                    pos = player.getTime()
                except Exception:
                    break
                for kind, (a, b) in seg.items():
                    if kind in done or not (a - 1 <= pos < b - 2):
                        continue
                    done.add(kind)
                    target = min(b, max(total - 1, 0))
                    if mode == 1:
                        if not xbmcgui.Dialog().yesno("Refract", "%s \u00fcberspringen?" % names[kind],
                                                      nolabel="Nein", yeslabel="Ja", autoclose=7000):
                            continue
                        if session != self._session:
                            return
                    info["own_seek_until"] = time.time() + 8
                    player.seekTime(target)
                    log("Ueberspringen: %s -> %.0f s" % (names[kind], target))
                    if mode == 2:
                        xbmcgui.Dialog().notification("Refract", "%s \u00fcbersprungen" % names[kind],
                                                      xbmcgui.NOTIFICATION_INFO, 2000, False)
                if len(done) >= len(seg):
                    break
                self.waitForAbort(1)
        except Exception as error:
            log("Ueberspringen-Fehler: %s" % error)

    def _track_progress(self, info):
        """Merkt sich Position und hoechsten erreichten Fortschritt; sichert laufend die Fortsetzen-Stelle."""
        player = xbmc.Player()
        saved_at = time.time()
        while not self.abortRequested() and self.playing is info:
            try:
                if player.isPlayingVideo():
                    total = player.getTotalTime()
                    if total > 0:
                        pos = player.getTime()
                        info["total"], info["pos"] = total, pos
                        pct = (pos / total) * 100.0
                        if pct > info.get("max_pct", 0):
                            info["max_pct"] = pct
                        if time.time() - saved_at >= 30 and not info.get("resume_pending"):
                            saved_at = time.time()
                            self._save_resume(info)
            except Exception:
                pass
            self.waitForAbort(2)

    @staticmethod
    def _note_seek(info, data):
        """Spruenge (Vorspulen, Ending ueberspringen) sofort mitzaehlen, damit die Prozentzahl stimmt.
        Ein grosser Sprung von weit vorne ans Ende wird gemerkt: wird gleich danach gestoppt, zaehlt er nicht."""
        try:
            player = json.loads(data)["player"]
            def seconds(t):
                return (t.get("hours", 0) * 3600 + t.get("minutes", 0) * 60 + t.get("seconds", 0)
                        + t.get("milliseconds", 0) / 1000.0)
            sec = seconds(player["time"])
            total = float(info.get("total") or 0)
            if total <= 0 or not 0 <= sec <= total:
                return
            offset = seconds(player["seekoffset"]) if player.get("seekoffset") else None
            before = sec - offset if offset is not None else float(info.get("pos") or 0)
            info["pos"] = sec
            min_pct = ADDON.getSettingInt("scrobble_percent") or 85
            to_pct, from_pct = sec / total * 100.0, max(0.0, before) / total * 100.0
            jump = info.get("jump")
            if time.time() >= info.get("own_seek_until", 0):
                if jump and to_pct < min_pct:                  # wieder zurueckgesprungen
                    info.pop("jump")
                    info["max_pct"] = max(jump["pct"], to_pct)
                    return
                if not jump and to_pct >= min_pct and from_pct < 70 and sec - before > 180:
                    info["jump"] = {"t": time.time(), "pct": from_pct, "pos": max(0.0, before)}
            info["max_pct"] = max(info.get("max_pct", 0), to_pct)
        except Exception:
            pass

    @staticmethod
    def _settle_jump(info, stop_data):
        """Beim Stoppen: ans Ende gesprungen und innerhalb einer Minute abgebrochen = nicht gesehen."""
        try:
            payload = json.loads(stop_data) if isinstance(stop_data, str) else (stop_data or {})
            jump = info.get("jump")
            if jump and not payload.get("end") and time.time() - jump["t"] < 60:
                info.update({"max_pct": jump["pct"], "pos": jump["pos"], "jumped": True})
        except Exception:
            pass

    # ---------- Fortsetzen ----------

    def _resume_entry(self, info):
        try:
            if ADDON.getSettingInt("resume_mode") <= 0:
                return None
            import resumepoints
            import main as refract_main
            return resumepoints.get(refract_main._PROFILE_DIR, resumepoints.key_of(info))
        except Exception as error:
            log("Fortsetzen: gemerkte Stelle nicht lesbar: %s" % error)
            return None

    def _save_resume(self, info):
        try:
            if ADDON.getSettingInt("resume_mode") <= 0:
                return
            import resumepoints
            import main as refract_main
            resumepoints.save_position(refract_main._PROFILE_DIR, info, ADDON.getSettingInt("scrobble_percent") or 85)
        except Exception as error:
            log("Fortsetzen: Stelle nicht gespeichert: %s" % error)

    def _after_stop_resume(self, info, finished):
        """Beim Stoppen: fertig gesehen -> Eintrag weg, sonst aktuelle Stelle merken."""
        try:
            if ADDON.getSettingInt("resume_mode") <= 0:
                return
            import resumepoints
            import main as refract_main
            if finished:
                k = resumepoints.key_of(info)
                if k:
                    resumepoints.drop(refract_main._PROFILE_DIR, k)
            else:
                resumepoints.save_position(refract_main._PROFILE_DIR, info, ADDON.getSettingInt("scrobble_percent") or 85)
        except Exception as error:
            log("Fortsetzen: Stelle nicht aktualisiert: %s" % error)

    def _resume_offer(self, info, session, entry):
        """Angefangene Folge / angefangener Film: an der gemerkten Stelle weitermachen (fragen oder automatisch)."""
        try:
            import resumepoints
            mode = ADDON.getSettingInt("resume_mode")
            pos = float(entry.get("pos") or 0)
            player = xbmc.Player()
            total = 0
            for _ in range(60):                       # bis zu 30 s auf die Laufzeit warten
                if self.abortRequested() or session != self._session:
                    return
                try:
                    total = player.getTotalTime()
                except Exception:
                    total = 0
                if total > 60:
                    break
                self.waitForAbort(0.5)
            if total <= 60 or pos >= total - 60:
                return
            now = player.getTime()
            if now > 90:                              # Kodi hat selbst fortgesetzt oder du hast schon gespult
                log("Fortsetzen: Wiedergabe ist schon bei %.0f s - nichts zu tun" % now)
                return
            stamp = resumepoints.fmt(pos)
            if mode == 1:
                if not self._ask_resume(stamp):
                    # "Von vorn" oder keine Antwort (Kodi meldet beides gleich): alten Stand noch nicht ueberschreiben
                    info["keep_old_until"] = time.time() + resumepoints.KEEP_OLD
                    return
                if session != self._session:
                    return
            info["own_seek_until"] = time.time() + 8
            player.seekTime(max(pos - 5, 0))
            log("Fortsetzen: %s ab %s" % (info.get("label"), stamp))
            if mode == 2:
                xbmcgui.Dialog().notification("Refract", "Weiter bei %s" % stamp, xbmcgui.NOTIFICATION_INFO, 3000, False)
        except Exception as error:
            log("Fortsetzen-Fehler: %s" % error)
        finally:
            info.pop("resume_pending", None)

    @staticmethod
    def _ask_resume(stamp):
        dlg = xbmcgui.Dialog()
        text = "Du warst bei %s. Dort fortsetzen?" % stamp
        try:
            return dlg.yesno("Refract", text, nolabel="Von vorn", yeslabel="Fortsetzen", autoclose=10000,
                             defaultbutton=xbmcgui.DLG_YESNO_YES_BTN)
        except (TypeError, AttributeError):           # Kodi 19 kennt 'defaultbutton' nicht
            return dlg.yesno("Refract", text, nolabel="Von vorn", yeslabel="Fortsetzen", autoclose=10000)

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
            by_hint = self._item_from_hint()
            if by_hint:
                return by_hint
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
                    "title": "" if title == "Serie" else title,
                    "label": "%s S%02dE%02d" % (title, int(season_str), int(ep_str)),
                }

            title = xbmc.getInfoLabel("VideoPlayer.Title") or "Film"
            return {
                "kind": "movie",
                "tmdb": tmdb_id,
                "imdb": None,
                "playcount": 0,
                "title": "" if title == "Film" else title,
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
        title = title.replace("\u2019", "'").replace("\u2018", "'")
        orig = orig.replace("\u2019", "'").replace("\u2018", "'")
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
                season, ep = str(season), str(ep)
                try:
                    slugs = refract_main._aniworld_lookup([title, orig])
                    if slugs:
                        ms, me = refract_main.map_aniworld_to_tmdb(tid, slugs[0], season, ep)
                        if (ms, me) != (int(season), int(ep)):
                            log("Scrobble: AniWorld S%sE%s = TMDB S%sE%s" % (season, ep, ms, me))
                        season, ep = str(ms), str(me)
                except Exception as error:
                    log("Scrobble: Staffel-Umrechnung nicht moeglich: %s" % error)
                return {"kind": "episode", "tmdb": tid, "tvdb": None, "season": int(season), "number": int(ep),
                        "playcount": 0, "label": "%s S%02dE%02d" % (title, int(season), int(ep))}
            return {"kind": "movie", "tmdb": tid, "imdb": None, "playcount": 0, "label": title or orig}
        except Exception as error:
            log("Scrobble: Titelsuche fehlgeschlagen: %s" % error)
            return None

    @staticmethod
    def _item_from_hint():
        """Folge, die dieses Add-on gerade selbst gestartet hat (z. B. ueber xStream/AniWorld), max. 10 Minuten alt."""
        try:
            win = xbmcgui.Window(10000)
            raw = win.getProperty("refract.now")
            if not raw:
                return None
            d = json.loads(raw)
            if time.time() - float(d.get("ts", 0)) > 600:
                return None
            win.clearProperty("refract.now")
            name = d.get("title") or "TMDB %s" % d["tmdb"]
            if d.get("kind") == "movie":
                return {"kind": "movie", "tmdb": str(d["tmdb"]), "imdb": None, "playcount": 0,
                        "title": d.get("title") or "", "label": name}
            return {"kind": "episode", "tmdb": str(d["tmdb"]), "tvdb": None, "season": int(d["season"]),
                    "number": int(d["number"]), "playcount": 0, "title": d.get("title") or "",
                    "label": "%s S%02dE%02d" % (name, int(d["season"]), int(d["number"]))}
        except Exception:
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
                    "number": int(ep), "playcount": 0, "title": title if title != "?" else "",
                    "label": "%s S%02dE%02d" % (title, int(season), int(ep))}
        if mtype in ("movie", "film") or not (season or ep):
            imdb = (q.get("imdb_id") or q.get("imdb") or "").strip() or None
            return {"kind": "movie", "tmdb": tmdb, "imdb": imdb, "playcount": 0, "label": title,
                    "title": title if title != "?" else ""}
        return None

    @staticmethod
    def _stop_problem(info, payload, min_pct):
        """Verdaechtiges Ende (kaputter Stream): Grund als Text, sonst None."""
        total = float(info.get("total") or 0)
        if total <= 0:
            return None
        pct = float(info.get("max_pct", 0))
        ended = bool(payload.get("end"))
        if total < 90 and (ended or pct >= min_pct):
            return "Video nur %d Sekunden lang (vermutlich Fehler-Clip des Anbieters)" % int(total)
        if ended and pct < min(min_pct, 70):
            return "Stream endete vorzeitig bei %d %%" % int(pct)
        return None

    @staticmethod
    def _watch_detail(info):
        import resumepoints
        parts = []
        if info.get("max_pct"):
            parts.append("bis %d %% gesehen" % int(info["max_pct"]))
        if info.get("t0"):
            parts.append("lief %s" % resumepoints.fmt(time.time() - info["t0"]))
        if info.get("total"):
            parts.append("L\u00e4nge %s" % resumepoints.fmt(info["total"]))
        return ", ".join(parts)

    def _log_mark(self, info, action, **fields):
        """Eintrag im Gesehen-Protokoll (Menue 'Gesehen-Protokoll', dort rueckgaengig machbar)."""
        try:
            import marklog
            import main as refract_main
            fields.setdefault("source", "Wiedergabe")
            marklog.add(refract_main._PROFILE_DIR, kind=info.get("kind"), action=action, tmdb=info.get("tmdb"),
                        tvdb=info.get("tvdb"), imdb=info.get("imdb"), season=info.get("season"),
                        number=info.get("number"), title=info.get("label"), **fields)
        except Exception as error:
            log("Protokoll nicht geschrieben: %s" % error)

    def _scrobble(self, info, stop_data):
        try:
            payload = json.loads(stop_data) if isinstance(stop_data, str) else (stop_data or {})
            min_pct = ADDON.getSettingInt("scrobble_percent") or 85
            reached = info.get("max_pct", 0) >= min_pct
            problem = self._stop_problem(info, payload, min_pct)
            self._after_stop_resume(info, bool(payload.get("end") or reached) and not problem)
            if not ADDON.getSettingBool("scrobble_enabled"):
                log("Scrobble: aus (Einstellung 'Automatisch als gesehen markieren' ist deaktiviert)")
                return
            if problem:
                log("Scrobble: %s nicht eingetragen - %s" % (info.get("label"), problem))
                self._log_mark(info, "skipped", detail=problem)
                xbmcgui.Dialog().notification("Refract Sync", "Nicht als gesehen eingetragen (Stream-Problem)",
                                              xbmcgui.NOTIFICATION_WARNING, 5000)
                return
            if info.get("jumped"):
                log("Scrobble: %s nicht eingetragen - ans Ende gesprungen und gleich gestoppt" % info.get("label"))
                self._log_mark(info, "skipped", detail="ans Ende gesprungen und gleich gestoppt")
                return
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
            info["watched_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            log("Scrobble: trage %s bei Refract ein" % info.get("label"))
            if info.get("kind") == "movie":
                self._scrobble_movie(api, info)
            else:
                self._scrobble_episode(api, info)
            try:
                import main as refract_main
                refract_main.invalidate_upnext()
            except Exception:
                pass
        except RefractError as error:
            log("Scrobble fehlgeschlagen: %s" % error)
            if self._temporary(error):
                self._remember(info)
        except Exception as error:
            log("Scrobble-Fehler: %s" % error)
            if self._temporary(error):
                self._remember(info)
        finally:
            self._refresh_view()

    @staticmethod
    def _temporary(error):
        """Lohnt ein spaeterer Versuch? (Netz weg, Refract gestoert oder ausgebremst)"""
        if isinstance(error, RefractError):
            return error.status in (0, 408, 429) or error.status >= 500
        return isinstance(error, OSError)

    def _remember(self, info):
        if not info.get("watched_at"):
            return
        try:
            pending.add(translatePath(ADDON.getAddonInfo("profile")), info)
            log("Scrobble: %s gemerkt, wird spaeter nachgeschickt" % info.get("label"))
            xbmcgui.Dialog().notification("Refract Sync", "%s wird sp\u00e4ter nachgetragen" % info.get("label"),
                                          xbmcgui.NOTIFICATION_INFO, 5000)
        except Exception as error:
            log("Scrobble: konnte nicht gemerkt werden: %s" % error)

    def _flush_pending(self):
        """Gemerkte Gesehen-Meldungen nachschicken; beim ersten Netzfehler spaeter weiter."""
        profile = translatePath(ADDON.getAddonInfo("profile"))
        entries = pending.load(profile)
        if not entries or not ADDON.getSettingBool("scrobble_enabled"):
            return
        api = _api()
        if not api:
            return
        for entry in entries:
            try:
                if entry.get("kind") == "movie":
                    self._scrobble_movie(api, dict(entry))
                else:
                    self._scrobble_episode(api, dict(entry))
                log("Scrobble: %s nachgetragen" % entry.get("label"))
            except Exception as error:
                if self._temporary(error):
                    log("Scrobble: Nachschicken spaeter (%s)" % error)
                    return
                log("Scrobble: %s verworfen: %s" % (entry.get("label"), error))
            pending.remove(profile, entry)

    def _refresh_view(self):
        """Offene Refract-Liste nach dem Abspielen neu laden, damit Haekchen und Fortschritt sofort stimmen."""
        self._refresh_gen = gen = getattr(self, "_refresh_gen", 0) + 1
        threading.Thread(target=self._refresh_when_shown, args=(gen,), daemon=True).start()

    def _refresh_when_shown(self, gen):
        try:
            monitor = xbmc.Monitor()
            idle_since = None
            while gen == self._refresh_gen and not monitor.waitForAbort(0.5):
                if xbmc.getCondVisibility("Player.HasMedia"):
                    idle_since = None                  # z. B. startet die naechste Folge von selbst
                    continue
                idle_since = idle_since or time.time()
                if time.time() - idle_since < 1.0:     # Kodi erst zur Liste zurueckkehren lassen
                    continue
                if time.time() - idle_since > 30:      # woanders hingegangen: dort wird ohnehin neu geladen
                    return
                path = xbmc.getInfoLabel("Container.FolderPath")
                if (time.time() - idle_since >= 2.0 and xbmc.getCondVisibility("Window.IsMedia")
                        and path.startswith("plugin://plugin.video.xstream")
                        and xbmc.getInfoLabel("Container.NumItems") in ("", "0")):
                    log("Nach der Wiedergabe leerer xStream-Ordner - einen Schritt zurueck")
                    xbmc.executebuiltin("Action(Back)")
                    return
                if (xbmc.getCondVisibility("Window.IsMedia")
                        and xbmc.getInfoLabel("Container.FolderPath").startswith("plugin://plugin.video.refract")):
                    log("Nach der Wiedergabe: Liste neu geladen (%s)" % path.split("?")[-1][:80])
                    xbmc.executebuiltin("Container.Refresh")
                    return
                if time.time() - idle_since >= 3.0 and not getattr(self, "_folder_logged", None) == gen:
                    self._folder_logged = gen
                    log("Nach der Wiedergabe: Ordner %s (%s Eintraege)" % (path.split("?")[0][:80] or "-",
                                                                          xbmc.getInfoLabel("Container.NumItems") or "?"))
        except Exception as error:
            log("Liste nicht neu geladen: %s" % error)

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
        res = api.mark_movie_play(refract_id, watched_at=info.get("watched_at")) or {}
        action = {"rewatched": "rewatch", "duplicate": "again"}.get(res.get("result"), "watched")
        self._log_mark(info, action, refract=refract_id, play_id=(res.get("play") or {}).get("id"),
                       detail=self._watch_detail(info))
        xbmcgui.Dialog().notification("Refract Sync", "%s gesehen" % info.get("label"))

    @staticmethod
    def _was_watched(refract_id, info):
        """Stand die Folge laut gespeichertem Verlauf schon als gesehen drin?"""
        try:
            import main as refract_main
            return refract_main.episode_in_watched_cache(
                {"refract": refract_id, "tmdb": info.get("tmdb"), "tvdb": info.get("tvdb")},
                info["season"], info["number"])
        except Exception:
            return False

    def _other_refract_id(self, api, info, tried, first_error):
        """404 beim Eintragen: andere Refract-Ids zur selben TMDB-/TVDB-Nummer probieren und alles protokollieren.
        Liefert die Id, mit der das Eintragen geklappt hat, sonst None."""
        season, number = info["season"], info["number"]
        log("Scrobble 404: show=%s S%sE%s tmdb=%s (%s)" % (tried, season, number, info.get("tmdb"), first_error))
        candidates = []
        for kind, value in (("tmdb", info.get("tmdb")), ("tvdb", info.get("tvdb"))):
            if not value:
                continue
            for params in ({"type": "show"}, {"type": "episode", "season": int(season), "number": int(number)}):
                try:
                    data = api._request("GET", "/search/%s/%s" % (kind, value), params=params) or {}
                except RefractError as error:
                    if self._temporary(error):
                        raise                     # Netz weg usw.: spaeter nachschicken
                    log("Scrobble 404: Suche %s %s -> %s" % (kind, params["type"], error))
                    continue
                for entry in data.get("data") or []:
                    log("Scrobble 404: Suche %s %s -> %s" % (kind, params["type"], json.dumps(entry)[:300]))
                    for source in (entry.get("show"), entry if params["type"] == "show" else None):
                        rid = ((source or {}).get("ids") or {}).get("refract")
                        if rid and rid != tried and rid not in candidates:
                            candidates.append(rid)
        for rid in candidates[:3]:
            try:
                api.mark_episode(rid, season, number, watched=True, watched_at=info.get("watched_at"))
            except RefractError as error:
                if error.status != 404:
                    raise
                log("Scrobble 404: auch mit %s nicht" % rid)
                continue
            log("Scrobble: mit anderer Refract-Id %s eingetragen" % rid)
            if info.get("tmdb"):
                self.idmap.put("tmdb", info["tmdb"], rid)
            return rid
        return None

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
        # beim Nachschicken gilt der Stand von damals
        was = info["was"] if "was" in info else self._was_watched(refract_id, info)
        info["was"] = was
        action, rewatch_id = "watched", None
        try:
            if was and ADDON.getSettingBool("scrobble_rewatches"):
                try:
                    res = api.log_rewatch(refract_id, info["season"], info["number"], watched_at=info.get("watched_at")) or {}
                    if res.get("result") == "duplicate":
                        action = "again"
                    else:
                        action, rewatch_id = "rewatch", (res.get("rewatch") or {}).get("id")
                except RefractError as error:
                    if error.status != 409:
                        raise
                    api.mark_episode(refract_id, info["season"], info["number"], watched=True,
                                     watched_at=info.get("watched_at"))   # doch noch nicht gesehen
            else:
                api.mark_episode(refract_id, info["season"], info["number"], watched=True,
                                     watched_at=info.get("watched_at"))
                if was:
                    action = "again"
        except RefractError as error:
            if error.status != 404:
                raise
            other = self._other_refract_id(api, info, refract_id, error)
            if not other:
                log("Scrobble: Refract kennt %s nicht (404) - nicht eingetragen" % info.get("label"))
                self._log_mark(info, "skipped", refract=refract_id, detail="Refract kennt diese Folge nicht (404)")
                xbmcgui.Dialog().notification("Refract Sync", "%s: Refract hat diese Folge nicht" % info.get("label"),
                                              xbmcgui.NOTIFICATION_WARNING, 5000)
                return
            refract_id, action = other, "watched"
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
        self._log_mark(info, action, refract=refract_id, rewatch_id=rewatch_id, detail=self._watch_detail(info))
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

    def _fill_descriptions(self):
        """Vorgemerkte Anime-Beschreibungen in einem eigenen Thread holen (hoechstens einer)."""
        thread = getattr(self, "_desc_thread", None)
        if thread and thread.is_alive():
            return
        if not os.path.exists(os.path.join(translatePath(ADDON.getAddonInfo("profile")), "descriptions_wanted.json")):
            return

        def work():
            try:
                import main as refract_main
                refract_main.fill_descriptions(self.abortRequested)
            except Exception as error:
                log("Beschreibungen fehlgeschlagen: %s" % error)

        self._desc_thread = threading.Thread(target=work, daemon=True)
        self._desc_thread.start()

    def run(self):
        try:                                    # ein beim Beenden/Update abgebrochener Abgleich zaehlt nicht mehr
            xbmcgui.Window(10000).clearProperty("refract.busy_until")
        except Exception:
            pass
        self._publish_flags()
        interval_hours = max(1, ADDON.getSettingInt("sync_interval") or 6)
        next_sync = time.time() + 60
        next_news = time.time() + 120
        next_watched = time.time() + 90
        next_genre = time.time() + 300
        next_desc = time.time() + 150
        next_aw = time.time() + 100
        next_pending = time.time() + 40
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
            if time.time() >= next_pending:
                next_pending = time.time() + 300
                try:
                    self._flush_pending()
                except Exception:
                    log("Nachschicken fehlgeschlagen:\n%s" % traceback.format_exc())
            if time.time() >= next_watched:
                next_watched = time.time() + 600
                if not self._rebuilding:
                    # Eigener Thread: der Aufbau kann bei Rate-Limit Minuten warten
                    threading.Thread(target=self._rebuild_watched_safe, daemon=True).start()
            if time.time() >= next_aw and not self._rebuilding:     # vor dem Season-Abgleich: spart dort Abfragen
                next_aw = time.time() + 30 * 60
                try:
                    import main as refract_main
                    refract_main.check_refract_changelog()
                    refract_main.aw_news_refresh()
                except Exception:
                    log("AniWorld-Neuigkeiten fehlgeschlagen:\n%s" % traceback.format_exc())
            if time.time() >= next_news and not self._rebuilding:   # erst den Verlauf fertig laden (Rate-Limit)
                next_news = time.time() + 12 * 3600
                try:
                    if not ADDON.getSettingBool("anime_features"):
                        raise _SkipAnime()
                    import main as refract_main
                    if refract_main._busy():
                        next_news = time.time() + 300
                        raise _SkipAnime()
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
            if time.time() >= next_desc:
                next_desc = time.time() + 90
                self._fill_descriptions()
            self.waitForAbort(30)


if __name__ == "__main__":
    RefractService().run()
