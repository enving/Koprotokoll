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
    assert {"jarvis_auftrag", "jarvis_auftrag_status"} <= names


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
