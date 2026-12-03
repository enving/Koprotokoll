import base64
import hashlib
import hmac
import json
import os
import shutil
import threading
import time
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import koprotokoll.google as google_mod
import koprotokoll.microsoft as microsoft_mod
from koprotokoll.app import create_app
from koprotokoll.bot.platforms import detect_platform, find_meeting_url
from koprotokoll.config import Settings
from koprotokoll.recap import build_recap
from test_koprotokoll import FakeDiarizer, FakeTranscriber, NoLLM, wait_done, wav_bytes

FIXTURES = Path(__file__).parent / "fixtures"
REMOTE = {"X-Forwarded-For": "203.0.113.7"}  # simuliert Zugriff von außen (über Proxy)


def make_client(tmp_path, **settings):
    s = Settings(data_dir=tmp_path, google_client_id="cid", google_client_secret="csecret",
                 **settings)
    app = create_app(s, transcriber=FakeTranscriber(), diarizer=FakeDiarizer(), llm=NoLLM(), background=False)
    return TestClient(app)


def make_ms_client(tmp_path, **settings):
    s = Settings(data_dir=tmp_path, microsoft_client_id="mid", microsoft_client_secret="msecret",
                 **settings)
    app = create_app(s, transcriber=FakeTranscriber(), diarizer=FakeDiarizer(), llm=NoLLM(), background=False)
    return TestClient(app)


@pytest.fixture
def client(tmp_path):
    with make_client(tmp_path) as c:
        yield c


# --------------------------------------------------------------------------- Konfiguration
def test_bot_max_minutes_default(monkeypatch):
    """Die maximale Bot-Dauer bleibt standardmäßig bei drei Stunden."""
    monkeypatch.delenv("KOPROTOKOLL_BOT_MAX_MINUTES", raising=False)
    assert Settings().bot_max_minutes == 180


def test_bot_max_minutes_env_override(monkeypatch):
    """Die maximale Bot-Dauer lässt sich weiterhin per Umgebung anpassen."""
    monkeypatch.setenv("KOPROTOKOLL_BOT_MAX_MINUTES", "45")
    assert Settings().bot_max_minutes == 45


def test_bot_alone_grace_seconds_default(monkeypatch):
    """Die Allein-Erkennung-Schonfrist bleibt standardmäßig bei 15 Sekunden."""
    monkeypatch.delenv("KOPROTOKOLL_BOT_ALONE_SECONDS", raising=False)
    assert Settings().bot_alone_grace_seconds == 15


def test_bot_alone_grace_seconds_env_override(monkeypatch):
    """Die Allein-Erkennung-Schonfrist lässt sich per Umgebung anpassen."""
    monkeypatch.setenv("KOPROTOKOLL_BOT_ALONE_SECONDS", "30")
    assert Settings().bot_alone_grace_seconds == 30


def test_bot_silence_minutes_default(monkeypatch):
    """Die Stille-Erkennung springt standardmäßig nach einer Minute."""
    monkeypatch.delenv("KOPROTOKOLL_BOT_SILENCE_MINUTES", raising=False)
    assert Settings().bot_silence_minutes == 1


def test_bot_silence_minutes_env_override(monkeypatch):
    """Die Stille-Erkennung lässt sich per Umgebung anpassen."""
    monkeypatch.setenv("KOPROTOKOLL_BOT_SILENCE_MINUTES", "10")
    assert Settings().bot_silence_minutes == 10


# --------------------------------------------------------------------------- Plattformen
def test_detect_platform():
    assert detect_platform("https://meet.google.com/abc-defg-hij") == "google_meet"
    assert detect_platform("https://us02web.zoom.us/j/123456?pwd=x") == "zoom"
    assert detect_platform("https://teams.microsoft.com/l/meetup-join/19%3a…") == "teams"
    assert detect_platform("https://teams.live.com/meet/9378471055035?p=x") == "teams"
    assert detect_platform("https://teams.live.com/v2/meet/9378471055035?p=x") == "teams"
    # Vorbereitungsseite „Sofortbesprechung“ ist kein Beitrittslink
    assert detect_platform("https://teams.live.com/v2/meet/meet-now") is None
    assert detect_platform("https://teams.live.com/v2/meet/meet-now?launch=true") is None
    assert detect_platform("https://example.com/") is None


def test_find_meeting_url_prefers_conference_data():
    event = {"conferenceData": {"entryPoints": [
        {"entryPointType": "phone", "uri": "tel:+49"},
        {"entryPointType": "video", "uri": "https://meet.google.com/xyz-abcd-efg"}]},
        "description": "Alternativ: https://zoom.us/j/999"}
    assert find_meeting_url(event) == ("https://meet.google.com/xyz-abcd-efg", "google_meet")
    assert find_meeting_url({"description": "<a href=\"https://zoom.us/j/999\">"}) == ("https://zoom.us/j/999", "zoom")
    assert find_meeting_url({"summary": "Mittag"}) is None


def test_detect_platform_jitsi():
    assert detect_platform("https://meet.jit.si/MeinRaum") == "jitsi"
    assert detect_platform("https://meet.jit.si/Team-Sync?password=x") == "jitsi"
    # Eigene Instanzen werden nur mit Konfiguration erkannt
    assert detect_platform("https://jitsi.example.org/Meeting") is None
    assert detect_platform("https://jitsi.example.org/Meeting", jitsi_hosts=["jitsi.example.org"]) == "jitsi"
    # meet.jit.si bleibt auch mit eigener Host-Liste erkannt
    assert detect_platform("https://meet.jit.si/Raum", jitsi_hosts=["jitsi.example.org"]) == "jitsi"


def test_find_meeting_url_jitsi():
    assert find_meeting_url({"description": "Termin: https://meet.jit.si/Planung"}) == (
        "https://meet.jit.si/Planung", "jitsi")
    assert find_meeting_url(
        {"location": "https://jitsi.example.org/Review"},
        jitsi_hosts=["jitsi.example.org"]) == ("https://jitsi.example.org/Review", "jitsi")
    # Ohne Konfiguration wird der eigene Host nicht erkannt
    assert find_meeting_url({"location": "https://jitsi.example.org/Review"}) is None


def test_find_meeting_url_prefers_supported_platform():
    # Zoom-Link im Termin (noch nicht unterstützt), Jitsi in der Beschreibung → Jitsi hat Vorrang
    event = {"meeting_url": "https://us02web.zoom.us/j/123456?pwd=x",
             "description": "Alternativ: https://meet.jit.si/Planung"}
    assert find_meeting_url(event) == ("https://meet.jit.si/Planung", "jitsi")
    # Ohne unterstützten Link bleibt der Zoom-Link (Anzeige kann ihn zeigen)
    only_zoom = {"meeting_url": "https://us02web.zoom.us/j/123456?pwd=x"}
    assert find_meeting_url(only_zoom) == ("https://us02web.zoom.us/j/123456?pwd=x", "zoom")
    # Teams ist unterstützt: der Link im Termin gewinnt vor dem Beschreibungslink
    mixed = {"meeting_url": "https://teams.live.com/meet/123?p=x",
             "description": "Alternativ: https://meet.jit.si/Planung"}
    assert find_meeting_url(mixed) == ("https://teams.live.com/meet/123?p=x", "teams")


def test_jitsi_join_url():
    from koprotokoll.bot.platforms import Jitsi
    url = Jitsi._join_url("https://meet.jit.si/Raum", "Koprotokoll")
    assert "config.defaultLanguage=" in url
    assert "config.startWithAudioMuted=true" in url
    assert "config.startWithVideoMuted=true" in url
    assert "userInfo.displayName=" in url
    assert "Koprotokoll" in url
    # Bestehender Fragment wird erweitert, nicht ersetzt
    url2 = Jitsi._join_url("https://meet.jit.si/Raum#config.prejoinConfig.enabled=true", "Bot")
    assert "config.prejoinConfig.enabled=true" in url2
    assert "config.defaultLanguage=" in url2


def test_teams_join_url():
    from koprotokoll.bot.platforms import Teams
    url = Teams._join_url("https://teams.microsoft.com/l/meetup-join/19%3ameeting_x%40thread.v2/0?context=abc")
    assert "anon=true" in url
    assert "context=abc" in url  # bestehende Parameter bleiben erhalten
    # Ein bereits vorhandenes anon wird nicht überschrieben
    url2 = Teams._join_url("https://teams.live.com/meet/123?anon=false")
    assert "anon=false" in url2


# --------------------------------------------------------------------------- API-Schlüssel
def test_remote_requests_need_api_key(client):
    assert client.get("/api/meetings").status_code == 200  # lokal ohne Schlüssel
    assert client.get("/api/meetings", headers=REMOTE).status_code == 401
    key = client.post("/api/keys", json={"name": "n8n"}).json()["key"]
    assert key.startswith("kp_")
    ok = client.get("/api/meetings", headers={**REMOTE, "Authorization": f"Bearer {key}"})
    assert ok.status_code == 200
    assert client.get(f"/api/meetings?key={key}", headers=REMOTE).status_code == 200
    assert client.get("/api/meetings", headers={**REMOTE, "Authorization": "Bearer kp_falsch"}).status_code == 401
    listed = client.get("/api/keys").json()
    entry = next(k for k in listed if k["name"] == "n8n")  # Keychain-Key steht zuerst (conftest)
    assert "key" not in entry and entry["last_used"]
    client.delete(f"/api/keys/{entry['id']}")
    assert client.get("/api/meetings", headers={**REMOTE, "Authorization": f"Bearer {key}"}).status_code == 401
    # OpenAPI-Doku und Weboberfläche bleiben erreichbar
    assert client.get("/openapi.json", headers=REMOTE).status_code == 200


