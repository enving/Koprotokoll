"""Ziel einer Aufnahme („an wen ist das gerichtet?“) – manuell oder per Sprache erkannt.

Wird am Anfang einer Aufnahme das Ziel angesagt (z. B. „Kompass, ich brauche …“),
wird es aus den ersten gesprochenen Wörtern erkannt und in ``meta.target`` gespeichert
(``meta.target_source``: „manual“ aus dem Dialog, „voice“ aus dem Transkript).

Ziele sind konfigurierbar: ``<Datenordner>/targets.json`` als JSON-Liste von Texten
(erste Schreibweise gewinnt, z. B. „Kompass“), sonst die eingebauten Standardziele.
Damit ist klar, wohin eine Aufgabe gehört (z. B. Projekt Kompass) – ohne dass die
Klassifikation raten muss, welches Repository gemeint ist.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

DEFAULT_TARGETS = ["Kompass"]

# Nur die ersten Sekunden zählen – ein „Kompass“ mitten im Meeting ist kein Ziel.
DETECT_WINDOW_SECONDS = 20.0


class TargetsError(ValueError):
    """Ungültige Ziel-Liste – Meldung ist deutsch und für API/UI gedacht."""


def load_targets(data_dir: Path | str, targets_file: str | None = None) -> list[str]:
    """Ziel-Liste: expliziter Pfad, sonst <Datenordner>/targets.json, sonst Standard."""
    candidates = []
    if targets_file:
        candidates.append(Path(targets_file).expanduser())
    candidates.append(Path(data_dir) / "targets.json")
    for path in candidates:
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as e:
                raise TargetsError(f"Ziel-Datei {path} ist kein gültiges JSON: {e}") from None
            if not isinstance(raw, list) or not all(isinstance(t, str) for t in raw):
                raise TargetsError(f'Ziel-Datei {path} muss eine JSON-Liste von Texten sein.')
            targets = [t.strip() for t in raw if t.strip()]
            if not targets:
                raise TargetsError(f"Ziel-Datei {path} enthält keine Ziele.")
            return targets
    return list(DEFAULT_TARGETS)


def detect_target(segments: list[dict], targets: list[str],
                  window: float = DETECT_WINDOW_SECONDS) -> str | None:
    """Erstes Ziel-Wort in den ersten ``window`` Sekunden finden (Groß-/Kleinschreibung egal).

    Liefert die Schreibweise aus der Ziel-Liste (kanonisch, z. B. „Kompass“) oder None.
    """
    if not segments or not targets:
        return None
    text = " ".join(s.get("text", "") for s in segments if s.get("start", 0) < window)
    for target in targets:
        if re.search(rf"(?<![\w]){re.escape(target)}(?![\w])", text, re.IGNORECASE | re.UNICODE):
            return target
    return None
