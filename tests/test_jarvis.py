import base64
import json
import queue
import sys
import time
import types
from pathlib import Path

import pytest

from koprotokoll import jarvis


class FakeDB:
    def __init__(self, segments):
        self._segments = segments
        self.meeting = {"meta": {}}
        self.updates = []

    def get_segments(self, meeting_id, original=False):
        return self._segments

    def get_meeting(self, meeting_id):
        return self.meeting

    def update_meeting(self, meeting_id, **fields):
        self.updates.append(fields)
        if "meta" in fields:
            self.meeting["meta"] = fields["meta"]


class FakeLLM:
    def __init__(self, settings):
        self.s = settings
        self.calls = []

    def chat(self, system, user):
        self.calls.append((system, user))
        return "Testantwort"


def make_settings(tmp_path, **env):
    import os
    from koprotokoll.config import Settings
    old = {}
    for k, v in env.items():
        old[k] = os.environ.get(k)
        os.environ[k] = v
    try:
        s = Settings()
        s.data_dir = tmp_path
        return s
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_detect_trigger_varianten():
    assert jarvis.detect_trigger("Hey Jarvis, wie spät ist es?") == "Hey Jarvis"
    assert jarvis.detect_trigger("jarvis was ist 2+2") == "jarvis"
    assert jarvis.detect_trigger("Giraffen sind gross") is None
    assert jarvis.detect_trigger("") is None
    # ASR-Fehlschreibungen tolerieren (Parakeet lieferte „Javis“):
    assert jarvis.detect_trigger("Hey Javis, klappt das?") == "Hey Javis"
    assert jarvis.detect_trigger("Jarvis") == "Jarvis"


def test_question_after():
    assert jarvis.question_after("Hey Jarvis, wie spät ist es?") == "wie spät ist es?"
    assert jarvis.question_after("Jarvis") == ""


def test_build_context_kommando(tmp_path):
    assert jarvis.build_context("echo hallo", 5) == "hallo"
    assert jarvis.build_context("", 5) == ""
    assert jarvis.build_context("definitely-not-a-command-xyz", 5) == ""


def test_build_user_message():
    assert jarvis.build_user_message("Frage?", "KON") == "Kontext (lokaler Wissensstand):\nKON\n\nFrage: Frage?"
    assert jarvis.build_user_message("Frage?", "") == "Frage: Frage?"


def test_command_answer_startverzeichnis(tmp_path):
    from pathlib import Path
    assert jarvis.command_answer("pwd", "frage", 5, cwd=str(tmp_path)) == str(Path(tmp_path).resolve())
    assert jarvis.command_answer("pwd", "frage", 5) != str(Path(tmp_path).resolve())


def test_run_meeting_kein_trigger(tmp_path):
    s = make_settings(tmp_path, KOPROTOKOLL_JARVIS="1")
    db = FakeDB([{"text": "Hallo Welt"}])
    result = jarvis.run_meeting(db, 1, FakeLLM(s), s, tmp_path / "jarvis")
    assert result["status"] == "no_trigger"
    assert not (tmp_path / "jarvis" / "1.json").exists()


def test_run_meeting_mit_trigger_und_kontext(tmp_path):
    s = make_settings(tmp_path, KOPROTOKOLL_JARVIS="1", KOPROTOKOLL_JARVIS_CONTEXT_CMD="echo kontext123")
    db = FakeDB([{"text": "Hey Jarvis, wie spät ist es?"}])
    llm = FakeLLM(s)
    out = tmp_path / "jarvis"
    result = jarvis.run_meeting(db, 7, llm, s, out)
    assert result["status"] == "ok"
    assert result["trigger"] == "Hey Jarvis"
    assert result["question"] == "wie spät ist es?"
    assert result["answer"] == "Testantwort"
    assert result["audio"] is None  # keine voice_id konfiguriert
    assert "kontext123" in llm.calls[0][1]
    saved = json.loads((out / "7.json").read_text())
    assert saved["meeting_id"] == 7
    assert db.meeting["meta"]["jarvis"]["status"] == "ok"


