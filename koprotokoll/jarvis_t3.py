"""T3-Delegation für Jarvis-Anrufe: Arbeitsaufträge als eigene, parallele T3-Threads.

Tristan (30.11.): Jarvis soll mehr an T3 delegieren. Ablauf pro Wortmeldung: Das LLM zerlegt
die Nachricht in Aufträge (JSON), jeder Auftrag startet einen eigenen Thread
(``t3 thread start --json``) im konfigurierten Projekt. Die gesprochene Antwort bestätigt
den Eingang sofort. Fertige Thread-Ergebnisse werden beim nächsten Anruf in den Kontext
gehoben und vorgelesen. Zustand liegt in data/jarvis/t3-threads.json.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import time
from pathlib import Path

log = logging.getLogger(__name__)

MAX_TASKS = 5
STATE_FILE = "t3-threads.json"
TERMINAL_STATES = ("completed", "failed", "cancelled", "error")

# Deterministischer Vorab-Check: klare Imperative/Arbeitsverben sind immer Aufträge —
# 30.11.: „Löschen, löschen ist das alles spurlos.“ erkannte das LLM nicht als Auftrag.
IMPERATIVE = re.compile(
    r"\b(lösch\w*|entfern\w*|ändere|änder\w*|installier\w*|aktualisier\w*|push\w*|erstelle|"
    r"baue|bau\w*|räum\w*|fix\w*|reparier\w*|führe\s+aus|starte|schreibe|lade\s+hoch|check\w*|"
    r"prüfe|teste|update\w*|mach\s+(das|es|bitte|das\s+bitte|es\s+bitte)|macht\s+(das|es|bitte))\b",
    re.IGNORECASE,
)

CLASSIFY_SYSTEM = (
    "Du zerlegst eine deutsche Sprachnachricht in Arbeitsaufträge für einen Agenten. "
    "Antworte ausschließlich als JSON-Array von Auftragstexten, z. B. "
    '["Prüfe PR #65 auf CI-Status", "Installiere das Excalidraw-Plugin in Obsidian"]. '
    "Reine Fragen, Smalltalk oder Meinungen sind KEINE Aufträge → dann []. "
    "Höchstens 5 Aufträge, jeder ein vollständiger, handlungsleitender Satz."
)


def classify_tasks(llm, message: str, conversation: str = "") -> list[str]:
    """LLM-Zerlegung der Wortmeldung in Aufträge; bei jedem Fehler konservativ [].

    conversation ist der bisherige Gesprächsverlauf — Kurzantworten wie „Ja, mach das!"
    lösen sich nur daraus auf (30.11.)."""
    if IMPERATIVE.search(message):
        return [message.strip()[:500]]
    prompt = message if not conversation else f"Bisheriges Gespräch:\n{conversation}\n\nAktuelle Wortmeldung: {message}"
    try:
        raw = llm.chat(CLASSIFY_SYSTEM, prompt, json_mode=True)
        data = json.loads(raw)
        if isinstance(data, list):
            tasks = [str(t).strip() for t in data if str(t).strip()]
            return tasks[:MAX_TASKS]
        if isinstance(data, dict):
            for key in ("tasks", "auftraege", "items"):
                if isinstance(data.get(key), list):
                    return [str(t).strip() for t in data[key] if str(t).strip()][:MAX_TASKS]
    except Exception as exc:  # noqa: BLE001 – Klassifikation ist best effort, nie hart fehlschlagen
        log.warning("jarvis-t3: Auftragszerlegung fehlgeschlagen (%s)", type(exc).__name__)
    return []


def _state_path(settings) -> Path:
    return settings.data_dir / "jarvis" / STATE_FILE


def load_state(settings) -> list[dict]:
    try:
        data = json.loads(_state_path(settings).read_text())
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def save_state(settings, entries: list[dict]) -> None:
    path = _state_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=2))
        tmp.replace(path)
    except OSError:
        log.warning("jarvis-t3: Thread-Zustand konnte nicht gespeichert werden")


def project_arg(settings) -> str:
    """T3-Projekt für delegierte Aufträge: explizit gesetzt, sonst das workdir."""
    return settings.jarvis_t3_project or settings.jarvis_workdir or "."


def run_t3(settings, args: list[str], stdin: str = "") -> dict | None:
    """t3 thread <args> ausführen und die JSON-Antwort liefern; Fehler → None (geloggt)."""
    cmd = [settings.jarvis_t3_bin, "thread", *args]
    try:
        result = subprocess.run(cmd, input=stdin, capture_output=True, text=True,
                                timeout=45, cwd=settings.jarvis_workdir or None)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("jarvis-t3: t3-Aufruf fehlgeschlagen (%s)", type(exc).__name__)
        return None
    if result.returncode != 0:
        log.warning("jarvis-t3: t3 thread %s Exit-Code %d", args[0], result.returncode)
        return None
    try:
        return json.loads(result.stdout)
    except ValueError:
        log.warning("jarvis-t3: t3-Antwort ist kein JSON")
        return None


def delegate(settings, tasks: list[str]) -> list[dict]:
    """Jeder Auftrag startet einen eigenen T3-Thread. Liefert die neuen Thread-Einträge."""
    started = []
    for task in tasks:
        out = run_t3(settings, ["start", "--json", project_arg(settings), "-"], stdin=task)
        # start antwortet flach {"threadId": …}, show verschachtelt unter "thread"
        thread = (out or {}).get("thread") or out or {}
        entry = {"id": thread.get("threadId") or "", "link": thread.get("link") or "",
                 "title": (thread.get("title") or task.splitlines()[0])[:80],
                 "task": task, "started": round(time.time(), 3),
                 "reported": False, "status": "running", "result": ""}
        if not entry["id"]:
            entry["error"] = "Thread konnte nicht gestartet werden"
        started.append(entry)
    if started:
        save_state(settings, (load_state(settings) + started)[-50:])
    return started


def collect_results(settings) -> list[dict]:
    """Neu fertige Threads einsammeln, als gemeldet markieren und zurückgeben (einmalig)."""
    entries = load_state(settings)
    changed = False
    fresh = []
    for entry in entries:
        if entry.get("reported") or not entry.get("id") or entry.get("error"):
            continue
        out = run_t3(settings, ["show", "--json", entry["id"]])
        if not out:
            continue
        thread = out.get("thread") or {}
        status = thread.get("status")
        if status in TERMINAL_STATES:
            messages = [m for m in out.get("messages", []) if m.get("role") == "assistant"]
            entry["result"] = (messages[-1].get("text", "") if messages else "").strip()[:1500]
            entry["status"] = status
            entry["reported"] = True
            fresh.append(entry)
            changed = True
    if changed:
        save_state(settings, entries)
    return [e for e in fresh if e.get("result")]


def results_text(entries: list[dict]) -> str:
    """Fertige Ergebnisse als Kontextblock fürs nächste Gespräch."""
    if not entries:
        return ""
    lines = [f"- {e['title']}: {e['result']}" for e in entries]
    return "Ergebnisse der delegierten T3-Aufträge:\n" + "\n".join(lines)
