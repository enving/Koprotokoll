"""Browser-Anruf: /api/jarvis/call — Wortmeldung als WAV, Antwort als Ereignisstrom."""

import base64
from contextlib import closing
import io
import json
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from koprotokoll import jarvis
from koprotokoll.app import create_app
from koprotokoll.config import Settings
from koprotokoll.jarvis_call import (
    ACK_TEXT, CALL_HISTORY, MAX_AUDIO_BYTES, call_events, call_sentences, speech_text, validate_audio,
)
from koprotokoll.speech import Word
from koprotokoll.summarize import LLM
from test_koprotokoll import FakeTranscriber


def wav(rate=16000, seconds=1, channels=1, width=2):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(rate * seconds))
    return buf.getvalue()


def make_client(tmp_path, **settings):
    s = Settings(data_dir=tmp_path, jarvis_enabled=True,
                 jarvis_ref_audio=str(tmp_path / "stimme.wav"),
                 jarvis_answer_cmd="printf 'Hallo Welt. Fertig.'",
                 **settings)
    return TestClient(create_app(s, transcriber=FakeTranscriber(), llm=LLM(s), background=False))


def events(text):
    out = []
    for block in text.split("\n\n"):
        for line in block.strip().split("\n"):
            if line.startswith("data: "):
                out.append(json.loads(line[6:]))
    return out


# ------------------------------------------------------------------ Eingabeprüfung
def test_speech_text_strippt_markdown_fuer_die_stimme():
    assert speech_text("Es ist **15:35 Uhr** (siehe [Quelle](x)).") == "Es ist 15:35 Uhr siehe Quelle."
    assert speech_text("  a\n\n b  ") == "a b"


def test_vad_pause_darf_denkpausen_nicht_abschneiden():
    # 29.11.: Tristan wurde mitten im Satz abgeschnitten (Luft holen) — Pause bewusst großzügig,
    # aber nicht mehr 2,2 s (30.11.: addiert sich spürbar vor jeder Antwort).
    import koprotokoll
    js = (Path(koprotokoll.__file__).parent / "static" / "call.js").read_text()
    assert "endMs: 1500" in js


def test_barge_in_und_sofort_ack_im_client_verankert():
    # 29.11.: Unterbrechen während Antwort/Wartezeit funktionierte nicht — das finally in
    # answerTurn überschrieb den capture-State des Barge-in; außerdem gab es kein Lebenszeichen
    # vor der ersten Antwort (bis zu ~1 min Stille).
    import koprotokoll
    js = (Path(koprotokoll.__file__).parent / "static" / "call.js").read_text()
    assert 'state === "think"' in js      # Reden in der Wartephase startet sofort eine Aufnahme
    assert 'ev.type === "ack"' in js       # Ack-Event wird als Jarvis-Blase angezeigt
    assert 'state !== "capture"' in js or 'state === "think" || state === "speak"' in js  # finally überschreibt Barge-in nicht


def test_app_wechsel_laesst_gespraech_im_hintergrund_weiterlaufen():
    # 29.11.: Tristan will, dass das Gespräch beim App-Wechsel WEITERLÄUFT („im Hintergrund
    # weitermachen geht nicht“). visibilitychange darf nicht mehr auflegen, sondern nur den
    # Zustand markieren; beim Zurückkommen wird ein beendetes Mikrofon neu geholt (restartMic).
    import koprotokoll
    js = (Path(koprotokoll.__file__).parent / "static" / "call.js").read_text()
    assert 'document.addEventListener("visibilitychange"' in js
    assert 'window.addEventListener("pagehide"' in js
    assert "Im Hintergrund" in js                 # Zustand wird nur markiert
    assert "restartMic" in js                      # Mikrofon wird nach App-Wechsel neu geholt
    assert "readyState === \"ended\"" in js
    hidden_block = js.split("function onHidden()", 1)[1].split("document.addEventListener", 1)[0]
    assert "endCall()" not in hidden_block         # App-Wechsel legt NICHT auf


def test_anruf_nimmt_48khz_mit_fallback_und_sperrpause_zaehlt_nicht_als_satzende():
    # 30.11.: Transkription im Anruf schlechter als über den Kurzbefehl (zu niedrige Rate),
    # und bei gesperrtem iPhone (Mikrofon-Track stumm) darf die Stille die Wortmeldung nicht
    # abschneiden — sonst fehlen in der Transkription Teile.
    import koprotokoll
    js = (Path(koprotokoll.__file__).parent / "static" / "call.js").read_text()
    assert "sampleRate: 48000" in js          # Aufnahme mit 48 kHz, wenn das Gerät kann
    assert "OverconstrainedError" in js       # … sonst Fallback ohne sampleRate
    assert "function micSuspended()" in js    # stummer/endeichter Track = iOS-Sperre
    assert "if (micSuspended())" in js        # Sperrpause setzt die Stille-Uhr zurück


def test_anruf_hat_warteschlange_statt_abbruch_in_denkphase():
    # 30.11.: mehrere Wortmeldungen auf einmal — Reden in der Denkphase (think) wird nicht
    # mehr abgebrochen, sondern in die Warteschlange (pending/pump) gestellt; Barge-in
    # während der Wiedergabe (speak) bleibt Abbruch.
    import koprotokoll
    js = (Path(koprotokoll.__file__).parent / "static" / "call.js").read_text()
    assert "let pending = []" in js and "let turnBusy = false" in js
    assert "async function pump()" in js
    think_block = js.split('state === "think"', 1)[1].split('state === "speak"', 1)[0]
    assert "startCapture(now)" in think_block and "stopSpeaking" not in think_block
    speak_block = js.split('state === "speak"', 1)[1].split('state === "capture"', 1)[0]
    assert "stopSpeaking(true)" in speak_block  # Barge-in während der Wiedergabe bleibt
    assert "Warteschlange" in js                # Status zeigt die Warteschlange an
    assert "function vadStart()" in js          # 30.11. AirPods: Schwelle relativ zum Ruhepegel
    assert "noiseAvg" in js                     # sonst ging bei AirPods-Pegel kein POST mehr raus
    assert "noiseSuppression: false" in js      # WebKit-NS verdirbt AirPods-Aufnahmen (ASR-Murks)