def test_run_meeting_force_ohne_trigger(tmp_path):
    s = make_settings(tmp_path, KOPROTOKOLL_JARVIS="1")
    db = FakeDB([{"text": "Hallo, teste mal, sag irgendwas"}])
    db.meeting["meta"]["jarvis_force"] = True
    llm = FakeLLM(s)
    result = jarvis.run_meeting(db, 9, llm, s, tmp_path / "jarvis")
    assert result["status"] == "ok"
    assert result.get("trigger") is None
    assert result["question"] == "Hallo, teste mal, sag irgendwas"


def test_maybe_run_ausgeschaltet(tmp_path):
    s = make_settings(tmp_path, KOPROTOKOLL_JARVIS="0")
    db = FakeDB([{"text": "Hey Jarvis, hallo"}])
    assert jarvis.maybe_run(db, 1, FakeLLM(s), s, tmp_path / "jarvis") is None


def test_build_tts_body():
    s = make_settings(Path("/tmp"), KOPROTOKOLL_JARVIS_VOICE_ID="v123")
    b = jarvis.build_tts_body("Hallo", s, None)
    assert b["voice"] == "v123" and "ref_audio" not in b and b["response_format"] == "wav"  # Default wav (iOS playsound)
    s2 = make_settings(Path("/tmp"))
    b2 = jarvis.build_tts_body("Hallo", s2, "QkFTRTY0")
    assert b2["ref_audio"] == "QkFTRTY0" and "voice" not in b2
    s3 = make_settings(Path("/tmp"))
    with pytest.raises(ValueError):
        jarvis.build_tts_body("Hallo", s3, None)


def test_iter_sentences():
    chunks = ["Hallo", " Welt. Wie", " geht es dir? Gut", "!"]
    assert list(jarvis.iter_sentences(chunks)) == ["Hallo Welt. ", "Wie geht es dir? ", "Gut!"]


class _FakeLoop:
    """Statt asyncio-Loop: Callbacks direkt ausführen (Test ohne laufende Loop)."""

    def call_soon_threadsafe(self, cb, *args):
        cb(*args)


class _FakeSSEResp:
    def __init__(self, lines):
        self._lines = [ln.encode() for ln in lines]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        return iter(self._lines)


class _FakeOpener:
    def __init__(self, responses):
        # responses: Liste von Antworten, jede Antwort eine Liste von SSE-Zeilen
        if responses and isinstance(responses[0], str):
            responses = [responses]
        self._responses = list(responses)
        self.requests = []

    def open(self, req, timeout=None):
        self.requests.append(req)
        lines = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
        return _FakeSSEResp(lines)


def _patch_opener(monkeypatch, responses):
    """urllib.request.build_opener gegen einen Fake austauschen, der SSE-Zeilen liefert."""
    import urllib.request
    opener = _FakeOpener(responses)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **k: opener)
    return opener


def test_stream_flags_default_aus(tmp_path, monkeypatch):
    monkeypatch.delenv("KOPROTOKOLL_JARVIS_STREAM", raising=False)
    monkeypatch.delenv("KOPROTOKOLL_JARVIS_REALTIME", raising=False)
    s = make_settings(tmp_path)
    assert s.jarvis_stream is False and s.jarvis_realtime is False  # kein Cloud-Zwang per Default
    s2 = make_settings(tmp_path, KOPROTOKOLL_JARVIS_STREAM="1", KOPROTOKOLL_JARVIS_REALTIME="1")
    assert s2.jarvis_stream is True and s2.jarvis_realtime is True


def test_chat_stream_sse(monkeypatch, tmp_path):
    s = make_settings(tmp_path)
    lines = [
        'data: {"choices": [{"delta": {"content": "Hallo "}}]}',
        "",
        'data: {"choices": [{"delta": {"content": "Welt."}}]}',
        'data: {"choices": [{"delta": {}}]}',
        "data: [DONE]",
    ]
    opener = _patch_opener(monkeypatch, lines)
    chunks = list(jarvis.chat_stream(jarvis.LLM(s), "sys", "user"))
    assert chunks == ["Hallo ", "Welt."]
    body = json.loads(opener.requests[0].data.decode())
    assert body["stream"] is True
    assert body["messages"] == [{"role": "system", "content": "sys"}, {"role": "user", "content": "user"}]