def test_remote_requests_accept_api_key_cookie(client):
    # 01.12.: iPhone-Safari speichert den Key als First-Party-Cookie (10 Jahre) —
    # localStorage wird nach 7 Tagen geleert, Cookies nicht.
    key = client.post("/api/keys", json={"name": "iPhone"}).json()["key"]
    ok = client.get("/api/meetings", headers={**REMOTE, "Cookie": f"koprotokoll_api_key={key}"})
    assert ok.status_code == 200
    bad = client.get("/api/meetings", headers={**REMOTE, "Cookie": "koprotokoll_api_key=kp_falsch"})
    assert bad.status_code == 401
    listed = client.get("/api/keys").json()
    entry = next(k for k in listed if k["name"] == "iPhone")
    client.delete(f"/api/keys/{entry['id']}")


def test_login_sets_long_lived_cookie_only_from_tailnet(client):
    # 01.12.: /login setzt den stabilen Key als 10-Jahres-Cookie — ein Lesezeichen
    # genügt auf Mac und iPhone (iCloud-Sync), Key-Eingabe entfällt.
    from koprotokoll import auth
    tailnet = {"X-Forwarded-For": "100.94.78.9"}
    r = client.get("/login", headers=tailnet, follow_redirects=False)
    assert r.status_code == 303
    cookie = r.headers["set-cookie"]
    assert "koprotokoll_api_key=kp_" in cookie and "Max-Age=315360000" in cookie
    key = auth.keychain_key()
    assert key and f"koprotokoll_api_key={key}" in cookie
    # extern ohne Tailnet-IP: 403, kein Cookie
    r = client.get("/login", headers=REMOTE, follow_redirects=False)
    assert r.status_code == 403 and "set-cookie" not in r.headers
    # mit gesetztem Cookie ist der API-Zugriff von extern schlüssel- äquivalent
    ok = client.get("/api/meetings", headers={**REMOTE, "Cookie": f"koprotokoll_api_key={key}"})
    assert ok.status_code == 200


def test_require_key_also_locally(client, monkeypatch):
    monkeypatch.setenv("KOPROTOKOLL_REQUIRE_KEY", "1")
    assert client.get("/api/meetings").status_code == 401


def test_tailnet_clients_are_trusted_like_loopback(client, monkeypatch):
    # 30.11.: Tristan vertraut dem Tailnet-Weg — Geräte im Tailscale-CGNAT (100.64.0.0/10)
    # brauchen keinen API-Schlüssel, genau wie Loopback. Proxy-Header machen auch im
    # Tailnet unvertraut; KOPROTOKOLL_REQUIRE_KEY=1 gilt weiterhin überall.
    from fastapi import HTTPException
    from starlette.requests import Request

    from koprotokoll import auth

    monkeypatch.delenv("KOPROTOKOLL_REQUIRE_KEY", raising=False)

    def req(host, headers=None):
        raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
        scope = {"type": "http", "method": "GET", "path": "/api/meetings", "headers": raw,
                 "query_string": b"", "client": (host, 50000), "server": ("testserver", 80),
                 "scheme": "http", "app": client.app}
        return Request(scope)

    for host in ("100.84.208.8", "100.94.78.9", "100.127.255.254"):
        auth.require_auth(req(host))  # 200 ohne Schlüssel
    # tailscale serve setzt X-Forwarded-For auf die echte Tailnet-IP: weiter schlüsselfrei
    auth.require_auth(req("100.94.78.9", {"X-Forwarded-For": "100.94.78.9"}))
    # fremde Adresse im Proxy-Header: Spoof-Schutz greift, auch mit Tailnet-client.host
    with pytest.raises(HTTPException) as exc:
        auth.require_auth(req("100.94.78.9", {"X-Forwarded-For": "203.0.113.7"}))
    assert exc.value.status_code == 401
    with pytest.raises(HTTPException) as exc:
        auth.require_auth(req("203.0.113.7"))  # außerhalb des Tailnets weiterhin Schlüsselpflicht
    assert exc.value.status_code == 401
    monkeypatch.setenv("KOPROTOKOLL_REQUIRE_KEY", "1")
    with pytest.raises(HTTPException) as exc:
        auth.require_auth(req("100.94.78.9"))
    assert exc.value.status_code == 401


# --------------------------------------------------------------------------- OpenAI-kompatible Transkription
def _transcribe(c, tmp_path, headers=None, filename="audio.wav", **data):
    files = {"file": (filename, wav_bytes(tmp_path, seconds=2), "audio/wav")}
    return c.post("/v1/audio/transcriptions", files=files, data=data, headers=headers or {})


def test_transcription_formats(client, tmp_path):
    r = _transcribe(client, tmp_path)
    assert r.status_code == 200 and r.json()["text"].startswith("Guten Morgen zusammen")
    assert client.get("/api/meetings").json() == []  # kein Meeting angelegt

    text = _transcribe(client, tmp_path, response_format="text")
    assert text.headers["content-type"].startswith("text/plain")
    assert text.text.strip() == r.json()["text"]

    verbose = _transcribe(client, tmp_path, response_format="verbose_json", language="de").json()
    assert verbose["language"] == "" and verbose["duration"] == 2.0
    assert verbose["asr"]["mode"] == "de" and verbose["asr"]["language_forced"] is False
    assert verbose["text"] == r.json()["text"]
    seg = verbose["segments"][0]
    assert seg["id"] == 0 and seg["start"] == 0.0 and seg["end"] > seg["start"] and seg["text"]

    srt = _transcribe(client, tmp_path, response_format="srt").text
    assert srt.startswith("1\n00:00:00,000 --> ") and "Budget" in srt
    vtt = _transcribe(client, tmp_path, response_format="vtt").text
    assert vtt.startswith("WEBVTT\n\n00:00:00.000 --> ")

    bad = _transcribe(client, tmp_path, response_format="xml")
    assert bad.status_code == 400 and "response_format" in bad.json()["detail"]
    assert _transcribe(client, tmp_path, filename="notiz.txt").status_code == 400
    # keine Aufnahme bleibt liegen
    assert list((tmp_path / "tmp").iterdir()) == []
    assert list((tmp_path / "media").iterdir()) == []


def test_transcription_needs_key_like_kodiktat(client, tmp_path):
    assert _transcribe(client, tmp_path, headers=REMOTE).status_code == 401
    assert _transcribe(client, tmp_path, headers={**REMOTE, "Authorization": "Bearer kp_falsch"}).status_code == 401
    assert client.get("/api/tokens", headers=REMOTE).status_code == 401

    key = client.post("/api/keys", json={"name": "Kodiktat"}).json()["key"]
    auth = {**REMOTE, "Authorization": f"Bearer {key}"}
    assert client.get("/api/tokens", headers=auth).status_code == 200
    # genau so, wie Kodiktat sendet: multipart mit file, model, response_format=text
    r = _transcribe(client, tmp_path, headers=auth, filename="recording.wav",
                    model="parakeet", response_format="text")
    assert r.status_code == 200 and r.text.startswith("Guten Morgen")
    assert list((tmp_path / "tmp").iterdir()) == []


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg fehlt")
def test_transcription_converts_other_formats(client, tmp_path):
    import subprocess

    src = tmp_path / "ton.ogg"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=440:d=1", str(src)], check=True)
    r = client.post("/v1/audio/transcriptions", files={"file": ("ton.ogg", src.read_bytes(), "audio/ogg")},
                    data={"response_format": "verbose_json"})
    assert r.status_code == 200 and r.json()["duration"] == 1.0
    assert list((tmp_path / "tmp").iterdir()) == []


def test_title_from_transcript_uses_first_words():
    from koprotokoll.transcriptions import title_from_transcript
    assert title_from_transcript("") == "Aufnahme"
    assert title_from_transcript("   ") == "Aufnahme"
    assert title_from_transcript("Hallo Welt.") == "Hallo Welt"
    t = title_from_transcript("Guten Morgen zusammen heute besprechen wir das Budget für das Projekt Atlas im Detail")
    assert t == "Guten Morgen zusammen heute besprechen wir das Budget"


def test_transcription_save_meeting_keeps_audio_and_transcript_title(client, tmp_path):
    r = _transcribe(client, tmp_path, response_format="text", save_meeting="1", num_speakers="1")
    assert r.status_code == 200 and r.text.startswith("Guten Morgen")
    assert r.headers["content-type"].startswith("text/plain")
    mid = int(r.headers["x-koprotokoll-meeting"])
    meetings = client.get("/api/meetings").json()
    assert [m["id"] for m in meetings] == [mid]
    assert meetings[0]["title"].startswith("Guten Morgen zusammen")  # erste Worte statt Datum
    assert meetings[0]["status"] == "done"  # sofort fertig, Pipeline transkribiert nicht erneut
    detail = client.get(f"/api/meetings/{mid}").json()
    assert detail["num_speakers"] == 1
    assert detail["meta"]["source"] == "api-transcription"
    assert detail["meta"]["diarization"]["status"] == "fixed"
    assert len(detail["segments"]) > 0 and detail["segments"][0]["text"].startswith("Guten Morgen")
    assert detail["speakers"] == {"S1": "Sprecher 1"}
    assert list((tmp_path / "media").glob(f"{mid}.*")), "Audio liegt nicht in data/media"
    assert detail["audio"]["bytes"] > 0
    assert list((tmp_path / "tmp").iterdir()) == []
    # Upload bekommt lokale Heuristik-Zusammenfassung (Übersicht nicht leer)
    assert detail["summary"] and detail["summary"]["engine"] == "heuristik"
    assert detail["summary"]["overview"]
    # ohne save_meeting bleibt alles flüchtig
    r2 = _transcribe(client, tmp_path)
    assert "x-koprotokoll-meeting" not in r2.headers
    assert len(client.get("/api/meetings").json()) == 1


