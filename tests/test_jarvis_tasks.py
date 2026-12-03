"""Voice-Agent-Aufträge: POST /api/jarvis/task (T3- oder Vibe-Engine) + Status-Abruf."""

import json

import pytest
from fastapi.testclient import TestClient

from koprotokoll.app import create_app
from koprotokoll.config import Settings
from koprotokoll import jarvis_t3, jarvis_tasks


def make_client(tmp_path, **settings):
    s = Settings(data_dir=tmp_path, jarvis_enabled=True, **settings)
    return TestClient(create_app(s, background=False))


def fake_run_t3_start(*args, **kwargs):
    return {"threadId": "abc123", "link": "https://t3.example/thread/abc123", "title": "Bericht prüfen"}


# ------------------------------------------------------------------ T3-Engine
def test_t3_auftrag_startet_thread_und_status_holt_ergebnis(tmp_path, monkeypatch):
    calls = []

    def fake_run_t3(settings, args, stdin=""):
        calls.append(args[0])
        if args[0] == "start":
            return fake_run_t3_start()
        if calls.count("show") == 1:
            return {"thread": {"status": "running"}, "messages": []}
        return {"thread": {"status": "completed"},
                "messages": [{"role": "assistant", "text": "Ergebnis: alles gut."}]}

    monkeypatch.setattr(jarvis_t3, "run_t3", fake_run_t3)
    s = Settings(data_dir=tmp_path, jarvis_enabled=True)
    entry = jarvis_tasks.start_task(s, "Prüfe den Bericht.", engine="t3")
    assert entry["status"] == "running" and entry["thread_id"] == "abc123"
    assert entry["link"] == "https://t3.example/thread/abc123"

    running = jarvis_tasks.task_status(s, entry["id"])
    assert running["status"] == "running" and running["result"] == ""
    done = jarvis_tasks.task_status(s, entry["id"])
    assert done["status"] == "completed" and done["result"] == "Ergebnis: alles gut."

    # Die öffentliche Sicht enthält keine lokalen Pfade/PIDs/Secrets.
    pub = jarvis_tasks.public(entry)
    assert set(pub) == {"id", "engine", "task", "status", "title", "link", "result", "started",
                        "finished", "thread_id"}
    assert "run_dir" not in pub and "pid" not in pub

    # Zustand liegt in der eigenen Datei — Mitschnitte der Anruf-Delegation bleiben unberührt.
    state = json.loads((tmp_path / "jarvis" / "voice-tasks.json").read_text())
    assert state[0]["id"] == entry["id"]
    assert not (tmp_path / "jarvis" / "t3-threads.json").exists()


def test_t3_auftrag_mit_fehlgeschlagenem_start(tmp_path, monkeypatch):
    monkeypatch.setattr(jarvis_t3, "run_t3", lambda *a, **k: None)
    s = Settings(data_dir=tmp_path, jarvis_enabled=True)
    entry = jarvis_tasks.start_task(s, "Irgendwas.", engine="t3")
    assert entry["status"] == "failed" and "nicht gestartet" in entry["result"]


def test_unbekannte_engine_wirft_valueerror(tmp_path):
    s = Settings(data_dir=tmp_path)
    with pytest.raises(ValueError, match="Unbekannte Engine"):
        jarvis_tasks.start_task(s, "egal", engine="jython")


# ------------------------------------------------------------------ Vibe-Engine
def test_vibe_auftrag_laeuft_und_liest_export(tmp_path, monkeypatch):
    monkeypatch.setattr("koprotokoll.jarvis_tasks.shutil.which", lambda b: "/usr/local/bin/vibe")

    class FakePopen:
        def __init__(self, cmd, **kwargs):
            self.pid = 424242
            FakePopen.cmd = cmd

    monkeypatch.setattr("koprotokoll.jarvis_tasks.subprocess.Popen", FakePopen)
    monkeypatch.setattr("koprotokoll.jarvis_tasks.os.kill",
                        lambda pid, sig: (_ for _ in ()).throw(ProcessLookupError()))

    s = Settings(data_dir=tmp_path, jarvis_enabled=True, jarvis_workdir=str(tmp_path))
    entry = jarvis_tasks.start_task(s, "Räum den Schreibtisch auf.", engine="vibe")
    assert entry["status"] == "running" and entry["pid"] == 424242
    assert "--auto-approve" in FakePopen.cmd and str(tmp_path) in FakePopen.cmd

    # Lauf "beendet": export.json liegt im run_dir.
    run_dir = tmp_path / "jarvis" / "vibe-runs" / entry["id"]
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "export.json").write_text(json.dumps({"outcome": "Erledigt.", "stop_reason": "done"}))
    done = jarvis_tasks.task_status(s, entry["id"])
    assert done["status"] == "completed" and "Erledigt." in done["result"]


