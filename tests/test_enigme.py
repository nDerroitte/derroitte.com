"""Tests du formulaire de dechiffrement des enigmes.

    .venv/bin/python -m pytest tests/ -q

Aucun acces reseau : app Flask de test + base SQLite temporaire.
"""
import base64
import json
import logging
import multiprocessing as mp
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timezone

import pytest
from flask import Flask

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(ROOT, "derroitte.com", "flask_app")
PUBLIC = os.path.join(ROOT, "derroitte.com", "public_html")
sys.path.insert(0, APP_DIR)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import enigme  # noqa: E402
import enigme_provision as prov  # noqa: E402

SLUG = "TestSlug1"
PHRASE = "Dupont Durand"
MESSAGE = "Bravo !\nLe tresor est sous le sapin."
FAST = {"n": 2 ** 10, "r": 8, "p": 1}   # scrypt rapide pour les tests
UTC = timezone.utc


class Clock:
    def __init__(self, dt):
        self.dt = dt

    def __call__(self):
        return self.dt


@pytest.fixture
def env(tmp_path):
    key = secrets.token_bytes(32)
    secrets_path = tmp_path / "enigmes.secret.json"
    prov.write_entry(str(secrets_path), SLUG, prov.build_entry(SLUG, PHRASE, MESSAGE, key, FAST))
    return {
        "ENIGME_KEY": base64.b64encode(key).decode(),
        "ENIGME_SECRETS": str(secrets_path),
        "ENIGME_DB": str(tmp_path / "data" / "enigme.sqlite3"),
        "clock": Clock(datetime(2026, 12, 31, 12, 0, tzinfo=UTC)),
    }


def make_app(env, **extra):
    app = Flask("enigme_test")
    app.config.update(ENIGME_KEY=env["ENIGME_KEY"], ENIGME_SECRETS=env["ENIGME_SECRETS"],
                      ENIGME_DB=env["ENIGME_DB"], ENIGME_CLOCK=env["clock"], **extra)
    enigme.init_app(app)
    return app


@pytest.fixture
def app(env):
    return make_app(env)


URL = f"/enigme/{SLUG}"
IP1 = {"REMOTE_ADDR": "203.0.113.7"}


def submit(client, guess, sid=None, ip=IP1, **kw):
    sid = sid or secrets.token_urlsafe(12)
    return client.post(f"{URL}/submit", json={"guess": guess, "submission_id": sid},
                       environ_base=ip, **kw)


def state(client, ip=IP1):
    return client.get(f"{URL}/state", environ_base=ip)


# ---------------------------------------------------------------- parcours
def test_success_on_third_attempt(app):
    c = app.test_client()
    assert state(c).json == {"status": "open", "remaining": 3, "max": 3,
                             "retry_at": "2027-01-01T00:00:00+01:00"}
    assert submit(c, "faux 1").json["remaining"] == 2
    assert submit(c, "faux 2").json["remaining"] == 1
    r = submit(c, PHRASE)
    assert r.status_code == 200
    assert r.json["status"] == "solved" and r.json["result"] == "correct"
    assert r.json["message"] == MESSAGE


def test_fourth_refused_even_if_correct(app):
    c = app.test_client()
    for i in range(3):
        r = submit(c, f"faux {i}")
    assert r.json["status"] == "locked" and r.json["remaining"] == 0
    assert r.json["retry_at"] == "2027-01-01T00:00:00+01:00"
    r = submit(c, PHRASE)
    assert r.status_code == 429
    assert r.json["status"] == "locked"
    assert "message" not in r.json
    assert state(c).json["status"] == "locked"


def test_normalization_trim_and_case(app):
    c = app.test_client()
    r = submit(c, "  \tDUPONT durand \n")
    assert r.json["status"] == "solved" and r.json["message"] == MESSAGE


def test_empty_submission_is_free(app):
    c = app.test_client()
    for g in ["", "   ", "\n\t"]:
        r = submit(c, g)
        assert r.status_code == 400 and r.json["error"] == "empty"
    assert state(c).json["remaining"] == 3