def test_meeting_list_shows_first_spoken_words_as_preview(client, tmp_path):
    r = _transcribe(client, tmp_path, response_format="text", save_meeting="1", num_speakers="1")
    mid = int(r.headers["x-koprotokoll-meeting"])
    m = next(x for x in client.get("/api/meetings").json() if x["id"] == mid)
    # Vorschau sind die ersten gesprochenen Wörter, auf 10 Wörter begrenzt
    assert m["preview"] == "Guten Morgen zusammen, heute besprechen wir das Budget für das"
    # Meeting ohne Segmente (noch in Arbeit) liefert leere Vorschau statt Absturz
    from koprotokoll.db import Database
    db = Database(tmp_path / "koprotokoll.sqlite3")
    other = db.create_meeting("Läuft noch", "test")
    db.update_meeting(other, status="transcribing", progress=0.4)
    m2 = next(x for x in client.get("/api/meetings").json() if x["id"] == other)
    assert m2["preview"] == ""


def test_transcription_save_meeting_validates_speakers(client, tmp_path):
    r = _transcribe(client, tmp_path, save_meeting="1", num_speakers="0")
    assert r.status_code == 400 and "Sprecherzahl" in r.json()["detail"]
    assert client.get("/api/meetings").json() == []


def test_bulk_delete_meetings(client, tmp_path):
    ids = []
    for i in range(3):
        r = client.post("/api/meetings", files={"file": (f"a{i}.wav", wav_bytes(tmp_path, 1), "audio/wav")})
        assert r.status_code == 201
        ids.append(r.json()["id"])
    assert len(client.get("/api/meetings").json()) == 3
    r = client.post("/api/meetings/bulk-delete", json={"ids": [ids[0], ids[2], ids[0], 999]})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "deleted": [ids[0], ids[2]]}
    rest = client.get("/api/meetings").json()
    assert [m["id"] for m in rest] == [ids[1]]
    assert not list((tmp_path / "media").glob(f"{ids[0]}.*"))
    assert not list((tmp_path / "media").glob(f"{ids[2]}.*"))
    assert list((tmp_path / "media").glob(f"{ids[1]}.*"))
    assert client.post("/api/meetings/bulk-delete", json={"ids": []}).json()["deleted"] == []
    assert client.post("/api/meetings/bulk-delete", json={"ids": [424242]}).json()["deleted"] == []
    # einzeln löschen funktioniert weiterhin und räumt Dateien auf
    client.delete(f"/api/meetings/{ids[1]}")
    assert client.get("/api/meetings").json() == []
    assert list((tmp_path / "media").iterdir()) == []


# --------------------------------------------------------------------------- Webhooks
class Receiver:
    def __init__(self):
        self.requests = []
        received = self.requests

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                received.append((dict(self.headers), body))
                self.send_response(204)
                self.end_headers()

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/hook"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def wait(self, n=1, timeout=10):
        deadline = time.time() + timeout
        while len(self.requests) < n and time.time() < deadline:
            time.sleep(0.05)
        return self.requests


def test_webhook_signed_meeting_completed(client, tmp_path):
    rx = Receiver()
    try:
        assert client.post("/api/webhooks", json={"url": rx.url, "events": ["nope"]}).status_code == 400
        hook = client.post("/api/webhooks", json={"url": rx.url, "events": ["meeting.completed"]}).json()
        r = client.post("/api/meetings", files={"file": ("a.wav", wav_bytes(tmp_path), "audio/wav")})
        wait_done(client, r.json()["id"])
        (headers, body), = rx.wait()
        expected = "sha256=" + hmac.new(hook["secret"].encode(), body, hashlib.sha256).hexdigest()
        assert headers["X-Koprotokoll-Signature"] == expected
        payload = json.loads(body)
        assert payload["event"] == "meeting.completed"
        assert payload["data"]["id"] == r.json()["id"] and payload["data"]["summary"]["action_items"]
        assert client.get("/api/webhooks").json()[0]["secret"].endswith("…")
        assert client.post(f"/api/webhooks/{hook['id']}/test").json() == {"delivered": True}
    finally:
        rx.server.shutdown()


# --------------------------------------------------------------------------- Bots
def test_bot_api_schedule_and_cancel(client):
    later = time.time() + 3600
    r = client.post("/api/bots", json={"meeting_url": "https://meet.google.com/abc-defg-hij",
                                       "title": "Weekly", "join_at": later})
    assert r.status_code == 201
    bot = r.json()
    assert bot["platform"] == "google_meet" and bot["status"] == "scheduled"
    assert client.post("/api/bots", json={"meeting_url": "https://zoom.us/j/1"}).status_code == 400
    assert client.post("/api/bots", json={"meeting_url": "https://example.com"}).status_code == 400
    assert client.post("/api/bots", json={"meeting_url": "javascript:alert(1)", "platform": "web"}).status_code == 400
    assert client.delete(f"/api/bots/{bot['id']}").status_code == 200
    assert client.get(f"/api/bots/{bot['id']}").json()["status"] == "cancelled"
    assert client.delete(f"/api/bots/{bot['id']}").status_code == 404


def test_bot_rejects_teams_preparation_page(client):
    # „Sofortbesprechung“-Vorbereitungsseite statt Einladungslink → deutscher Tipp statt Ratlosigkeit
    r = client.post("/api/bots", json={"meeting_url": "https://teams.live.com/v2/meet/meet-now"})
    assert r.status_code == 400
    assert "Beitrittslink" in r.json()["detail"]


def _chrome_path() -> str | None:
    custom = os.environ.get("KOPROTOKOLL_BOT_CHROME")
    if custom and Path(custom).exists():
        return custom
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            return pw.chromium.executable_path if Path(pw.chromium.executable_path).exists() else None
    except Exception:  # noqa: BLE001
        return None


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg fehlt")
def test_bot_records_webrtc_meeting(tmp_path):
    """Echter Browser: Bot tritt einer lokalen WebRTC-Testseite bei und nimmt den Ton des Gegenübers auf."""
    pytest.importorskip("playwright")
    chrome = _chrome_path()
    if chrome is None:
        pytest.skip("Chromium für Playwright nicht installiert")
    handler = partial(SimpleHTTPRequestHandler, directory=str(FIXTURES))
    handler.log_message = lambda *a: None
    web = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    try:
        with make_client(tmp_path, bot_chrome_path=chrome, bot_max_minutes=0.15) as c:
            url = f"http://127.0.0.1:{web.server_port}/webrtc_meeting.html"
            bot = c.post("/api/bots", json={"meeting_url": url, "platform": "web", "title": "WebRTC-Test"}).json()
            deadline = time.time() + 90
            while time.time() < deadline:
                bot = c.get(f"/api/bots/{bot['id']}").json()
                if bot["status"] in ("completed", "failed", "stopped"):
                    break
                time.sleep(0.5)
            assert bot["status"] == "completed", bot["error"]
            m = wait_done(c, bot["meeting_id"], timeout=60)
            assert m["status"] == "done", m["error"]
            assert m["meta"]["source"] == "bot" and m["meta"]["meeting_url"] == url
            assert 6 <= m["duration"] <= 15
            audio = Path(c.app.state.db.get_meeting(m["id"])["audio_path"])
            assert audio.exists()
            c.delete(f"/api/meetings/{m['id']}")
            assert not audio.exists()
    finally:
        web.shutdown()


def test_jitsi_adapter_join_and_leave(tmp_path):
    """Jitsi-Adapter gegen einen lokalen Stub: Prejoin → Meeting → Verlassen."""
    pytest.importorskip("playwright")
    chrome = _chrome_path()
    if chrome is None:
        pytest.skip("Chromium für Playwright nicht installiert")
    handler = partial(SimpleHTTPRequestHandler, directory=str(FIXTURES))
    handler.log_message = lambda *a: None
    web = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    try:
        from playwright.sync_api import sync_playwright
        from koprotokoll.bot.platforms import Jitsi

        url = f"http://127.0.0.1:{web.server_port}/jitsi_stub.html"
        statuses = []
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=chrome, headless=True)
            page = browser.new_page()
            adapter = Jitsi()

            # Beitritt: Prejoin ausfüllen und Join klicken
            adapter.join(page, url, "Koprotokoll", 10, statuses.append)
            assert not adapter.ended(page)

            # Allein-Erkennung: Stub zeigt Teilnehmerzahl 1
            assert adapter.alone(page)

            # Teilnehmerzahl auf 2 setzen → nicht mehr allein
            page.evaluate("window.__setParticipants(2)")
            assert not adapter.alone(page)

            # Verlassen
            adapter.leave(page)
            assert adapter.ended(page)
            browser.close()
    finally:
        web.shutdown()


def test_jitsi_adapter_denied(tmp_path):
    """Jitsi-Adapter: Passwort-geschützter Raum wird als abgelehnt erkannt."""
    pytest.importorskip("playwright")
    chrome = _chrome_path()
    if chrome is None:
        pytest.skip("Chromium für Playwright nicht installiert")
    handler = partial(SimpleHTTPRequestHandler, directory=str(FIXTURES))
    handler.log_message = lambda *a: None
    web = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    try:
        from playwright.sync_api import sync_playwright
        from koprotokoll.bot.platforms import BotError, Jitsi

        url = f"http://127.0.0.1:{web.server_port}/jitsi_stub.html?denied=1"
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=chrome, headless=True)
            page = browser.new_page()
            adapter = Jitsi()
            with pytest.raises(BotError, match="abgelehnt"):
                adapter.join(page, url, "Koprotokoll", 5, lambda s: None)
            browser.close()
    finally:
        web.shutdown()


