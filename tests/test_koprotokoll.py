import shutil
import subprocess
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient

from koprotokoll.app import create_app
from koprotokoll.config import Settings
from koprotokoll.speech import Turn, Word, build_utterances, tokens_to_words
from koprotokoll.summarize import heuristic_summary, parse_json

SCRIPT = [
    (0.0, 0, "Guten Morgen zusammen, heute besprechen wir das Budget für das Projekt Atlas."),
    (5.0, 1, "Danke. Das Budget für Atlas liegt aktuell bei fünfzigtausend Euro."),
    (10.0, 0, "Ich werde die Kostenaufstellung bis Freitag an alle schicken."),
    (15.0, 1, "Wann startet der Pilot mit dem Kunden?"),
    (20.0, 0, "Der Pilot startet im November, das Budget reicht dafür."),
]


class FakeTranscriber:
    def transcribe(self, audio, progress):
        words = []
        for start, _, text in SCRIPT:
            toks = text.split()
            step = 4.0 / len(toks)
            words += [Word(start + i * step, start + (i + 1) * step, t) for i, t in enumerate(toks)]
        progress(1.0)
        return words


class FakeDiarizer:
    def diarize(self, audio, num_speakers, progress):
        progress(1.0)
        return [Turn(start, start + 4.5, spk) for start, spk, _ in SCRIPT]


class NoLLM:
    def available(self):
        return False


class FailingDiarizer:
    def diarize(self, audio, num_speakers, progress):
        raise RuntimeError("Testfehler der Sprechererkennung")


@pytest.fixture
def client(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings, transcriber=FakeTranscriber(), diarizer=FakeDiarizer(), llm=NoLLM())
    with TestClient(app) as c:
        c.app = app
        yield c


def wav_bytes(tmp_path, seconds=25):
    import soundfile as sf

    p = tmp_path / "in.wav"
    sf.write(p, np.zeros(16000 * seconds, dtype=np.float32), 16000)
    return p.read_bytes()


