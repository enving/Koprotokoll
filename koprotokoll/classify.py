"""Lokale Meeting-Klassifikation: Backfill bestehender Meetings + Auto-Schritt (Issue #62).

Der Klassifizierer ist austauschbar (Protokoll `Classifier`): `LocalModelClassifier` nutzt
bei vorhandenem Modell (Issue #61: multilingual-e5-small als ONNX auf CPU + Few-shot-Head
aus den Label-Beispielen) Embeddings, sonst greift die keyword-basierte Heuristik
`KeywordClassifier`; Tests nutzen einen Fake. Labels landen additiv in `meta.labels` –
bestehende Labels, Titel und Notizen bleiben erhalten. Label-Sets kommen aus `labels.py`
(Issue #63, JSON konfigurierbar). Bei Label `aufgabe` wird das angesprochene Repository
erkannt (`meta.target_repo`) und `build_handoff()` liefert einen Übergabe-Text.
"""

from __future__ import annotations

import json
import os
import re
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import numpy as np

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


# --------------------------------------------------------------------------- Ziel-Repo
# Ko-Familie: nackter Name genügt (auch gesprochene Varianten wie „Co-Protokoll“),
# Kanonisch ist enving/<name>.
KNOWN_REPOS = {
    "koprotokoll": "enving/Koprotokoll",
    "co-protokoll": "enving/Koprotokoll",
    "coprotokoll": "enving/Koprotokoll",
    "kodiktat": "enving/kodiktat",
}
_OWNER_REPO = re.compile(r"\b([A-Za-z0-9][A-Za-z0-9_.-]{1,})/([A-Za-z0-9][A-Za-z0-9_.-]{2,})\b")


def detect_repo(text: str) -> str | None:
    """Angesprochenes Repository im Text finden: erst explizit ‚owner/repo‘, dann bekannte Namen."""
    if not text:
        return None
    for m in _OWNER_REPO.finditer(text):
        return f"{m.group(1)}/{m.group(2)}"
    low = text.lower()
    for name, full in KNOWN_REPOS.items():
        if re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", low):
            return full
    return None


# ------------------------------------------------------------------ Lokales Modell (#61)
# e5-small: mehrsprachig (inkl. Deutsch), als ONNX quantized für CPU, Export mit
# last_hidden_state. Tokenizer: Unigram (SentencePiece-kompatibel) – below in reinem
# Python aus tokenizer.json, damit kein Zusatzpaket (tokenizers/sentencepiece) nötig ist.
CLASSIFIER_REPO = "Xenova/multilingual-e5-small"
CLASSIFIER_FILES = ["onnx/model_quantized.onnx", "tokenizer.json", "tokenizer_config.json", "config.json"]


def ensure_classifier_model(models_dir: Path | str) -> Path:
    """Klassifikationsmodell (e5-small, ONNX quantized, CPU) nach <models_dir>/classifier laden."""
    from huggingface_hub import snapshot_download

    target = Path(models_dir) / "classifier"
    snapshot_download(CLASSIFIER_REPO, allow_patterns=CLASSIFIER_FILES, local_dir=target)
    return target


class UnigramTokenizer:
    """Unigram-Tokenizer (SentencePiece/e5) aus tokenizer.json – nur stdlib.

    Normalisierung per NFKC (Approximation des Precompiled-Charsmaps), Metaspace-
    Prätokenisierung mit ‚▁‘, Viterbi-Segmentierung gegen das Unigram-Vokabular.
    Gegen die Referenz-Implementierung (tokenizers) auf deutschen Beispielen
    id-gleich validiert.
    """

    def __init__(self, tokenizer_json: Path | str, max_len: int = 512):
        raw = json.loads(Path(tokenizer_json).read_text(encoding="utf-8"))
        vocab = raw["model"]["vocab"]
        self.vocab = {t: i for i, (t, _s) in enumerate(vocab)}
        self.scores = {t: float(s) for t, s in vocab}
        self.unk_id = self.vocab.get("<unk>", self.vocab.get("[UNK]", 3))
        self.bos_id = self.vocab.get("<s>", self.vocab.get("[CLS]", 0))
        self.eos_id = self.vocab.get("</s>", self.vocab.get("[SEP]", 2))
        self.pad_id = self.vocab.get("<pad>", self.vocab.get("[PAD]", 1))
        self.unk_score = self.scores.get("<unk>", -20.0)
        self.max_len = max_len
        self.max_piece = 20

    def _normalize(self, text: str) -> str:
        text = unicodedata.normalize("NFKC", text)
        return "".join(ch for ch in text if not unicodedata.category(ch).startswith("C"))

    def _metaspace(self, text: str) -> list[str]:
        s = "▁" + text.replace(" ", "▁")
        return ["▁" + p for p in s.split("▁") if p]

    def _viterbi(self, piece: str) -> list[str]:
        n = len(piece)
        best = [float("-inf")] * (n + 1)
        best[0] = 0.0
        back = [0] * (n + 1)
        for i in range(1, n + 1):
            for j in range(max(0, i - self.max_piece), i):
                sub = piece[j:i]
                sc = self.scores.get(sub)
                if sc is not None and best[j] + sc > best[i]:
                    best[i] = best[j] + sc
                    back[i] = j
            if best[i] == float("-inf"):  # nicht segmentierbar -> <unk>
                best[i] = best[i - 1] + self.unk_score
                back[i] = i - 1
        out, i = [], n
        while i > 0:
            j = back[i]
            sub = piece[j:i]
            out.append(sub if sub in self.scores else "<unk>")
            i = j
        out.reverse()
        return out

    def encode_batch(self, texts: list[str], prefix: str = "query: "):
        rows = []
        for t in texts:
            ids = [self.bos_id]
            for piece in self._metaspace(self._normalize(prefix + t)):
                for tok in self._viterbi(piece):
                    ids.append(self.vocab.get(tok, self.unk_id))
            rows.append(ids[: self.max_len - 1] + [self.eos_id])
        width = max(len(r) for r in rows)
        input_ids = np.zeros((len(rows), width), dtype=np.int64)
        mask = np.zeros((len(rows), width), dtype=np.int64)
        for i, r in enumerate(rows):
            input_ids[i, : len(r)] = r
            mask[i, : len(r)] = 1
        return input_ids, mask


