import json
import time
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
