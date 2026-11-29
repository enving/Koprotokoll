"""Klassifikation (Issue #62): Backfill, Label-Filter und API – mit Fake-Klassifizierer."""

import pytest
from fastapi.testclient import TestClient

from koprotokoll.app import create_app
from koprotokoll.classify import Classification, KeywordClassifier, classify_meeting, meeting_text
from koprotokoll.config import Settings
from koprotokoll.db import Database
from koprotokoll.labels import parse_label_set
from test_koprotokoll import FakeDiarizer, FakeTranscriber, NoLLM, wait_done, wav_bytes


class FakeClassifier:
    engine = "fake"

    def __init__(self, labels):
        self.labels = list(labels)
        self.calls: list[str] = []

    def classify(self, text, label_set):
        self.calls.append(text)
        return Classification(labels=list(self.labels),
                              scores={name: 1.0 for name in self.labels}, engine=self.engine)


def make_client(tmp_path, classifier=None, **settings):
    s = Settings(data_dir=tmp_path, **settings)
    app = create_app(s, transcriber=FakeTranscriber(), diarizer=FakeDiarizer(), llm=NoLLM(),
                     background=False, classifier=classifier)
    client = TestClient(app)
    client.app = app
    return client


def make_db(tmp_path):
    return Database(tmp_path / "db.sqlite")


def add_meeting(db, title="Alt-Meeting", labels=None):
    mid = db.create_meeting(title, "test", meta={"labels": labels} if labels else {})
    db.replace_segments(mid, [{"start": 0.0, "end": 2.0, "speaker": "S1",
                               "text": "Budget Projekt Atlas Pilot Kunde Freitag"}])
    return mid


TEST_SET = parse_label_set({
    "threshold": 0.3,
    "labels": [
        {"name": "meeting", "description": "Echtes Meeting", "examples": ["Budget Projekt besprechen"]},
        {"name": "notiz", "description": "Reine Notiz", "examples": ["Idee aufschreiben"]},
    ],
})


# --------------------------------------------------------------- Klassifizierer
def test_keyword_classifier_trifft_bei_vielen_keywords():
    text = "Budget Projekt besprechen beim Meeting mit dem Kunden am Freitag"
    result = KeywordClassifier().classify(text, TEST_SET)
    assert result.engine == "keyword-heuristik"
    assert "meeting" in result.labels
    assert result.scores["meeting"] >= TEST_SET.threshold


def test_keyword_classifier_ohne_treffer_und_leerer_text():
    clf = KeywordClassifier()
    assert clf.classify("völlig anderer Inhalt ohne Bezug", TEST_SET).labels == []
    assert clf.classify("", TEST_SET).labels == []


def test_classify_meeting_ist_additiv_und_schreibt_protokoll(tmp_path):
    db = make_db(tmp_path)
    mid = add_meeting(db, labels=["manuell"])
    r = classify_meeting(db, mid, FakeClassifier(["meeting"]), TEST_SET)
    assert r["labels"] == ["manuell", "meeting"]
    m = db.get_meeting(mid)
    assert m["meta"]["labels"] == ["manuell", "meeting"]
    assert m["meta"]["classification"]["engine"] == "fake"
    assert m["title"] == "Alt-Meeting"  # Backfill ändert keine bestehenden Daten
    # Unbekannte Labels des Klassifizierers landen nicht im Bestand.
    r = classify_meeting(db, mid, FakeClassifier(["gibts-nicht"]), TEST_SET)
    assert r["labels"] == ["manuell", "meeting"]


def test_meeting_text_ist_titel_plus_transkript(tmp_path):
    db = make_db(tmp_path)
    mid = add_meeting(db, title="Titel-Test")
    assert "Titel-Test" in meeting_text(db, mid)
    assert "Budget" in meeting_text(db, mid)


# --------------------------------------------------------------- Datenbank
def test_add_labels_vereint_und_dedupliziert(tmp_path):
    db = make_db(tmp_path)
    mid = add_meeting(db, labels=["b", "a"])
    assert db.add_labels(mid, ["a", "c", " "]) == ["a", "b", "c"]
    assert db.add_labels(999, ["x"]) == []


def test_list_meetings_label_filter(tmp_path):
    db = make_db(tmp_path)
    m1 = add_meeting(db, "Eins", labels=["privat"])
    m2 = add_meeting(db, "Zwei", labels=["meeting"])
    m3 = add_meeting(db, "Drei")
    assert [m["id"] for m in db.list_meetings(label="privat")] == [m1]
    assert {m["id"] for m in db.list_meetings(nolabel="privat")} == {m2, m3}
    assert len(db.list_meetings()) == 3


def test_search_label_filter(tmp_path):
    db = make_db(tmp_path)
    m1 = add_meeting(db, "Eins", labels=["privat"])
    m2 = add_meeting(db, "Zwei", labels=["meeting"])
    assert {d["meeting_id"] for d in db.search("Budget")} == {m1, m2}
    assert [d["meeting_id"] for d in db.search("Budget", label="privat")] == [m1]
    assert db.search("Budget", label="diktat") == []


# --------------------------------------------------------------- API
def test_upload_klassifiziert_automatisch_und_liefert_labels(tmp_path):
    clf = FakeClassifier(["meeting"])
    with make_client(tmp_path, classifier=clf) as client:
        r = client.post("/api/meetings", files={"file": ("a.wav", wav_bytes(tmp_path, 1), "audio/wav")})
        assert r.status_code == 201
        mid = r.json()["id"]
        m = wait_done(client, mid)
        assert m["labels"] == ["meeting"]
        assert m["meta"]["classification"]["engine"] == "fake"
        row = next(x for x in client.get("/api/meetings").json() if x["id"] == mid)
        assert row["labels"] == ["meeting"]
        assert clf.calls and "Budget" in clf.calls[0]  # Titel + Transkript als Grundlage