def test_vibe_ohne_cli_schlaegt_fehl(tmp_path, monkeypatch):
    monkeypatch.setattr("koprotokoll.jarvis_tasks.shutil.which", lambda b: None)
    s = Settings(data_dir=tmp_path)
    entry = jarvis_tasks.start_task(s, "egal", engine="vibe")
    assert entry["status"] == "failed" and "nicht gefunden" in entry["result"]


# ------------------------------------------------------------------ Endpoints
def test_endpoint_post_get_list(tmp_path, monkeypatch):
    monkeypatch.setattr(jarvis_t3, "run_t3", lambda settings, args, stdin="": fake_run_t3_start()
                        if args[0] == "start" else {"thread": {"status": "completed"},
                                                    "messages": [{"role": "assistant", "text": "Fertig."}]})
    with make_client(tmp_path) as client:
        r = client.post("/api/jarvis/task", json={"task": "Prüfe den Bericht.", "engine": "t3"})
        assert r.status_code == 200
        body = r.json()
        assert body["engine"] == "t3" and body["status"] == "running"
        assert len(body["id"]) == 32

        r = client.get(f"/api/jarvis/task/{body['id']}")
        assert r.status_code == 200 and r.json()["status"] == "completed" and r.json()["result"] == "Fertig."

        r = client.get("/api/jarvis/tasks")
        assert r.status_code == 200 and r.json()["tasks"][0]["id"] == body["id"]

        assert client.get("/api/jarvis/task/zu-kurz").status_code == 400
        assert client.get("/api/jarvis/task/" + "a" * 32).status_code == 404
        assert client.post("/api/jarvis/task", json={"task": "", "engine": "t3"}).status_code == 422
        assert client.post("/api/jarvis/task", json={"task": "x", "engine": "jython"}).status_code == 422


def test_post_von_fremder_webseite_wird_abgelehnt(tmp_path):
    # Server-zu-Server (Mistral-Tool-Call ohne Origin) geht durch; fremde Webseite nicht.
    with make_client(tmp_path) as client:
        r = client.post("/api/jarvis/task", json={"task": "x"},
                        headers={"Origin": "https://evil.example"})
        assert r.status_code == 403


# ------------------------------------------------------- Projektauswahl
def _dev_root(tmp_path, monkeypatch, *names):
    root = tmp_path / "dev"
    for n in names:
        (root / n).mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("KOPROTOKOLL_JARVIS_PROJECT_ROOTS", str(root))
    return root


def test_start_task_errät_projekt_aus_text(tmp_path, monkeypatch):
    root = _dev_root(tmp_path, monkeypatch, "kompass", "kanal")
    seen = {}

    def fake_run_t3(settings, args, stdin="", timeout=45):
        if args[0] == "start":
            seen["project"] = args[-2]
            return fake_run_t3_start()
        return None

    monkeypatch.setattr(jarvis_t3, "run_t3", fake_run_t3)
    s = Settings(data_dir=tmp_path / "data", jarvis_enabled=True)
    entry = jarvis_tasks.start_task(s, "Trage das ins Kompass ein.", engine="t3")
    assert seen["project"] == str(root / "kompass")
    assert entry["project"] == str(root / "kompass")


def test_start_task_projektname_trennt_kompass_von_kompass_code(tmp_path, monkeypatch):
    root = _dev_root(tmp_path, monkeypatch, "kompass", "kompass-code")
    seen = {}

    def fake_run_t3(settings, args, stdin="", timeout=45):
        if args[0] == "start":
            seen["project"] = args[-2]
            return fake_run_t3_start()
        return None

    monkeypatch.setattr(jarvis_t3, "run_t3", fake_run_t3)
    s = Settings(data_dir=tmp_path / "data", jarvis_enabled=True)
    jarvis_tasks.start_task(s, "Schau im kompass-code nach.", engine="t3")
    assert seen["project"] == str(root / "kompass-code")


