# -*- coding: utf-8 -*-
"""API-Keys: Einstellung zuerst, Datei im Profilordner als Rueckfall.

Hintergrund: Wird ein Key von aussen gesetzt (QR-Eingabe), kann ein noch offener Einstellungsdialog
den Wert beim Schliessen wieder ueberschreiben. Die Datei ueberlebt das; gelesen wird beides.
"""
import json
import os

import xbmcaddon

try:
    from xbmcvfs import translatePath
except ImportError:                      # aeltere Kodi-Versionen
    from xbmc import translatePath


def _path():
    prof = translatePath(xbmcaddon.Addon().getAddonInfo("profile"))
    os.makedirs(prof, exist_ok=True)
    return os.path.join(prof, "secrets.json")


def _load():
    try:
        with open(_path(), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def get(name):
    try:
        v = xbmcaddon.Addon().getSettingString(name).strip()
    except Exception:
        v = ""
    return v or str(_load().get(name, "")).strip()


def save(name, value):
    """Schreibt in die Einstellung UND in die Datei. Gibt zurueck, ob die Einstellung angekommen ist."""
    data = _load()
    data[name] = value
    try:
        tmp = _path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, _path())
    except Exception:
        pass
    try:
        addon = xbmcaddon.Addon()
        addon.setSetting(name, value)
        return addon.getSettingString(name).strip() == value
    except Exception:
        return False