# --------------------------------------------------------------------------- Teams
def test_teams_adapter_join_and_leave(tmp_path):
    """Teams-Adapter gegen einen lokalen Stub: Interstitial → Prejoin → Lobby → Meeting → Verlassen."""
    pytest.importorskip("playwright")
    chrome = _chrome_path()
    if chrome is None:
        pytest.skip("Chromium für Playwright nicht installiert")
    handler = partial(SimpleHTTPRequestHandler, directory=str(FIXTURES))
    handler.log_message = lambda *a: None
    web = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    try:
        from playwright.sync_api import sync_playwright
        from koprotokoll.bot.platforms import Teams

        url = f"http://127.0.0.1:{web.server_port}/teams_stub.html"
        statuses = []
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=chrome, headless=True)
            page = browser.new_page()
            adapter = Teams()

            # Beitritt: „In diesem Browser fortfahren" → Prejoin → Lobby → Meeting
            adapter.join(page, url, "Koprotokoll", 15, statuses.append)
            assert "waiting_admit" in statuses  # Lobby wurde durchlaufen
            assert not adapter.ended(page)

            # Allein-Erkennung: keine Kacheln + Hinweistext → allein
            assert adapter.alone(page)

            # Zwei Kacheln (echtes DOM-Muster: Rolle menuitem) → nicht allein
            page.evaluate("window.__setParticipants(2)")
            assert not adapter.alone(page)

            # Nur die eigene Kachel → allein
            page.evaluate("window.__setTiles(['Koprotokoll'])")
            assert adapter.alone(page)

            # Nur eine fremde Kachel → nicht allein
            page.evaluate("window.__setTiles(['Sebastian Schade'])")
            assert not adapter.alone(page)

            # Verlassen
            adapter.leave(page)
            assert adapter.ended(page)
            browser.close()
    finally:
        web.shutdown()


def test_teams_ui_labels_match_live_capture():
    """Teams-Selektoren müssen die live aufgenommenen Original-Strings matchen.

    Die Strings stammen aus einer ARIA-Aufnahme der echten deutschen
    teams.live.com-Oberfläche (Light-Meetings, Gastbeitritt, 2026-10) – sie
    dürfen nicht „geraten" werden, dieser Test pinnt die Realität fest.
    """
    from koprotokoll.bot.platforms import Teams

    t = Teams()
    # Interstitial: Accessible Name des Buttons (die Überschrift darin ist ein
    # eigener String und trägt nicht zum Accessible Name bei)
    assert t.BROWSER.search("Join meeting from this browser")
    assert t.BROWSER.search("Continue on this browser")
    assert t.BROWSER.search("Treten Sie der Besprechung über diesen Browser bei")
    assert t.BROWSER.search("In diesem Browser fortfahren")
    # Prejoin
    assert t.JOIN.search("Join now")
    assert t.JOIN.search("Jetzt teilnehmen")
    assert t.NO_MEDIA.search("Continue without audio or video")
    assert t.NO_MEDIA.search("Ohne Audio oder Video fortfahren")
    assert t.NAME_FIELD.search("Type your name")
    assert t.NAME_FIELD.search("Geben Sie Ihren Namen ein")
    # Lobby
    assert t.WAITING.search("Hi, Koprotokoll Bot. Someone will let you in shortly.")
    assert t.WAITING.search("Hallo, Koprotokoll Bot. Jemand wird Sie einlassen, "
                            "wenn die Besprechung beginnt.")
    # In-Meeting: Verlassen (title ohne aria-label; #hangup-button ist der Anker)
    assert t.LEAVE.search("Verlassen")
    # Allein
    assert t.ALONE.search("Warten auf weitere Teilnehmer...")
    # Beendet
    assert t.ENDED.search("Did you leave by mistake?")
    assert t.ENDED.search("Rejoin the call")
    assert t.ENDED.search("Returning to Teams meetings")
    assert t.ENDED.search("Sind Sie aus Versehen gegangen?")
    assert t.ENDED.search("Erneut am Anruf teilnehmen")


def test_teams_adapter_denied(tmp_path):
    """Teams-Adapter: Gesperrter Gastbeitritt wird als abgelehnt erkannt."""
    pytest.importorskip("playwright")
    chrome = _chrome_path()
    if chrome is None:
        pytest.skip("Chromium für Playwright nicht installiert")
    handler = partial(SimpleHTTPRequestHandler, directory=str(FIXTURES))
    handler.log_message = lambda *a: None
    web = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    try:
        from playwright.sync_api import sync_playwright
        from koprotokoll.bot.platforms import BotError, Teams

        url = f"http://127.0.0.1:{web.server_port}/teams_stub.html?denied=1"
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=chrome, headless=True)
            page = browser.new_page()
            adapter = Teams()
            with pytest.raises(BotError, match="abgelehnt"):
                adapter.join(page, url, "Koprotokoll", 5, lambda s: None)
            browser.close()
    finally:
        web.shutdown()


# --------------------------------------------------------------------------- Google
class FakeGoogle:
    """Ersetzt google._http: simuliert Token-Endpunkt, Kalender und Gmail."""

    def __init__(self, events):
        self.events, self.sent, self.calls = events, [], []

    def __call__(self, method, url, *, form=None, body=None, token=None):
        self.calls.append((method, url))
        if url == google_mod.TOKEN_URL:
            claims = base64.urlsafe_b64encode(json.dumps({"email": "ich@example.com"}).encode()).decode().rstrip("=")
            out = {"access_token": "at", "expires_in": 3600, "id_token": f"x.{claims}.y"}
            if form.get("grant_type") == "authorization_code":
                out["refresh_token"] = "rt"
            return out
        if url.startswith(google_mod.CALENDAR_EVENTS):
            assert token == "at"
            return {"items": self.events}
        if url == google_mod.GMAIL_SEND:
            self.sent.append(base64.urlsafe_b64decode(body["raw"]).decode())
            return {"id": "m1"}
        return {}


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def test_google_oauth_calendar_autojoin_and_recap(client, monkeypatch):
    now = time.time()
    events = [
        {"id": "e1", "summary": "Kundentermin", "hangoutLink": "https://meet.google.com/aaa-bbbb-ccc",
         "start": {"dateTime": _iso(now + 300)}, "end": {"dateTime": _iso(now + 3600)},
         "attendees": [{"email": "ich@example.com", "self": True, "responseStatus": "accepted"},
                       {"email": "kunde@example.com"}, {"email": "raum@resource", "resource": True}]},
        {"id": "e2", "summary": "Abgelehnt", "hangoutLink": "https://meet.google.com/ddd-eeee-fff",
         "start": {"dateTime": _iso(now + 300)}, "end": {"dateTime": _iso(now + 900)},
         "attendees": [{"email": "ich@example.com", "self": True, "responseStatus": "declined"}]},
        {"id": "e3", "summary": "Zoom-Call", "location": "https://zoom.us/j/123",
         "start": {"dateTime": _iso(now + 300)}, "end": {"dateTime": _iso(now + 900)}},
        {"id": "e4", "summary": "Ganztägig", "start": {"date": "2026-10-16"}, "end": {"date": "2026-10-17"}},
    ]
    fake = FakeGoogle(events)
    monkeypatch.setattr(google_mod, "_http", fake)

    st = client.get("/api/integrations/google").json()
    assert st["configured"] and not st["connected"]
    assert st["redirect_uri"].endswith("/api/integrations/google/callback")

    r = client.get("/api/integrations/google/connect", follow_redirects=False)
    assert r.status_code in (302, 307)
    loc = r.headers["location"]
    assert loc.startswith(google_mod.AUTH_URL) and "gmail.send" in loc and "access_type=offline" in loc
    state = loc.split("state=")[1].split("&")[0]

    # Callback ist ohne Schlüssel erreichbar, prüft aber den OAuth-Status
    assert client.get("/api/integrations/google/callback?code=c&state=falsch", headers=REMOTE).status_code == 400
    r = client.get(f"/api/integrations/google/callback?code=c&state={state}", headers=REMOTE, follow_redirects=False)
    assert r.status_code in (302, 307) and r.headers["location"] == "/"
    st = client.get("/api/integrations/google").json()
    assert st["connected"] and st["email"] == "ich@example.com"

    created = client.post("/api/integrations/google/sync").json()["created"]
    assert [b["title"] for b in created] == ["Kundentermin"]
    bot = created[0]
    assert bot["status"] == "scheduled" and bot["platform"] == "google_meet"
    assert bot["meta"]["attendees"] == ["ich@example.com", "kunde@example.com"]
    assert bot["join_at"] == pytest.approx(now + 240, abs=5)
    assert client.post("/api/integrations/google/sync").json()["created"] == []  # idempotent

    # Recap per Gmail nach einer Bot-Aufnahme
    client.patch("/api/integrations/google/settings", json={"recap_to_attendees": True})
    app = client.app
    meeting = {"id": 7, "title": "Kundentermin", "duration": 125, "status": "done",
               "summary": {"overview": "Alles besprochen.", "action_items": [{"owner": "Anna", "task": "Angebot senden"}]},
               "meta": {"source": "bot", "attendees": ["ich@example.com", "kunde@example.com"]}}
    app.state.events.emit("meeting.completed", meeting)
    app.state.events.emit("meeting.completed", {**meeting, "meta": {"source": "upload"}})  # kein Recap
    app.state.events.join()
    assert len(fake.sent) == 1
    mail = fake.sent[0]
    assert "To: ich@example.com, kunde@example.com" in mail
    assert "Meeting-Zusammenfassung: Kundentermin" in mail

    client.delete("/api/integrations/google")
    assert not client.get("/api/integrations/google").json()["connected"]