def test_start_task_projekt_per_name_oder_pfad(tmp_path, monkeypatch):
    root = _dev_root(tmp_path, monkeypatch, "kompass")
    seen = {}

    def fake_run_t3(settings, args, stdin="", timeout=45):
        if args[0] == "start":
            seen["project"] = args[-2]
            return fake_run_t3_start()
        return None

    monkeypatch.setattr(jarvis_t3, "run_t3", fake_run_t3)
    s = Settings(data_dir=tmp_path / "data", jarvis_enabled=True, jarvis_workdir=str(tmp_path))
    jarvis_tasks.start_task(s, "auftrag eins", engine="t3", project="KOMPASS")
    assert seen["project"] == str(root / "kompass")
    jarvis_tasks.start_task(s, "auftrag zwei", engine="t3", project="/tmp/woanders")
    assert seen["project"] == "/tmp/woanders"
    # kein Treffer im Text → Default (workdir)
    jarvis_tasks.start_task(s, "auftrag drei ohne projektbezug", engine="t3")
    assert seen["project"] == str(tmp_path)


def test_endpoint_akzeptiert_auftrag_als_alias_fuer_task(tmp_path, monkeypatch):
    monkeypatch.setattr(jarvis_t3, "run_t3", lambda settings, args, stdin="", timeout=45: fake_run_t3_start()
                        if args[0] == "start" else {"thread": {"status": "completed"},
                                                    "messages": [{"role": "assistant", "text": "ok"}]})
    with make_client(tmp_path) as client:
        r = client.post("/api/jarvis/task", json={"auftrag": "Schreib Übergabe.md.", "engine": "t3"})
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "running" and len(body["id"]) == 32


def test_endpoint_latest_liefert_neuesten_auftrag(tmp_path, monkeypatch):
    monkeypatch.setattr(jarvis_t3, "run_t3", lambda settings, args, stdin="", timeout=45: fake_run_t3_start()
                        if args[0] == "start" else {"thread": {"status": "completed"},
                                                    "messages": [{"role": "assistant", "text": "fertig"}]})
    with make_client(tmp_path) as client:
        client.post("/api/jarvis/task", json={"task": "Erster Auftrag.", "engine": "t3"})
        r2 = client.post("/api/jarvis/task", json={"task": "Zweiter Auftrag.", "engine": "t3"})
        latest = client.get("/api/jarvis/task/latest")
        assert latest.status_code == 200
        assert latest.json()["id"] == r2.json()["id"]
        assert latest.json()["task"] == "Zweiter Auftrag."


def test_start_task_dedup_lleich_laufenden_auftrag(tmp_path, monkeypatch):
    calls = []

    def fake_run_t3(settings, args, stdin="", timeout=45):
        calls.append(args)
        return fake_run_t3_start()

    monkeypatch.setattr(jarvis_t3, "run_t3", fake_run_t3)
    s = Settings(data_dir=tmp_path / "data", jarvis_enabled=True)
    e1 = jarvis_tasks.start_task(s, "Schreib die Übergabe.md fertig.", engine="t3")
    e2 = jarvis_tasks.start_task(s, "  schreib die übergabe.md   fertig. ", engine="t3")
    assert e2["id"] == e1["id"] and "bereits" in e2.get("hinweis", "")
    assert len(calls) == 1  # kein zweiter Thread gestartet
    assert jarvis_tasks.public(e2).get("hinweis")


def test_start_task_titel_und_fuzzy_projekt(tmp_path, monkeypatch):
    root = _dev_root(tmp_path, monkeypatch, "koprotokoll")
    seen = {}

    def fake_run_t3(settings, args, stdin="", timeout=45):
        if args[0] == "start":
            seen["args"] = args
            return fake_run_t3_start()
        return None

    monkeypatch.setattr(jarvis_t3, "run_t3", fake_run_t3)
    s = Settings(data_dir=tmp_path / "data", jarvis_enabled=True)
    jarvis_tasks.start_task(s, "Schreib die Übergabe.md fertig. Zweiter Satz.", engine="t3",
                            project="Q-Protokoll")  # verhört → fuzzy match
    args = seen["args"]
    assert "--title" in args
    assert args[args.index("--title") + 1] == "Schreib die Übergabe.md fertig. Zweiter Satz."[:60]
    assert args[-2] == str(root / "koprotokoll")


