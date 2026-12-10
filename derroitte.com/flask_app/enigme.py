"""Formulaire de dechiffrement anonyme des enigmes de Nouvel An.

Toute la verification se fait ici, cote serveur :
- le navigateur ne recoit jamais le texte chiffre, la cle ni une empreinte ;
- la phrase proposee n'est jamais journalisee ni stockee ;
- quota : 3 propositions par navigateur et par jour civil (Europe/Brussels),
  plus un plafond secondaire par IP (stockee uniquement sous forme de HMAC
  dont la cle tourne chaque jour) ;
- compteurs dans SQLite, reservation atomique (BEGIN IMMEDIATE), donc
  correct meme avec plusieurs workers Passenger concurrents.

Secrets (hors public_html, jamais dans git) :
- ENIGME_KEY (.env)         : cle maitre 32 octets (base64) qui chiffre les
                              messages de victoire et derive les HMAC d'IP ;
- enigmes.secret.json        : par enigme, sel + parametres scrypt + empreinte
                              de la phrase normalisee + message chiffre
                              (AES-256-GCM). Genere par scripts/enigme_provision.py.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import time
import unicodedata
from datetime import datetime, timedelta, timezone
try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python 3.8 (hebergement) : backport
    from backports.zoneinfo import ZoneInfo

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from flask import Blueprint, current_app, jsonify, request
from urllib.parse import urlsplit

bp = Blueprint("enigme", __name__, url_prefix="/enigme")

TZ = ZoneInfo("Europe/Brussels")
COOKIE_NAME = "enigme_bid"
COOKIE_MAX_AGE = 400 * 24 * 3600          # plafond navigateur (~13 mois)
BID_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")  # token_urlsafe(32)
SUBMISSION_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
SLUG_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_GUESS_LEN = 256
MAX_BODY = 4096          # octets ; refuse avant toute lecture du corps
PENDING_STALE_SECONDS = 60  # une reservation orpheline (crash) est remboursee


# --------------------------------------------------------------------------
# Utilitaires purs (aussi utilises par le script de provisionnement)
# --------------------------------------------------------------------------
def normalize(phrase: str) -> str:
    """Espaces de debut/fin ignores, casse ignoree, Unicode NFC."""
    return unicodedata.normalize("NFC", phrase).strip().casefold()


def scrypt_hash(phrase: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return Scrypt(salt=salt, length=32, n=n, r=r, p=p).derive(
        normalize(phrase).encode("utf-8"))


def b64d(s: str) -> bytes:
    return base64.b64decode(s.encode("ascii"))


def b64e(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
def init_app(app):
    base = app.root_path
    cfg = app.config
    cfg.setdefault("ENIGME_DB", os.getenv("ENIGME_DB") or os.path.join(base, "data", "enigme.sqlite3"))
    cfg.setdefault("ENIGME_SECRETS", os.getenv("ENIGME_SECRETS") or os.path.join(base, "enigmes.secret.json"))
    cfg.setdefault("ENIGME_KEY", os.getenv("ENIGME_KEY"))
    cfg.setdefault("ENIGME_MAX_TRIES", int(os.getenv("ENIGME_MAX_TRIES", "3")))
    cfg.setdefault("ENIGME_IP_MAX", int(os.getenv("ENIGME_IP_MAX", "10")))
    cfg.setdefault("ENIGME_COOKIE_SECURE", os.getenv("ENIGME_COOKIE_SECURE", "1") != "0")
    cfg.setdefault("ENIGME_COOKIE_PATH", os.getenv("ENIGME_COOKIE_PATH"))  # defaut: <montage>/enigme/
    cfg.setdefault("ENIGME_TRUSTED_PROXIES", os.getenv("ENIGME_TRUSTED_PROXIES", ""))
    cfg.setdefault("ENIGME_CLOCK", lambda: datetime.now(timezone.utc))
    app.register_blueprint(bp)


def _cfg(name):
    return current_app.config[name]


def _master_key() -> bytes:
    raw = _cfg("ENIGME_KEY")
    if not raw:
        raise RuntimeError("ENIGME_KEY manquant")
    key = b64d(raw)
    if len(key) != 32:
        raise RuntimeError("ENIGME_KEY doit faire 32 octets")
    return key


_secrets_cache: dict = {}


def _riddle(slug: str):
    """Charge la config secrete de l'enigme (None si inconnue)."""
    path = _cfg("ENIGME_SECRETS")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    cached = _secrets_cache.get(path)
    if not cached or cached[0] != mtime:
        with open(path, encoding="utf-8") as fh:
            cached = (mtime, json.load(fh))
        _secrets_cache[path] = cached
    return cached[1].get(slug)


