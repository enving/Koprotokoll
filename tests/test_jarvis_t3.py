import json

from koprotokoll import jarvis_t3
from koprotokoll.config import Settings


class FakeLLM:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def chat(self, system, user, json_mode=False):
        self.calls.append((system, user, json_mode))
        return self.reply


def test_classify_tasks_json_array_mit_json_mode():
    llm = FakeLLM('["Aufgabe eins", "Aufgabe zwei"]')
    assert jarvis_t3.classify_tasks(llm, "mach eins und zwei") == ["Aufgabe eins", "Aufgabe zwei"]
    assert llm.calls[0][2] is True  # json_mode an


def test_classify_tasks_fallback_und_cap():
    class Boom:
        def chat(self, *a, **k):
            raise RuntimeError("kaputt")

    assert jarvis_t3.classify_tasks(Boom(), "egal") == []
    assert jarvis_t3.classify_tasks(FakeLLM("kein json"), "egal") == []
    assert jarvis_t3.classify_tasks(FakeLLM('{"tasks": ["a"]}'), "x") == ["a"]
    assert jarvis_t3.classify_tasks(FakeLLM('["a","b","c","d","e","f","g"]'), "x") == ["a", "b", "c", "d", "e"]


def test_classify_tasks_imperativ_ohne_llm():
    # 30.11.: „Löschen, löschen ist das alles spurlos.“ — klare Imperative gehen direkt als
    # Auftrag durch, ohne LLM-Runde (das LLM hatte sie nicht erkannt).
    class Boom:
        def chat(self, *a, **k):
            raise AssertionError("LLM darf bei Imperativ nicht aufgerufen werden")

    msg = "Löschen, löschen ist das alles spurlos."
    assert jarvis_t3.classify_tasks(Boom(), msg) == [msg]
    assert jarvis_t3.classify_tasks(Boom(), "Prüfe bitte PR #65 auf CI-Status") == [
        "Prüfe bitte PR #65 auf CI-Status"]
    # Fragen bleiben LLM-Weg
    llm = FakeLLM("[]")
    assert jarvis_t3.classify_tasks(llm, "Was ist nischen-test genau?") == []
    assert llm.calls  # LLM wurde gefragt


def test_classify_tasks_mach_das_und_kontext():
    # 30.11.: „Ja, mach das!“ ohne Kontext war nicht als Auftrag erkennbar — mit Verlauf
    # geht die Wortmeldung samt Gespräch an das LLM.
    class Boom:
        def chat(self, *a, **k):
            raise AssertionError("Imperativ darf LLM nicht rufen")

    assert jarvis_t3.classify_tasks(Boom(), "Ja, mach das bitte.") == ["Ja, mach das bitte."]
    assert jarvis_t3.classify_tasks(Boom(), "Ja, macht das.") == ["Ja, macht das."]
    llm = FakeLLM("[]")
    jarvis_t3.classify_tasks(llm, "Ja, bitte", "Du: Lösch nischen-test\nJarvis: Alles klar")
    assert "Lösch nischen-test" in llm.calls[0][1]  # Verlauf landet im Klassifikations-Prompt


def test_delegate_startet_einen_thread_pro_auftrag(tmp_path, monkeypatch):
    s = Settings(data_dir=tmp_path, jarvis_workdir=str(tmp_path), jarvis_t3_bin="t3")
    calls = []

    def fake_run(cmd, input="", **kw):
        calls.append((cmd, input))

        class R:
            returncode = 0
            # echtes Format von t3 thread start --json: flach, ohne "thread"-Objekt
            stdout = json.dumps({"threadId": f"id-{len(calls)}", "runId": "run:1"})
        return R()

    monkeypatch.setattr(jarvis_t3.subprocess, "run", fake_run)
    entries = jarvis_t3.delegate(s, ["erster Auftrag", "zweiter Auftrag"])
    assert [e["id"] for e in entries] == ["id-1", "id-2"]
    assert calls[0][0][0] == "t3" and calls[0][0][1:3] == ["thread", "start"]
    assert calls[0][0][-1] == "-" and calls[0][1] == "erster Auftrag"
    state = jarvis_t3.load_state(s)
    assert len(state) == 2 and state[0]["task"] == "erster Auftrag"


def test_delegate_t3_fehler_wird_geloggt_und_gemerkt(tmp_path, monkeypatch):
    s = Settings(data_dir=tmp_path, jarvis_t3_bin="t3")

    def fake_run(cmd, **kw):
        class R:
            returncode = 1
            stdout = ""
        return R()

    monkeypatch.setattr(jarvis_t3.subprocess, "run", fake_run)
    entries = jarvis_t3.delegate(s, ["kaputt"])
    assert entries[0]["error"] and entries[0]["id"] == ""


def test_collect_results_meldet_fertige_threads_genau_einmalig(tmp_path, monkeypatch):
    s = Settings(data_dir=tmp_path, jarvis_t3_bin="t3")
    jarvis_t3.save_state(s, [{"id": "t1", "title": "Auftrag", "task": "x",
                              "reported": False, "status": "running", "result": ""}])

    def fake_run(cmd, **kw):
        assert cmd[1:3] == ["thread", "show"] and cmd[-1] == "t1"

        class R:
            returncode = 0
            stdout = json.dumps({"thread": {"status": "completed"},
                                 "messages": [{"role": "assistant", "text": "Ergebnis: alles grün."}]})
        return R()

    monkeypatch.setattr(jarvis_t3.subprocess, "run", fake_run)
    out = jarvis_t3.collect_results(s)
    assert out[0]["result"] == "Ergebnis: alles grün."
    assert "Ergebnisse der delegierten" in jarvis_t3.results_text(out)
    assert jarvis_t3.collect_results(s) == []  # schon gemeldet
    # laufender Thread wird nicht angefasst
    jarvis_t3.save_state(s, [{"id": "t2", "title": "Läuft", "task": "y",
                              "reported": False, "status": "running", "result": ""}])

    def fake_running(cmd, **kw):
        class R:
            returncode = 0
            stdout = json.dumps({"thread": {"status": "running"}, "messages": []})
        return R()

    monkeypatch.setattr(jarvis_t3.subprocess, "run", fake_running)
    assert jarvis_t3.collect_results(s) == []
