"""Anruf-Seite im Browser: Bereitschaft anzeigen, Gespräch starten und auflegen."""

from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

from koprotokoll.app import create_app
from koprotokoll.config import Settings
from koprotokoll.summarize import LLM
from test_integrations import _chrome_path
from test_koprotokoll import FakeTranscriber


def make_app(tmp_path, jarvis_enabled):
    s = Settings(data_dir=tmp_path, jarvis_enabled=jarvis_enabled,
                 jarvis_ref_audio=str(tmp_path / "stimme.wav") if jarvis_enabled else None,
                 jarvis_answer_cmd="printf 'Hallo Welt. Fertig.'" if jarvis_enabled else None)
    return create_app(s, transcriber=FakeTranscriber(), llm=LLM(s), background=False)


@pytest.mark.parametrize("width", [1280, 390])
def test_anrufseite_ohne_jarvis_zeigt_grund(tmp_path, width):
    app = make_app(tmp_path, jarvis_enabled=False)
    with TestClient(app) as client, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=_chrome_path(), headless=True,
                                     args=["--use-fake-device-for-media-stream",
                                           "--use-fake-ui-for-media-stream"])
        page = browser.new_page(viewport={"width": width, "height": 1000}, color_scheme="dark")
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def serve(route):
            req = route.request
            path = urlsplit(req.url).path
            response = client.request(req.method, path, content=req.post_data_buffer or b"",
                                      headers={"content-type": req.headers.get("content-type", "")})
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        page.route("**/*", serve)
        page.goto("http://127.0.0.1/anruf.html")
        expect(page.locator("#call-status")).to_have_text("Nicht bereit")
        expect(page.locator("#transcript [role='alert']")).to_contain_text("deaktiviert")
        expect(page.locator("#btn-call")).to_be_disabled()
        browser.close()
        assert not errors


@pytest.mark.parametrize("width", [1280, 390])
def test_anrufseite_startet_und_beendet_das_gespraech(tmp_path, width):
    app = make_app(tmp_path, jarvis_enabled=True)
    with TestClient(app) as client, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=_chrome_path(), headless=True,
                                     args=["--use-fake-device-for-media-stream",
                                           "--use-fake-ui-for-media-stream"])
        page = browser.new_page(viewport={"width": width, "height": 1000}, color_scheme="dark")
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def serve(route):
            req = route.request
            path = urlsplit(req.url).path
            response = client.request(req.method, path, content=req.post_data_buffer or b"",
                                      headers={"content-type": req.headers.get("content-type", "")})
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        page.route("**/*", serve)
        page.goto("http://127.0.0.1/anruf.html")
        expect(page.locator("#call-status")).to_have_text("Bereit")
        expect(page.locator("#btn-call")).to_be_enabled()
        page.locator("#btn-call").click()
        expect(page.locator("#btn-call")).to_contain_text("Auflegen")
        expect(page.locator("#call-status")).to_have_text("Bereit — sprich einfach")
        page.locator("#btn-call").click()
        expect(page.locator("#btn-call")).to_contain_text("Gespräch starten")
        expect(page.locator("#call-status")).to_have_text("Beendet")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        browser.close()
        assert not errors


def test_anrufseite_zeigt_einstellungen_und_speichert_workdir(tmp_path):
    app = make_app(tmp_path, jarvis_enabled=True)
    with TestClient(app) as client, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=_chrome_path(), headless=True,
                                     args=["--use-fake-device-for-media-stream",
                                           "--use-fake-ui-for-media-stream"])
        page = browser.new_page(viewport={"width": 390, "height": 900}, color_scheme="dark")
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def serve(route):
            req = route.request
            path = urlsplit(req.url).path
            response = client.request(req.method, path, content=req.post_data_buffer or b"",
                                      headers={"content-type": req.headers.get("content-type", "")})
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        page.route("**/*", serve)
        page.goto("http://127.0.0.1/anruf.html")
        expect(page.locator("#call-status")).to_have_text("Bereit")
        # Stimminfo aus /api/jarvis/config
        expect(page.locator("#jarvis-config-info")).to_contain_text("Referenz-Audio")
        # workdir speichern und wieder laden
        page.locator("#settings-card").click()
        page.locator("#workdir-input").fill(str(tmp_path))
        page.locator("#workdir-form button[type='submit']").click()
        expect(page.locator("#transcript .notice")).to_contain_text("gespeichert")
        assert client.get("/api/jarvis/config").json()["workdir"] == str(tmp_path)
        page.reload()
        expect(page.locator("#call-status")).to_have_text("Bereit")
        expect(page.locator("#workdir-input")).to_have_value(str(tmp_path))
        browser.close()
        assert not errors