# ------------------------------------------------------- Review-Pending (Auto-Feedback)
def test_review_pending_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setattr(jarvis_t3, "run_t3", lambda settings, args, stdin="", timeout=45: fake_run_t3_start()
                        if args[0] == "start" else None)
    with make_client(tmp_path) as client:
        assert client.get("/api/jarvis/review").json()["count"] == 0
        assert client.post("/api/jarvis/review").status_code == 404

        s = Settings(data_dir=tmp_path, jarvis_enabled=True)
        jarvis_tasks.add_pending_review(s, "20261201-101500-abc.json",
                                         {"ts": 1.0, "question": "q", "answer": "a", "outcome": "done"})
        jarvis_tasks.add_pending_review(s, "20261201-101500-abc.json", {"ts": 1.0})  # Duplikat
        r = client.get("/api/jarvis/review")
        assert r.json()["count"] == 1 and r.json()["pending"][0]["name"].endswith("abc.json")

        r = client.post("/api/jarvis/review")
        assert r.status_code == 200
        body = r.json()
        assert body["status"] == "running" and len(body["id"]) == 32
        assert "20261201-101500-abc.json" in body["task"]
        assert client.get("/api/jarvis/review").json()["count"] == 0  # geleert


# ------------------------------------------------------- Stabiler Keychain-API-Key
def test_ensure_stable_api_key_keychain(tmp_path, monkeypatch):
    from koprotokoll import auth
    from koprotokoll.db import Database

    key = "kp_test123"
    monkeypatch.setattr(auth, "keychain_key", lambda: key)
    writes = []
    monkeypatch.setattr(auth, "_write_keychain", writes.append)
    db = Database(tmp_path / "t.sqlite3")
    auth.ensure_stable_api_key(db)  # Key aus Keychain → in DB, kein Schreiben
    assert db.find_api_key(auth.hash_key(key)) and not writes
    auth.ensure_stable_api_key(db)  # zweiter Lauf: nicht doppelt anlegen
    assert len(db.list_api_keys()) == 1

    # Keychain leer → neuen Key erzeugen UND in Keychain schreiben
    monkeypatch.setattr(auth, "keychain_key", lambda: None)
    db2 = Database(tmp_path / "t2.sqlite3")
    auth.ensure_stable_api_key(db2)
    keys = db2.list_api_keys()
    assert len(keys) == 1 and keys[0]["name"] == auth.KEYCHAIN_NAME
    assert writes and writes[0].startswith("kp_")


# ------------------------------------------------------- Antworten für Sprach-Agenten (03.12.)
def test_langes_ergebnis_wird_gekuerzt_und_verweist_auf_thread(tmp_path, monkeypatch):
    long_text = "x" * (jarvis_tasks.RESULT_MAX + 500)
    monkeypatch.setattr(jarvis_t3, "run_t3", lambda settings, args, stdin="", timeout=45:
                        fake_run_t3_start() if args[0] == "start" else
                        {"thread": {"status": "completed"},
                         "messages": [{"role": "assistant", "text": long_text}]})
    s = Settings(data_dir=tmp_path, jarvis_enabled=True)
    entry = jarvis_tasks.start_task(s, "Liste alles auf.", engine="t3")
    done = jarvis_tasks.task_status(s, entry["id"])
    assert done["status"] == "completed"
    assert len(done["result"]) == jarvis_tasks.RESULT_MAX
    assert "jarvis_thread_lesen" in done["hinweis"]
    # Die vollständige Antwort lag deutlich über dem alten Limit von 1500 Zeichen.
    assert jarvis_tasks.RESULT_MAX > 1500
    assert jarvis_tasks.public(done)["thread_id"] == "abc123"


def test_kurzes_ergebnis_bleibt_unverändert_ohne_hinweis(tmp_path, monkeypatch):
    monkeypatch.setattr(jarvis_t3, "run_t3", lambda settings, args, stdin="", timeout=45:
                        fake_run_t3_start() if args[0] == "start" else
                        {"thread": {"status": "completed"},
                         "messages": [{"role": "assistant", "text": "Alles erledigt."}]})
    s = Settings(data_dir=tmp_path, jarvis_enabled=True)
    entry = jarvis_tasks.start_task(s, "Kurze Sache.", engine="t3")
    done = jarvis_tasks.task_status(s, entry["id"])
    assert done["result"] == "Alles erledigt." and "hinweis" not in done


def test_auftrag_bittet_thread_um_kompakte_antwort(tmp_path, monkeypatch):
    seen = {}

    def fake_run_t3(settings, args, stdin="", timeout=45):
        if args[0] == "start":
            seen["stdin"] = stdin
            return fake_run_t3_start()
        return None

    monkeypatch.setattr(jarvis_t3, "run_t3", fake_run_t3)
    s = Settings(data_dir=tmp_path, jarvis_enabled=True)
    jarvis_tasks.start_task(s, "Welche Aufgaben sind offen?", engine="t3")
    assert seen["stdin"].startswith("Welche Aufgaben sind offen?")
    assert "keine Tabellen" in seen["stdin"] and seen["stdin"].endswith("Wichtigste zuerst.")