def test_solved_replay_without_consuming(app, env):
    c = app.test_client()
    submit(c, "faux")
    submit(c, PHRASE)
    for _ in range(5):
        r = state(c)
        assert r.json == {"status": "solved", "message": MESSAGE}
    r = submit(c, "nimporte quoi")          # meme apres reussite : rien n'est consomme
    assert r.status_code == 200 and r.json["status"] == "solved"
    env["clock"].dt = datetime(2027, 1, 5, 12, 0, tzinfo=UTC)  # et les jours suivants
    assert state(c).json["status"] == "solved"
    import sqlite3
    n = sqlite3.connect(env["ENIGME_DB"]).execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
    assert n == 2


# ---------------------------------------------------------------- identite
def test_two_browsers_same_ip(app):
    a, b = app.test_client(), app.test_client()
    for i in range(3):
        submit(a, f"faux {i}")
    assert state(a).json["status"] == "locked"
    assert state(b).json == {"status": "open", "remaining": 3, "max": 3,
                             "retry_at": "2027-01-01T00:00:00+01:00"}
    r = submit(b, PHRASE)
    assert r.json["status"] == "solved"
    assert state(a).json["status"] == "locked"   # a reste bloque


def test_cookie_attributes(app):
    c = app.test_client()
    r = state(c)
    sc = r.headers["Set-Cookie"]
    assert sc.startswith("enigme_bid=")
    assert "HttpOnly" in sc and "SameSite=Lax" in sc and "Secure" in sc
    assert "Path=/enigme/" in sc and "Max-Age=" in sc
    assert re.match(r"enigme_bid=[A-Za-z0-9_-]{43};", sc)
    assert "Set-Cookie" not in state(c).headers     # pas reemis a chaque requete


def test_cookie_not_secure_when_disabled(env):
    c = make_app(env, ENIGME_COOKIE_SECURE=False).test_client()
    assert "Secure" not in state(c).headers["Set-Cookie"]


def test_forged_cookie_does_not_reset_quota(app):
    c = app.test_client()
    for i in range(3):
        submit(c, f"faux {i}")
    # cookie au format invalide : nouveau navigateur, mais le plafond IP s'applique toujours
    c.set_cookie("enigme_bid", "admin", path="/enigme/")
    r = state(c)
    assert r.json["remaining"] == 3 and "enigme_bid=" in r.headers["Set-Cookie"]


def test_ip_cap_across_cookie_resets(app):
    for i in range(10):                       # 10 navigateurs differents, meme IP
        c = app.test_client()
        assert submit(c, f"faux {i}").json["result"] == "wrong"
    for _ in range(20):                       # les visites ne comptent pas
        state(app.test_client())
    c = app.test_client()                     # 11e proposition depuis l'IP
    assert state(c).json["status"] == "ip_limited"
    r = submit(c, PHRASE)
    assert r.status_code == 429 and r.json["status"] == "ip_limited"
    assert submit(app.test_client(), "x", ip={"REMOTE_ADDR": "198.51.100.1"}).json["result"] == "wrong"


def test_ip_cap_configurable(env):
    app = make_app(env, ENIGME_IP_MAX=2)
    submit(app.test_client(), "a")
    submit(app.test_client(), "b")
    assert submit(app.test_client(), "c").status_code == 429


def test_xff_ignored_without_trusted_proxy(app):
    for i in range(10):
        submit(app.test_client(), f"f{i}", headers={"X-Forwarded-For": f"10.0.0.{i}"})
    assert submit(app.test_client(), "x", headers={"X-Forwarded-For": "10.9.9.9"}).status_code == 429


def test_xff_trusted_proxy(env):
    app = make_app(env, ENIGME_TRUSTED_PROXIES="127.0.0.1/32")
    proxy = {"REMOTE_ADDR": "127.0.0.1"}
    for i in range(10):
        submit(app.test_client(), f"f{i}", ip=proxy, headers={"X-Forwarded-For": "1.2.3.4, 9.9.9.9"})
    # client reel = 9.9.9.9 (le plus a droite non fiable) -> bloque ; un autre client passe
    assert submit(app.test_client(), "x", ip=proxy, headers={"X-Forwarded-For": "9.9.9.9"}).status_code == 429
    assert submit(app.test_client(), "x", ip=proxy, headers={"X-Forwarded-For": "8.8.8.8"}).status_code == 200


