"""MCP-Server: Voice-Agent-Tools jarvis_auftrag / jarvis_auftrag_status."""

from koprotokoll import mcp_server


def test_jarvis_auftrag_postet_task(monkeypatch):
    seen = []

    def fake_call(method, path, body=None):
        seen.append((method, path, body))
        return {"id": "a" * 32, "engine": body["engine"], "status": "running"}

    monkeypatch.setattr(mcp_server, "_call", fake_call)
    out = mcp_server.jarvis_auftrag("Prüfe den Bericht.", engine="vibe", project="/tmp/repo")
    assert out["status"] == "running"
    assert seen == [("POST", "/api/jarvis/task",
                     {"task": "Prüfe den Bericht.", "engine": "vibe", "project": "/tmp/repo"})]


def test_jarvis_auftrag_default_engine_ohne_projekt(monkeypatch):
    seen = []

    def fake_call(method, path, body=None):
        seen.append(body)
        return {"id": "b" * 32}

    monkeypatch.setattr(mcp_server, "_call", fake_call)
    mcp_server.jarvis_auftrag("Mach X.")
    assert seen == [{"task": "Mach X.", "engine": "t3"}]  # project erst bei Bedarf mitsenden


def test_jarvis_auftrag_status_holt_id(monkeypatch):
    seen = []

    def fake_call(method, path, body=None):
        seen.append((method, path))
        return {"id": "c" * 32, "status": "completed", "result": "ok"}

    monkeypatch.setattr(mcp_server, "_call", fake_call)
    out = mcp_server.jarvis_auftrag_status("c" * 32)
    assert out["result"] == "ok"
    assert seen == [("GET", f"/api/jarvis/task/{'c' * 32}")]


def test_voice_tools_sind_registriert():
    # Die Tools müssen im MCP-Server auftauchen, sonst sieht der Mistral-Connector sie nicht.
    import anyio

    tools = anyio.run(mcp_server.server.list_tools)
    names = {t.name for t in tools}
    assert {"jarvis_auftrag", "jarvis_auftrag_status", "jarvis_threads", "jarvis_thread_antwort",
            "jarvis_thread_lesen"} <= names


def test_jarvis_threads_filtert_offene_fragen(monkeypatch):
    import json as jsonlib

    class FakeRun:
        returncode = 0
        stdout = jsonlib.dumps([
            {"threadId": "t1", "title": "wartet", "status": "running", "link": "l1",
             "pendingRequestCount": 1},
            {"threadId": "t2", "title": "läuft, Feld fehlt im list", "status": "running",
             "link": "l2"},  # pendingRequestCount fehlt → show wird nachgefragt
            {"threadId": "t3", "title": "fertig", "status": "completed", "link": "l3",
             "pendingRequestCount": 0},
        ])

    def fake_run(cmd, **kwargs):
        if "show" in cmd:
            pending = 0 if cmd[-1] == "t2" else 1

            class ShowRun:
                returncode = 0
                stdout = jsonlib.dumps({"thread": {"pendingRequestCount": pending}})
            return ShowRun()
        return FakeRun()

    monkeypatch.setattr("koprotokoll.mcp_server.subprocess.run", fake_run)
    offen = mcp_server.jarvis_threads()
    assert [t["threadId"] for t in offen] == ["t1"]  # t2 hat laut show 0 offene Fragen
    assert offen[0]["pendingRequestCount"] == 1
    alle = mcp_server.jarvis_threads(nur_offene_fragen=False)
    assert [t["threadId"] for t in alle] == ["t1", "t2", "t3"]


def test_jarvis_thread_antwort_sendet_an_t3(monkeypatch):
    seen = []

    class FakeRun:
        returncode = 0
        stdout = '{"ok": true}'

    def fake_run(cmd, **kwargs):
        seen.append(cmd)
        return FakeRun()

    monkeypatch.setattr("koprotokoll.mcp_server.subprocess.run", fake_run)
    out = mcp_server.jarvis_thread_antwort("t1", "Nimm die neueste code.html.")
    assert out["gesendet"] is True
    assert seen[0][:2] == ["t3", "thread"] and seen[0][2:4] == ["send", "--json"]
    assert seen[0][4] == "t1" and seen[0][5] == "Nimm die neueste code.html."


def test_mcp_http_mount_mit_auth(tmp_path):
    # /mcp/ ist im FastAPI-App gemountet; lokal ohne Key ok, mit fremder X-Forwarded-For 401.
    import json as jsonlib

    from fastapi.testclient import TestClient

    from koprotokoll.app import create_app
    from koprotokoll.config import Settings

    s = Settings(data_dir=tmp_path)
    with TestClient(create_app(s, background=False)) as client:
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                           "clientInfo": {"name": "t", "version": "0"}}}
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        r = client.post("/mcp/", content=jsonlib.dumps(init), headers=headers)
        assert r.status_code == 200 and "serverInfo" in r.text
        r = client.post("/mcp/", content=jsonlib.dumps(init), headers=headers,
                        ).request  # Session bekannt — jetzt mit fremder Proxy-IP
        r2 = client.post("/mcp/", content=jsonlib.dumps(init),
                         headers={**headers, "X-Forwarded-For": "203.0.113.9"})
        assert r2.status_code == 401


def test_jarvis_thread_antwort_meldet_offene_frage(monkeypatch):
    import json as jsonlib

    class FakeRun:
        def __init__(self, payload):
            self.returncode = 0
            self.stdout = jsonlib.dumps(payload)

    def fake_run(cmd, **kwargs):
        if "show" in cmd:
            return FakeRun({"thread": {"status": "waiting", "pendingRequestCount": 1}})
        return FakeRun({"ok": True})

    monkeypatch.setattr("koprotokoll.mcp_server.subprocess.run", fake_run)
    out = mcp_server.jarvis_thread_antwort("t1", "Nimm die neueste code.html.")
    assert out["gesendet"] is True
    assert out["status"] == "waiting" and out["pendingRequestCount"] == 1
    assert "T3-UI" in out["hinweis"]