def wait_done(client, mid, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        m = client.get(f"/api/meetings/{mid}").json()
        if m["status"] in ("done", "error"):
            return m
        time.sleep(0.05)
    raise AssertionError("Verarbeitung nicht abgeschlossen")


def test_tokens_to_words_joins_subwords():
    words = tokens_to_words([" I", " have", " a", " dre", "am", "."], [0.0, 0.24, 0.48, 0.64, 0.88, 1.12], 1.0, 2.4)
    assert [w.text for w in words] == ["I", "have", "a", "dream."]
    assert words[0].start == pytest.approx(1.0)
    assert words[-1].start == pytest.approx(1.64)
    assert words[-1].end == pytest.approx(2.4)


def test_build_utterances_splits_on_speaker_change():
    words = [Word(0, 0.5, "Hallo"), Word(0.5, 1, "Welt."), Word(1.2, 1.6, "Hi"), Word(1.6, 2, "zurück.")]
    turns = [Turn(0, 1.1, 7), Turn(1.1, 2.2, 3)]
    utts = build_utterances(words, turns)
    assert [(u["speaker"], u["text"]) for u in utts] == [("S1", "Hallo Welt."), ("S2", "Hi zurück.")]


def test_build_utterances_without_diarization():
    utts = build_utterances([Word(0, 1, "Eins."), Word(1.1, 2, "Zwei.")], [])
    assert len(utts) == 1 and utts[0]["speaker"] == "S1"


def test_heuristic_summary_finds_keywords_and_actions():
    segs = [{"start": s, "end": s + 4, "speaker": f"S{k + 1}", "text": t} for s, k, t in SCRIPT]
    out = heuristic_summary(segs, {"S1": "Anna", "S2": "Ben"})
    assert "budget" in out["keywords"]
    assert any("Kostenaufstellung" in a["task"] and a["owner"] == "Anna" for a in out["action_items"])
    assert out["questions"] == ["Wann startet der Pilot mit dem Kunden?"]


def test_parse_json_tolerates_code_fences():
    assert parse_json('```json\n{"a": 1}\n```') == {"a": 1}


def test_full_flow(client, tmp_path):
    r = client.post("/api/meetings", files={"file": ("weekly.wav", wav_bytes(tmp_path), "audio/wav")},
                    data={"title": "Weekly"})
    assert r.status_code == 201
    mid = r.json()["id"]
    m = wait_done(client, mid)
    assert m["status"] == "done", m["error"]
    assert m["duration"] == pytest.approx(25.0)
    assert [s["speaker"] for s in m["segments"]] == ["S1", "S2", "S1", "S2", "S1"]
    assert m["summary"]["engine"] == "heuristik"
    assert set(m["talk_time"]) == {"S1", "S2"}
    assert m["meta"]["diarization"] == {
        "status": "completed",
        "turn_count": 5,
        "speaker_count": 2,
        "turns": [
            {"start": 0.0, "end": 4.5, "speaker": 0},
            {"start": 5.0, "end": 9.5, "speaker": 1},
            {"start": 10.0, "end": 14.5, "speaker": 0},
            {"start": 15.0, "end": 19.5, "speaker": 1},
            {"start": 20.0, "end": 24.5, "speaker": 0},
        ],
    }

    # Sprecher umbenennen
    client.patch(f"/api/meetings/{mid}", json={"speakers": {"S1": "Anna"}})
    assert client.get(f"/api/meetings/{mid}").json()["speakers"]["S1"] == "Anna"

    # Volltextsuche (Präfix, ohne Umlaut-Abhängigkeit)
    hits = client.get("/api/search", params={"q": "kostenauf"}).json()
    assert len(hits) == 1 and hits[0]["speaker_name"] == "Anna" and "[[" in hits[0]["snippet"]
    assert client.get("/api/search", params={"q": '"; DROP'}).status_code == 200

    # Markierungen
    b = client.post(f"/api/meetings/{mid}/bookmarks", json={"start": 10, "end": 14, "note": "Wichtig"}).json()
    assert len(client.get(f"/api/meetings/{mid}").json()["bookmarks"]) == 1

    # Frag das Meeting (ohne LLM → Suchtreffer)
    a = client.post(f"/api/meetings/{mid}/ask", json={"question": "Wann startet der Pilot?"}).json()
    assert a["engine"] == "suche" and a["hits"]

    # Exporte
    md = client.get(f"/api/meetings/{mid}/export", params={"format": "md"}).text
    assert "## Action Items" in md and "Anna" in md and "Wichtig" in md
    srt = client.get(f"/api/meetings/{mid}/export", params={"format": "srt"}).text
    assert srt.startswith("1\n00:00:00,000 --> ")
    assert client.get(f"/api/meetings/{mid}/export", params={"format": "exe"}).status_code == 400

    # Audio abspielen und herunterladen
    assert client.get(f"/api/meetings/{mid}/audio").status_code == 200
    detail = client.get(f"/api/meetings/{mid}").json()
    assert detail["audio"]["suffix"] == ".wav" and detail["audio"]["bytes"] > 0
    download = client.get(f"/api/meetings/{mid}/audio", params={"download": "1"})
    assert download.status_code == 200 and download.content == client.get(f"/api/meetings/{mid}/audio").content
    assert download.headers["content-disposition"] == 'attachment; filename="Weekly.wav"'
    assert client.delete(f"/api/meetings/{mid}/bookmarks/{b['id']}").status_code == 200
    assert client.delete(f"/api/meetings/{mid}").status_code == 200
    assert client.get(f"/api/meetings/{mid}").status_code == 404
    assert client.get("/api/search", params={"q": "budget"}).json() == []


def test_audio_download_names_file_after_title(tmp_path):
    app = create_app(Settings(data_dir=tmp_path), transcriber=FakeTranscriber(), diarizer=FakeDiarizer(),
                     llm=NoLLM(), background=False)
    with TestClient(app) as client:
        mid = app.state.db.create_meeting("Besprechung Geräte & Größen", "gerät")
        audio = tmp_path / "media" / f"{mid}.mp3"
        audio.parent.mkdir(parents=True, exist_ok=True)
        audio.write_bytes(b"ID3-test")
        app.state.db.update_meeting(mid, audio_path=str(audio), status="done")

        assert client.get(f"/api/meetings/{mid}").json()["audio"] == {"suffix": ".mp3", "bytes": 8}
        download = client.get(f"/api/meetings/{mid}/audio", params={"download": "1"})
        assert download.status_code == 200 and download.content == b"ID3-test"
        assert download.headers["content-disposition"] == 'attachment; filename="Besprechung_Geraete_Groessen.mp3"'

        audio.unlink()
        assert client.get(f"/api/meetings/{mid}").json()["audio"] is None
        assert client.get(f"/api/meetings/{mid}/audio").status_code == 404
        assert client.get(f"/api/meetings/{mid}/audio", params={"download": "1"}).status_code == 404


def test_rejects_unknown_file_type(client):
    r = client.post("/api/meetings", files={"file": ("x.exe", b"MZ", "application/octet-stream")})
    assert r.status_code == 400


def test_diarization_failure_is_visible_in_meeting_metadata(tmp_path):
    settings = Settings(data_dir=tmp_path)
    app = create_app(settings, transcriber=FakeTranscriber(), diarizer=FailingDiarizer(), llm=NoLLM())
    with TestClient(app) as c:
        r = c.post("/api/meetings", files={"file": ("fehler.wav", wav_bytes(tmp_path), "audio/wav")},
                   data={"num_speakers": "2"})
        m = wait_done(c, r.json()["id"])

    assert m["status"] == "done"
    assert m["meta"]["diarization"] == {
        "status": "failed", "error": "Testfehler der Sprechererkennung"
    }
    assert {s["speaker"] for s in m["segments"]} == {"S1"}


def test_hardware_capture_starts_pipeline_only_after_stop(tmp_path, monkeypatch):
    import soundfile as sf
    import koprotokoll.app as app_mod

    original = tmp_path / "hardware.wav"
    sf.write(original, np.zeros(48_000, dtype=np.float32), 48_000)

    class FakeRecorder:
        def __init__(self, _capture_dir):
            self.active = False

        def devices(self):
            return {"backend": "test", "devices": [{"id": "0", "name": "Testmikrofon"}], "details": ""}

        def status(self):
            return {"active": self.active}

        def start(self, device, channels, sample_rate):
            assert (device, channels, sample_rate) == ("0", 2, 48_000)
            self.active = True
            return {"active": True, "device": device, "started_at": 1.0}

        def stop(self):
            self.active = False
            return original, 1.0, "Testmikrofon"

    monkeypatch.setattr(app_mod, "HardwareRecorder", FakeRecorder)
    settings = Settings(data_dir=tmp_path / "data")
    app = app_mod.create_app(settings, transcriber=FakeTranscriber(), diarizer=FakeDiarizer(), llm=NoLLM())
    with TestClient(app) as c:
        devices = c.get("/api/capture/devices").json()
        assert devices["devices"] == [{"id": "0", "name": "Testmikrofon"}]
        started = c.post("/api/capture/start", json={"device": "0", "title": "Hardwaretest", "num_speakers": 2})
        assert started.status_code == 200 and started.json()["active"] is True
        # Bis zum Stopp gibt es kein neues Meeting und damit keine Inferenz.
        assert c.get("/api/meetings").json() == []
        meeting = c.post("/api/capture/stop").json()
        result = wait_done(c, meeting["id"])

    assert result["status"] == "done"
    assert result["meta"]["source"] == "hardware"
    assert result["meta"]["device"] == "Testmikrofon"
    assert (settings.media_dir / f"{meeting['id']}.original.wav").exists()
    assert (settings.media_dir / f"{meeting['id']}.normalized.wav").exists()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg fehlt")
def test_converts_compressed_upload(client, tmp_path):
    src = tmp_path / "tone.mp3"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=440:d=3", str(src)], check=True)
    r = client.post("/api/meetings", files={"file": ("tone.mp3", src.read_bytes(), "audio/mpeg")})
    m = wait_done(client, r.json()["id"])
    assert m["status"] == "done" and m["duration"] == pytest.approx(3.0, abs=0.1)


def test_index_served(client):
    assert "Koprotokoll" in client.get("/").text


def test_llm_summary_and_ask_via_openai_compatible_api(tmp_path):
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from koprotokoll.summarize import LLM, ask, summarize

    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, obj):
            body = json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._send({"data": [{"id": "test"}]})

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(req)
            if req.get("response_format"):
                content = '```json\n{"title": "Atlas Weekly", "overview": "Budget besprochen.", "keywords": ["Budget"],'
                content += ' "action_items": [{"owner": "Anna", "task": "Kosten schicken", "due": "Freitag", "time": "00:10"}]}\n```'
            else:
                content = "Der Pilot startet im November [00:20]."
            self._send({"choices": [{"message": {"content": content}}]})

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        llm = LLM(Settings(data_dir=tmp_path, llm_base_url=f"http://127.0.0.1:{server.server_port}/v1",
                           llm_model="test"))
        segs = [{"id": i, "start": s, "end": s + 4, "speaker": f"S{k + 1}", "text": t}
                for i, (s, k, t) in enumerate(SCRIPT)]
        out = summarize(segs, {"S1": "Anna"}, llm)
        assert out["engine"] == "llm:test" and out["title"] == "Atlas Weekly"
        assert out["action_items"][0]["owner"] == "Anna" and out["outline"] == []
        assert "[00:10] Anna: Ich werde" in calls[0]["messages"][1]["content"]
        assert ask("Wann startet der Pilot?", segs, {}, llm, [])["answer"].startswith("Der Pilot")
    finally:
        server.shutdown()