def test_tts_speech_stream_append_und_on_chunk(monkeypatch, tmp_path):
    s = make_settings(tmp_path, KOPROTOKOLL_JARVIS_VOICE_ID="v123")
    a = base64.b64encode(b"AAA").decode()
    c = base64.b64encode(b"CCC").decode()
    _patch_opener(monkeypatch, [
        [f'data: {{"type": "speech.audio.delta", "audio_data": "{a}"}}', "data: [DONE]"],
        [f'data: {{"type": "speech.audio.delta", "audio_data": "{c}"}}', "data: [DONE]"],
    ])
    out = tmp_path / "5.wav"
    seen = []
    jarvis.tts_speech_stream("eins", s, out, on_chunk=seen.append)
    jarvis.tts_speech_stream("zwei", s, out, append=True, on_chunk=seen.append)
    assert out.read_bytes() == b"AAACCC"  # append hängt an die wachsende Datei (kein wb)
    assert seen == [b"AAA", b"CCC"]


def test_tts_speech_json_antwort_wird_dekodiert(monkeypatch, tmp_path):
    """Ohne stream=true antwortet Voxtral als JSON {"audio_data": base64} (egal welcher
    Accept-Header) — das muss dekodiert werden, sonst landet JSON-Rohtext im Audio-File."""
    import urllib.request
    s = make_settings(tmp_path, KOPROTOKOLL_JARVIS_VOICE_ID="v123")
    payload = json.dumps({"audio_data": base64.b64encode(b"RIFF-test").decode()}).encode()

    class _Resp:
        headers = {"Content-Type": "application/json"}
        def read(self):
            return payload
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    class _Opener:
        def open(self, req, timeout=None):
            return _Resp()

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **k: _Opener())
    out = tmp_path / "a.wav"
    jarvis.tts_speech("hallo", s, out)
    assert out.read_bytes() == b"RIFF-test"