def test_no_raw_ip_or_guess_in_db(app, env):
    c = app.test_client()
    submit(c, "motdepassetressecret")
    raw = open(env["ENIGME_DB"], "rb").read()
    assert b"203.0.113.7" not in raw and b"motdepassetressecret" not in raw


# ---------------------------------------------------------------- temps
def test_brussels_midnight_reset(app, env):
    c = app.test_client()
    env["clock"].dt = datetime(2026, 12, 31, 22, 59, 59, tzinfo=UTC)   # 23:59:59 a Bruxelles
    for i in range(3):
        submit(c, f"faux {i}")
    assert state(c).json["status"] == "locked"
    env["clock"].dt = datetime(2026, 12, 31, 23, 0, 0, tzinfo=UTC)     # 00:00:00 le 1er janvier
    st = state(c).json
    assert st["status"] == "open" and st["remaining"] == 3
    assert st["retry_at"] == "2027-01-02T00:00:00+01:00"


def test_brussels_midnight_summer_time(app, env):
    c = app.test_client()
    env["clock"].dt = datetime(2027, 7, 1, 21, 59, tzinfo=UTC)         # 23:59 CEST
    for i in range(3):
        submit(c, f"faux {i}")
    assert state(c).json["retry_at"] == "2027-07-02T00:00:00+02:00"
    env["clock"].dt = datetime(2027, 7, 1, 22, 0, tzinfo=UTC)          # minuit CEST
    assert state(c).json["remaining"] == 3


def test_utc_midnight_is_not_reset(app, env):
    c = app.test_client()
    env["clock"].dt = datetime(2026, 12, 31, 23, 30, tzinfo=UTC)       # 00:30 Bruxelles le 1/1
    for i in range(3):
        submit(c, f"faux {i}")
    env["clock"].dt = datetime(2027, 1, 1, 0, 30, tzinfo=UTC)          # minuit UTC passe, pas Bruxelles
    assert state(c).json["status"] == "locked"


# ---------------------------------------------------------------- idempotence / concurrence
def test_double_click_same_submission(app):
    c = app.test_client()
    r1 = submit(c, "faux", sid="clic-unique-123")
    r2 = submit(c, "faux", sid="clic-unique-123")
    assert r1.json["remaining"] == 2 and r2.json["remaining"] == 2
    assert r2.json["replay"] is True and r2.json["result"] == "wrong"


def _threads(n, fn):
    barrier = threading.Barrier(n)
    out = [None] * n

    def run(i):
        barrier.wait()
        out[i] = fn(i)
    ts = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    return out


def test_concurrent_double_click_counts_once(app):
    c = app.test_client()
    state(c)
    cookie = c.get_cookie("enigme_bid", path="/enigme/").value

    def go(_):
        cc = app.test_client()
        cc.set_cookie("enigme_bid", cookie, path="/enigme/")
        return submit(cc, "faux", sid="meme-soumission-1")
    res = _threads(8, go)
    assert sorted({r.status_code for r in res}) <= [200, 409]
    assert state(c).json["remaining"] == 2


def test_concurrent_distinct_submissions_threads(app):
    c = app.test_client()
    state(c)
    cookie = c.get_cookie("enigme_bid", path="/enigme/").value

    def go(i):
        cc = app.test_client()
        cc.set_cookie("enigme_bid", cookie, path="/enigme/")
        return submit(cc, f"faux {i}")
    res = _threads(12, go)
    assert sum(r.status_code == 200 for r in res) == 3
    assert sum(r.status_code == 429 for r in res) == 9
    assert state(c).json["remaining"] == 0


def _proc_worker(env_dict, cookie, guess, q):
    env_dict = dict(env_dict, clock=Clock(datetime(2026, 12, 31, 12, 0, tzinfo=UTC)))
    c = make_app(env_dict).test_client()
    c.set_cookie("enigme_bid", cookie, path="/enigme/")
    r = submit(c, guess)
    q.put((r.status_code, r.json.get("result"), r.json.get("replay")))


