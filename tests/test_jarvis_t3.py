import json

from koprotokoll import jarvis_t3
from koprotokoll.config import Settings


class FakeLLM:
    def __init__(self, reply, check='{"decision":"execute","targets":["Kalenderentwurf"]}'):
        self.reply = reply
        self.check = check
        self.calls = []

    def chat(self, system, user, json_mode=False):
        self.calls.append((system, user, json_mode))
        return self.check if system == jarvis_t3.TASK_CHECK else self.reply


def test_auftraege_werden_mit_verlauf_aufgeloest():
    llm = FakeLLM('{"tasks":["Prüfe den Kalenderentwurf."],"needs_context":false}')
    decision = jarvis_t3.route_turn(llm, "Ja, mach das.", "Jarvis: Soll ich den Kalenderentwurf prüfen?")
    assert decision.tasks == ["Prüfe den Kalenderentwurf."]
    assert "Kalenderentwurf" in llm.calls[0][1] and llm.calls[0][2]
    llm.check = json.dumps({"decision": "execute", "targets": ['"Kalenderentwurf"']})
    assert jarvis_t3.route_turn(llm, "Ja", "Prüfe den Kalenderentwurf").tasks == decision.tasks


def test_arbeitsverb_allein_startet_keinen_auftrag():
    llm = FakeLLM('{"tasks":[],"needs_context":false}')
    assert not jarvis_t3.route_turn(llm, "Was bedeutet Löschen?").tasks
    assert len(llm.calls) == 1


def test_router_prueft_typen_und_anzahl():
    for reply in ["kein JSON", "[]", '{"tasks":[null,{}],"needs_context":"false"}']:
        decision = jarvis_t3.route_turn(FakeLLM(reply), "Frage", "")
        assert decision.tasks == [] and not decision.needs_context
    llm = FakeLLM('{"tasks":["a","b","c","d","e","f"]}',
                  check='{"decision":"execute","targets":["a","b","c","d","e"]}')
    decision = jarvis_t3.route_turn(llm, "Prüfe a b c d e f")
    assert decision.tasks == ["a","b","c","d","e"]


def test_router_fehler_bleibt_beim_gespraech():
    class Boom:
        def chat(self, *args, **kwargs):
            raise RuntimeError("Modell fehlt")
    assert not jarvis_t3.route_turn(Boom(), "Prüfe die Notizen").tasks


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

def test_auftragspruefung_kann_fehlzuordnung_korrigieren():
    for check, expected in [('{"decision":"lookup"}', "lookup"), ('{}', "clarify"),
                            ('{"decision":"execute","targets":["Erfundener Gegenstand"]}', "clarify"),
                            ('kein JSON', "clarify"), ('{"decision":"answer"}', "answer")]:
        llm = FakeLLM('{"tasks":["Prüfe die Liste"]}', check=check)
        route = jarvis_t3.route_turn(llm, "Was steht auf meiner Liste?")
        assert not route.tasks
        assert route.needs_context == (expected == "lookup")
        assert bool(route.clarification) == (expected == "clarify")
