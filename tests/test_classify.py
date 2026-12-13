"""Klassifikation (Issue #62): Backfill, Label-Filter und API – mit Fake-Klassifizierer.

Plus Issue #61: lokales ONNX-Modell (Embeddings + Few-shot-Head), Ziel-Repo-Erkennung
und Übergabe-Text.
"""

import hashlib
import re

import numpy as np
import pytest
from fastapi.testclient import TestClient

from koprotokoll.app import create_app
from koprotokoll.classify import (Classification, FewShotHead, KeywordClassifier,
                                  LocalModelClassifier, UnigramTokenizer, build_handoff,
                                  classify_meeting, detect_repo, meeting_text)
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


# ------------------------------------------- Lokales Modell + Repo + Übergabe (Issue #61)
MODEL_SET = parse_label_set({
    "threshold": 0.2,
    "labels": [
        {"name": "privat", "description": "Privater Kram",
         "examples": ["Arzttermin vereinbaren", "Geburtstag Geschenk kaufen"]},
        {"name": "aufgabe", "description": "Auftrag an ein Repo oder einen Agenten",
         "examples": ["Leg ein Issue in enving/Koprotokoll an: Doku zur API fehlt"]},
        {"name": "meeting", "description": "Echtes Meeting",
         "examples": ["Team Weekly Budget besprechen"]},
    ],
})


class FakeEmbedder:
    """Deterministisch: gemittelte Token-Hash-Vektoren – Texte mit gleichen Wörtern liegen nah."""

    def __init__(self, dim=64):
        self.dim = dim

    def embed(self, texts, prefix=""):
        X = np.zeros((len(texts), self.dim), dtype=np.float32)
        for i, t in enumerate(texts):
            for tok in re.sub(r"[^\w]+", " ", (prefix + t).lower()).split():
                h = int(hashlib.md5(tok.encode()).hexdigest(), 16) % self.dim
                X[i, h] += 1.0
            n = np.linalg.norm(X[i])
            if n:
                X[i] /= n
        return X


def test_fewshot_head_trennt_labels_und_proba_summiert_zu_eins():
    emb = FakeEmbedder()
    texts, ys = [], []
    for i, label in enumerate(MODEL_SET.labels):
        for t in [label.name, label.description, *label.examples]:
            texts.append(t)
            ys.append(i)
    head = FewShotHead([l.name for l in MODEL_SET.labels]).fit(emb.embed(texts), np.array(ys))
    P = head.predict_proba(emb.embed(["Leg ein Issue in enving/Koprotokoll an: Doku fehlt"]))
    assert P.shape == (1, 3)
    assert abs(P.sum() - 1.0) < 1e-6
    assert head.labels[int(P.argmax())] == "aufgabe"


def test_local_model_classifier_few_shot_top_label():
    clf = LocalModelClassifier(embedder=FakeEmbedder())
    r = clf.classify("Leg bitte ein Issue in enving/Koprotokoll an: Doku zur API fehlt", MODEL_SET)
    assert r.engine == "onnx-embedding+few-shot"
    assert max(r.scores, key=r.scores.get) == "aufgabe"
    assert "aufgabe" in r.labels


def test_local_model_classifier_fallback_auf_keyword_ohne_embedder():
    clf = LocalModelClassifier(embedder=None)
    r = clf.classify("Budget Projekt besprechen beim Meeting mit dem Kunden", TEST_SET)
    assert r.engine == "keyword-heuristik"
    assert "meeting" in r.labels


def test_detect_repo():
    assert detect_repo("Leg ein Issue in enving/Koprotokoll an: Doku fehlt") == "enving/Koprotokoll"
    assert detect_repo("mach in kodiktat einen PR mit deutschem Commit") == "enving/kodiktat"
    assert detect_repo("das landet im Co-Protokoll, das ist hier das Repository") == "enving/Koprotokoll"
    assert detect_repo("allgemeines Thema ohne Repo-Bezug") is None
    assert detect_repo("siehe z. B. die Doku") is None
    assert detect_repo("") is None