def _run_processes(env, guesses):
    """Simule plusieurs workers Passenger (processus distincts, meme base)."""
    c = make_app(env).test_client()
    state(c)
    cookie = c.get_cookie("enigme_bid", path="/enigme/").value
    ctx = mp.get_context("fork")
    q = ctx.Queue()
    envd = {k: v for k, v in env.items() if k != "clock"}
    ps = [ctx.Process(target=_proc_worker, args=(envd, cookie, g, q)) for g in guesses]
    [p.start() for p in ps]
    [p.join() for p in ps]
    out = [q.get() for _ in ps]
    import sqlite3
    n_db = sqlite3.connect(env["ENIGME_DB"]).execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
    return c, out, n_db


@pytest.mark.parametrize("run", range(3))
def test_concurrent_processes_all_wrong(env, run):
    c, out, n_db = _run_processes(env, [f"faux {i}" for i in range(8)])
    assert sorted(o[0] for o in out) == [200] * 3 + [429] * 5
    assert n_db == 3 and state(c).json["status"] == "locked"


@pytest.mark.parametrize("run", range(3))
def test_concurrent_processes_with_correct(env, run):
    c, out, n_db = _run_processes(env, [PHRASE] + [f"faux {i}" for i in range(7)])
    processed = [o for o in out if o[1] in ("wrong", "correct") and not o[2]]
    assert 1 <= len(processed) <= 3 and n_db == len(processed)   # jamais plus de 3
    assert all(o[0] in (200, 429) for o in out)
    if any(o[1] == "correct" for o in processed):
        assert state(c).json["status"] == "solved"
    else:                                     # la bonne est arrivee apres 3 fausses : refusee
        assert len(processed) == 3 and state(c).json["status"] == "locked"


def test_ip_cap_concurrent(app):
    def go(i):
        return submit(app.test_client(), f"faux {i}")
    res = _threads(25, go)
    assert sum(r.status_code == 200 for r in res) == 10


# ---------------------------------------------------------------- erreurs serveur
def test_server_error_refunds_attempt(app, monkeypatch, caplog):
    c = app.test_client()
    real = enigme.Scrypt

    def boom(*a, **k):
        raise MemoryError("scrypt indisponible")
    monkeypatch.setattr(enigme, "Scrypt", boom)
    with caplog.at_level(logging.DEBUG):
        r = submit(c, "phrase-qui-ne-doit-pas-fuiter", sid="retry-apres-erreur")
    assert r.status_code == 500 and r.json == {"status": "error", "error": "server"}
    assert "phrase-qui-ne-doit-pas-fuiter" not in caplog.text
    monkeypatch.setattr(enigme, "Scrypt", real)
    assert state(c).json["remaining"] == 3
    # le navigateur renvoie la meme soumission : traitee normalement
    assert submit(c, PHRASE, sid="retry-apres-erreur").json["status"] == "solved"


def test_crashed_pending_is_refunded(app, env):
    c = app.test_client()
    state(c)
    bid = c.get_cookie("enigme_bid", path="/enigme/").value
    import sqlite3
    import time
    db = sqlite3.connect(env["ENIGME_DB"])
    db.execute("INSERT INTO attempts VALUES (?,?,?,?,?, 'pending', ?)",
               (SLUG, bid, "orphelin-123", "2026-12-31", "x", time.time() - 120))
    db.commit()
    assert state(c).json["remaining"] == 2          # visible tant que non nettoye
    assert submit(c, "faux").json["remaining"] == 2  # orphelin rembourse, nouvel essai compte


def test_unprovisioned_riddle(app):
    c = app.test_client()
    assert c.get("/enigme/Inconnue/state").status_code == 404
    assert c.post("/enigme/Inconnue/submit", json={"guess": "a", "submission_id": "abcdefgh"}).status_code == 404


def test_bad_requests_are_free(app):
    c = app.test_client()
    assert c.post(f"{URL}/submit", data="x", environ_base=IP1).status_code == 415
    assert submit(c, "a" * 300).status_code == 400
    assert c.post(f"{URL}/submit", json={"guess": "a", "submission_id": "!"}, environ_base=IP1).status_code == 400
    assert submit(c, "x", headers={"Origin": "https://evil.example"}).status_code == 403
    assert state(c).json["remaining"] == 3


