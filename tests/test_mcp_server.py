"""MCP-Server von Koprotokoll: nur Meeting-Werkzeuge, gemountet unter /mcp/ mit Auth."""

import json as jsonlib

import anyio

from koprotokoll import mcp_server


def test_nur_meeting_werkzeuge_registriert():
    # Persönliche Jarvis-Aufträge liegen seit 03.12. im eigenen Dienst „jarvis-bruecke“.
    tools = anyio.run(mcp_server.server.list_tools)
    names = {t.name for t in tools}
    assert {"list_meetings", "search_meetings", "get_summary", "get_transcript", "ask_meeting",
            "send_bot"} == names


def test_meeting_tools_rufen_api_ab(monkeypatch):
    seen = []

    def fake_call(method, path, body=None):
        seen.append((method, path, body))
        if path == "/api/meetings":
            return []
        if path.startswith("/api/search"):
            return [{"meeting_id": 1, "title": "M", "speaker_name": "Ada", "start": 0, "snippet": "[[a]]b"}]
        return {"ok": True}

    monkeypatch.setattr(mcp_server, "_call", fake_call)
    assert mcp_server.list_meetings(5) == [] and seen[0][1] == "/api/meetings"
    hit = mcp_server.search_meetings("bayern")[0]
    assert hit["text"] == "ab" and hit["speaker"] == "Ada" and "q=bayern" in seen[1][1]
    assert mcp_server.send_bot("https://meet.example/x") == {"ok": True}
    assert seen[-1] == ("POST", "/api/bots", {"meeting_url": "https://meet.example/x", "title": None})


def test_mcp_http_mount_mit_auth(tmp_path):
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
        r2 = client.post("/mcp/", content=jsonlib.dumps(init),
                         headers={**headers, "X-Forwarded-For": "203.0.113.9"})
        assert r2.status_code == 401
