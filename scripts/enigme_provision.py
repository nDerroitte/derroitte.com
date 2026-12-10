#!/usr/bin/env python3
"""Prepare le secret serveur d'une enigme (a lancer EN LOCAL, jamais deploye).

    .venv/bin/python scripts/enigme_provision.py <slug-de-la-page>

1. lit le texte chiffre original (format OpenSSL "Salted__", aes-256-cbc)
   dans private/enigmes/<slug>.aes.txt (hors public_html, gitignore) ;
2. demande la phrase secrete (getpass, rien n'est affiche ni journalise) et
   verifie qu'elle dechiffre bien le message ;
3. ecrit dans derroitte.com/flask_app/enigmes.secret.json :
   sel + parametres scrypt + empreinte de la phrase normalisee
   (trim + casse ignoree) + message de victoire chiffre AES-256-GCM
   avec ENIGME_KEY ;
4. ajoute ENIGME_KEY a derroitte.com/flask_app/.env s'il manque.

Options :
    --plaintext-file F   message de victoire pris dans F (UTF-8) au lieu de
                         dechiffrer l'original (ex. pour reformuler le message)
    --passphrase-stdin   lit la phrase sur stdin (tests automatises)
"""
from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import json
import os
import secrets
import sys

from cryptography.hazmat.primitives import hashes, padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(ROOT, "derroitte.com", "flask_app")
sys.path.insert(0, APP_DIR)
from enigme import b64d, b64e, normalize, scrypt_hash  # noqa: E402

SCRYPT = {"n": 2 ** 15, "r": 8, "p": 1}


def _evp_bytes_to_key(pw, salt, md):
    d, prev = b"", b""
    while len(d) < 48:
        prev = hashlib.new(md, prev + pw + salt).digest()
        d += prev
    return d[:32], d[32:48]


def openssl_decrypt(blob_b64: str, passphrase: str) -> str | None:
    """Dechiffre un blob `openssl enc -aes-256-cbc -a` (ou CryptoJS).
    Essaie les derivations usuelles ; None si aucune ne donne un UTF-8 valide."""
    raw = base64.b64decode("".join(blob_b64.split()))
    if raw[:8] != b"Salted__":
        raise ValueError("format OpenSSL 'Salted__' attendu")
    salt, ct = raw[8:16], raw[16:]
    pw = passphrase.encode("utf-8")
    derivs = [_evp_bytes_to_key(pw, salt, "md5"), _evp_bytes_to_key(pw, salt, "sha256")]
    kd = PBKDF2HMAC(algorithm=hashes.SHA256(), length=48, salt=salt, iterations=10000).derive(pw)
    derivs.append((kd[:32], kd[32:]))
    for key, iv in derivs:
        dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        padded = dec.update(ct) + dec.finalize()
        unp = padding.PKCS7(128).unpadder()
        try:
            data = unp.update(padded) + unp.finalize()
            return data.decode("utf-8")
        except ValueError:
            continue
    return None


def ensure_master_key(env_path: str) -> bytes:
    lines = []
    if os.path.exists(env_path):
        with open(env_path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    for ln in lines:
        if ln.startswith("ENIGME_KEY="):
            return b64d(ln.split("=", 1)[1].strip().strip('"\''))
    key = secrets.token_bytes(32)
    with open(env_path, "a", encoding="utf-8") as fh:
        if lines and lines[-1] != "":
            fh.write("\n")
        fh.write(f"ENIGME_KEY={b64e(key)}\n")
    print(f"ENIGME_KEY genere et ajoute a {env_path}")
    return key


def build_entry(slug: str, passphrase: str, plaintext: str, master_key: bytes, params=None) -> dict:
    params = params or SCRYPT
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(12)
    return {
        "kdf": "scrypt", **params, "salt": b64e(salt),
        "hash": b64e(scrypt_hash(passphrase, salt, **params)),
        "nonce": b64e(nonce),
        "message": b64e(AESGCM(master_key).encrypt(nonce, plaintext.encode("utf-8"), slug.encode())),
    }


def write_entry(path: str, slug: str, entry: dict):
    data = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    data[slug] = entry
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("slug")
    ap.add_argument("--aes-file")
    ap.add_argument("--plaintext-file")
    ap.add_argument("--passphrase-stdin", action="store_true")
    ap.add_argument("--secrets", default=os.path.join(APP_DIR, "enigmes.secret.json"))
    ap.add_argument("--env", default=os.path.join(APP_DIR, ".env"))
    a = ap.parse_args()

    phrase = sys.stdin.readline().rstrip("\n") if a.passphrase_stdin else getpass.getpass("Phrase secrete : ")
    if not normalize(phrase):
        sys.exit("Phrase vide.")

    if a.plaintext_file:
        with open(a.plaintext_file, encoding="utf-8") as fh:
            plaintext = fh.read()
    else:
        aes_file = a.aes_file or os.path.join(ROOT, "private", "enigmes", f"{a.slug}.aes.txt")
        with open(aes_file, encoding="ascii") as fh:
            blob = fh.read()
        # La phrase originale est en minuscules : on essaie la forme normalisee puis brute.
        plaintext = None
        for cand in dict.fromkeys([normalize(phrase), phrase.strip()]):
            plaintext = openssl_decrypt(blob, cand)
            if plaintext is not None:
                break
        if plaintext is None:
            sys.exit("Cette phrase ne dechiffre pas le message original. Rien n'a ete ecrit.")

    key = ensure_master_key(a.env)
    write_entry(a.secrets, a.slug, build_entry(a.slug, phrase, plaintext, key))
    print(f"OK : enigme '{a.slug}' provisionnee dans {a.secrets} ({len(plaintext)} caracteres de message).")


if __name__ == "__main__":
    main()