def test_anruf_speichert_aufnahme_wav_und_loggt_format(tmp_path, monkeypatch, caplog):
    # 30.11.: Aufnahme wird lokal mitgespeichert und Format/Pegel geloggt — Diagnose, warum
    # die Anruf-Transkription (AirPods) schlechter ist als die Kurzbefehl-Aufnahme.
    import logging

    import koprotokoll.jarvis_call as jc
    monkeypatch.setattr(jc, "normalize_for_asr", lambda data, tmp: data)  # Bytes 1:1 speichern
    monkeypatch.setattr(jarvis, "tts_speech_stream",
                        lambda text, settings, out_path, append=False, on_chunk=None: out_path.write_bytes(b"x"))
    caplog.set_level(logging.INFO)
    with make_client(tmp_path) as client:
        client.post("/api/jarvis/call",
                    files={"file": ("meldung.wav", wav(), "audio/wav")}, data={"history": "[]"})
        saved, = client.get("/api/jarvis/calls").json()["calls"]
    wav_file = tmp_path / "jarvis" / "calls" / (saved["name"].rsplit(".", 1)[0] + ".wav")
    assert wav_file.exists() and wav_file.read_bytes() == wav()
    assert "Aufnahme 16000 Hz, 1 Kanal, 1.0 s" in caplog.text


def test_zwei_anrufe_gleichzeitig_laufen_parallel(tmp_path, monkeypatch):
    # Server-seitig: zwei Wortmeldungen gleichzeitig werden nebenläufig beantwortet
    # (sync-Generator im Threadpool), nicht hintereinander.
    import threading
    import time

    s = Settings(data_dir=tmp_path, jarvis_enabled=True, jarvis_ref_audio=str(tmp_path / "stimme.wav"),
                 jarvis_answer_cmd="", llm_enabled=True)

    def slow_chat(llm, system, user):
        time.sleep(0.8)
        yield "Fertig. "

    monkeypatch.setattr(jarvis, "chat_stream", slow_chat)
    monkeypatch.setattr(jarvis, "tts_speech_stream",
                        lambda text, settings, out_path, append=False, on_chunk=None: out_path.write_bytes(b"x"))
    monkeypatch.setattr("koprotokoll.jarvis_call.condition_wav", lambda _: None)
    llm = LLM(s)
    results = []

    def run():
        results.append(list(call_events(wav(), FakeTranscriber(), llm, [])))

    threads = [threading.Thread(target=run) for _ in range(2)]
    t0 = time.time()
    for t in threads: t.start()
    for t in threads: t.join()
    elapsed = time.time() - t0
    assert len(results) == 2
    assert all(any('"done"' in e for e in r) for r in results)
    assert elapsed < 1.5  # seriell wären es mindestens 1,6 s
    calls = list((tmp_path / "jarvis" / "calls").glob("*.json"))
    assert len(calls) == 2 and all(json.loads(c.read_text())["answer"] == "Fertig. " for c in calls)


def test_anruf_delegiert_auftraege_an_t3_threads(tmp_path, monkeypatch):
    # 30.11.: Aufträge aus der Wortmeldung werden als eigene T3-Threads gestartet; die
    # gesprochene Antwort bestätigt sofort (kein minutenlanges Warten), der Mitschnitt
    # vermerkt die Thread-IDs.
    from koprotokoll import jarvis_t3

    s = Settings(data_dir=tmp_path, jarvis_enabled=True, jarvis_ref_audio=str(tmp_path / "stimme.wav"),
                 jarvis_answer_cmd="", llm_enabled=True, jarvis_call_t3=True,
                 jarvis_workdir=str(tmp_path), jarvis_t3_bin="t3")
    monkeypatch.setattr(jarvis_t3, "route_turn",
                        lambda *args, **kwargs: jarvis_t3.TurnRoute(tasks=["Prüfe PR #65", "Installiere Plugin"]))
    monkeypatch.setattr(jarvis_t3, "collect_results", lambda settings: [])

    def fake_delegate(settings, tasks):
        return [{"id": f"tid-{i}", "title": t[:30], "task": t, "reported": False,
                 "status": "running", "result": ""} for i, t in enumerate(tasks)]

    monkeypatch.setattr(jarvis_t3, "delegate", fake_delegate)
    monkeypatch.setattr(jarvis, "tts_speech_stream",
                        lambda text, settings, out_path, append=False, on_chunk=None: out_path.write_bytes(b"x"))
    with TestClient(create_app(s, transcriber=FakeTranscriber(), llm=LLM(s), background=False)) as client:
        r = client.post("/api/jarvis/call",
                        files={"file": ("meldung.wav", wav(), "audio/wav")}, data={"history": "[]"})
        saved, = client.get("/api/jarvis/calls").json()["calls"]
        detail = client.get(f"/api/jarvis/calls/{saved['name']}").json()
    ev = events(r.text)
    texts = "".join(e.get("text", "") for e in ev)
    assert "2 Aufträge" in texts and "T3" in texts
    assert ev[-1]["type"] == "done"
    assert detail["t3"][0]["id"] == "tid-0" and detail["t3"][1]["id"] == "tid-1"


def test_anruf_reicht_t3_ergebnisse_in_den_kontext_und_antwortet_normal(tmp_path, monkeypatch):
    # Keine neuen Aufträge → normaler LLM-Pfad, aber fertige T3-Ergebnisse hängen am Kontext.
    from koprotokoll import jarvis_t3

    s = Settings(data_dir=tmp_path, jarvis_enabled=True, jarvis_ref_audio=str(tmp_path / "stimme.wav"),
                 jarvis_answer_cmd="", llm_enabled=True, jarvis_call_t3=True,
                 jarvis_workdir=str(tmp_path), jarvis_t3_bin="t3")
    monkeypatch.setattr(jarvis_t3, "route_turn", lambda *args, **kwargs: jarvis_t3.TurnRoute())
    monkeypatch.setattr(jarvis_t3, "collect_results",
                        lambda settings: [{"title": "PR-Check", "result": "CI ist grün."}])
    seen = []

    def fake_chat(llm, system, user):
        seen.append(user)
        yield "Alles erledigt. "

    monkeypatch.setattr(jarvis, "chat_stream", fake_chat)
    monkeypatch.setattr(jarvis, "tts_speech_stream",
                        lambda text, settings, out_path, append=False, on_chunk=None: out_path.write_bytes(b"x"))
    monkeypatch.setattr("koprotokoll.jarvis_call.condition_wav", lambda _: None)
    with TestClient(create_app(s, transcriber=FakeTranscriber(), llm=LLM(s), background=False)) as client:
        r = client.post("/api/jarvis/call",
                        files={"file": ("meldung.wav", wav(), "audio/wav")}, data={"history": "[]"})
    assert events(r.text)[-1]["type"] == "done"
    assert "CI ist grün." in seen[0]  # T3-Ergebnis landet im Prompt