def test_jarvis_auftrag_akzeptiert_auftrag_alias(monkeypatch):
    seen = []

    def fake_call(method, path, body=None):
        seen.append((method, path, body))
        return {"id": "a" * 32, "status": "running"}

    monkeypatch.setattr(mcp_server, "_call", fake_call)
    out = mcp_server.jarvis_auftrag(auftrag="Schreib Übergabe.md.", project="kompass")
    assert out["status"] == "running"
    assert seen[0][2] == {"task": "Schreib Übergabe.md.", "engine": "t3", "project": "kompass"}
    # beide leer → Fehler statt Request
    out2 = mcp_server.jarvis_auftrag()
    assert out2.get("status") == "error" and len(seen) == 1


# ------------------------------------------------------- Sprach-Agenten (03.12.): IDs, Warten, Lesen
def test_jarvis_auftrag_verlangt_statusabfrage_ohne_vorlesen(monkeypatch):
    monkeypatch.setattr(mcp_server, "_call",
                        lambda *a, **k: {"id": "d" * 32, "status": "running", "title": "Test"})
    out = mcp_server.jarvis_auftrag("Test-Thread mit Begrüßung.")
    assert "nicht vorlesen" in out["hinweis"] and "jarvis_auftrag_status" in out["hinweis"]
    assert out["status"] == "running"  # kein Warten beim Start, nur der Hinweis


def test_jarvis_auftrag_dedup_hinweis_bleibt_erhalten(monkeypatch):
    monkeypatch.setattr(mcp_server, "_call", lambda *a, **k: {
        "id": "e" * 32, "status": "running", "hinweis": "Dieser Auftrag läuft bereits"})
    out = mcp_server.jarvis_auftrag("Noch einmal.")
    assert out["hinweis"].startswith("Dieser Auftrag läuft bereits") and "nicht vorlesen" in out["hinweis"]


def test_jarvis_auftrag_status_wartet_auf_laufenden_auftrag(monkeypatch):
    calls = []
    sleeps = []
    statuses = iter(["running", "running", "completed"])

    def fake_call(method, path, body=None):
        calls.append(path)
        return {"id": "f" * 32, "status": next(statuses, "completed"),
                "result": "ok" if len(calls) == 3 else ""}

    monkeypatch.setattr(mcp_server, "_call", fake_call)
    monkeypatch.setattr(mcp_server.time, "sleep", sleeps.append)
    out = mcp_server.jarvis_auftrag_status("f" * 32, warten=10)
    assert out["status"] == "completed" and out["result"] == "ok"
    assert len(calls) == 3 and sum(sleeps) == 4
    assert "hinweis" not in out


def test_jarvis_auftrag_status_nach_zeitlimit_mit_hinweis(monkeypatch):
    calls = []

    def fake_call(method, path, body=None):
        calls.append(path)
        return {"id": "g" * 32, "status": "running"}

    monkeypatch.setattr(mcp_server, "_call", fake_call)
    monkeypatch.setattr(mcp_server.time, "sleep", lambda s: None)
    out = mcp_server.jarvis_auftrag_status("g" * 32, warten=3)
    assert out["status"] == "running" and "läuft noch" in out["hinweis"]
    assert len(calls) == 3  # 0 s, 2 s, 3 s
    # warten=0 → genau ein Abruf
    calls.clear()
    mcp_server.jarvis_auftrag_status("g" * 32, warten=0)
    assert len(calls) == 1


def test_jarvis_thread_lesen_liefert_letzte_antwort(monkeypatch):
    import json as jsonlib

    class FakeRun:
        returncode = 0
        stdout = jsonlib.dumps({
            "thread": {"title": "Bildtest", "status": "completed", "pendingRequestCount": 0},
            "messages": [{"role": "user", "text": "Frage"},
                         {"role": "assistant", "text": "Erste Antwort"},
                         {"role": "assistant", "text": "Letzte Antwort"}]})

    seen = []
    monkeypatch.setattr("koprotokoll.mcp_server.subprocess.run",
                        lambda cmd, **kw: (seen.append(cmd), FakeRun())[1])
    out = mcp_server.jarvis_thread_lesen("t9")
    assert out["antwort"] == "Letzte Antwort" and out["status"] == "completed"
    assert out["gekuerzt"] is False and out["title"] == "Bildtest"
    assert seen[0][2:5] == ["show", "--json", "t9"]

    # Kürzung auf max_chars
    lang = type("L", (), {"returncode": 0, "stdout": jsonlib.dumps(
        {"thread": {"status": "completed"}, "messages": [{"role": "assistant", "text": "y" * 500}]})})
    monkeypatch.setattr("koprotokoll.mcp_server.subprocess.run", lambda cmd, **kw: lang())
    kurz = mcp_server.jarvis_thread_lesen("t9", max_chars=200)
    assert len(kurz["antwort"]) == 200 and kurz["gekuerzt"] is True

    class Leer:
        returncode = 0
        stdout = jsonlib.dumps({"thread": {"status": "running"}, "messages": []})

    monkeypatch.setattr("koprotokoll.mcp_server.subprocess.run", lambda cmd, **kw: Leer())
    assert "noch keine" in mcp_server.jarvis_thread_lesen("t9")["hinweis"].lower()
    # nicht erreichbar
    monkeypatch.setattr("koprotokoll.mcp_server.subprocess.run",
                        lambda cmd, **kw: type("R", (), {"returncode": 1, "stdout": ""})())
    assert "error" in mcp_server.jarvis_thread_lesen("t9")
