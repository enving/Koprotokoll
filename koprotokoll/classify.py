"""Lokale Meeting-Klassifikation: Backfill bestehender Meetings + Auto-Schritt (Issue #62).

Der Klassifizierer ist austauschbar (Protokoll `Classifier`): bis das lokale Modell aus
Issue #61 steht, greift die keyword-basierte Heuristik `KeywordClassifier`; Tests nutzen
einen Fake. Labels landen additiv in `meta.labels` – bestehende Labels, Titel und Notizen
bleiben erhalten. Label-Sets kommen aus `labels.py` (Issue #63, JSON konfigurierbar).
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Protocol

from .db import Database
from .labels import LabelSet


@dataclass
class Classification:
    """Ergebnis eines Klassifikationslaufs."""

    labels: list[str]
    scores: dict[str, float] = field(default_factory=dict)
    engine: str = "unbekannt"


class Classifier(Protocol):
    def classify(self, text: str, label_set: LabelSet) -> Classification:
        ...


def _tokens(text: str) -> set[str]:
    return {t for t in re.sub(r"[^\w]+", " ", text.lower(), flags=re.UNICODE).split() if len(t) > 2}


class KeywordClassifier:
    """Modellfreie Heuristik: Anteil der Label-Schlüsselwörter (Name/Beschreibung/Beispiele),
    die im Text vorkommen. Ersetzt durch das Modell aus #61, sobald es steht."""

    engine = "keyword-heuristik"

    def classify(self, text: str, label_set: LabelSet) -> Classification:
        toks = _tokens(text)
        scores: dict[str, float] = {}
        for label in label_set.labels:
            keywords = _tokens(" ".join([label.name, label.description, *label.examples]))
            if not keywords:
                continue
            scores[label.name] = len(toks & keywords) / len(keywords)
        labels = sorted(name for name, score in scores.items() if score >= label_set.threshold)
        return Classification(labels=labels, scores=scores, engine=self.engine)


def meeting_text(db: Database, meeting_id: int) -> str:
    """Klassifikationsgrundlage: Titel + Transkript."""
    meeting = db.get_meeting(meeting_id)
    if meeting is None:
        return ""
    parts = [meeting.get("title") or ""]
    parts += [s["text"] for s in db.get_segments(meeting_id)]
    return " ".join(parts).strip()


def classify_meeting(db: Database, meeting_id: int, classifier: Classifier,
                     label_set: LabelSet) -> dict:
    """Meeting (erneut) klassifizieren; Labels werden additiv übernommen.

    Rückgabe: {"id", "labels" (Gesamtliste nach dem Lauf), "classification" (Protokoll des
    Laufs in meta.classification)}. Wirft KeyError bei unbekannter Meeting-ID.
    """
    meeting = db.get_meeting(meeting_id)
    if meeting is None:
        raise KeyError(meeting_id)
    result = classifier.classify(meeting_text(db, meeting_id), label_set)
    known = {label.name for label in label_set.labels}
    labels = db.add_labels(meeting_id, [name for name in result.labels if name in known])
    current = db.get_meeting(meeting_id)
    classification = {
        "engine": result.engine,
        "at": time.time(),
        "source": label_set.source,
        "threshold": label_set.threshold,
        "labels": result.labels,
        "scores": {name: round(score, 4) for name, score in result.scores.items()},
    }
    db.update_meeting(meeting_id, meta={**current["meta"], "classification": classification})
    return {"id": meeting_id, "labels": labels, "classification": classification}
