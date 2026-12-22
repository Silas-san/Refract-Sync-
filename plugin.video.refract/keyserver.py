# -*- coding: utf-8 -*-
"""Kleiner einmaliger Webserver im WLAN: Handy scannt den QR-Code, fuegt den API-Key ein, fertig.

Sicherheit: zufaelliger Token in der URL, nur ein Speichervorgang, laeuft hoechstens ein paar
Minuten, bindet nur an die Kodi-IP im Heimnetz. Die Verbindung ist unverschluesselt (HTTP) -
deshalb nur im eigenen WLAN benutzen.
"""
import html
import secrets
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

PAGE = """<!doctype html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Refract API-Key</title>
<style>body{font-family:system-ui,sans-serif;margin:0;padding:24px;background:#10131a;color:#eee}
h1{font-size:20px}textarea{width:100%%;box-sizing:border-box;font-size:16px;padding:12px;border-radius:8px;
border:1px solid #445;background:#1b2030;color:#fff;min-height:110px}button{margin-top:14px;width:100%%;
padding:14px;font-size:17px;border:0;border-radius:8px;background:#6b5cff;color:#fff}p{color:#aab}</style></head>
<body><h1>Refract API-Key an Kodi senden</h1>
<p>Refract-API-Key aus der Refract-App/Webseite kopieren und hier einfügen.</p>
<form method="post" action="/save?t=%(token)s"><textarea name="key" autocomplete="off" autocapitalize="off"
spellcheck="false" placeholder="rfk_..." required></textarea>
<p>TMDB-API-Key (optional, nur beim ersten Einrichten nötig):</p>
<textarea name="tmdb" autocomplete="off" autocapitalize="off" spellcheck="false" style="min-height:60px"
placeholder="32 Zeichen"></textarea><button type="submit">An Kodi senden</button></form></body></html>"""

DONE = """<!doctype html><html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{font-family:system-ui,sans-serif;padding:24px;background:#10131a;color:#eee}</style></head>
<body><h1>%s</h1><p>%s</p></body></html>"""


def _is_private(ip):
    p = ip.split(".")
    try:
        a, b = int(p[0]), int(p[1])
    except Exception:
        return False
    return a == 10 or (a == 192 and b == 168) or (a == 172 and 16 <= b <= 31)


def local_ips(extra=None):
    """Moegliche Heimnetz-IPs. Zuerst die der Standardroute (das ist meist das richtige WLAN/LAN),
    danach weitere private Adressen (z. B. wenn ein virtueller Adapter vorne liegt)."""
    found = []

    def add(ip):
        if ip and ip not in found and ip != "127.0.0.1" and not ip.startswith("169.254.") and _is_private(ip):
            found.append(ip)

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        add(s.getsockname()[0])
    except Exception:
        pass
    finally:
        s.close()
    for e in (extra or []):
        add(e)
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            add(ip)
    except Exception:
        pass
    return found or ["127.0.0.1"]


class KeyServer:
    def __init__(self, on_key, host_ip=None, validate=None, port=8765):
        self.token = secrets.token_urlsafe(9)
        self.on_key = on_key
        self.validate = validate or (lambda k: len(k) >= 8)
        self.ips = local_ips([host_ip] if host_ip else None)
        self.ip = self.ips[0]
        self.received = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body):
                data = body.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

            def _deny(self):
                if outer.received.is_set():
                    self._send(403, DONE % ("Schon gespeichert", "Über diesen Link wurde bereits ein Key gesendet."))
                else:
                    self._send(403, DONE % ("Alter Link",
                               "Dieser Link gehört zu einer früheren Eingabe (bei jedem Start entsteht ein neuer Code). "
                               "Bitte den QR-Code, der jetzt in Kodi angezeigt wird, neu scannen und nicht den Browser-Verlauf benutzen."))

            def _token_ok(self):
                return parse_qs(urlparse(self.path).query).get("t", [""])[0] == outer.token

            def do_GET(self):
                if urlparse(self.path).path == "/" and self._token_ok() and not outer.received.is_set():
                    self._send(200, PAGE % {"token": html.escape(outer.token)})
                else:
                    self._deny()

            def do_POST(self):
                if urlparse(self.path).path != "/save" or not self._token_ok() or outer.received.is_set():
                    return self._deny()
                n = min(int(self.headers.get("Content-Length") or 0), 4096)
                form = parse_qs(self.rfile.read(n).decode("utf-8", "replace"))
                key = "".join((form.get("key", [""])[0]).split())
                tmdb = "".join((form.get("tmdb", [""])[0]).split())
                if not outer.validate(key):
                    return self._send(400, DONE % ("Das sieht nicht wie ein Key aus", "Bitte zurück und erneut einfügen."))
                outer.on_key(key, tmdb)
                outer.received.set()
                self._send(200, DONE % ("Fertig ✔", "Der Key ist in Kodi gespeichert. Du kannst dieses Fenster schließen."))

        # An allen Adaptern lauschen (nicht nur an einer IP), feste Portnummer wenn frei (einfacher fuer die Firewall)
        try:
            self.httpd = HTTPServer(("0.0.0.0", port), Handler)
        except OSError:
            self.httpd = HTTPServer(("0.0.0.0", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.url = "http://%s:%d/?t=%s" % (self.ip, self.port, self.token)
        self.alt_urls = ["http://%s:%d/?t=%s" % (ip, self.port, self.token) for ip in self.ips[1:]]
        self._t = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self):
        self._t.start()

    def stop(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
