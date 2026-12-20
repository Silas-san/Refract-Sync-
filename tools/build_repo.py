#!/usr/bin/env python3
"""Baut aus dem Quellordner das Kodi-Repository: zips/, addons.xml, addons.xml.md5.

Aufruf (im Repo-Hauptordner):   python3 tools/build_repo.py
Die Werte aus config.json (GitHub-Name, Repo, Branch) landen im Repository-Add-on.
"""
import hashlib
import json
import os
import re
import shutil
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADDONS = ["plugin.video.refract", "repository.refract"]
SKIP_DIRS = {"__pycache__", ".git"}
SKIP_EXT = {".pyc", ".pyo", ".template"}


def read(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def render_repo_addon(cfg):
    tpl = read(os.path.join(ROOT, "repository.refract", "addon.xml.template"))
    out = tpl.format(user=cfg["github_user"], repo=cfg["github_repo"], branch=cfg["branch"])
    with open(os.path.join(ROOT, "repository.refract", "addon.xml"), "w", encoding="utf-8") as f:
        f.write(out)


def addon_version(addon_dir):
    m = re.search(r'<addon[^>]*\bversion="([^"]+)"', read(os.path.join(addon_dir, "addon.xml")))
    return m.group(1)


def build_zip(addon_id):
    src = os.path.join(ROOT, addon_id)
    ver = addon_version(src)
    out_dir = os.path.join(ROOT, "zips", addon_id)
    os.makedirs(out_dir, exist_ok=True)
    for old in os.listdir(out_dir):
        if old.endswith(".zip"):
            os.remove(os.path.join(out_dir, old))     # nur die aktuelle Version behalten
    zpath = os.path.join(out_dir, "%s-%s.zip" % (addon_id, ver))
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for r, dirs, files in os.walk(src):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            for n in sorted(files):
                if os.path.splitext(n)[1] in SKIP_EXT:
                    continue
                full = os.path.join(r, n)
                z.write(full, os.path.join(addon_id, os.path.relpath(full, src)))
    for asset in ("icon.png", "fanart.jpg"):
        if os.path.exists(os.path.join(src, asset)):
            shutil.copy(os.path.join(src, asset), os.path.join(out_dir, asset))
    return ver


def write_indexes():
    """Einfache index.html-Dateien, damit Kodi die Ordner per GitHub Pages durchsuchen kann."""
    for rel in ("zips", "zips/plugin.video.refract", "zips/repository.refract"):
        d = os.path.join(ROOT, rel)
        if not os.path.isdir(d):
            continue
        links = []
        if rel != "zips":
            links.append('<a href="../">../</a>')
        for n in sorted(os.listdir(d)):
            full = os.path.join(d, n)
            if n == "index.html":
                continue
            if os.path.isdir(full):
                links.append('<a href="%s/">%s/</a>' % (n, n))
            elif n.endswith(".zip"):
                links.append('<a href="%s">%s</a>' % (n, n))
        with open(os.path.join(d, "index.html"), "w", encoding="utf-8", newline="\n") as f:
            f.write("<!DOCTYPE html>\n<html><head><meta charset=\"utf-8\"><title>Refract Sync</title></head><body>\n"
                    "<pre>\n%s\n</pre>\n</body></html>\n" % "\n".join(links))
    top = os.path.join(ROOT, "index.html")
    zips = os.path.join(ROOT, "zips")
    links = ['<a href="zips/">zips/</a>']
    with open(top, "w", encoding="utf-8", newline="\n") as f:
        f.write("<!DOCTYPE html>\n<html><head><meta charset=\"utf-8\"><title>Refract Sync</title></head><body>\n"
                "<h1>Refract Sync (Kodi-Repository)</h1>\n<pre>\n%s\n</pre>\n</body></html>\n" % "\n".join(links))


def main():
    cfg = json.loads(read(os.path.join(ROOT, "config.json")))
    if cfg["github_user"].startswith("DEIN-"):
        print("Hinweis: In config.json steht noch der Platzhalter fuer deinen GitHub-Namen.", file=sys.stderr)
    render_repo_addon(cfg)
    parts = []
    for a in ADDONS:
        ver = build_zip(a)
        xml = read(os.path.join(ROOT, a, "addon.xml"))
        parts.append(re.sub(r"^<\?xml[^>]*\?>\s*", "", xml).strip())
        print("%s %s -> zips/%s/%s-%s.zip" % (a, ver, a, a, ver))
    addons_xml = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<addons>\n%s\n</addons>\n' % "\n".join(parts)
    with open(os.path.join(ROOT, "addons.xml"), "w", encoding="utf-8", newline="\n") as f:
        f.write(addons_xml)
    with open(os.path.join(ROOT, "addons.xml.md5"), "w", encoding="utf-8") as f:
        f.write(hashlib.md5(addons_xml.encode("utf-8")).hexdigest())
    write_indexes()
    print("addons.xml, addons.xml.md5 und index.html geschrieben")


if __name__ == "__main__":
    main()