def test_anruf_nimmt_verlauf_aus_mitschnitten_wenn_client_keinen_sendet(tmp_path, monkeypatch):
    # 30.11.: Tristan spricht durchgehend — nach Seiten-Reload (history="[]") soll der Verlauf
    # aus den gespeicherten Mitschnitten kommen, nicht „neue Unterhaltung ohne Kontext“.
    s = Settings(data_dir=tmp_path, jarvis_enabled=True, jarvis_ref_audio=str(tmp_path / "stimme.wav"),
                 jarvis_answer_cmd="cat", llm_enabled=True)
    calls_dir = tmp_path / "jarvis" / "calls"
    calls_dir.mkdir(parents=True)
    (calls_dir / "20261130-140000-abc.json").write_text(json.dumps(
        {"ts": 1, "session": "runde", "question": "Wie ist der Stand bei PR 65?", "answer": "CI ist grün."}), encoding="utf-8")
    monkeypatch.setattr(jarvis, "tts_speech_stream",
                        lambda text, settings, out_path, append=False, on_chunk=None: out_path.write_bytes(b"x"))
    with TestClient(create_app(s, transcriber=FakeTranscriber(), llm=LLM(s), background=False)) as client:
        r = client.post("/api/jarvis/call",
                        files={"file": ("meldung.wav", wav(), "audio/wav")}, data={"history": "[]", "session": "runde"})
    texts = "".join(e.get("text", "") for e in events(r.text))
    assert "Wie ist der Stand bei PR 65?" in texts and "CI ist grün." in texts  # alter Verlauf im Prompt


def test_speech_text_liest_bindestriche_nicht_als_minus():
    # 30.11.: „folge-30-datenschutz-betriebsrat“ wurde vorgelesen als „folge minus 30 …“.
    assert "-" not in speech_text("folge-30-datenschutz-betriebsrat, seit 33 Tagen offen")
    assert "folge 30 datenschutz betriebsrat" in speech_text("folge-30-datenschutz-betriebsrat")


def test_normalize_for_asr_faellt_auf_original_zurueck(tmp_path, monkeypatch):
    import koprotokoll.jarvis_call as jc

    def kaputt(*a, **k):
        raise OSError("ffmpeg weg")

    monkeypatch.setattr(jc.subprocess, "run", kaputt)
    assert jc.normalize_for_asr(b"RIFF-original", tmp_path) == b"RIFF-original"


def test_referenzstimmen_umfassen_airpods_referenz(tmp_path):
    import koprotokoll.jarvis_call as jc

    (tmp_path / "jarvis-stimme-airpods.wav").write_bytes(b"RIFF")
    s = Settings(data_dir=tmp_path, jarvis_ref_audio=str(tmp_path / "stimme.wav"))
    refs = jc.reference_voices(s)
    assert refs == [tmp_path / "stimme.wav", tmp_path / "jarvis-stimme-airpods.wav"]


def test_anruf_speakercheck_weist_fremde_stimme_ab(tmp_path, monkeypatch):
    # 30.11.: nur Tristans Stimme darf Anweisungen geben. Unter Schwellenwert: keine
    # Antwort, kein Delegieren, Mitschnitt mit speaker_ok=false.
    import koprotokoll.jarvis_call as jc

    monkeypatch.setattr(jc, "speaker_score", lambda settings, data: 0.05)
    monkeypatch.setattr(jarvis, "tts_speech_stream",
                        lambda text, settings, out_path, append=False, on_chunk=None: out_path.write_bytes(b"x"))
    with make_client(tmp_path) as client:
        r = client.post("/api/jarvis/call",
                        files={"file": ("meldung.wav", wav(), "audio/wav")}, data={"history": "[]"})
        saved, = client.get("/api/jarvis/calls").json()["calls"]
        detail = client.get(f"/api/jarvis/calls/{saved['name']}").json()
    ev = events(r.text)
    assert ev[-1]["type"] == "error" and "Stimme" in ev[-1]["message"]
    assert detail["speaker_ok"] is False and detail["speaker_score"] == 0.05
    assert detail["answer"] == ""


def test_anruf_speakercheck_laesst_eigene_stimme_durch(tmp_path, monkeypatch):
    import koprotokoll.jarvis_call as jc

    monkeypatch.setattr(jc, "speaker_score", lambda settings, data: 0.8)
    monkeypatch.setattr(jarvis, "tts_speech_stream",
                        lambda text, settings, out_path, append=False, on_chunk=None: out_path.write_bytes(b"x"))
    with make_client(tmp_path) as client:
        r = client.post("/api/jarvis/call",
                        files={"file": ("meldung.wav", wav(), "audio/wav")}, data={"history": "[]"})
        saved, = client.get("/api/jarvis/calls").json()["calls"]
        detail = client.get(f"/api/jarvis/calls/{saved['name']}").json()
    assert events(r.text)[-1]["type"] == "done"
    assert detail["speaker_ok"] is True


def test_anrufverlauf_nur_innerhalb_sitzung(tmp_path):
    # 30.11.: neues Gespräch startet frisch — alte Mitschnitte anderer Sitzungen nicht mischen.
    import koprotokoll.jarvis_call as jc

    calls_dir = tmp_path / "jarvis" / "calls"
    calls_dir.mkdir(parents=True)
    (calls_dir / "a.json").write_text(json.dumps(
        {"ts": 1, "question": "Alte Frage", "answer": "Alte Antwort", "session": "s-alt"}))
    (calls_dir / "b.json").write_text(json.dumps(
        {"ts": 2, "question": "Neue Frage", "answer": "Neue Antwort", "session": "s-neu"}))
    s = Settings(data_dir=tmp_path)
    (calls_dir / "c.json").write_text(json.dumps({"question": "Ohne Sitzung", "answer": "Alt"}))
    hist = jc.recent_call_history(s, "s-neu")
    assert [h.question for h in hist] == ["Neue Frage"]
    assert jc.recent_call_history(s, "") == []


def test_anruf_client_sendet_session_und_barge_in_raeumt_warteschlange():
    import koprotokoll
    js = (Path(koprotokoll.__file__).parent / "static" / "call.js").read_text()
    assert 'form.append("session"' in js               # Sitzung wird mitgeschickt
    assert "koprotokoll_call_session" in js            # nach Reload wiederhergestellt
    stop_block = js.split("function stopSpeaking(", 1)[1].split("}", 1)[0]
    assert "pending = []" in stop_block                # Unterbrechen stoppt auch die Warteschlange