def test_backfill_einzeln_und_additiv_ueber_api(tmp_path):
    with make_client(tmp_path, classifier=FakeClassifier(["meeting"])) as client:
        mid = client.post("/api/meetings",
                          files={"file": ("a.wav", wav_bytes(tmp_path, 1), "audio/wav")}).json()["id"]
        wait_done(client, mid)
        client.patch(f"/api/meetings/{mid}", json={"labels": ["alt"]})
        r = client.post(f"/api/meetings/{mid}/classify")
        assert r.status_code == 200
        assert r.json()["labels"] == ["alt", "meeting"]
        m = client.get(f"/api/meetings/{mid}").json()
        assert m["labels"] == ["alt", "meeting"]
        assert m["title"]  # Titel unverändert
        assert client.post("/api/meetings/999/classify").status_code == 404


def test_backfill_classify_all_mit_only_unlabeled(tmp_path):
    with make_client(tmp_path, classifier=FakeClassifier(["notiz"])) as client:
        ids = [client.post("/api/meetings",
                           files={"file": (f"a{i}.wav", wav_bytes(tmp_path, 1), "audio/wav")}).json()["id"]
               for i in range(2)]
        for mid in ids:
            wait_done(client, mid)
            client.patch(f"/api/meetings/{mid}", json={"labels": []})  # Auto-Labels zurücksetzen
        client.patch(f"/api/meetings/{ids[0]}", json={"labels": ["schon-da"]})
        r = client.post("/api/meetings/classify-all", json={"only_unlabeled": True})
        assert r.json()["classified"] == 1 and r.json()["skipped"] == 1
        assert [m["id"] for m in r.json()["meetings"]] == [ids[1]]
        r = client.post("/api/meetings/classify-all", json={"only_unlabeled": False})
        assert r.json()["classified"] == 2
        m0 = client.get(f"/api/meetings/{ids[0]}").json()
        assert m0["labels"] == ["notiz", "schon-da"]  # additiv, nichts verloren


def test_classify_sperrt_laufende_verarbeitung(tmp_path):
    with make_client(tmp_path, classifier=FakeClassifier(["meeting"])) as client:
        mid = client.app.state.db.create_meeting("wartet", "test")  # Status: queued
        r = client.post(f"/api/meetings/{mid}/classify")
        assert r.status_code == 409
        assert "noch verarbeitet" in r.json()["detail"]


def test_list_meetings_label_parameter(tmp_path):
    with make_client(tmp_path, classifier=FakeClassifier([])) as client:
        ids = [client.post("/api/meetings",
                           files={"file": (f"a{i}.wav", wav_bytes(tmp_path, 1), "audio/wav")}).json()["id"]
               for i in range(2)]
        for mid in ids:
            wait_done(client, mid)
        client.patch(f"/api/meetings/{ids[0]}", json={"labels": ["privat"]})
        assert [m["id"] for m in client.get("/api/meetings", params={"label": "privat"}).json()] == [ids[0]]
        assert [m["id"] for m in client.get("/api/meetings", params={"nolabel": "privat"}).json()] == [ids[1]]


def test_upload_mit_labels_formfeld(tmp_path):
    with make_client(tmp_path, classifier=FakeClassifier([])) as client:
        r = client.post("/api/meetings", files={"file": ("a.wav", wav_bytes(tmp_path, 1), "audio/wav")},
                        data={"labels": "privat, notiz ,privat"})
        assert r.status_code == 201
        m = client.get(f"/api/meetings/{r.json()['id']}").json()
        assert m["labels"] == ["notiz", "privat"]


def test_patch_labels_setzen_und_leeren(tmp_path):
    with make_client(tmp_path, classifier=FakeClassifier([])) as client:
        mid = client.post("/api/meetings",
                          files={"file": ("a.wav", wav_bytes(tmp_path, 1), "audio/wav")}).json()["id"]
        wait_done(client, mid)
        client.patch(f"/api/meetings/{mid}", json={"labels": ["diktat"]})
        assert client.get(f"/api/meetings/{mid}").json()["labels"] == ["diktat"]
        client.patch(f"/api/meetings/{mid}", json={"labels": []})
        assert client.get(f"/api/meetings/{mid}").json()["labels"] == []
        client.patch(f"/api/meetings/{mid}", json={"title": "Neu"})
        assert client.get(f"/api/meetings/{mid}").json()["labels"] == []


def test_search_mit_label(tmp_path):
    with make_client(tmp_path, classifier=FakeClassifier([])) as client:
        mid = client.post("/api/meetings",
                          files={"file": ("a.wav", wav_bytes(tmp_path, 1), "audio/wav")}).json()["id"]
        wait_done(client, mid)
        client.patch(f"/api/meetings/{mid}", json={"labels": ["meeting"]})
        assert client.get("/api/search", params={"q": "Budget"}).json()
        assert client.get("/api/search", params={"q": "Budget", "label": "meeting"}).json()
        assert client.get("/api/search", params={"q": "Budget", "label": "privat"}).json() == []


def test_webhook_payload_mit_labels(tmp_path):
    from test_integrations import Receiver
    with make_client(tmp_path, classifier=FakeClassifier(["meeting"])) as client:
        rx = Receiver()
        try:
            client.post("/api/webhooks", json={"url": rx.url, "events": ["meeting.completed"]})
            mid = client.post("/api/meetings",
                              files={"file": ("a.wav", wav_bytes(tmp_path, 1), "audio/wav")}).json()["id"]
            wait_done(client, mid)
            import json as _json
            (_headers, body), = rx.wait()
            payload = _json.loads(body)
            assert payload["data"]["labels"] == ["meeting"]
        finally:
            rx.server.shutdown()