# ---------------------------------------------------------------- persistance
def test_persistence_after_restart(env):
    c1 = make_app(env).test_client()
    submit(c1, "faux 1")
    submit(c1, "faux 2")
    cookie = c1.get_cookie("enigme_bid", path="/enigme/").value
    enigme._secrets_cache.clear()
    c2 = make_app(env).test_client()                 # "redemarrage" : nouvelle app, meme fichier
    c2.set_cookie("enigme_bid", cookie, path="/enigme/")
    assert state(c2).json["remaining"] == 1
    assert submit(c2, PHRASE).json["status"] == "solved"
    c3 = make_app(env).test_client()
    c3.set_cookie("enigme_bid", cookie, path="/enigme/")
    assert state(c3).json["message"] == MESSAGE


# ---------------------------------------------------------------- fuites
def test_responses_before_success_leak_nothing(app, env):
    entry = json.load(open(env["ENIGME_SECRETS"]))[SLUG]
    secrets_values = [entry["salt"], entry["hash"], entry["message"], entry["nonce"], env["ENIGME_KEY"]]
    c = app.test_client()
    bodies = [state(c), submit(c, "faux"), submit(c, ""), submit(c, "faux 2")]
    for r in bodies:
        assert r.headers["Cache-Control"] == "no-store"
        text = r.get_data(as_text=True)
        assert set(r.json) <= {"status", "remaining", "max", "retry_at", "result", "error", "replay"}
        assert "Tresor" not in text and "tresor" not in text
        for v in secrets_values:
            assert v not in text
    r = submit(c, PHRASE)
    assert r.headers["Cache-Control"] == "no-store" and r.json["message"] == MESSAGE


def test_published_files_leak_nothing():
    """Tout ce que deploy.py enverrait de public_html : aucun texte chiffre ni
    secret d'une enigme passee au formulaire, et pas de fichier de secrets.
    Une page laissee volontairement en mode AES (non convertie) peut garder SON
    bloc, mais jamais celui d'une enigme convertie."""
    converted = {slug for slug, _r, _h in _riddle_pages()}
    sec = os.path.join(APP_DIR, "enigmes.secret.json")
    entries = json.load(open(sec)) if os.path.exists(sec) else {}
    converted |= set(entries)
    secret_needles = [b"ENIGME_KEY"]
    for e in entries.values():
        secret_needles += [e["hash"].encode(), e["salt"].encode(), e["message"][:40].encode()]
    priv = os.path.join(ROOT, "private", "enigmes")
    for slug in converted:
        f = os.path.join(priv, f"{slug}.aes.txt")
        if os.path.exists(f):
            secret_needles.append(open(f).read().strip()[:40].encode())
    generic = [b"U2FsdGVkX1", b"Salted__", b"encrypt-online"]
    legacy = 0
    for root, _d, files in os.walk(PUBLIC):
        for f in files:
            assert not f.endswith((".secret.json", ".sqlite3", ".aes.txt"))
            data = open(os.path.join(root, f), "rb").read()
            for n in secret_needles:
                assert n not in data, (f, n[:20])
            top = os.path.relpath(root, PUBLIC).split(os.sep)[0]
            if top in converted or root == PUBLIC or top in ("js", "css"):
                for n in generic:
                    assert n not in data, (root, f, n)
            elif b"U2FsdGVkX1" in data:
                legacy += 1
    assert converted, "au moins une enigme convertie attendue"


def _riddle_pages():
    """Pages d'enigme detectees par leur formulaire (aucun slug en dur : le depot est public)."""
    pages = []
    for root, _d, files in os.walk(PUBLIC):
        if "index.html" in files:
            html = open(os.path.join(root, "index.html"), encoding="utf-8", errors="replace").read()
            m = re.search(r'data-enigme="([^"]+)"', html)
            if m:
                pages.append((m.group(1), os.path.relpath(root, PUBLIC), html))
    return pages


def test_pages_have_form_and_are_unlisted():
    pages = _riddle_pages()
    for slug, rel, html in pages:
        assert rel == slug
        assert ">Phrase secrète</label>" in html and ">Déchiffrer</button>" in html
        assert "3 essais par jour sur ce navigateur" in html
        assert '<script src="/js/enigme.js" defer></script>' in html
        assert "noindex" in html
    for f in ("sitemap.xml", "index.html", "robots.txt", "404.html", "403.html"):
        txt = open(os.path.join(PUBLIC, f), encoding="utf-8", errors="replace").read()
        for slug, _r, _h in pages:
            assert slug not in txt