# --------------------------------------------------------------------------- Ziel-Erkennung
def test_detect_target_aus_ersten_worten():
    from koprotokoll.targets import detect_target
    segs = [{"start": 0.0, "text": "Kompass, ich brauche eine Übersicht über die offenen Aufgaben."},
            {"start": 5.0, "text": "Alles klar, ich schreibe mit."}]
    assert detect_target(segs, ["Kompass"]) == "Kompass"
    # Kleinschreibung und Doppelpunkt am Anfang zählen auch
    assert detect_target([{"start": 0.0, "text": "kompass: bitte mitschreiben"}], ["Kompass"]) == "Kompass"
    # erst nach dem Erkennungsfenster (> 20 s) wird es nicht als Ziel gewertet
    assert detect_target([{"start": 0.0, "text": "Hallo zusammen."},
                          {"start": 60.0, "text": "Zum Kompass: …"}], ["Kompass"]) is None
    # Wortbestandteil („Kompasses“) ist kein Ziel
    assert detect_target([{"start": 0.0, "text": "Der Kompasses zeigt nach Norden."}], ["Kompass"]) is None
    assert detect_target([], ["Kompass"]) is None
    assert detect_target(segs, []) is None


def test_load_targets(tmp_path):
    from koprotokoll.targets import TargetsError, load_targets
    assert load_targets(tmp_path) == ["Kompass"]
    (tmp_path / "targets.json").write_text('["Kompass", "Kanal"]', encoding="utf-8")
    assert load_targets(tmp_path) == ["Kompass", "Kanal"]
    (tmp_path / "targets.json").write_text('{"labels": []}', encoding="utf-8")
    with pytest.raises(TargetsError):
        load_targets(tmp_path)