def test_build_recap_escapes_html():
    subject, text, html = build_recap(
        {"id": 3, "title": "<b>Plan</b>", "duration": 61,
         "summary": {"overview": "x < y", "action_items": [{"owner": None, "task": "Doku"}], "decisions": ["Go"]}},
        "http://localhost:8000")
    assert subject == "Meeting-Zusammenfassung: <b>Plan</b>"
    assert "&lt;b&gt;Plan&lt;/b&gt;" in html and "x &lt; y" in html and "<b>Plan</b>" not in html
    assert "- Doku" in text and "http://localhost:8000/#meeting=3" in text


# --------------------------------------------------------------------------- Microsoft
class FakeMicrosoft:
    """Ersetzt microsoft._http: simuliert Token-Endpunkt und Microsoft Graph Kalender."""

    def __init__(self, events):
        self.events, self.calls = events, []

    def __call__(self, method, url, *, form=None, body=None, token=None):
        self.calls.append((method, url))
        if url == microsoft_mod.TOKEN_URL:
            claims = base64.urlsafe_b64encode(json.dumps({"email": "ich@example.com"}).encode()).decode().rstrip("=")
            out = {"access_token": "at", "expires_in": 3600, "id_token": f"x.{claims}.y"}
            if form.get("grant_type") == "authorization_code":
                out["refresh_token"] = "rt"
            return out
        if url.startswith(microsoft_mod.GRAPH_BASE + "/me/calendarview"):
            assert token == "at"
            return {"value": self.events}
        return {}


def test_microsoft_oauth_calendar_autojoin(monkeypatch, tmp_path):
    now = time.time()
    events = [
        {"id": "m1", "subject": "Team-Weekly", "isCancelled": False,
         "start": {"dateTime": _iso(now + 300)}, "end": {"dateTime": _iso(now + 3600)},
         "responseStatus": {"response": "accepted"},
         # Absage eines Kollegen darf den Bot nicht verhindern
         "attendees": [{"emailAddress": {"address": "kollege@example.com"},
                        "status": {"response": "declined"}},
                       {"emailAddress": {"address": "ich@example.com"},
                        "status": {"response": "accepted"}}],
         "onlineMeeting": {"joinUrl": "https://meet.jit.si/TeamWeekly"}},
        {"id": "m2", "subject": "Abgelehnt", "isCancelled": False,
         "responseStatus": {"response": "declined"},
         "start": {"dateTime": _iso(now + 300)}, "end": {"dateTime": _iso(now + 900)},
         "attendees": [{"emailAddress": {"address": "ich@example.com"},
                        "status": {"response": "declined"}}]},
        {"id": "m3", "subject": "Abgesagt", "isCancelled": True,
         "start": {"dateTime": _iso(now + 300)}, "end": {"dateTime": _iso(now + 900)}},
        {"id": "m4", "subject": "Teams-Call", "isCancelled": False,
         "start": {"dateTime": _iso(now + 600)}, "end": {"dateTime": _iso(now + 1200)},
         "attendees": [{"emailAddress": {"address": "ich@example.com"},
                        "status": {"response": "accepted"}}],
         "onlineMeeting": {"joinUrl": "https://teams.microsoft.com/l/meetup-join/"
                                      "19%3ameeting_x%40thread.v2/0?context=t"}},
    ]
    fake = FakeMicrosoft(events)
    monkeypatch.setattr(microsoft_mod, "_http", fake)

    with make_ms_client(tmp_path) as c:
        st = c.get("/api/integrations/microsoft").json()
        assert st["configured"] and not st["connected"]
        assert st["redirect_uri"].endswith("/api/integrations/microsoft/callback")

        r = c.get("/api/integrations/microsoft/connect", follow_redirects=False)
        assert r.status_code in (302, 307)
        loc = r.headers["location"]
        assert loc.startswith(microsoft_mod.AUTH_URL) and "Calendars.Read" in loc
        state = loc.split("state=")[1].split("&")[0]

        # Falscher Status wird abgelehnt, richtiger führt zur Verbindung
        assert c.get("/api/integrations/microsoft/callback?code=c&state=falsch",
                     headers=REMOTE).status_code == 400
        r = c.get(f"/api/integrations/microsoft/callback?code=c&state={state}",
                  headers=REMOTE, follow_redirects=False)
        assert r.status_code in (302, 307) and r.headers["location"] == "/"
        st = c.get("/api/integrations/microsoft").json()
        assert st["connected"] and st["email"] == "ich@example.com"

        created = c.post("/api/integrations/google/sync").json()["created"]
        titles = [b["title"] for b in created]
        assert "Team-Weekly" in titles
        assert "Abgelehnt" not in titles and "Abgesagt" not in titles
        weekly = next(b for b in created if b["title"] == "Team-Weekly")
        assert weekly["platform"] == "jitsi"
        assert weekly["join_at"] == pytest.approx(now + 240, abs=5)
        # Teams-joinUrl aus dem Graph-Termin wird als Teams-Bot geplant
        teams_bot = next(b for b in created if b["title"] == "Teams-Call")
        assert teams_bot["platform"] == "teams"

        # Verschobener Termin bekommt einen neuen Bot, unveränderter keinen zweiten
        assert c.post("/api/integrations/google/sync").json()["created"] == []
        events[0]["start"] = {"dateTime": _iso(now + 600)}
        moved = c.post("/api/integrations/google/sync").json()["created"]
        assert [b["title"] for b in moved] == ["Team-Weekly"]

        c.delete("/api/integrations/microsoft")
        assert not c.get("/api/integrations/microsoft").json()["connected"]


def test_scheduler_plans_ahead_and_cancels_gone_events(tmp_path):
    """Bots werden früh sichtbar geplant; entfallene Termine werden storniert."""
    import koprotokoll.scheduler as scheduler_mod
    from koprotokoll.calendar_source import CalendarEvent
    from koprotokoll.db import Database

    now = time.time()
    far = CalendarEvent(
        id="e1", title="Später", start=now + 3 * 3600, end=now + 4 * 3600,
        description="https://meet.jit.si/Planungstest")

    class FakeSource:
        name = "fake"
        label = "Fake-Kalender"

        def __init__(self):
            self.items = [far]

        def enabled(self):
            return True

        def events(self, time_min, time_max):
            return [e for e in self.items if time_min <= e.start < time_max]

    src = FakeSource()
    db = Database(tmp_path / "t.db")
    cal = scheduler_mod.CalendarScheduler(db, [src])

    # Termin in 3 Stunden → Bot wird JETZT schon angelegt, tritt aber erst
    # 60 Sekunden vor Beginn bei
    created = cal.sync(now)
    assert len(created) == 1
    bot = db.get_bot(created[0])
    assert bot["platform"] == "jitsi"
    assert bot["status"] == "scheduled"
    assert bot["join_at"] == pytest.approx(far.start - scheduler_mod.JOIN_EARLY_S, abs=2)

    # Idempotent: erneuter Abgleich legt keinen Zwilling an
    assert cal.sync(now) == []
    assert db.get_bot(bot["id"])["status"] == "scheduled"  # Planungsstatus bleibt

    # Termin wird abgesagt → der geplante Bot wird beim nächsten Abgleich storniert
    far.cancelled = True
    cal.sync(now)
    stale = db.get_bot(bot["id"])
    assert stale["status"] == "cancelled"
    assert "entfällt" in stale["error"]


def test_scheduler_source_error_keeps_scheduled_bots(tmp_path):
    """Ein Ausfall der Kalenderquelle darf geplante Bots nicht stornieren."""
    import koprotokoll.scheduler as scheduler_mod
    from koprotokoll.calendar_source import CalendarEvent
    from koprotokoll.db import Database

    now = time.time()
    far = CalendarEvent(
        id="e1", title="Später", start=now + 3 * 3600, end=now + 4 * 3600,
        description="https://meet.jit.si/Quellenfehler")

    class FlakySource:
        name = "flaky"
        label = "Wackel-Kalender"

        def __init__(self):
            self.items = [far]
            self.down = False

        def enabled(self):
            return True

        def events(self, time_min, time_max):
            if self.down:
                raise RuntimeError("Netz weg")
            return [e for e in self.items if time_min <= e.start < time_max]

    src = FlakySource()
    db = Database(tmp_path / "t.db")
    cal = scheduler_mod.CalendarScheduler(db, [src])

    # Termin wird geplant
    created = cal.sync(now)
    assert len(created) == 1
    bot_id = created[0]
    assert db.get_bot(bot_id)["status"] == "scheduled"

    # Quelle fällt aus → es wird nichts aufgeräumt, der Fehler wird vermerkt
    src.down = True
    assert cal.sync(now) == []
    survived = db.get_bot(bot_id)
    assert survived["status"] == "scheduled"
    assert "flaky" in cal.last_sync.get("error", "")

    # Quelle kommt zurück und meldet den Termin entfallen → jetzt wird storniert
    src.down = False
    far.cancelled = True
    cal.sync(now)
    assert db.get_bot(bot_id)["status"] == "cancelled"