def test_anruf_systemprompt_verbietet_sarkasmus(tmp_path, monkeypatch):
    # 30.11.: Tristan fand Antworten teils sarkastisch („Das war ein Scherz, oder?“) —
    # der Anruf-Systemprompt muss Freundlichkeit festschreiben.
    s = Settings(data_dir=tmp_path, jarvis_enabled=True, jarvis_ref_audio=str(tmp_path / "stimme.wav"),
                 jarvis_answer_cmd="", llm_enabled=True)
    seen = {}

    def fake_chat(llm, system, user):
        seen["system"] = system
        yield "Alles klar. "

    monkeypatch.setattr(jarvis, "chat_stream", fake_chat)
    list(call_sentences(LLM(s), "Hallo"))
    assert "nie sarkastisch" in seen["system"] and "freundlich" in seen["system"]
    # 30.11.: keine "ich höre dich"-Floskeln, kein ungefragter Kompass-Stand in jeder Antwort
    assert "keine Floskeln" in seen["system"] and "nur, wenn Tristan danach fragt" in seen["system"]


def test_condition_wav_macht_leise_stimme_lauter(tmp_path):
    """Voxtral liefert ~-26 LUFS — fürs Telefon auf -14 LUFS normalisieren (gemessen 29.11.)."""
    import numpy as np
    import soundfile as sf
    from koprotokoll.jarvis_call import condition_wav
    p = tmp_path / "leise.wav"
    t = np.arange(24000) / 24000
    sf.write(p, (0.02 * np.sin(2 * np.pi * 220 * t)).astype(np.float32), 24000)
    before = float(np.abs(sf.read(p, dtype="float32")[0]).max())
    condition_wav(p)
    data, rate = sf.read(p, dtype="float32")
    after = float(np.abs(data).max())
    assert rate == 24000 and after > before * 4  # deutlich lauter, valides 24-kHz-WAV


def test_condition_wav_laesst_kaputten_input_liegen(tmp_path):
    from koprotokoll.jarvis_call import condition_wav
    p = tmp_path / "kaputt.wav"
    p.write_bytes(b"kein wav")
    condition_wav(p)  # darf nicht werfen
    assert p.read_bytes() == b"kein wav"  # Original bleibt liegen


def test_llm_pfad_bekommt_sprechhinweis_ohne_arbeitszugriff(tmp_path, monkeypatch):
    captured = {}

    def fake_chat(llm, system, user):
        captured["system"] = system
        captured["user"] = user
        yield "Alles klar. "

    monkeypatch.setattr(jarvis, "chat_stream", fake_chat)
    s = Settings(data_dir=tmp_path, jarvis_enabled=True, llm_enabled=True,
                 jarvis_workdir=str(tmp_path))
    assert list(call_sentences(LLM(s), "Frage?")) == ["Alles klar. "]
    assert "live mit Tristan am Telefon" in captured["system"]
    assert "keine Werkzeuge" in captured["system"]
    assert str(tmp_path) not in captured["system"] + captured["user"]


def test_validate_audio_nimmt_kurze_mono_aufnahmen():
    validate_audio(wav())
    validate_audio(wav(rate=48000, seconds=0.2))
    validate_audio(wav(seconds=30))  # Obergrenze aus der Fehlermeldung


@pytest.mark.parametrize("data,match", [
    (b"kein wav", "Mono-WAV"),
    (wav(channels=2), "Mono-WAV"),
    (wav(width=1), "Mono-WAV"),
    (wav(rate=4000), "Mono-WAV"),
    (wav(seconds=31), "Mono-WAV"),
    (wav(rate=16000, seconds=0), "Mono-WAV"),
])
def test_validate_audio_lehnt_ungueltige_aufnahmen_ab(data, match):
    with pytest.raises(ValueError, match=match):
        validate_audio(data)


def test_verlauf_maximal_sechs_wortmeldungen():
    turn = {"question": "Frage?", "answer": "Antwort."}
    CALL_HISTORY.validate_json(json.dumps([turn] * 6))
    with pytest.raises(Exception):
        CALL_HISTORY.validate_json(json.dumps([turn] * 7))
    with pytest.raises(Exception):
        CALL_HISTORY.validate_json(json.dumps([{"question": "", "answer": "x"}]))


# ------------------------------------------------------------------ Bereitschaft
def test_status_meldet_anrufmodus(tmp_path):
    client = make_client(tmp_path)
    assert client.get("/api/status").json()["jarvis_call"] is True


def test_bereitschaft_ohne_stimme_und_antwortwerk(tmp_path):
    s = Settings(data_dir=tmp_path, jarvis_enabled=False)
    client = TestClient(create_app(s, transcriber=FakeTranscriber(), llm=LLM(s), background=False))
    r = client.get("/api/jarvis/call")
    assert r.status_code == 503 and "deaktiviert" in r.json()["detail"]


def test_bereitschaft_ohne_stimme(tmp_path):
    s = Settings(data_dir=tmp_path, jarvis_enabled=True, jarvis_answer_cmd="printf 'ok.'")
    client = TestClient(create_app(s, transcriber=FakeTranscriber(), llm=LLM(s), background=False))
    r = client.get("/api/jarvis/call")
    assert r.status_code == 503 and "Stimme" in r.json()["detail"]


def test_bereitschaft_mit_konfiguration(tmp_path):
    client = make_client(tmp_path)
    assert client.get("/api/jarvis/call").json() == {"ready": True}