def test_no_secret_slug_in_tracked_sources():
    """Le depot GitHub est public : aucun fichier destine a git ne doit citer
    une page d'enigme (sinon on saute des etapes en lisant le code)."""
    slugs = [s for s, _r, _h in _riddle_pages()]
    priv = os.path.join(ROOT, "private", "enigmes")
    if os.path.isdir(priv):
        slugs += [f.split(".")[0] for f in os.listdir(priv)]
    out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"],
                         cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    for rel in out:
        path = os.path.join(ROOT, rel)
        if not os.path.isfile(path):
            continue
        data = open(path, "rb").read()
        for slug in set(slugs):
            assert slug.encode() not in data, (rel, "cite une page secrete")


def test_deploy_excludes_runtime_data():
    src = open(os.path.join(ROOT, "deploy.py"), encoding="utf-8").read()
    assert 'EXCLUDE = {"data", "uploads", "__pycache__"} if APP else set()' in src
    assert "_dirs[:] = [d for d in _dirs if not (root == LOCAL_DIR and d in EXCLUDE)]" in src


# ---------------------------------------------------------------- provisionnement
@pytest.mark.skipif(not shutil.which("openssl"), reason="openssl CLI absent")
@pytest.mark.parametrize("flags", [["-md", "md5"], ["-md", "sha256"], ["-pbkdf2"]])
def test_provision_from_openssl_blob(tmp_path, flags):
    plain = "Message de victoire\navec accents : éàü"
    blob = subprocess.run(["openssl", "enc", "-aes-256-cbc", "-a", "-A", "-salt", *flags,
                           "-pass", "pass:dupont durand"],
                          input=plain.encode(), capture_output=True, check=True).stdout.decode()
    assert prov.openssl_decrypt(blob, "dupont durand") == plain
    assert prov.openssl_decrypt(blob, "mauvaise phrase") is None
    aes = tmp_path / "x.aes.txt"
    aes.write_text(blob)
    envf, secf = tmp_path / ".env", tmp_path / "s.json"
    envf.write_text("SECRET_KEY=abc\n")
    subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "enigme_provision.py"), "X1",
                    "--aes-file", str(aes), "--secrets", str(secf), "--env", str(envf),
                    "--passphrase-stdin"], input="  Dupont DURAND \n", text=True, check=True,
                   capture_output=True)
    key = re.search(r"ENIGME_KEY=(\S+)", envf.read_text()).group(1)
    assert "SECRET_KEY=abc" in envf.read_text()
    app = Flask("p")
    app.config.update(ENIGME_KEY=key, ENIGME_SECRETS=str(secf), ENIGME_DB=str(tmp_path / "db.sqlite3"))
    enigme.init_app(app)
    c = app.test_client()
    r = c.post("/enigme/X1/submit", json={"guess": "dupont durand", "submission_id": "abcdefgh"})
    assert r.json["message"] == plain
    assert blob[:30] not in secf.read_text()


def test_provision_rejects_wrong_phrase(tmp_path):
    blob = subprocess.run(["openssl", "enc", "-aes-256-cbc", "-a", "-A", "-salt", "-pass", "pass:bon"],
                          input=b"x" * 50, capture_output=True, check=True).stdout.decode()
    aes = tmp_path / "x.aes.txt"
    aes.write_text(blob)
    r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "enigme_provision.py"), "X1",
                        "--aes-file", str(aes), "--secrets", str(tmp_path / "s.json"),
                        "--env", str(tmp_path / ".env"), "--passphrase-stdin"],
                       input="mauvais\n", text=True, capture_output=True)
    assert r.returncode != 0 and not (tmp_path / "s.json").exists() and not (tmp_path / ".env").exists()


# ---------------------------------------------------------------- durcissement
def test_origin_scheme_mismatch_behind_proxy(app):
    """Derriere LiteSpeed l'app peut se voir en http alors que le navigateur est en https."""
    c = app.test_client()
    r = submit(c, "faux", headers={"Origin": "https://localhost"})
    assert r.status_code == 200
    assert submit(c, "faux", headers={"Origin": "https://localhost.evil.example"}).status_code == 403
    assert submit(c, "faux", headers={"Origin": "null"}).status_code == 403