def test_upcoming_lists_calendar_events(monkeypatch, tmp_path):
    now = time.time()
    events = [
        {"id": "m1", "subject": "Team-Weekly", "isCancelled": False,
         "start": {"dateTime": _iso(now + 300)}, "end": {"dateTime": _iso(now + 3600)},
         "attendees": [], "onlineMeeting": {"joinUrl": "https://meet.jit.si/TeamWeekly"}},
        {"id": "m2", "subject": "Abgelehnt", "isCancelled": False,
         "responseStatus": {"response": "declined"},
         "start": {"dateTime": _iso(now + 3600)}, "end": {"dateTime": _iso(now + 7200)},
         "attendees": [{"emailAddress": {"address": "ich@example.com"},
                        "status": {"response": "declined"}}]},
        {"id": "m3", "subject": "Abgesagt", "isCancelled": True,
         "start": {"dateTime": _iso(now + 9000)}, "end": {"dateTime": _iso(now + 9600)}},
    ]
    monkeypatch.setattr(microsoft_mod, "_http", FakeMicrosoft(events))

    with make_ms_client(tmp_path) as c:
        # Vor der Verbindung: keine Termine (Quelle nicht erreichbar)
        assert c.get("/api/upcoming").json() == []

        # Verbinden
        r = c.get("/api/integrations/microsoft/connect", follow_redirects=False)
        state = r.headers["location"].split("state=")[1].split("&")[0]
        c.get(f"/api/integrations/microsoft/callback?code=c&state={state}", headers=REMOTE)

        upcoming = c.get("/api/upcoming").json()
        assert [e["title"] for e in upcoming] == ["Team-Weekly", "Abgelehnt"]  # Abgesagt fehlt
        weekly = upcoming[0]
        assert weekly["platform"] == "jitsi" and weekly["will_join"] is True
        assert weekly["meeting_url"] == "https://meet.jit.si/TeamWeekly"
        assert weekly["reason"] == ""
        declined = upcoming[1]
        assert declined["will_join"] is False  # abgelehnt = kein Bot
        assert declined["reason"] == "abgelehnt – kein Bot"