def test_classify_meeting_erkennt_target_repo_bei_aufgabe(tmp_path):
    db = make_db(tmp_path)
    mid = db.create_meeting("Auftrag", "test")
    db.replace_segments(mid, [{"start": 0.0, "end": 2.0, "speaker": "S1",
                              "text": "Leg ein Issue in enving/Koprotokoll an: Doku fehlt"}])
    r = classify_meeting(db, mid, FakeClassifier(["aufgabe"]), TEST_SET)
    assert r["target_repo"] == "enving/Koprotokoll"
    assert db.get_meeting(mid)["meta"]["target_repo"] == "enving/Koprotokoll"
    assert db.get_meeting(mid)["meta"]["classification"]["target_repo"] == "enving/Koprotokoll"
    # Ohne Label „aufgabe“ wird kein Repo gesetzt.
    mid2 = add_meeting(db, "Nur Meeting")
    r2 = classify_meeting(db, mid2, FakeClassifier(["meeting"]), TEST_SET)
    assert r2["target_repo"] is None
    assert "target_repo" not in db.get_meeting(mid2)["meta"]


def test_build_handoff_markdown_mit_repo_und_auszug(tmp_path):
    db = make_db(tmp_path)
    mid = db.create_meeting("Übergabe-Test", "test")
    db.replace_segments(mid, [{"start": 0.0, "end": 2.0, "speaker": "S1",
                              "text": "Issue in enving/kodiktat anlegen: Hotkey konfigurierbar"}])
    classify_meeting(db, mid, FakeClassifier(["aufgabe"]), MODEL_SET)
    h = build_handoff(db, mid, MODEL_SET)
    assert h["target_repo"] == "enving/kodiktat"
    assert h["labels"] == ["aufgabe"]
    assert "# Übergabe: Übergabe-Test" in h["markdown"]
    assert "enving/kodiktat" in h["markdown"]
    assert "Hotkey konfigurierbar" in h["markdown"]
    with pytest.raises(KeyError):
        build_handoff(db, 999, TEST_SET)


def test_api_handoff_endpoint(tmp_path):
    with make_client(tmp_path, classifier=FakeClassifier(["aufgabe"])) as client:
        db = client.app.state.db
        mid = db.create_meeting("Api-Übergabe", "test")
        db.replace_segments(mid, [{"start": 0.0, "end": 1.0, "speaker": "S1",
                                  "text": "in enving/Koprotokoll ein Issue anlegen"}])
        db.update_meeting(mid, status="done")
        r = client.get(f"/api/meetings/{mid}/handoff")
        assert r.status_code == 200
        body = r.json()
        assert body["target_repo"] == "enving/Koprotokoll"
        assert "enving/Koprotokoll" in body["markdown"]
        m = client.get(f"/api/meetings/{mid}").json()
        assert "target_repo" in m  # Feld in der Meeting-Antwort vorhanden
        assert "target_repo" in client.get("/api/meetings").json()[0]
        assert client.get("/api/meetings/999/handoff").status_code == 404


def test_unigram_tokenizer_sondertoken_maske_deterministisch(tmp_path):
    import json as _json
    vocab = [["<s>", 0.0], ["<pad>", 0.0], ["</s>", 0.0], ["<unk>", -20.0],
             ["▁", -3.9], ["▁hallo", -5.0], ["h", -9.0], ["a", -9.0], ["l", -9.0], ["o", -9.0]]
    tj = tmp_path / "tokenizer.json"
    tj.write_text(_json.dumps({"model": {"type": "Unigram", "vocab": vocab}}), encoding="utf-8")
    tok = UnigramTokenizer(tj)
    ids, mask = tok.encode_batch(["hallo", "hallo"], prefix="")
    assert ids.shape == mask.shape and ids.shape[0] == 2
    assert ids[0, 0] == tok.bos_id                      # BOS am Anfang
    assert ids[0, mask[0].sum() - 1] == tok.eos_id      # EOS vor dem Padding
    assert (ids[0, mask[0].sum():] == tok.pad_id).all()  # Padding
    assert tok.vocab["▁hallo"] in ids[0]                # bekanntes Wort als ein Token
    assert (ids[0] == ids[1]).all()                      # deterministisch
