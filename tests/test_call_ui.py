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
        page.add_init_script("""(() => {
            let clickActive = false;
            document.addEventListener("click", event => {
                if (!event.target.closest("#btn-call")) return;
                clickActive = true;
                setTimeout(() => { clickActive = false; }, 0);
            }, true);
            window.playbackElements = new Set();
            window.Audio = class {
                async play() {
                    this.unlocked ||= clickActive;
                    if (!this.unlocked) throw new DOMException("Wiedergabe gesperrt", "NotAllowedError");
                    playbackElements.add(this);
                    setTimeout(() => this.onended?.(), 0);
                }
                pause() {}
            };
        })()""")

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
        assert page.evaluate("""async () => {
            await playSentence("AA==", new AbortController().signal);
            await playSentence("AA==", new AbortController().signal);
            return playbackElements.size;
        }""") == 1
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
        fail_first_config = True

        def serve(route):
            nonlocal fail_first_config
            req = route.request
            path = urlsplit(req.url).path
            if path == "/api/jarvis/config" and fail_first_config:
                fail_first_config = False
                route.fulfill(status=503, body="Vorübergehend nicht erreichbar")
                return
            response = client.request(req.method, path, content=req.post_data_buffer or b"",
                                      headers={"content-type": req.headers.get("content-type", "")})
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        page.route("**/*", serve)
        page.goto("http://127.0.0.1/anruf.html")
        expect(page.locator("#call-status")).to_have_text("Bereit")
        expect(page.locator("#jarvis-config-info")).to_have_text("Konfiguration nicht erreichbar.")
        page.locator("#settings-card").click()
        expect(page.locator("#jarvis-config-info")).to_contain_text("Referenz-Audio")
        page.locator("#workdir-input").fill(str(tmp_path))
        page.locator("#workdir-form button[type='submit']").click()
        expect(page.locator("#transcript .notice")).to_contain_text("gespeichert")
        assert client.get("/api/jarvis/config").json()["workdir"] == str(tmp_path)
        page.reload()
        expect(page.locator("#call-status")).to_have_text("Bereit")
        expect(page.locator("#workdir-input")).to_have_value(str(tmp_path))
        browser.close()
        assert not errors


def test_anrufseite_laedt_startverzeichnis_nach_schluessel(tmp_path):
    app = make_app(tmp_path, jarvis_enabled=True)
    with TestClient(app) as client, sync_playwright() as pw:
        assert client.post("/api/jarvis/settings", json={"workdir": str(tmp_path)}).status_code == 200
        key = client.post("/api/keys", json={"name": "Browserprobe"}).json()["key"]
        browser = pw.chromium.launch(executable_path=_chrome_path(), headless=True)
        page = browser.new_page(viewport={"width": 390, "height": 900})

        def serve(route):
            request = route.request
            headers = {"X-Forwarded-For": "192.0.2.8"}
            if authorization := request.headers.get("authorization"):
                headers["Authorization"] = authorization
            response = client.get(urlsplit(request.url).path, headers=headers)
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        page.route("**/*", serve)
        page.goto("http://127.0.0.1/anruf.html")
        expect(page.locator("#key-card")).to_be_visible()
        page.locator("#settings-card summary").click()
        message_before = page.locator("#jarvis-config-info").inner_text()
        page.locator("#key-input").fill(key)
        page.locator("#key-form button").click()
        expect(page.locator("#call-status")).to_have_text("Bereit")
        expect(page.locator("#workdir-input")).to_have_value(str(tmp_path))
        assert "API-Schlüssel" in message_before
        browser.close()


@pytest.mark.parametrize("pause_rejects_play", [False, True])
def test_unterbrechen_verwirft_gepufferte_audio_saetze(tmp_path, pause_rejects_play):
    app = make_app(tmp_path, jarvis_enabled=True)
    with TestClient(app) as client, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=_chrome_path(), headless=True)
        page = browser.new_page(viewport={"width": 390, "height": 900})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def serve(route):
            response = client.get(urlsplit(route.request.url).path)
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        page.route("**/*", serve)
        page.goto("http://127.0.0.1/anruf.html")
        expect(page.locator("#call-status")).to_have_text("Bereit")
        page.evaluate("""pauseRejectsPlay => {
            window.played = [];
            window.Audio = class {
                play() {
                    played.push(this);
                    return new Promise((_, reject) => { this.reject = reject; });
                }
                pause() {
                    if (pauseRejectsPlay) this.reject(new DOMException("Pausiert", "AbortError"));
                }
            };
            let request = 0;
            window.fetch = async () => {
                const sentences = ++request === 1 ? ["Erster Satz.", "Veralteter Satz."] : ["Neue Antwort."];
                const events = sentences.flatMap(text => [
                    {type: "text", text}, {type: "audio", b64: "AA=="},
                ]);
                return new Response(events.map(event => "data: " + JSON.stringify(event) + "\\n\\n").join(""));
            };
            window.firstTurnFinished = false;
            state = "think";
            answerTurn(new Uint8Array()).then(() => { window.firstTurnFinished = true; });
        }""", pause_rejects_play)
        page.wait_for_function("played.length === 1")
        page.evaluate("""() => {
            stopSpeaking(true);
            state = "think";
            void answerTurn(new Uint8Array());
        }""")
        expect(page.locator("#transcript")).to_contain_text("Neue Antwort.")
        assert "Veralteter Satz." not in page.locator("#transcript").inner_text()
        assert page.evaluate("firstTurnFinished && played.length === 2")
        expect(page.locator("#call-status")).to_have_text("Spricht …")
        expect(page.locator("#transcript .notice")).to_have_count(0)
        page.evaluate("played.at(-1).onended()")
        expect(page.locator("#call-status")).to_have_text("Bereit — sprich einfach")
        browser.close()
        assert not errors