# --------------------------------------------------------------------------- ICS-Kalender
ICS_SAMPLE = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Koprotokoll//Test//DE
BEGIN:VEVENT
UID:serie-1
DTSTAMP:20260101T000000Z
SUMMARY:Team-Woche
DTSTART;TZID=Europe/Berlin:20260105T100000
DTEND;TZID=Europe/Berlin:20260105T110000
RRULE:FREQ=DAILY;COUNT=5
EXDATE;TZID=Europe/Berlin:20260106T100000
LOCATION:https://meet.jit.si/TeamSync
ATTENDEE;CN=Ich;PARTSTAT=ACCEPTED:mailto:ich@example.com
ATTENDEE;CN=Kunde:mailto:kunde@example.com
END:VEVENT
BEGIN:VEVENT
UID:serie-1
DTSTAMP:20260101T000000Z
RECURRENCE-ID;TZID=Europe/Berlin:20260107T100000
SUMMARY:Team-Woche verschoben
DTSTART;TZID=Europe/Berlin:20260107T140000
DTEND;TZID=Europe/Berlin:20260107T150000
LOCATION:https://zoom.us/j/999
END:VEVENT
BEGIN:VEVENT
UID:abgesagt-1
DTSTAMP:20260101T000000Z
SUMMARY:Abgesagt
DTSTART:20260108T090000Z
DTEND:20260108T100000Z
STATUS:CANCELLED
END:VEVENT
BEGIN:VEVENT
UID:abgelehnt-1
DTSTAMP:20260101T000000Z
SUMMARY:Abgelehnt
DTSTART:20260109T090000Z
DTEND:20260109T100000Z
LOCATION:https://meet.google.com/abc-defg-hij
ATTENDEE;CN=Ich;PARTSTAT=DECLINED:mailto:ich@example.com
END:VEVENT
BEGIN:VEVENT
UID:ganztg-1
DTSTAMP:20260101T000000Z
SUMMARY:Ganztägig
DTSTART;VALUE=DATE:20260110
DTEND;VALUE=DATE:20260111
END:VEVENT
END:VCALENDAR
"""


def test_ics_source_parses_series_and_skips_cancelled(tmp_path):
    import datetime as dt
    from datetime import timezone

    from koprotokoll.ics_source import IcsCalendarSource

    ics_file = tmp_path / "kalender.ics"
    ics_file.write_text(ICS_SAMPLE, encoding="utf-8")
    src = IcsCalendarSource("ics-1", "Test", str(ics_file), own_email="ich@example.com",
                            base_dir=tmp_path)
    assert src.enabled()

    start = dt.datetime(2026, 1, 5, tzinfo=timezone.utc).timestamp()
    end = dt.datetime(2026, 1, 12, tzinfo=timezone.utc).timestamp()
    events = src.events(start, end)

    titles = [e.title for e in events]
    assert titles == ["Team-Woche", "Team-Woche verschoben", "Team-Woche", "Team-Woche",
                      "Abgelehnt", "Ganztägig"]
    # Serien-Termin: 5x täglich, eines per EXDATE entfernt, eines verschoben
    series = [e for e in events if e.title == "Team-Woche"]
    assert [dt.datetime.fromtimestamp(e.start, tz=timezone.utc).day for e in series] == [5, 8, 9]

    team = series[0]
    assert team.location == "https://meet.jit.si/TeamSync"
    assert team.attendees == ["ich@example.com", "kunde@example.com"]
    assert team.self_response == "accepted"

    verschoben = next(e for e in events if e.title == "Team-Woche verschoben")
    assert verschoben.location == "https://zoom.us/j/999"

    abgelehnt = next(e for e in events if e.title == "Abgelehnt")
    assert abgelehnt.self_response == "declined"

    all_day = next(e for e in events if e.title == "Ganztägig")
    assert all_day.all_day


def test_ics_source_rejects_paths_outside_data_dir(tmp_path):
    """Lokale ICS-Dateien liegen per resolve() nur im Datenordner – keine Traversale."""
    import datetime as dt
    from datetime import timezone

    from koprotokoll.ics_source import IcsCalendarSource, IcsError

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    outside = tmp_path / "draussen.ics"
    outside.write_text(ICS_SAMPLE, encoding="utf-8")
    start = dt.datetime(2026, 1, 5, tzinfo=timezone.utc).timestamp()
    end = dt.datetime(2026, 1, 12, tzinfo=timezone.utc).timestamp()

    # Absoluter Pfad außerhalb des Datenordners
    src = IcsCalendarSource("ics-1", "Test", str(outside), base_dir=data_dir)
    with pytest.raises(IcsError, match="Datenordner"):
        src.events(start, end)

    # Traversale über ".."
    src2 = IcsCalendarSource("ics-1", "Test", "..\\draussen.ics", base_dir=data_dir)
    with pytest.raises(IcsError, match="Datenordner"):
        src2.events(start, end)

    # Ohne Datenordner werden lokale Dateien ganz abgelehnt
    src3 = IcsCalendarSource("ics-1", "Test", str(outside))
    with pytest.raises(IcsError, match="Datenordner"):
        src3.events(start, end)


def test_ics_source_missing_extras_german_error(tmp_path, monkeypatch):
    """Ohne icalendar/recurring-ical-events: deutsche Meldung statt ImportError."""
    import datetime as dt
    import sys
    from datetime import timezone

    from koprotokoll.ics_source import IcsCalendarSource, IcsError

    ics_file = tmp_path / "kalender.ics"
    ics_file.write_text(ICS_SAMPLE, encoding="utf-8")
    monkeypatch.setitem(sys.modules, "icalendar", None)
    monkeypatch.setitem(sys.modules, "recurring_ical_events", None)

    src = IcsCalendarSource("ics-1", "Test", str(ics_file), base_dir=tmp_path)
    with pytest.raises(IcsError, match="pip install icalendar"):
        src.events(dt.datetime(2026, 1, 5, tzinfo=timezone.utc).timestamp(),
                   dt.datetime(2026, 1, 12, tzinfo=timezone.utc).timestamp())


def test_ics_source_reads_from_url(tmp_path):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from koprotokoll.ics_source import IcsCalendarSource

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = ICS_SAMPLE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/calendar")
            self.end_headers()
            self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        src = IcsCalendarSource("ics-1", "Web", f"http://127.0.0.1:{server.server_port}/kal.ics")
        import datetime as dt
        from datetime import timezone
        events = src.events(dt.datetime(2026, 1, 5, tzinfo=timezone.utc).timestamp(),
                            dt.datetime(2026, 1, 12, tzinfo=timezone.utc).timestamp())
        assert len(events) == 6  # 3x Serie, 1x verschoben, 1x abgelehnt, 1x ganztägig
    finally:
        server.shutdown()


def test_calendar_source_api_and_autojoin(client, tmp_path):
    import datetime as dt
    from datetime import timezone

    now = time.time()
    start_utc = dt.datetime.fromtimestamp(now + 300, tz=timezone.utc)
    dtstart = start_utc.strftime("%Y%m%dT%H%M%SZ")
    dtend = (start_utc + dt.timedelta(hours=1)).strftime("%Y%m%dT%H%M%SZ")
    ics = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Koprotokoll//Test//DE\r\n"
        "BEGIN:VEVENT\r\nUID:live-1\r\nDTSTAMP:20260101T000000Z\r\nSUMMARY:Live-Termin\r\n"
        f"DTSTART:{dtstart}\r\nDTEND:{dtend}\r\n"
        "DESCRIPTION:Bitte dabei sein: https://meet.google.com/aaa-bbbb-ccc\r\n"
        "ATTENDEE;CN=Ich;PARTSTAT=ACCEPTED:mailto:ich@example.com\r\n"
        "ATTENDEE;CN=Kunde:mailto:kunde@example.com\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    ).replace("\r\n", "\n").replace("\n", "\r\n")
    ics_file = tmp_path / "live.ics"
    ics_file.write_text(ics, encoding="utf-8")

    r = client.post("/api/calendars", json={"kind": "ics", "label": "Outlook",
                                            "url": str(ics_file), "own_email": "ich@example.com"})
    assert r.status_code == 201, r.text
    source = r.json()
    assert source["label"] == "Outlook" and source["enabled"]

    listed = client.get("/api/calendars").json()
    assert len(listed) == 1 and listed[0]["id"] == source["id"]

    r = client.post(f"/api/calendars/{source['id']}/test")
    assert r.status_code == 200, r.text
    shown = r.json()["events"]
    assert shown and shown[0]["title"] == "Live-Termin"

    r = client.post("/api/calendars/sync")
    assert r.status_code == 200, r.text
    created = r.json()["created"]
    assert [b["title"] for b in created] == ["Live-Termin"]
    bot = created[0]
    assert bot["platform"] == "google_meet"
    assert bot["meta"]["attendees"] == ["ich@example.com", "kunde@example.com"]
    assert bot["join_at"] == pytest.approx(now + 240, abs=5)
    assert bot["calendar_event_id"].startswith("ics-")

    assert client.post("/api/calendars/sync").json()["created"] == []

    assert client.patch(f"/api/calendars/{source['id']}", json={"enabled": False}).json()["enabled"] is False
    assert client.post("/api/calendars/sync").json()["created"] == []

    assert client.delete(f"/api/calendars/{source['id']}").status_code == 200
    assert client.get("/api/calendars").json() == []
    assert client.delete(f"/api/calendars/{source['id']}").status_code == 404


def test_calendar_source_validation(client):
    assert client.post("/api/calendars", json={"kind": "icloud", "url": "https://x"}).status_code == 400
    assert client.post("/api/calendars", json={"kind": "ics", "url": "ftp://x"}).status_code == 400
    assert client.get("/api/calendars/999/test").status_code == 404


# --------------------------------------------------------------------------- CalDAV-Kalender
DAV_MULTISTATUS = {
    "principal": '<?xml version="1.0" encoding="UTF-8"?>'
                 '<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                 "<d:response><d:href>/dav/</d:href><d:propstat><d:prop>"
                 "<d:current-user-principal><d:href>/dav/principals/ich/</d:href>"
                 "</d:current-user-principal></d:prop>"
                 "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>",
    "home": '<?xml version="1.0" encoding="UTF-8"?>'
            '<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
            "<d:response><d:href>/dav/principals/ich/</d:href><d:propstat><d:prop>"
            "<c:calendar-home-set><d:href>/dav/calendars/ich/</d:href></c:calendar-home-set>"
            "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>",
    "collections": '<?xml version="1.0" encoding="UTF-8"?>'
                   '<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                   "<d:response><d:href>/dav/calendars/ich/</d:href><d:propstat><d:prop>"
                   "<d:resourcetype><d:collection/></d:resourcetype><d:displayname>Home</d:displayname>"
                   "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
                   "<d:response><d:href>/dav/calendars/ich/default/</d:href><d:propstat><d:prop>"
                   "<d:resourcetype><d:collection/><d:calendar/></d:resourcetype>"
                   "<d:displayname>Privat</d:displayname>"
                   '<c:supported-calendar-component-set><c:comp name="VEVENT"/>'
                   "</c:supported-calendar-component-set></d:prop>"
                   "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
                   "<d:response><d:href>/dav/calendars/ich/todo/</d:href><d:propstat><d:prop>"
                   "<d:resourcetype><d:collection/><d:calendar/></d:resourcetype>"
                   "<d:displayname>Aufgaben</d:displayname>"
                   '<c:supported-calendar-component-set><c:comp name="VTODO"/>'
                   "</c:supported-calendar-component-set></d:prop>"
                   "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>",
}


def _dav_report(ics: str) -> str:
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
            "<d:response><d:href>/dav/calendars/ich/default/1.ics</d:href><d:propstat><d:prop>"
            f"<c:calendar-data>{ics}</c:calendar-data></d:prop>"
            "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>")


class FakeCalDavHandler(BaseHTTPRequestHandler):
    """Minimaler CalDAV-Server für Tests: Erkennung + calendar-query-REPORT.

    Die Pfade bilden den üblichen Aufbau ab (well-known → /dav/ → Principal →
    Kalender-Verzeichnis), Auth per Basic; ein Aufgaben-Kalender (VTODO) dient
    als Stolperstein für die Filterung.
    """

    calendar_ics = ICS_SAMPLE
    expected_auth = ("ich@example.com", "app-pass")
    seen: list = []  # (Methode, Pfad, Body) – für die Read-only-Prüfung

    def log_message(self, *a):
        pass

    def _authed(self) -> bool:
        want = "Basic " + base64.b64encode(":".join(self.expected_auth).encode()).decode()
        return self.headers.get("Authorization") == want

    def _xml(self, status: int, body: str) -> None:
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/xml; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> str:
        return self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()

    def do_PROPFIND(self):
        FakeCalDavHandler.seen.append(("PROPFIND", self.path, self._body()))
        if not self._authed():
            self.send_response(401)
            self.end_headers()
            return
        if self.path == "/.well-known/caldav":
            self.send_response(301)
            self.send_header("Location", "/dav/")
            self.end_headers()
        elif self.path == "/dav/":
            self._xml(207, DAV_MULTISTATUS["principal"])
        elif self.path == "/dav/principals/ich/":
            self._xml(207, DAV_MULTISTATUS["home"])
        elif self.path == "/dav/calendars/ich/":
            self._xml(207, DAV_MULTISTATUS["collections"])
        else:
            self.send_response(404)
            self.end_headers()

    def do_REPORT(self):
        FakeCalDavHandler.seen.append(("REPORT", self.path, self._body()))
        if not self._authed():
            self.send_response(401)
            self.end_headers()
            return
        if self.path == "/dav/calendars/ich/default/":
            self._xml(207, _dav_report(self.calendar_ics))
        else:
            self.send_response(404)
            self.end_headers()


def start_fake_caldav(ics: str = ICS_SAMPLE):
    class Handler(FakeCalDavHandler):
        calendar_ics = ics

    FakeCalDavHandler.seen.clear()
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def live_ics() -> str:
    """ICS mit einem Termin in fünf Minuten (jitsi-Link) für API- und Sync-Tests."""
    import datetime as dt
    from datetime import timezone

    start = dt.datetime.fromtimestamp(time.time() + 300, tz=timezone.utc)
    dtstart = start.strftime("%Y%m%dT%H%M%SZ")
    dtend = (start + dt.timedelta(hours=1)).strftime("%Y%m%dT%H%M%SZ")
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Koprotokoll//Test//DE\r\n"
            "BEGIN:VEVENT\r\nUID:live-cal-1\r\nDTSTAMP:20260101T000000Z\r\nSUMMARY:Live-Termin\r\n"
            f"DTSTART:{dtstart}\r\nDTEND:{dtend}\r\n"
            "LOCATION:https://meet.jit.si/LiveSync\r\n"
            "ATTENDEE;CN=Ich;PARTSTAT=ACCEPTED:mailto:ich@example.com\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n")


def test_caldav_source_discovers_and_reads_events():
    import datetime as dt
    from datetime import timezone

    from koprotokoll.caldav_source import CalDavCalendarSource, CalDavError, discover

    server = start_fake_caldav()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        found = discover(base, "ich@example.com", "app-pass")
        # Nur der VEVENT-Kalender – der Aufgaben-Kalender wird aussortiert
        assert [c["name"] for c in found] == ["Privat"]
        assert found[0]["url"].endswith("/dav/calendars/ich/default/")

        src = CalDavCalendarSource("caldav-1", "Posteo", server_url=base,
                                   username="ich@example.com", password="app-pass")
        events = src.events(dt.datetime(2026, 1, 5, tzinfo=timezone.utc).timestamp(),
                            dt.datetime(2026, 1, 12, tzinfo=timezone.utc).timestamp())
        assert [e.title for e in events] == ["Team-Woche", "Team-Woche verschoben", "Team-Woche",
                                             "Team-Woche", "Abgelehnt", "Ganztägig"]
        assert events[0].source == "caldav-1"

        # Falsches Passwort schlägt mit deutscher Meldung fehl
        bad = CalDavCalendarSource("caldav-2", "X", server_url=base,
                                   username="ich@example.com", password="falsch")
        with pytest.raises(CalDavError, match="Anmeldung"):
            bad.events(dt.datetime(2026, 1, 5, tzinfo=timezone.utc).timestamp(),
                       dt.datetime(2026, 1, 12, tzinfo=timezone.utc).timestamp())

        # Read-only: die Quelle verschickt ausschließlich lesende Methoden …
        methods = {m for m, _, _ in FakeCalDavHandler.seen}
        assert methods <= {"PROPFIND", "REPORT", "GET"}
        # … und fragt im REPORT gezielt VEVENTs im Zeitraum ab (keine VTODOs)
        report_body = next(b for m, _, b in FakeCalDavHandler.seen if m == "REPORT")
        assert '<c:comp-filter name="VEVENT">' in report_body
        assert "<c:time-range " in report_body
    finally:
        server.shutdown()


def test_caldav_api_presets_expert_fallback_and_multiple_sources(client):
    presets = client.get("/api/calendars/presets").json()
    assert {"icloud", "posteo", "mailbox", "fastmail", "nextcloud", "other"} <= {p["id"] for p in presets}

    server = start_fake_caldav(live_ics())
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        # Preset mit manueller Server-URL (hier der Test-Server) → wird angelegt
        r = client.post("/api/calendars", json={
            "kind": "caldav", "label": "Posteo-Test", "provider": "posteo", "server_url": base,
            "username": "ich@example.com", "password": "app-pass", "own_email": "ich@example.com"})
        assert r.status_code == 201, r.text
        source = r.json()
        assert source["label"] == "Posteo-Test"
        assert source["password"] == "" and source["password_set"] is True

        shown = client.post(f"/api/calendars/{source['id']}/test").json()["events"]
        assert [e["title"] for e in shown] == ["Live-Termin"]

        # Zweite Quelle über die erweiterten Einstellungen (direkte Kalender-URL)
        r = client.post("/api/calendars", json={
            "kind": "caldav", "label": "Manuell", "url": base + "/dav/calendars/ich/default/",
            "username": "ich@example.com", "password": "app-pass"})
        assert r.status_code == 201, r.text
        assert len(client.get("/api/calendars").json()) == 2

        # Sync legt pro Quelle einen Bot an (Mehrfach-Quellen laut Q7)
        created = client.post("/api/calendars/sync").json()["created"]
        assert [b["title"] for b in created] == ["Live-Termin", "Live-Termin"]
        assert all(b["calendar_event_id"].startswith("caldav-") for b in created)

        # Nextcloud-Preset ergänzt den /remote.php/dav-Pfad
        r = client.post("/api/calendars", json={
            "kind": "caldav", "label": "Cloud", "provider": "nextcloud", "server_url": base,
            "username": "ich@example.com", "password": "app-pass"})
        assert r.status_code == 201, r.text
        cloud = next(s for s in client.get("/api/calendars").json() if s["label"] == "Cloud")
        assert cloud["server_url"].endswith("/remote.php/dav")

        # Ohne Serverdaten → Fehler mit Hinweis auf die erweiterten Einstellungen
        r = client.post("/api/calendars", json={
            "kind": "caldav", "label": "Ohne", "provider": "other",
            "username": "x", "password": "y"})
        assert r.status_code == 400 and "Erweiterte Einstellungen" in r.json()["detail"]

        # Server nicht erreichbar → derselbe Stufen-Hinweis
        r = client.post("/api/calendars", json={
            "kind": "caldav", "label": "Tot", "server_url": "http://127.0.0.1:1",
            "username": "x", "password": "y"})
        assert r.status_code == 400 and "Erweiterte Einstellungen" in r.json()["detail"]

        for s in client.get("/api/calendars").json():
            assert client.delete(f"/api/calendars/{s['id']}").status_code == 200
        assert client.get("/api/calendars").json() == []
    finally:
        server.shutdown()


def test_caldav_request_drops_auth_on_cross_host_redirect():
    """Zugangsdaten werden bei Redirects auf fremde Hosts nicht mitgeschickt.

    Ein Redirect auf denselben Host behält die Zugangsdaten (das ist nötig,
    z. B. für /.well-known/caldav → /dav/); ein Redirect auf einen anderen
    Host:Port darf das Authorization-Header-Feld nicht sehen.
    """
    from koprotokoll.caldav_source import _request

    seen: list = []

    class Target(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_PROPFIND(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

    target = HTTPServer(("127.0.0.1", 0), Target)
    target_url = f"http://127.0.0.1:{target.server_port}/ziel"

    class Redirector(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_PROPFIND(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(302)
            self.send_header("Location", target_url)
            self.end_headers()

    redirector = HTTPServer(("127.0.0.1", 0), Redirector)
    threading.Thread(target=target.serve_forever, daemon=True).start()
    threading.Thread(target=redirector.serve_forever, daemon=True).start()
    try:
        # Fremder Host (hier anderer Port) bekommt die Zugangsdaten nicht
        status, _, final = _request("PROPFIND",
                                    f"http://127.0.0.1:{redirector.server_port}/start",
                                    body=b"<x/>", depth="1",
                                    username="ich@example.com", password="app-pass")
        assert status == 200 and final == target_url
        assert seen == [None]

        # Gleicher Host: Zugangsdaten bleiben auch bei Anfragen erhalten
        seen.clear()
        status, _, _ = _request("PROPFIND", target_url, body=b"<x/>", depth="1",
                                username="ich@example.com", password="app-pass")
        assert status == 200
        assert seen and all(a is not None for a in seen)
    finally:
        target.shutdown()
        redirector.shutdown()


# --------------------------------------------------------------------------- Ziel (Target)
def test_upload_with_manual_target(client, tmp_path):
    r = client.post("/api/meetings", files={"file": ("a.wav", wav_bytes(tmp_path, 1), "audio/wav")},
                    data={"target": "Kompass"})
    assert r.status_code == 201
    mid = r.json()["id"]
    m = client.get(f"/api/meetings/{mid}").json()
    assert m["meta"]["target"] == "Kompass" and m["meta"]["target_source"] == "manual"
    row = [x for x in client.get("/api/meetings").json() if x["id"] == mid][0]
    assert row["target"] == "Kompass"
    # ohne Ziel bleibt das Feld leer
    r2 = client.post("/api/meetings", files={"file": ("b.wav", wav_bytes(tmp_path, 1), "audio/wav")})
    assert r2.status_code == 201


def test_target_detected_from_voice(client, tmp_path, monkeypatch):
    import test_koprotokoll
    monkeypatch.setattr(test_koprotokoll, "SCRIPT", [
        (0.0, 0, "Kompass, bitte notiere: Der Launch ist am Freitag."),
        (5.0, 0, "Alles klar, ich kümmere mich drum."),
    ])
    r = client.post("/api/meetings", files={"file": ("c.wav", wav_bytes(tmp_path, 1), "audio/wav")})
    m = wait_done(client, r.json()["id"])
    assert m["meta"]["target"] == "Kompass" and m["meta"]["target_source"] == "voice"

    # „Kompass“ erst nach 20 s ist kein Ziel
    monkeypatch.setattr(test_koprotokoll, "SCRIPT", [
        (0.0, 0, "Hallo zusammen, willkommen."),
        (60.0, 0, "Zum Kompass schicken wir das später."),
    ])
    r2 = client.post("/api/meetings", files={"file": ("d.wav", wav_bytes(tmp_path, 1), "audio/wav")})
    m2 = wait_done(client, r2.json()["id"])
    assert "target" not in m2["meta"]
    # manuelles Ziel gewinnt gegenüber der Spracherkennung
    r3 = client.post("/api/meetings", files={"file": ("e.wav", wav_bytes(tmp_path, 1), "audio/wav")},
                     data={"target": "Kanal"})
    m3 = wait_done(client, r3.json()["id"])
    assert m3["meta"]["target"] == "Kanal" and m3["meta"]["target_source"] == "manual"


# --------------------------------------------------------------------------- Assistent-Hook: SSE-Streaming (Issue #71)
def test_jarvis_stream_sse_fertiger_job(tmp_path):
    """Fertiger Job: Der SSE-Endpunkt liefert sofort ein done-Event mit dem Ergebnis."""
    c = make_client(tmp_path, jarvis_enabled=True)
    out = tmp_path / "jarvis"
    out.mkdir()
    (out / "5.json").write_text(json.dumps({"meeting_id": 5, "status": "ok", "answer": "Fertig",
                                            "audio": "5.wav", "streamed": True}))
    r = c.get("/api/jarvis/stream/5")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    ev = json.loads(r.text.split("data: ", 1)[1].strip())
    assert ev["type"] == "done" and ev["answer"] == "Fertig" and ev["meeting_id"] == 5


def test_jarvis_stream_sse_live_events(tmp_path):
    """Laufender Job: Events (start/text/audio/done), die der Pipeline-Thread publiziert,
    kommen als SSE-Stream an."""
    from koprotokoll import jarvis
    c = make_client(tmp_path, jarvis_enabled=True)

    def pub():
        for _ in range(200):  # warten, bis der Endpunkt subscribed hat
            if jarvis._subs.get(6):
                break
            time.sleep(0.05)
        jarvis.publish(6, {"type": "start", "meeting_id": 6, "realtime": False})
        jarvis.publish(6, {"type": "text", "text": "Hallo. "})
        jarvis.publish(6, {"type": "audio", "b64": base64.b64encode(b"PCM").decode()})
        jarvis.publish(6, {"type": "done", "meeting_id": 6, "status": "ok", "answer": "Hallo."})

    t = threading.Thread(target=pub)
    t.start()
    events = []
    with c.stream("GET", "/api/jarvis/stream/6?wait=20") as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        for line in r.iter_lines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))
            if events and events[-1].get("type") in ("done", "error", "timeout"):
                break
    t.join(timeout=5)
    assert [e["type"] for e in events] == ["start", "text", "audio", "done"]
    assert base64.b64decode(events[2]["b64"]) == b"PCM"


def test_jarvis_stream_sse_deaktiviert(tmp_path):
    c = make_client(tmp_path)  # KOPROTOKOLL_JARVIS default 0
    r = c.get("/api/jarvis/stream/5")
    assert r.status_code == 400
    assert "deaktiviert" in r.json()["detail"]


def test_ensure_stable_api_key_keychain(tmp_path, monkeypatch):
    # Stabiler Key im macOS-Schluesselbund überlebt Restart und DB-Verlust (01.12.).
    from koprotokoll import auth
    from koprotokoll.db import Database

    key = "kp_test123"
    monkeypatch.setattr(auth, "keychain_key", lambda: key)
    writes = []
    monkeypatch.setattr(auth, "_write_keychain", writes.append)
    db = Database(tmp_path / "t.sqlite3")
    auth.ensure_stable_api_key(db)  # Key aus Keychain → in DB, kein Schreiben
    assert db.find_api_key(auth.hash_key(key)) and not writes
    auth.ensure_stable_api_key(db)  # zweiter Lauf: nicht doppelt anlegen
    assert len(db.list_api_keys()) == 1

    # Keychain leer → neuen Key erzeugen UND in Keychain schreiben
    monkeypatch.setattr(auth, "keychain_key", lambda: None)
    db2 = Database(tmp_path / "t2.sqlite3")
    auth.ensure_stable_api_key(db2)
    keys = db2.list_api_keys()
    assert len(keys) == 1 and keys[0]["name"] == auth.KEYCHAIN_NAME
    assert writes and writes[0].startswith("kp_")
