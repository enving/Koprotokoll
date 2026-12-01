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
    assert {"jarvis_auftrag", "jarvis_auftrag_status",
            "jarvis_threads", "jarvis_thread_antwort"} <= names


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