class Embedder(Protocol):
    def embed(self, texts: list[str], prefix: str = "query: ") -> np.ndarray: ...


def _model_file(model_dir: Path | str) -> Path | None:
    """ONNX-Gewichte finden – direkt im Ordner oder im HF-Snapshot-Layout unter onnx/."""
    model_dir = Path(model_dir)
    for cand in (model_dir / "onnx" / "model_quantized.onnx", model_dir / "model_quantized.onnx"):
        if cand.exists():
            return cand
    return None


class OnnxEmbedder:
    """Embeddings per ONNX Runtime auf der CPU (Mean-Pooling, L2-normalisiert)."""

    def __init__(self, model_dir: Path | str):
        import onnxruntime as ort  # über onnx-asr/sherpa-onnx bereits installiert

        model_dir = Path(model_dir)
        onnx = _model_file(model_dir)
        if onnx is None:
            raise FileNotFoundError(f"Kein model_quantized.onnx unter {model_dir}")
        self.sess = ort.InferenceSession(str(onnx), providers=["CPUExecutionProvider"])
        self.in_names = {i.name for i in self.sess.get_inputs()}
        out_names = [o.name for o in self.sess.get_outputs()]
        # Feature-Extraction-Exporte liefern last_hidden_state; MaskedLM-Exporte nur logits.
        self.out_name = "last_hidden_state" if "last_hidden_state" in out_names else out_names[0]
        self.tok = UnigramTokenizer(model_dir / "tokenizer.json")

    def embed(self, texts: list[str], prefix: str = "query: ") -> np.ndarray:
        ids, mask = self.tok.encode_batch(texts, prefix=prefix)
        feeds = {"input_ids": ids, "attention_mask": mask}
        if "token_type_ids" in self.in_names:
            feeds["token_type_ids"] = np.zeros_like(ids)
        hidden = self.sess.run([self.out_name], feeds)[0]
        m = mask[:, :, None].astype(np.float32)
        pooled = (hidden * m).sum(1) / m.sum(1).clip(min=1)
        return (pooled / np.linalg.norm(pooled, axis=1, keepdims=True)).astype(np.float32)


class FewShotHead:
    """Few-shot-Head: Softmax-Regression auf Embeddings – nur numpy, deterministisch (Start bei 0).

    Klassengewichte balancieren die Beispiele automatisch (w_i = n / (k * |class i|)), damit
    seltene Labels (z. B. ‚privat‘) nicht von häufigen (‚aufgabe‘) plattgedrückt werden.
    """

    def __init__(self, labels: list[str]):
        self.labels = list(labels)
        self.W: np.ndarray | None = None
        self.b: np.ndarray | None = None

    def fit(self, X: np.ndarray, y: np.ndarray, iters: int = 400, lr: float = 0.3,
            l2: float = 1e-4, balanced: bool = True):
        k, d = len(self.labels), X.shape[1]
        self.W = np.zeros((k, d), dtype=np.float64)
        self.b = np.zeros(k, dtype=np.float64)
        Y = np.eye(k, dtype=np.float64)[y]
        if balanced:
            counts = np.bincount(y, minlength=k).clip(min=1).astype(np.float64)
            sample_w = (len(y) / (k * counts))[y][:, None]
        else:
            sample_w = np.ones((len(y), 1))
        for _ in range(iters):
            Z = X @ self.W.T + self.b
            Z -= Z.max(axis=1, keepdims=True)
            P = np.exp(Z)
            P /= P.sum(axis=1, keepdims=True)
            G = (P - Y) * sample_w / len(y)
            self.W -= lr * (G.T @ X + l2 * self.W)
            self.b -= lr * G.sum(axis=0)
        return self

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        Z = X @ self.W.T + self.b
        Z -= Z.max(axis=1, keepdims=True)
        P = np.exp(Z)
        return P / P.sum(axis=1, keepdims=True)