# --------------------------------------------------------------------------
# Temps : jour civil a Bruxelles
# --------------------------------------------------------------------------
def _now_utc() -> datetime:
    return _cfg("ENIGME_CLOCK")()


def _day_and_reset(now_utc: datetime):
    local = now_utc.astimezone(TZ)
    day = local.date()
    nxt = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=TZ)
    return day.isoformat(), nxt


# --------------------------------------------------------------------------
# Base de donnees
# --------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS attempts (
    riddle        TEXT NOT NULL,
    bid           TEXT NOT NULL,
    submission_id TEXT NOT NULL,
    day           TEXT NOT NULL,
    ip_hash       TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('pending','wrong','correct')),
    created_at    REAL NOT NULL,
    PRIMARY KEY (riddle, bid, submission_id)
);
CREATE INDEX IF NOT EXISTS attempts_bid_day ON attempts (riddle, bid, day);
CREATE INDEX IF NOT EXISTS attempts_ip_day  ON attempts (riddle, ip_hash, day);
CREATE TABLE IF NOT EXISTS solves (
    riddle    TEXT NOT NULL,
    bid       TEXT NOT NULL,
    solved_at REAL NOT NULL,
    PRIMARY KEY (riddle, bid)
);
"""


def _connect() -> sqlite3.Connection:
    path = _cfg("ENIGME_DB")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # isolation_level=None : on gere les transactions a la main (BEGIN IMMEDIATE)
    conn = sqlite3.connect(path, timeout=15, isolation_level=None)
    conn.execute("PRAGMA busy_timeout = 15000")
    conn.executescript(SCHEMA)
    return conn


class _Tx:
    """BEGIN IMMEDIATE : verrou d'ecriture pris des le debut -> lecture +
    ecriture du quota atomiques entre processus."""

    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, *_):
        self.conn.execute("ROLLBACK" if exc_type else "COMMIT")
        return False


# --------------------------------------------------------------------------
# Identite navigateur / IP
# --------------------------------------------------------------------------
def _browser_id():
    bid = request.cookies.get(COOKIE_NAME, "")
    if BID_RE.match(bid):
        return bid, False
    return secrets.token_urlsafe(32), True


def _client_ip() -> str:
    remote = request.remote_addr or ""
    trusted = [n.strip() for n in _cfg("ENIGME_TRUSTED_PROXIES").split(",") if n.strip()]
    if not trusted:
        return remote  # pas de proxy de confiance : X-Forwarded-For ignore

    nets = [ipaddress.ip_network(n, strict=False) for n in trusted]

    def is_trusted(ip):
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return any(a in n for n in nets)

    if not is_trusted(remote):
        return remote
    # On remonte la chaine depuis la droite : la premiere IP non fiable est le client.
    chain = [p.strip() for p in request.headers.get("X-Forwarded-For", "").split(",") if p.strip()]
    for ip in reversed(chain):
        if not is_trusted(ip):
            return ip
    return remote


_proxy_warned = False


def _ip_key(ip: str) -> str:
    """IPv4 telle quelle ; IPv6 regroupee par /64 (un abonne dispose de tout le
    /64 et pourrait sinon changer d'adresse a chaque essai)."""
    global _proxy_warned
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if (a.is_private or a.is_loopback) and not _proxy_warned:
        # Diagnostic sans IP : si cela apparait en prod, tout le monde partage
        # le meme plafond -> configurer ENIGME_TRUSTED_PROXIES.
        _proxy_warned = True
        current_app.logger.warning("enigme: l'adresse client vue est privee/loopback "
                                   "(proxy non declare ?)")
    if a.version == 6:
        if a.ipv4_mapped:
            return str(a.ipv4_mapped)
        return str(ipaddress.ip_network(f"{a}/64", strict=False))
    return str(a)


def _ip_hash(ip: str, day: str) -> str:
    # HMAC avec une cle derivee du jour : pas d'IP brute en base, et pas de
    # correlation possible d'un jour a l'autre.
    day_key = hmac.new(_master_key(), b"ip-day|" + day.encode(), hashlib.sha256).digest()
    return hmac.new(day_key, _ip_key(ip).encode(), hashlib.sha256).hexdigest()[:32]


# --------------------------------------------------------------------------
# Etat et reponses
# --------------------------------------------------------------------------
def _decrypt_message(slug: str, riddle: dict) -> str:
    aes = AESGCM(_master_key())
    pt = aes.decrypt(b64d(riddle["nonce"]), b64d(riddle["message"]), slug.encode())
    return pt.decode("utf-8")


def _cleanup_stale(conn):
    conn.execute("DELETE FROM attempts WHERE status = 'pending' AND created_at < ?",
                 (time.time() - PENDING_STALE_SECONDS,))


def _state(conn, slug, bid, day, reset_at, ip_hash=None):
    max_tries = _cfg("ENIGME_MAX_TRIES")
    if conn.execute("SELECT 1 FROM solves WHERE riddle=? AND bid=?", (slug, bid)).fetchone():
        return {"status": "solved"}
    used = conn.execute("SELECT COUNT(*) FROM attempts WHERE riddle=? AND bid=? AND day=?",
                        (slug, bid, day)).fetchone()[0]
    remaining = max(0, max_tries - used)
    st = {"status": "open" if remaining else "locked", "remaining": remaining,
          "max": max_tries, "retry_at": reset_at.isoformat()}
    if remaining and ip_hash is not None:
        ip_used = conn.execute("SELECT COUNT(*) FROM attempts WHERE riddle=? AND ip_hash=? AND day=?",
                               (slug, ip_hash, day)).fetchone()[0]
        if ip_used >= _cfg("ENIGME_IP_MAX"):
            st["status"] = "ip_limited"
    return st


def _respond(payload, code=200, bid=None, set_cookie=False):
    resp = jsonify(payload)
    resp.status_code = code
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Vary"] = "Cookie"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["X-LiteSpeed-Cache-Control"] = "no-cache"
    if bid and set_cookie:
        resp.set_cookie(COOKIE_NAME, bid, max_age=COOKIE_MAX_AGE,
                        path=_cfg("ENIGME_COOKIE_PATH") or (request.script_root + bp.url_prefix + "/"),
                        secure=_cfg("ENIGME_COOKIE_SECURE"), httponly=True, samesite="Lax")
    return resp


def _with_message(st, slug, riddle):
    if st.get("status") == "solved":
        st = dict(st, message=_decrypt_message(slug, riddle))
    return st


def _same_origin() -> bool:
    origin = request.headers.get("Origin")
    if origin is None:
        return True  # vieux navigateurs ; SameSite=Lax + JSON couvrent le reste
    # Comparaison sur l'hote seulement : derriere LiteSpeed/Passenger le schema
    # vu par l'app peut etre http alors que le navigateur est en https.
    return urlsplit(origin).netloc.lower() == request.host.lower()


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------
@bp.get("/<slug>/state")
def state(slug):
    riddle = _riddle(slug) if SLUG_RE.match(slug) else None
    if not riddle:
        return _respond({"status": "unavailable"}, 404)
    bid, new = _browser_id()
    day, reset_at = _day_and_reset(_now_utc())
    conn = _connect()
    try:
        st = _state(conn, slug, bid, day, reset_at, _ip_hash(_client_ip(), day))
    finally:
        conn.close()
    return _respond(_with_message(st, slug, riddle), bid=bid, set_cookie=new)


@bp.post("/<slug>/submit")
def submit(slug):
    riddle = _riddle(slug) if SLUG_RE.match(slug) else None
    if not riddle:
        return _respond({"status": "unavailable"}, 404)
    if not _same_origin():
        return _respond({"status": "error", "error": "origin"}, 403)
    if request.content_length is None or request.content_length > MAX_BODY:
        return _respond({"status": "error", "error": "bad_request"}, 413)
    if not request.is_json:
        return _respond({"status": "error", "error": "bad_request"}, 415)

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _respond({"status": "error", "error": "bad_request"}, 400)
    guess = data.get("guess")
    sub_id = data.get("submission_id")
    if not isinstance(sub_id, str) or not SUBMISSION_RE.match(sub_id):
        return _respond({"status": "error", "error": "bad_request"}, 400)
    if not isinstance(guess, str) or len(guess) > MAX_GUESS_LEN:
        return _respond({"status": "error", "error": "bad_request"}, 400)

    bid, new = _browser_id()
    day, reset_at = _day_and_reset(_now_utc())
    ip_hash = _ip_hash(_client_ip(), day)
    normalized = normalize(guess)

    conn = _connect()
    try:
        # --- 1. reservation atomique d'un essai ---------------------------
        with _Tx(conn):
            _cleanup_stale(conn)
            st = _state(conn, slug, bid, day, reset_at, ip_hash)
            if st["status"] == "solved":
                return _respond(_with_message(st, slug, riddle), bid=bid, set_cookie=new)
            if not normalized:
                # soumission vide : aucun essai consomme
                return _respond(dict(st, error="empty"), 400, bid=bid, set_cookie=new)
            prev = conn.execute(
                "SELECT status FROM attempts WHERE riddle=? AND bid=? AND submission_id=?",
                (slug, bid, sub_id)).fetchone()
            if prev:
                # meme soumission renvoyee (double-clic, retry reseau) : traitee une seule fois
                if prev[0] == "pending":
                    return _respond(dict(st, error="in_progress"), 409, bid=bid, set_cookie=new)
                return _respond(dict(st, result=prev[0], replay=True), bid=bid, set_cookie=new)
            if st["status"] != "open":
                return _respond(st, 429, bid=bid, set_cookie=new)
            conn.execute(
                "INSERT INTO attempts (riddle, bid, submission_id, day, ip_hash, status, created_at)"
                " VALUES (?,?,?,?,?, 'pending', ?)",
                (slug, bid, sub_id, day, ip_hash, time.time()))

        # --- 2. verification (hors verrou : scrypt est lent) ---------------
        try:
            candidate = Scrypt(salt=b64d(riddle["salt"]), length=32, n=riddle["n"],
                               r=riddle["r"], p=riddle["p"]).derive(normalized.encode("utf-8"))
            correct = hmac.compare_digest(candidate, b64d(riddle["hash"]))
            message = _decrypt_message(slug, riddle) if correct else None
            with _Tx(conn):
                conn.execute(
                    "UPDATE attempts SET status=? WHERE riddle=? AND bid=? AND submission_id=?",
                    ("correct" if correct else "wrong", slug, bid, sub_id))
                if correct:
                    conn.execute("INSERT OR IGNORE INTO solves (riddle, bid, solved_at) VALUES (?,?,?)",
                                 (slug, bid, time.time()))
                st = _state(conn, slug, bid, day, reset_at, ip_hash)
        except Exception:
            # erreur serveur : l'essai reserve est rembourse
            with _Tx(conn):
                conn.execute("DELETE FROM attempts WHERE riddle=? AND bid=? AND submission_id=?"
                             " AND status='pending'", (slug, bid, sub_id))
            current_app.logger.exception("enigme: erreur de verification (%s)", slug)
            return _respond({"status": "error", "error": "server"}, 500, bid=bid, set_cookie=new)

        if correct:
            return _respond(dict(st, result="correct", message=message), bid=bid, set_cookie=new)
        return _respond(dict(st, result="wrong"), bid=bid, set_cookie=new)
    finally:
        conn.close()
