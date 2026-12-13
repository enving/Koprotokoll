"""API-Schlüssel für externe Anbindungen.

Regel: Anfragen von diesem Rechner (Loopback) oder aus dem eigenen Tailnet (Tailscale-CGNAT
100.64.0.0/10) dürfen ohne Schlüssel zugreifen — der Server lauscht nur auf Loopback und
ist über ``tailscale serve`` (Tailnet-only, ohne Funnel) erreichbar, der Weg ist also
Tristans eigene Geräte (Tristan vertraut dem Weg ausdrücklich, 30.11.). Alle anderen
Anfragen brauchen ``Authorization: Bearer kp_…`` (oder ``X-API-Key``). Mit
``KOPROTOKOLL_REQUIRE_KEY=1`` gilt die Pflicht überall.

Proxy-Header: uvicorn vertraut X-Forwarded-For nur von Loopback-Peers (Default), setzt
daraus ``request.client.host``. Ein Proxy-Header mit fremder Adresse macht den Request
unvertraut (Spoof-Schutz); zeigt er ins eigene Tailnet/Loopback, stammt er von einem lokalen
Proxy wie tailscale serve und die effektive Client-IP ist echt.
"""

from __future__ import annotations

import hashlib
import ipaddress
import os
import secrets
import subprocess
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

from .db import Database

LOOPBACK = {"127.0.0.1", "::1", "localhost", "testclient"}

KEYCHAIN_ACCOUNT = "KOPROTOKOLL_API_KEY"
KEYCHAIN_NAME = "Keychain (iPhone/Tunnel)"
TAILNET = ipaddress.ip_network("100.64.0.0/10")  # Tailscale-CGNAT: die eigenen Geräte


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def create_key(db: Database, name: str) -> dict:
    key = "kp_" + secrets.token_urlsafe(32)
    key_id = db.add_api_key(name, key[:10], hash_key(key))
    return {"id": key_id, "name": name, "key": key}


def keychain_key() -> str | None:
    """Stabilen API-Key aus dem macOS-Schlüsselbund lesen (None, wenn keiner liegt)."""
    try:
        r = subprocess.run(["security", "find-generic-password", "-a", KEYCHAIN_ACCOUNT, "-w"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    key = r.stdout.strip()
    return key or None


def _write_keychain(key: str) -> None:
    try:
        subprocess.run(["security", "add-generic-password", "-U", "-a", KEYCHAIN_ACCOUNT,
                        "-s", "koprotokoll", "-w", key],
                       capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def ensure_stable_api_key(db: Database) -> None:
    """iPhone/Tunnel-Key überlebt Neustarts und DB-Verlust (01.12.).

    Liegt ein Key im Schlüsselbund, wird er in die DB übernommen (falls dort fehlt).
    Liegt keiner, wird EIN neuer erzeugt und in den Schlüsselbund geschrieben — ab dann
    bleibt derselbe Key bestehen, das Handy muss ihn nie wieder neu anlegen.
    """
    key = keychain_key()
    if key:
        if not db.find_api_key(hash_key(key)):
            db.add_api_key(KEYCHAIN_NAME, key[:10], hash_key(key))
        return
    key = "kp_" + secrets.token_urlsafe(32)
    _write_keychain(key)
    db.add_api_key(KEYCHAIN_NAME, key[:10], hash_key(key))


def is_trusted_host(host: str) -> bool:
    """Loopback oder eigenes Tailnet (100.64.0.0/10)."""
    if host in LOOPBACK:
        return True
    try:
        return ipaddress.ip_address(host) in TAILNET
    except ValueError:
        return False


def forwarded_host(request: Request) -> str | None:
    """Erster Hop aus Proxy-Headern (X-Forwarded-For, X-Real-IP, Forwarded), falls gesetzt."""
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    real = request.headers.get("x-real-ip")
    if real:
        return real.strip()
    fwd = request.headers.get("forwarded")
    if fwd:
        for part in fwd.split(";")[0].split(","):
            part = part.strip()
            if part.lower().startswith("for="):
                return part[4:].strip().strip('"')
    return None


def is_local(request: Request) -> bool:
    host = request.client.host if request.client else ""
    if not is_trusted_host(host):
        return False
    forwarded = forwarded_host(request)
    return forwarded is None or is_trusted_host(forwarded)


def presented_key(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.headers.get("x-api-key")
            or request.query_params.get("key")
            or request.cookies.get("koprotokoll_api_key"))


def require_auth(request: Request) -> None:
    # Auch ein fremdes HTML-Formular erreicht Loopback; CORS verhindert dessen POST nicht.
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        public = urlsplit(request.app.state.settings.public_url)
        allowed = {str(request.base_url).rstrip("/").lower(), f"{public.scheme}://{public.netloc}".lower()}
        if (request.headers.get("sec-fetch-site") == "cross-site"
                or (origin is not None and origin.rstrip("/").lower() not in allowed)):
            raise HTTPException(403, "Änderungen aus einer fremden Webseite sind nicht erlaubt.")
    db: Database = request.app.state.db
    key = presented_key(request)
    if key and db.find_api_key(hash_key(key)):
        return
    if not key and is_local(request) and os.environ.get("KOPROTOKOLL_REQUIRE_KEY", "0") != "1":
        return
    raise HTTPException(401, "Gültiger API-Schlüssel erforderlich (Authorization: Bearer kp_…)",
                        headers={"WWW-Authenticate": "Bearer"})