def test_realtime_tts_fake_ws(monkeypatch, tmp_path):
    import wave
    pcm1, pcm2 = b"\x01\x02", b"\x03\x04"

    class FakeWS:
        def __init__(self):
            import asyncio
            self.inbox = asyncio.Queue()
            self.sent = []

        async def recv(self):
            return json.dumps(await self.inbox.get())  # WS liefert Text-Frames

        async def send(self, raw):
            msg = json.loads(raw)
            self.sent.append(msg)
            if msg["type"] == "session.update":
                await self.inbox.put({"type": "session.updated"})
            elif msg["type"] == "input_text.flush":
                for p in (pcm1, pcm2):
                    await self.inbox.put({"type": "speech.audio.delta",
                                          "audio_data": base64.b64encode(p).decode()})
                await self.inbox.put({"type": "speech.audio.done"})

    class FakeConnect:
        def __init__(self, ws):
            self.ws = ws

        async def __aenter__(self):
            await self.ws.inbox.put({"type": "session.created"})
            return self.ws

        async def __aexit__(self, *a):
            return False

    ws = FakeWS()
    fake_ws_mod = types.SimpleNamespace(connect=lambda url, **kw: FakeConnect(ws))
    monkeypatch.setitem(sys.modules, "websockets", fake_ws_mod)
    monkeypatch.setattr(jarvis, "chat_stream", lambda llm, system, user: iter(["Hallo. ", "Welt. "]))
    s = make_settings(tmp_path, KOPROTOKOLL_JARVIS_VOICE_ID="v123")
    texts, audios = [], []
    out = tmp_path / "rt.wav"
    answer, first = jarvis.realtime_tts(jarvis.LLM(s), "sys", "user", s, out,
                                        on_text=texts.append, on_audio=audios.append)
    assert answer == "Hallo. Welt. "
    assert first is not None
    assert texts == ["Hallo. ", "Welt. "]
    assert audios == [pcm1, pcm2, pcm1, pcm2]  # pro Satz (flush) zwei Deltas
    with wave.open(str(out)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (24000, 1, 2)
        assert w.readframes(100) == pcm1 + pcm2 + pcm1 + pcm2
    assert [m["type"] for m in ws.sent] == [
        "session.update",
        "input_text.append", "input_text.flush",
        "input_text.append", "input_text.flush",
        "input_text.end",
    ]


def test_realtime_tts_ohne_websockets_paket(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "websockets", None)  # ImportError simulieren
    s = make_settings(tmp_path, KOPROTOKOLL_JARVIS_VOICE_ID="v123")
    with pytest.raises(RuntimeError, match="websockets"):
        jarvis.realtime_tts(jarvis.LLM(s), "sys", "user", s, tmp_path / "rt.wav")


def _fake_tts(monkeypatch):
    def fake_tts(text, settings, out_path, append=False, on_chunk=None):
        data = text.encode()
        with open(out_path, "ab" if append else "wb") as f:
            f.write(data)
        if on_chunk:
            on_chunk(data)
        return out_path
    monkeypatch.setattr(jarvis, "tts_speech_stream", fake_tts)


def test_run_meeting_streaming_publiziert_events(monkeypatch, tmp_path):
    s = make_settings(tmp_path, KOPROTOKOLL_JARVIS="1", KOPROTOKOLL_JARVIS_VOICE_ID="v123",
                      KOPROTOKOLL_JARVIS_STREAM="1", KOPROTOKOLL_JARVIS_REALTIME="0")
    loop = _FakeLoop()
    q = queue.Queue()
    jarvis.subscribe(5, loop, q)
    monkeypatch.setattr(jarvis, "chat_stream", lambda llm, system, user: iter(["Hallo. ", "Welt. "]))
    _fake_tts(monkeypatch)
    try:
        db = FakeDB([{"text": "Hey Jarvis, wie spät ist es?"}])
        result = jarvis.run_meeting(db, 5, jarvis.LLM(s), s, tmp_path / "jarvis")
    finally:
        jarvis.unsubscribe(5, loop, q)
    events = []
    while not q.empty():
        events.append(q.get())
    assert [e["type"] for e in events] == ["start", "text", "audio", "text", "audio", "done"]
    assert events[1]["text"] == "Hallo. "
    assert base64.b64decode(events[2]["b64"]) == b"Hallo. "
    assert result["status"] == "ok" and result["answer"] == "Hallo. Welt. "
    assert result["streamed"] is True and result["realtime"] is False
    assert events[-1]["answer"] == "Hallo. Welt. "
    assert (tmp_path / "jarvis" / "5.wav").read_bytes() == b"Hallo. Welt. "
    saved = json.loads((tmp_path / "jarvis" / "5.json").read_text())
    assert saved["status"] == "ok" and saved["streamed"] is True


def test_run_meeting_realtime_fallback_publiziert_info(monkeypatch, tmp_path):
    s = make_settings(tmp_path, KOPROTOKOLL_JARVIS="1", KOPROTOKOLL_JARVIS_VOICE_ID="v123",
                      KOPROTOKOLL_JARVIS_STREAM="1", KOPROTOKOLL_JARVIS_REALTIME="1")
    loop = _FakeLoop()
    q = queue.Queue()
    jarvis.subscribe(6, loop, q)

    def boom(*a, **k):
        raise RuntimeError("WS 1011 Upstream connection failed")

    monkeypatch.setattr(jarvis, "realtime_tts", boom)
    monkeypatch.setattr(jarvis, "chat_stream", lambda llm, system, user: iter(["Nur ein Satz. "]))
    _fake_tts(monkeypatch)
    try:
        result = jarvis.run_meeting(FakeDB([{"text": "Jarvis, hallo?"}]), 6, jarvis.LLM(s), s,
                                    tmp_path / "jarvis")
    finally:
        jarvis.unsubscribe(6, loop, q)
    events = []
    while not q.empty():
        events.append(q.get())
    assert [e["type"] for e in events] == ["start", "info", "text", "audio", "done"]
    assert "Fallback" in events[1]["message"]
    assert result["realtime"] is False and result["answer"] == "Nur ein Satz. "


def test_maybe_run_publiziert_error(monkeypatch, tmp_path):
    s = make_settings(tmp_path, KOPROTOKOLL_JARVIS="1")
    loop = _FakeLoop()
    q = queue.Queue()
    jarvis.subscribe(3, loop, q)

    def boom(*a, **k):
        raise ValueError("kaputt")

    monkeypatch.setattr(jarvis, "run_meeting", boom)
    try:
        result = jarvis.maybe_run(FakeDB([{"text": "x"}]), 3, FakeLLM(s), s, tmp_path / "jarvis")
    finally:
        jarvis.unsubscribe(3, loop, q)
    assert result["status"] == "error"
    assert q.get_nowait()["type"] == "error"


def test_publish_ohne_subscriber_ist_ruhig(tmp_path):
    jarvis.publish(999, {"type": "done"})  # darf nicht werfen


def test_find_job(tmp_path):
    out = tmp_path / "jarvis"
    out.mkdir()
    (out / "1.json").write_text(json.dumps({"meeting_id": 1}))
    (out / "2.json").write_text(json.dumps({"meeting_id": 2}))
    assert jarvis.find_job(out, 2)["meeting_id"] == 2
    assert jarvis.find_job(out, 99) is None


def test_latest_job(tmp_path):
    out = tmp_path / "jarvis"
    out.mkdir()
    assert jarvis.latest_job(out) is None
    (out / "1.json").write_text(json.dumps({"meeting_id": 1, "ts": 1}))
    time.sleep(0.01)
    (out / "2.json").write_text(json.dumps({"meeting_id": 2, "ts": 2}))
    assert jarvis.latest_job(out)["meeting_id"] == 2
    assert [j["meeting_id"] for j in jarvis.list_jobs(out)] == [1, 2]


def test_answer_cmd_setting(tmp_path, monkeypatch):
    monkeypatch.delenv("KOPROTOKOLL_JARVIS_ANSWER_CMD", raising=False)
    assert make_settings(tmp_path).jarvis_answer_cmd == ""
    assert make_settings(tmp_path, KOPROTOKOLL_JARVIS_ANSWER_CMD="agent --stdin").jarvis_answer_cmd == "agent --stdin"


def test_harness_vorrang_und_stdin(tmp_path, monkeypatch):
    import subprocess
    s = make_settings(tmp_path, KOPROTOKOLL_JARVIS_ANSWER_CMD='agent "zwei Worte"')
    monkeypatch.setattr(jarvis, "build_context", lambda *args: "Lokaler Kontext")
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, "  Harness-Antwort\n", "")

    monkeypatch.setattr(jarvis.subprocess, "run", run)
    llm = FakeLLM(s)
    db = FakeDB([{"text": "Hey Jarvis, was bedeutet $(echo test)?"}])
    result = jarvis.run_meeting(db, 8, llm, s, tmp_path / "jarvis")
    assert result["answer"] == "Harness-Antwort"
    assert not llm.calls
    args, kwargs = calls[0]
    assert args == ["agent", "zwei Worte"]
    assert kwargs["input"] == jarvis.build_user_message(result["question"], "Lokaler Kontext")
    assert kwargs["timeout"] == s.jarvis_timeout
    assert kwargs.get("shell", False) is False
    assert kwargs["encoding"] == "utf-8"
    assert json.loads((tmp_path / "jarvis/8.json").read_text())["answer"] == "Harness-Antwort"
    assert db.meeting["meta"]["jarvis"]["answer"] == "Harness-Antwort"


