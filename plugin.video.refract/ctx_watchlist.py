# -*- coding: utf-8 -*-
import traceback
import xbmcgui
import ctx_common as C


def run():
    import main as refract_main
    sel = C.selected_title()
    if not (sel["tmdb"] or sel["imdb"] or sel["title"]):
        C.info("Titel nicht erkannt", "red")
        return
    try:
        api = refract_main.get_api()
        rid = C.resolve(api, sel)
        if not rid:
            C.info("%s: bei Refract nicht gefunden" % sel["title"], "red")
            return
        try:   # nicht still einen vorhandenen Status (z. B. 'Am Schauen') ueberschreiben
            cur = api._request("GET", "/library/%s" % rid) or {}
            cur = cur.get("data") or cur
            status = cur.get("status")
            if status and status != "planned":
                if not xbmcgui.Dialog().yesno("Refract", "%s ist schon in deiner Bibliothek (Status: %s).\nTrotzdem auf die Merkliste setzen?" % (sel["title"], status)):
                    return
        except Exception:
            pass
        api.add_to_watchlist(rid, sel["kind"])
        C.info("Merkliste: %s hinzugefuegt" % sel["title"])
    except Exception as error:
        refract_main.log("Kontextmenue Merkliste: %s\n%s" % (error, traceback.format_exc()))
        C.info("Fehler: %s" % error, "red")


run()
