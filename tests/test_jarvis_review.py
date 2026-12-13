"""Auto-Feedback nach Jarvis-Anrufen: review-pending.json und POST /api/jarvis/review."""

import pytest
from fastapi.testclient import TestClient

from koprotokoll.app import create_app
from koprotokoll.config import Settings
from koprotokoll import jarvis_t3


def make_client(tmp_path, **settings):
    s = Settings(data_dir=tmp_path, jarvis_enabled=True, **settings)
    return TestClient(create_app(s, background=False))


def test_review_pending_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setattr(jarvis_t3, "run_t3", lambda settings, args, stdin="", timeout=45:
                        {"threadId": "rev1", "link": "https://t3.example/rev1", "title": "Review"}
                        if args[0] == "start" else None)
    with make_client(tmp_path) as client:
        assert client.get("/api/jarvis/review").json()["count"] == 0
        assert client.post("/api/jarvis/review").status_code == 404

        from koprotokoll import jarvis_review
        s = Settings(data_dir=tmp_path, jarvis_enabled=True)
        jarvis_review.add_pending_review(s, "20261201-101500-abc.json",
                                         {"ts": 1.0, "question": "q", "answer": "a", "outcome": "done"})
        jarvis_review.add_pending_review(s, "20261201-101500-abc.json", {"ts": 1.0})  # Duplikat
        r = client.get("/api/jarvis/review")
        assert r.json()["count"] == 1 and r.json()["pending"][0]["name"].endswith("abc.json")

        r = client.post("/api/jarvis/review")
        assert r.status_code == 200
        body = r.json()
        assert body["id"] == "rev1" and body["status"] == "running"
        assert "20261201-101500-abc.json" in body["task"]
        assert client.get("/api/jarvis/review").json()["count"] == 0  # geleert
        # Der Review-Thread läuft über die Anruf-Delegation, nicht über eigene Auftrags-Endpunkte.
        assert client.get("/api/jarvis/tasks").status_code == 404
        assert client.post("/api/jarvis/task", json={"task": "x"}).status_code == 405