@pytest.mark.parametrize(("override", "expected"), [
    (None, "Meeting."),
    ("", "Sprachmodell."),
    ("printf 'Anruf.'", "Anruf."),
])
def test_antwortkommando_laesst_sich_je_anruf_konfigurieren(
    tmp_path, monkeypatch, override, expected,
):
    if override is None:
        monkeypatch.delenv("KOPROTOKOLL_JARVIS_CALL_ANSWER_CMD", raising=False)
    else:
        monkeypatch.setenv("KOPROTOKOLL_JARVIS_CALL_ANSWER_CMD", override)
    monkeypatch.setattr(jarvis, "chat_stream", lambda *args: iter(["Sprachmodell."]))
    monkeypatch.setattr(jarvis, "tts_speech_stream",
                        lambda text, settings, path: path.write_bytes(b"audio"))
    monkeypatch.setattr("koprotokoll.jarvis_call.condition_wav", lambda path: None)
    s = Settings(data_dir=tmp_path, jarvis_enabled=True, llm_enabled=True,
                 jarvis_ref_audio=str(tmp_path / "stimme.wav"),
                 jarvis_answer_cmd="printf 'Meeting.'")
    with TestClient(create_app(s, transcriber=FakeTranscriber(), llm=LLM(s), background=False)) as client:
        response = client.post("/api/jarvis/call", files={"file": ("meldung.wav", wav(), "audio/wav")})
        assert [e["text"] for e in events(response.text) if e["type"] == "text"] == [expected]
        assert client.get("/api/jarvis/config").json()["answer_cmd_set"] is (override != "")
    assert s.jarvis_answer_cmd == "printf 'Meeting.'"


def test_anruf_ohne_antwortwerk_meldet_nicht_bereit(tmp_path, monkeypatch):
    monkeypatch.setenv("KOPROTOKOLL_JARVIS_CALL_ANSWER_CMD", "")
    with make_client(tmp_path, llm_enabled=False) as client:
        response = client.get("/api/jarvis/call")
    assert response.status_code == 503 and "Antwort-Konfiguration" in response.json()["detail"]


# ------------------------------------------------------------------ Antwortstrom
def test_wortmeldung_liefert_frage_saetze_und_audio(tmp_path, monkeypatch):
    def fake_tts(text, settings, out_path, append=False, on_chunk=None):
        out_path.write_bytes(("AUDIO:" + text).encode())
        return out_path

    monkeypatch.setattr(jarvis, "tts_speech_stream", fake_tts)
    with make_client(tmp_path) as client:
        r = client.post("/api/jarvis/call",
                        files={"file": ("meldung.wav", wav(), "audio/wav")},
                        data={"history": "[]"})
    assert r.status_code == 200
    ev = events(r.text)
    assert ev[0]["type"] == "question" and "Guten Morgen" in ev[0]["text"]
    # Schnelle Antwort: kein Ack dazwischen — der Ack kommt nur, wenn die Antwort länger
    # dauert (30.11.: vorher lief er vor JEDER Wortmeldung).
    assert [e["type"] for e in ev] == ["question", "text", "audio", "text", "audio", "done"]
    assert ev[1]["text"] == "Hallo Welt. "
    assert base64.b64decode(ev[2]["b64"]) == b"AUDIO:Hallo Welt."  # TTS bekommt speech_text (ohne Leerzeichen am Ende)
    assert ev[3]["text"] == "Fertig."


def test_ack_kommt_erst_wenn_die_antwort_laenger_dauert(tmp_path, monkeypatch):
    # 30.11.: Antwort startet sofort im Hintergrund; das Lebenszeichen („Einen Moment …“) wird
    # erst nach KOPROTOKOLL_JARVIS_ACK_DELAY nachgereicht, wenn bis dahin kein Satz da ist.
    import time as time_mod

    def slow_answer(*args, **kwargs):
        time_mod.sleep(0.4)
        return "Langsame Antwort. Fertig."

    monkeypatch.setattr(jarvis, "command_answer", slow_answer)

    def fake_tts(text, settings, out_path, append=False, on_chunk=None):
        out_path.write_bytes(("AUDIO:" + text).encode())
        return out_path

    monkeypatch.setattr(jarvis, "tts_speech_stream", fake_tts)
    with make_client(tmp_path, jarvis_ack_delay=0.05) as client:
        r = client.post("/api/jarvis/call",
                        files={"file": ("meldung.wav", wav(), "audio/wav")},
                        data={"history": "[]"})
    ev = events(r.text)
    assert [e["type"] for e in ev] == ["question", "ack", "audio", "text", "audio", "text", "audio", "done"]
    assert ev[1]["text"] == ACK_TEXT
    assert base64.b64decode(ev[2]["b64"]) == ("AUDIO:" + ACK_TEXT).encode()
    assert ev[3]["text"] == "Langsame Antwort. "


def test_ack_schwelle_ueber_env_konfigurierbar(tmp_path, monkeypatch):
    monkeypatch.setenv("KOPROTOKOLL_JARVIS_ACK_DELAY", "2.5")
    s = Settings(data_dir=tmp_path)
    assert s.jarvis_ack_delay == 2.5
    monkeypatch.setenv("KOPROTOKOLL_JARVIS_ACK_DELAY", "-3")
    assert Settings(data_dir=tmp_path).jarvis_ack_delay == 0.0  # nie negativ


def test_verlauf_geht_in_die_frage_ein(tmp_path, monkeypatch):
    # „cat“ gibt die übergebene Nachricht zurück: so ist der Verlauf in der Antwort sichtbar.
    s = Settings(data_dir=tmp_path, jarvis_enabled=True,
                 jarvis_ref_audio=str(tmp_path / "stimme.wav"),
                 jarvis_answer_cmd="cat")
    monkeypatch.setattr(jarvis, "tts_speech_stream",
                        lambda text, settings, out_path, append=False, on_chunk=None: out_path.write_bytes(b"x"))
    with TestClient(create_app(s, transcriber=FakeTranscriber(), llm=LLM(s), background=False)) as client:
        r = client.post("/api/jarvis/call",
                        files={"file": ("meldung.wav", wav(), "audio/wav")},
                        data={"history": json.dumps([{"question": "Wie wird das Wetter?",
                                                      "answer": "Sonnig."}])})
    ev = events(r.text)
    texts = "".join(e.get("text", "") for e in ev)
    assert "Du: Wie wird das Wetter?" in texts
    assert "Jarvis: Sonnig." in texts
    assert "Aktuelle Frage:" in texts


def test_sprachausfall_laesst_textantwort_lesbar(tmp_path, monkeypatch):
    def kaputt_tts(text, settings, out_path, append=False, on_chunk=None):
        raise RuntimeError("TTS weg")

    monkeypatch.setattr(jarvis, "tts_speech_stream", kaputt_tts)
    with make_client(tmp_path) as client:
        r = client.post("/api/jarvis/call",
                        files={"file": ("meldung.wav", wav(), "audio/wav")},
                        data={"history": "[]"})
    ev = events(r.text)
    # Nach dem ersten Sprachfehler folgen weitere Sätze ohne erneute Warnung.
    # Schnelle Antwort, also kein Ack; bei kaputtem TTS käme er als Text-Event trotzdem.
    assert [e["type"] for e in ev] == ["question", "text", "warning", "text", "done"]
    assert ev[3]["text"] == "Fertig."
    assert "nicht erreichbar" in ev[2]["message"]