def test_body_size_and_type_limits(app):
    c = app.test_client()
    big = json.dumps({"guess": "a", "submission_id": "abcdefgh", "pad": "x" * 10000})
    r = c.post(f"{URL}/submit", data=big, content_type="application/json", environ_base=IP1)
    assert r.status_code == 413
    r = c.post(f"{URL}/submit", data='{"guess":"a","submission_id":"abcdefgh"}',
               content_type="text/plain", environ_base=IP1)
    assert r.status_code == 415
    assert state(c).json["remaining"] == 3


def test_ipv6_grouped_by_64(app):
    for i in range(10):    # 10 adresses differentes du meme /64
        submit(app.test_client(), f"f{i}", ip={"REMOTE_ADDR": f"2001:db8:1:2::{i + 1:x}"})
    assert submit(app.test_client(), "x", ip={"REMOTE_ADDR": "2001:db8:1:2:ffff::9"}).status_code == 429
    assert submit(app.test_client(), "x", ip={"REMOTE_ADDR": "2001:db8:1:3::1"}).status_code == 200


def test_ipv4_mapped_same_as_ipv4(app):
    for i in range(10):
        submit(app.test_client(), f"f{i}", ip={"REMOTE_ADDR": "198.51.100.20"})
    assert submit(app.test_client(), "x", ip={"REMOTE_ADDR": "::ffff:198.51.100.20"}).status_code == 429


def test_api_responses_not_cached_by_litespeed(app):
    r = state(app.test_client())
    assert r.headers["X-LiteSpeed-Cache-Control"] == "no-cache"
    assert r.headers["Cache-Control"] == "no-store"


# ---------------------------------------------------------------- app jeansimon
def _load_jeansimon(tmp_path, monkeypatch, break_enigme=False):
    import importlib
    import shutil as sh
    d = tmp_path / "app"
    sh.copytree(APP_DIR, d, ignore=sh.ignore_patterns("data", "__pycache__", ".env", "enigmes.secret.json", "uploads"))
    (d / "uploads" / "main").mkdir(parents=True)
    (d / "uploads" / "evg").mkdir()
    (d / ".env").write_text("SECRET_KEY=test\nPASSWORD=pw\n")
    if break_enigme:
        (d / "enigme.py").write_text("import module_qui_nexiste_pas\n")
    monkeypatch.chdir(d)
    monkeypatch.syspath_prepend(str(d))
    for m in ("app", "enigme"):
        sys.modules.pop(m, None)
    mod = importlib.import_module("app")
    for m in ("app", "enigme"):
        sys.modules.pop(m, None)
    sys.modules["enigme"] = enigme
    return mod, d


def test_jeansimon_survives_missing_dependency(tmp_path, monkeypatch):
    mod, _d = _load_jeansimon(tmp_path, monkeypatch, break_enigme=True)
    c = mod.app.test_client()
    assert c.get("/").status_code == 200
    assert c.get("/enigme/x/state").status_code == 404


def test_jeansimon_upload_requires_login_and_tab_whitelist(tmp_path, monkeypatch):
    import io
    mod, d = _load_jeansimon(tmp_path, monkeypatch)
    c = mod.app.test_client()
    r = c.post("/upload", data={"tab": "main", "file": (io.BytesIO(b"x"), "a.png")},
               content_type="multipart/form-data")
    assert r.status_code == 403 and not (d / "uploads" / "main" / "a.png").exists()
    body = c.get("/?tab=..").get_data(as_text=True)
    assert "enigme.py" not in body and "app.py" not in body
    assert "passwd" not in c.get("/?tab=/etc").get_data(as_text=True)
    c.post("/", data={"password": "pw"})
    r = c.post("/upload", data={"tab": "../data", "file": (io.BytesIO(b"x"), "b.png")},
               content_type="multipart/form-data")
    assert r.status_code == 302
    assert (d / "uploads" / "main" / "b.png").exists() and not (d / "data").exists()
    r = c.post("/upload", data={"tab": "evg", "file": (io.BytesIO(b"x"), "c.png")},
               content_type="multipart/form-data")
    assert (d / "uploads" / "evg" / "c.png").exists()
