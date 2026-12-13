"""Vorgemerkte Anrufe für das Auto-Feedback (Review nach Jarvis-Sprachanrufen, 01.12.).

Nach jedem Anruf wird der Mitschnitt hier als „noch nicht reviewt“ eingetragen. `POST /api/jarvis/review`
startet daraus einen Review-Auftrag und leert die Liste.
"""

from __future__ import annotations

import json
import logging

log = logging.getLogger(__name__)

REVIEW_PENDING_FILE = "review-pending.json"


def _review_pending_path(settings):
    return settings.data_dir / "jarvis" / REVIEW_PENDING_FILE


def add_pending_review(settings, name: str, record: dict) -> None:
    """Anruf fürs spätere Review vormerken (Auto-Feedback-Schleife, 01.12.)."""
    try:
        path = _review_pending_path(settings)
        entries = json.loads(path.read_text()) if path.is_file() else []
        if not isinstance(entries, list):
            entries = []
        if any(e.get("name") == name for e in entries):
            return
        entries.append({"name": name, "ts": record.get("ts", 0),
                        "question": str(record.get("question", ""))[:300],
                        "answer": str(record.get("answer", ""))[:300],
                        "outcome": str(record.get("outcome", "done"))})
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=2))
        tmp.replace(path)
    except OSError:
        log.warning("jarvis: review-pending konnte nicht gespeichert werden")


def load_pending_review(settings) -> list[dict]:
    try:
        data = json.loads(_review_pending_path(settings).read_text())
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def clear_pending_review(settings) -> int:
    """Pending-Liste leeren (nachdem der Review-Auftrag gestartet wurde); liefert Anzahl."""
    entries = load_pending_review(settings)
    try:
        _review_pending_path(settings).unlink()
    except OSError:
        pass
    return len(entries)