def test_unerwarteter_fehler_nennt_keine_details(tmp_path, monkeypatch):
    monkeypatch.setattr("koprotokoll.jarvis_call.transcribe_upload",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("passwort123")))
    with make_client(tmp_path) as client:
        r = client.post("/api/jarvis/call",
                        files={"file": ("meldung.wav", wav(), "audio/wav")},
                        data={"history": "[]"})
    assert r.status_code == 200
    ev = events(r.text)
    assert ev[-1]["type"] == "error"
    assert "passwort123" not in r.text


# ------------------------------------------------------------------ Fehlerwege
def test_ungueltiger_verlauf_wird_abgelehnt(tmp_path):
    with make_client(tmp_path) as client:
        r = client.post("/api/jarvis/call",
                        files={"file": ("meldung.wav", wav(), "audio/wav")},
                        data={"history": "nonsense"})
    assert r.status_code == 400


def test_kein_wav_wird_abgelehnt(tmp_path):
    with make_client(tmp_path) as client:
        r = client.post("/api/jarvis/call",
                        files={"file": ("meldung.bin", b"murks", "application/octet-stream")},
                        data={"history": "[]"})
    assert r.status_code == 400 and "Mono-WAV" in r.json()["detail"]


def test_zu_grosse_aufnahme_wird_abgelehnt(tmp_path):
    with make_client(tmp_path) as client:
        r = client.post("/api/jarvis/call",
                        files={"file": ("meldung.wav", b"x" * (MAX_AUDIO_BYTES + 1), "audio/wav")},
                        data={"history": "[]"})
    assert r.status_code == 413


# ------------------------------------------------------------------ Kontext, workdir, Persistenz
def test_anruf_nimmt_kontext_und_speichert_die_wortmeldung(tmp_path, monkeypatch):
    # „cat“ echoed die Nachricht: Kontext-Kommando und workdir müssen darin landen.
    s = Settings(data_dir=tmp_path, jarvis_enabled=True, jarvis_ref_audio=str(tmp_path / "stimme.wav"),
                 jarvis_answer_cmd="cat", jarvis_context_cmd="printf 'KONTEXT123'",
                 jarvis_workdir=str(tmp_path))
    monkeypatch.setattr(jarvis, "tts_speech_stream",
                        lambda text, settings, out_path, append=False, on_chunk=None: out_path.write_bytes(b"x"))
    with TestClient(create_app(s, transcriber=FakeTranscriber(), llm=LLM(s), background=False)) as client:
        r = client.post("/api/jarvis/call",
                        files={"file": ("meldung.wav", wav(), "audio/wav")},
                        data={"history": "[]"})
        assert r.status_code == 200
        texts = "".join(e.get("text", "") for e in events(r.text))
        assert "KONTEXT123" in texts  # Kontext-Kommando landet im Prompt
        # Persistenz: eine JSON-Datei unter data/jarvis/calls/
        calls = list((tmp_path / "jarvis" / "calls").glob("*.json"))
        assert len(calls) == 1
        record = json.loads(calls[0].read_text())
        assert record["question"].startswith("Guten Morgen")
        assert "KONTEXT123" in record["answer"]
        assert "live mit Tristan am Telefon" in record["answer"]  # Spoken-Style-Hinweis in der Nachricht
        # API: Liste und Detail
        listing = client.get("/api/jarvis/calls").json()["calls"]
        assert len(listing) == 1 and listing[0]["name"] == calls[0].name
        detail = client.get(f"/api/jarvis/calls/{calls[0].name}").json()
        assert detail["answer"] == record["answer"]
        assert client.get("/api/jarvis/calls/..%2Fsettings.json").status_code in (400, 404)


def test_anruf_ohne_kontext_und_ohne_gespeicherte_datei_bei_fehler(tmp_path, monkeypatch):
    monkeypatch.setattr("koprotokoll.jarvis_call.transcribe_upload",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("kaputt")))
    with make_client(tmp_path) as client:
        client.post("/api/jarvis/call", files={"file": ("m.wav", wav(), "audio/wav")}, data={"history": "[]"})
    assert not (tmp_path / "jarvis" / "calls").exists() or not list((tmp_path / "jarvis" / "calls").glob("*.json"))


def test_transkript_bleibt_beim_abbruch_ohne_antwort_abrufbar(tmp_path):
    with make_client(tmp_path) as client:
        llm = LLM(client.app.state.settings)
        with closing(call_events(wav(), FakeTranscriber(), llm, [])) as stream:
            question = events(next(stream))[0]["text"]
        saved, = client.get("/api/jarvis/calls").json()["calls"]
        assert saved["question"] == question
        assert saved["answer"] == ""


def test_client_abbruch_wird_geloggt_und_im_mitschnitt_markiert(tmp_path, monkeypatch, caplog):
    # Leeres Antwort-Kommando → LLM-Pfad; Generator wird nach dem ersten Antwort-Satz
    # geschlossen (clientseitiger Abbruch): Log-Eintrag + markierter Mitschnitt mit Teilantwort.
    s = Settings(data_dir=tmp_path, jarvis_enabled=True, jarvis_ref_audio=str(tmp_path / "stimme.wav"),
                 jarvis_answer_cmd="", llm_enabled=True)

    def fake_chat(llm, system, user):
        yield "Erster Satz. "
        yield "Zweiter Satz. "

    def fake_tts(text, settings, out_path, append=False, on_chunk=None):
        out_path.write_bytes(b"audio")

    monkeypatch.setattr(jarvis, "chat_stream", fake_chat)
    monkeypatch.setattr(jarvis, "tts_speech_stream", fake_tts)
    monkeypatch.setattr("koprotokoll.jarvis_call.condition_wav", lambda _: None)
    caplog.set_level("INFO")
    with TestClient(create_app(s, transcriber=FakeTranscriber(), llm=LLM(s), background=False)) as client:
        llm = LLM(client.app.state.settings)
        with closing(call_events(wav(), FakeTranscriber(), llm, [])) as stream:
            for raw in stream:
                if events(raw)[0]["type"] == "text":
                    break
            stream.close()  # GeneratorExit am Yield, wie bei clientseitigem SSE-Abbruch
        saved, = client.get("/api/jarvis/calls").json()["calls"]
        detail = client.get(f"/api/jarvis/calls/{saved['name']}").json()
    assert detail["answer"] == "Erster Satz. "
    assert detail["abgebrochen"] is True
    assert "clientseitig abgebrochen" in caplog.text