@pytest.mark.parametrize("failure", ["empty", "exit", "timeout", "missing", "quotes", "encoding"])
def test_harness_fallback(tmp_path, monkeypatch, caplog, failure):
    import subprocess
    s = make_settings(tmp_path, KOPROTOKOLL_JARVIS_ANSWER_CMD="agent SECRET")
    monkeypatch.setattr(jarvis, "build_context", lambda *args: "Kontext")

    def run(args, **kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired("SECRET", kwargs["timeout"], stderr="SECRET")
        if failure == "missing":
            raise OSError("SECRET")
        if failure == "encoding":
            raise UnicodeError("SECRET")
        return subprocess.CompletedProcess(args, 1 if failure == "exit" else 0,
                                           "SECRET" if failure == "exit" else " \n", "SECRET")

    if failure == "quotes":
        s.jarvis_answer_cmd = 'agent "SECRET'
    monkeypatch.setattr(jarvis.subprocess, "run", run)
    llm = FakeLLM(s)
    result = jarvis.run_meeting(FakeDB([{"text": "Jarvis, Frage?"}]), 9, llm, s, tmp_path / "jarvis")
    assert result["answer"] == "Testantwort"
    assert llm.calls == [(jarvis.SYSTEM_PROMPT, jarvis.build_user_message("Frage?", "Kontext"))]
    assert "SECRET" not in caplog.text
