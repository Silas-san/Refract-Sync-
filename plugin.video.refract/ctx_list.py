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
        lists = [l for l in api.lists() if not l.get("is_smart")]
        if not lists:
            C.info("Keine Refract-Listen vorhanden", "red")
            return
        names = [refract_main.title_of(l) for l in lists]
        pick = xbmcgui.Dialog().select("Refract: %s auf Liste setzen" % sel["title"], names)
        if pick < 0:
            return
        rid = C.resolve(api, sel)
        if not rid:
            C.info("%s: bei Refract nicht gefunden" % sel["title"], "red")
            return
        lid = (lists[pick].get("ids") or {}).get("refract") or lists[pick].get("id")
        api.add_to_list(lid, rid, sel["kind"])
        C.info("Liste '%s': %s hinzugefuegt" % (names[pick], sel["title"]), "gold")
    except Exception as error:
        refract_main.log("Kontextmenue Liste: %s\n%s" % (error, traceback.format_exc()))
        C.info("Fehler: %s" % error, "red")


run()