def test_leere_llm_antwort_wird_geloggt(tmp_path, monkeypatch, caplog):
    s = Settings(data_dir=tmp_path, jarvis_enabled=True, jarvis_ref_audio=str(tmp_path / "stimme.wav"),
                 jarvis_answer_cmd="", llm_enabled=True)
    def leerer_chat(llm, system, user):
        yield from ()

    monkeypatch.setattr(jarvis, "chat_stream", leerer_chat)
    monkeypatch.setattr(jarvis, "tts_speech_stream",
                        lambda text, settings, out_path, append=False, on_chunk=None: out_path.write_bytes(b"x"))
    with TestClient(create_app(s, transcriber=FakeTranscriber(), llm=LLM(s), background=False)) as client:
        r = client.post("/api/jarvis/call",
                        files={"file": ("meldung.wav", wav(), "audio/wav")},
                        data={"history": "[]"})
        saved, = client.get("/api/jarvis/calls").json()["calls"]
    ev = events(r.text)
    assert ev[-1]["type"] == "error"
    assert saved["answer"] == ""
    assert "leere Antwort" in caplog.text


def test_fehlgeschlagenes_antwortkommando_wird_angesagt_und_protokolliert(
    tmp_path, monkeypatch, caplog,
):
    import shlex
    import sys

    s = Settings(data_dir=tmp_path, jarvis_enabled=True, jarvis_ref_audio=str(tmp_path / "stimme.wav"),
                 jarvis_answer_cmd=f"{shlex.quote(sys.executable)} -c 'raise SystemExit(9)'",
                 jarvis_workdir=str(tmp_path), llm_enabled=True)
    prompts = []

    def fake_chat(llm, system, user):
        prompts.append((system, user))
        yield "Hier ist die Auskunft."

    def fake_tts(text, settings, out_path):
        out_path.write_bytes(text.encode())

    monkeypatch.setattr(jarvis, "chat_stream", fake_chat)
    monkeypatch.setattr(jarvis, "tts_speech_stream", fake_tts)
    monkeypatch.setattr("koprotokoll.jarvis_call.condition_wav", lambda _: None)
    with TestClient(create_app(s, transcriber=FakeTranscriber(), llm=LLM(s), background=False)) as client:
        response = client.post("/api/jarvis/call",
                               files={"file": ("meldung.wav", wav(), "audio/wav")})
        call, = client.get("/api/jarvis/calls").json()["calls"]
    stream = events(response.text)
    assert stream[-1]["type"] == "done"
    assert len([e for e in stream if e["type"] == "text"]) == 2
    warning, answer = (e["text"] for e in stream if e["type"] == "text")
    assert "keine Rückmeldung" in warning
    assert answer == "Hier ist die Auskunft."
    assert any(e["type"] == "audio" and base64.b64decode(e["b64"]).decode() == warning.strip()
               for e in stream)
    assert call["answer"] == warning + answer
    assert "Exit-Code 9" in caplog.text
    system, user = prompts[0]
    assert "keine Werkzeuge" in system
    assert str(tmp_path) not in user


def test_jarvis_config_und_settings_workdir(tmp_path):
    with make_client(tmp_path, jarvis_workdir=str(tmp_path)) as client:
        cfg = client.get("/api/jarvis/config").json()
        assert cfg["workdir"] == str(tmp_path)
        assert cfg["voice"]["type"] == "ref_audio" and cfg["voice"]["file"].endswith("stimme.wav")
        # ungültiger Pfad wird abgelehnt
        r = client.post("/api/jarvis/settings", json={"workdir": "/gibt/es/nicht-xyz"})
        assert r.status_code == 400
        # gültiger Pfad wird gespeichert und live übernommen
        other = tmp_path / "repo"
        other.mkdir()
        assert client.post("/api/jarvis/settings", json={"workdir": str(other)}).json() == {"workdir": str(other)}
        assert client.get("/api/jarvis/config").json()["workdir"] == str(other)
    # Persistenz: neue Settings-Instanz liest data/jarvis/settings.json (Env nicht gesetzt)
    monkeypatch_env = Settings(data_dir=tmp_path)
    assert monkeypatch_env.jarvis_workdir == str(other)


def test_jarvis_settings_leer_leert_workdir(tmp_path):
    with make_client(tmp_path, jarvis_workdir=str(tmp_path)) as client:
        assert client.post("/api/jarvis/settings", json={"workdir": "  "}).json() == {"workdir": ""}
        assert client.get("/api/jarvis/config").json()["workdir"] == ""


# ------------------------------------------------------------------ Transkriptionssprache im Anruf
class RecordingTranscriber(FakeTranscriber):
    asr_info = {"model": "fake", "model_path": "/fake", "quantization": None}


def test_anruf_nutzt_deutsch_wenn_asr_auto(monkeypatch, tmp_path):
    """Auto-Modus (Parakeet v3) transkribierte Deutsch teils als Englisch — der Anruf erzwingt de."""
    from koprotokoll import app as app_mod
    modes = []

    def recording_create(settings, mode=None):
        modes.append(mode)
        return RecordingTranscriber()

    monkeypatch.setattr(app_mod, "create_transcriber", recording_create)
    monkeypatch.setattr(jarvis, "tts_speech_stream",
                        lambda text, settings, out_path, append=False, on_chunk=None: out_path.write_bytes(b"x"))
    s = Settings(data_dir=tmp_path, jarvis_enabled=True, jarvis_ref_audio=str(tmp_path / "s.wav"),
                 jarvis_answer_cmd="printf 'ok.'", asr_language="auto")
    with TestClient(create_app(s, background=False)) as client:
        r = client.post("/api/jarvis/call",
                        files={"file": ("m.wav", wav(), "audio/wav")}, data={"history": "[]"})
    assert r.status_code == 200
    assert "de" in modes  # Primeline (de) statt v3-auto fürs Gespräch


