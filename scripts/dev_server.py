#!/usr/bin/env python3
"""Serveur LOCAL de test : public_html en statique + app jeansimon montee sur
/jeansimon (comme Passenger en prod). Aucun contact avec le serveur distant.

    .venv/bin/python scripts/dev_server.py [port]      # defaut 8780

Le cookie n'est pas marque Secure en local (http). Reproduit la CSP du .htaccess.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PUBLIC = os.path.join(ROOT, "derroitte.com", "public_html")
sys.path.insert(0, os.path.join(ROOT, "derroitte.com", "flask_app"))
os.environ.setdefault("ENIGME_COOKIE_SECURE", "0")
os.environ.setdefault("ENIGME_DB", os.path.join(ROOT, "private", "dev-enigme.sqlite3"))

from werkzeug.middleware.dispatcher import DispatcherMiddleware  # noqa: E402
from werkzeug.middleware.shared_data import SharedDataMiddleware  # noqa: E402
from werkzeug.serving import run_simple  # noqa: E402
from werkzeug.wrappers import Request, Response  # noqa: E402

from app import app as flask_app  # noqa: E402

CSP = ("default-src 'self'; frame-ancestors 'self'; form-action 'self'; base-uri 'self'; "
       "script-src 'self'; style-src 'self'; img-src 'self' ; object-src 'none';")


@Request.application
def not_found(request):
    path = os.path.join(PUBLIC, request.path.lstrip("/"), "index.html")
    if request.path.endswith("/") and os.path.isfile(path):
        with open(path, "rb") as fh:
            return Response(fh.read(), mimetype="text/html")
    return Response("404", status=404)


static = SharedDataMiddleware(not_found, {"/": PUBLIC})
site = DispatcherMiddleware(static, {"/jeansimon": flask_app})


def with_csp(environ, start_response):
    def sr(status, headers, exc_info=None):
        headers.append(("Content-Security-Policy", CSP))
        return start_response(status, headers, exc_info)
    return site(environ, sr)


def preflight(port):
    sys.stdout.reconfigure(line_buffering=True)
    import json
    import socket
    with socket.socket() as so:
        if so.connect_ex(("127.0.0.1", port)) == 0:
            sys.exit(f"Le port {port} est deja utilise par un autre programme. "
                     f"Choisis-en un autre : scripts/dev_server.py {port + 1}")
    cfg = flask_app.config
    print(f"Base des quotas : {cfg['ENIGME_DB']}")
    slugs = []
    if os.path.exists(cfg["ENIGME_SECRETS"]):
        with open(cfg["ENIGME_SECRETS"], encoding="utf-8") as fh:
            slugs = sorted(json.load(fh))
    if not cfg.get("ENIGME_KEY") or not slugs:
        print("ATTENTION : aucune enigme provisionnee (ENIGME_KEY ou enigmes.secret.json manquant),"
              " le formulaire affichera 'indisponible'. Lance d'abord :\n"
              "    .venv/bin/python scripts/enigme_provision.py <slug-de-la-page>")
    for slug in slugs:
        print(f"  -> http://127.0.0.1:{port}/{slug}/")


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8780
    preflight(port)
    run_simple("127.0.0.1", port, with_csp, threaded=True, use_reloader=False)