class LocalModelClassifier:
    """Lokaler Klassifizierer (Issue #61): ONNX-Embeddings + Few-shot-Head aus den Label-Beispielen.

    Ohne Embedder (Modell nicht geladen) fällt er auf die Keyword-Heuristik zurück.
    """

    engine = "onnx-embedding+few-shot"

    def __init__(self, embedder: Embedder | None = None):
        self.embedder = embedder
        self._heads: dict = {}

    @classmethod
    def default(cls, data_dir: Path | str) -> "LocalModelClassifier | None":
        """Embedder bauen, wenn das Modell unter <data_dir>/models/classifier (oder Env) liegt."""
        model_dir = Path(os.environ.get("KOPROTOKOLL_CLASSIFY_MODEL")
                         or Path(data_dir) / "models" / "classifier")
        if _model_file(model_dir) is None or not (model_dir / "tokenizer.json").exists():
            return None
        try:
            return cls(embedder=OnnxEmbedder(model_dir))
        except Exception:
            return None

    def _head(self, label_set: LabelSet) -> FewShotHead | None:
        key = (label_set.source,
               tuple((l.name, l.description, tuple(l.examples)) for l in label_set.labels))
        if key in self._heads:
            return self._heads[key]
        texts, ys = [], []
        for i, label in enumerate(label_set.labels):
            for t in [label.name, label.description, *label.examples]:
                if t.strip():
                    texts.append(t)
                    ys.append(i)
        if not texts:
            return None
        head = FewShotHead([l.name for l in label_set.labels])
        head.fit(self.embedder.embed(texts), np.array(ys))
        self._heads[key] = head
        return head

    def classify(self, text: str, label_set: LabelSet) -> Classification:
        if self.embedder is None:
            return KeywordClassifier().classify(text, label_set)
        head = self._head(label_set)
        if head is None:
            return KeywordClassifier().classify(text, label_set)
        proba = head.predict_proba(self.embedder.embed([text]))[0]
        scores = {name: float(p) for name, p in zip(head.labels, proba)}
        labels = sorted(name for name, score in scores.items() if score >= label_set.threshold)
        return Classification(labels=labels, scores=scores, engine=self.engine)


# --------------------------------------------------------------------------- Übergabe
def build_handoff(db: Database, meeting_id: int, label_set: LabelSet) -> dict:
    """Übergabe-Text auf Deutsch: Titel, Labels, erkanntes Ziel-Repo und Transkript-Auszug."""
    meeting = db.get_meeting(meeting_id)
    if meeting is None:
        raise KeyError(meeting_id)
    text = meeting_text(db, meeting_id)
    meta = meeting.get("meta") or {}
    classification = meta.get("classification") or {}
    labels = meta.get("labels") or []
    target_repo = meta.get("target_repo") or detect_repo(text)
    title = meeting.get("title") or "Meeting"
    preview = " ".join(s["text"] for s in db.get_segments(meeting_id)).strip()[:400]
    lines = [
        f"# Übergabe: {title}",
        "",
        f"- Labels: {', '.join(labels) if labels else '–'}",
        f"- Ziel-Repo: {target_repo or 'nicht erkannt'}",
    ]
    if meta.get("target"):
        lines.append(f"- Ziel (angesagt): {meta['target']}")
    if classification:
        top = max(classification.get("scores") or {None: 0.0}, key=lambda k: classification["scores"][k])
        lines.append(f"- Klassifikation: {classification.get('engine', '?')}, "
                     f"Top-Label {top} mit {classification['scores'].get(top, 0.0):.2f}")
    if preview:
        lines += ["", "## Auszug", "", preview]
    lines += ["", "## Nächster Schritt", "",
              (f"Aufgabe in {target_repo} anlegen bzw. Agenten übergeben."
               if target_repo and "aufgabe" in labels else
               "Kein Repo-Auftrag erkannt – als Notiz ablegen.")]
    return {"meeting_id": meeting_id, "title": title, "labels": labels,
            "target": meta.get("target"), "target_repo": target_repo,
            "classification": classification, "markdown": "\n".join(lines)}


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
    text = meeting_text(db, meeting_id)
    result = classifier.classify(text, label_set)
    known = {label.name for label in label_set.labels}
    labels = db.add_labels(meeting_id, [name for name in result.labels if name in known])
    current = db.get_meeting(meeting_id)
    # Bei Label „aufgabe“ das angesprochene Repo merken (für Übergabe/Weiterleitung).
    target_repo = detect_repo(text) if "aufgabe" in result.labels else None
    classification = {
        "engine": result.engine,
        "at": time.time(),
        "source": label_set.source,
        "threshold": label_set.threshold,
        "labels": result.labels,
        "scores": {name: round(score, 4) for name, score in result.scores.items()},
        "target_repo": target_repo,
    }
    meta = {**current["meta"], "classification": classification}
    if target_repo:
        meta["target_repo"] = target_repo
    db.update_meeting(meeting_id, meta=meta)
    return {"id": meeting_id, "labels": labels, "classification": classification,
            "target_repo": target_repo}