def test_anruf_respektiert_explizite_asr_sprache(monkeypatch, tmp_path):
    from koprotokoll import app as app_mod
    modes = []

    def recording_create(settings, mode=None):
        modes.append(mode)
        return RecordingTranscriber()

    monkeypatch.setattr(app_mod, "create_transcriber", recording_create)
    monkeypatch.setattr(jarvis, "tts_speech_stream",
                        lambda text, settings, out_path, append=False, on_chunk=None: out_path.write_bytes(b"x"))
    s = Settings(data_dir=tmp_path, jarvis_enabled=True, jarvis_ref_audio=str(tmp_path / "s.wav"),
                 jarvis_answer_cmd="printf 'ok.'", asr_language="en")
    with TestClient(create_app(s, background=False)) as client:
        client.post("/api/jarvis/call",
                    files={"file": ("m.wav", wav(), "audio/wav")}, data={"history": "[]"})
    assert "en" in modes and "de" not in modes


@pytest.mark.parametrize(("attempts", "expected"), [
    ([[], ["Erholt."]], ["Erholt."]),
    ([["Sofort."]], ["Sofort."]),
    ([["  "], []], []),
])
def test_llm_wiederholt_nur_leeren_stream(tmp_path, monkeypatch, attempts, expected):
    s = Settings(data_dir=tmp_path, jarvis_answer_cmd="fehler", llm_enabled=True)
    starts = []
    def command(*args, **kwargs):
        starts.append(1)
        return ""
    streams = iter(attempts)
    monkeypatch.setattr(jarvis, "command_answer", command)
    monkeypatch.setattr(jarvis, "chat_stream", lambda *args: (part for part in next(streams)))
    sentences = list(call_sentences(LLM(s), "Frage"))
    assert sentences == (["Der Arbeitsassistent hat keine Rückmeldung geliefert. "] + expected if expected else [])
    assert starts == [1]
    assert list(streams) == []

@pytest.mark.parametrize("needs_context", [True, False])
def test_anruf_laesst_wissensstand_bei_alltagsfragen_weg(tmp_path, monkeypatch, needs_context):
    settings = Settings(data_dir=tmp_path, jarvis_answer_cmd="", jarvis_context_cmd="quelle",
                        llm_enabled=True)
    prompts = []
    retrievals = []
    def context(*args):
        retrievals.append(1)
        return "Werkstattnotiz"
    def answer(llm, system, user):
        prompts.append(user)
        yield "Antwort."
    monkeypatch.setattr(LLM, "chat", lambda *args, **kwargs: json.dumps({"needs_context": needs_context}))
    monkeypatch.setattr(jarvis, "build_context", context)
    monkeypatch.setattr(jarvis, "chat_stream", answer)
    monkeypatch.setattr(jarvis, "tts_speech_stream", lambda text, settings, path: path.write_bytes(b"x"))
    result = list(call_events(wav(), FakeTranscriber(), LLM(settings), []))
    assert '"done"' in result[-1]
    assert retrievals == ([1] if needs_context else [])
    assert ("Werkstattnotiz" in prompts[0]) == needs_context

@pytest.mark.parametrize(("decision", "mode", "expected"), [
    ({"reply": "Gerne."}, "short_reply", "Gerne."),
    ({"clarification": "Welche Datei meinst du?", "tasks": ["Entferne die Datei."]},
     "clarify", "Welche Datei meinst du?"),
])
def test_kurze_antwort_und_rueckfrage_brauchen_nur_einen_modellaufruf(
    tmp_path, monkeypatch, decision, mode, expected,
):
    from koprotokoll import jarvis_t3

    s = Settings(data_dir=tmp_path, jarvis_call_t3=True, jarvis_answer_cmd="", llm_enabled=True)
    requests = []
    def classify(*args, **kwargs):
        requests.append(1)
        return json.dumps(decision)
    monkeypatch.setattr(LLM, "chat", classify)
    monkeypatch.setattr(jarvis, "chat_stream", lambda *args: pytest.fail("Zweiter Modellaufruf"))
    monkeypatch.setattr(jarvis_t3, "delegate", lambda *args: pytest.fail("Unerwarteter Auftrag"))
    monkeypatch.setattr(jarvis, "tts_speech_stream", lambda text, settings, path: path.write_bytes(b"x"))
    stream = events("".join(call_events(wav(), FakeTranscriber(), LLM(s), [])))
    assert [e["text"] for e in stream if e["type"] == "text"] == [expected]
    assert requests == [1] and stream[-1]["type"] == "done"
    path, = (tmp_path / "jarvis" / "calls").glob("*.json")
    assert json.loads(path.read_text())["route"] == mode

def test_anruf_bestaetigt_nur_gestartete_auftraege(tmp_path, monkeypatch):
    from koprotokoll import jarvis_t3

    settings = Settings(data_dir=tmp_path, jarvis_call_t3=True, llm_enabled=True)
    monkeypatch.setattr(FakeTranscriber, "transcribe", lambda self, audio, progress:
                        [Word(0, 1, "Prüfe den Bericht und kopiere den Text.")])
    decisions = iter(['{"tasks":["Bericht prüfen","Text kopieren"]}',
                      '{"decision":"execute","targets":["Bericht","Text"]}'])
    monkeypatch.setattr(LLM, "chat", lambda *args, **kwargs: next(decisions))
    replies = iter([{"threadId": "abc"}, None])
    monkeypatch.setattr(jarvis_t3, "run_t3", lambda *args, **kwargs: next(replies))
    monkeypatch.setattr(jarvis, "tts_speech_stream", lambda text, settings, path: path.write_bytes(b"x"))
    stream = events("".join(call_events(wav(), FakeTranscriber(), LLM(settings), [])))
    success, missing = (e["text"] for e in stream if e["type"] == "text")
    assert "1 Auftrag" in success and "Bericht prüfen" in success and "Text kopieren" not in success
    assert "Startbestätigung" in missing and "Text kopieren" in missing
    assert [e["status"] for e in jarvis_t3.load_state(settings)] == ["running", "failed"]


def test_finish_call_hook_marks_review_and_tolerates_webhook(tmp_path, monkeypatch):
    from koprotokoll import jarvis_call, jarvis_review
    s = Settings(data_dir=tmp_path, jarvis_enabled=True)
    monkeypatch.setenv("KOPROTOKOLL_JARVIS_CALL_WEBHOOK", "http://127.0.0.1:9/hook")  # nicht erreichbar
    jarvis_call.finish_call_hook(s, "20261201-101500-x.json", {"ts": 1.0, "question": "q", "answer": "a"})
    jarvis_call.finish_call_hook(s, "20261201-101500-x.json", {"ts": 1.0})  # Duplikat
    pending = jarvis_review.load_pending_review(s)
    assert len(pending) == 1 and pending[0]["name"].endswith("x.json") and pending[0]["outcome"] == "done"
