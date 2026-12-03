"""Arbeitsaufträge für externe Voice-Agenten (z. B. Mistral Studio Voice Agent).

Der Voice-Agent ruft per Tool-Call ``POST /api/jarvis/task`` auf dem Mac (public URL mit
API-Schlüssel — Mistral-Cloud erreicht das Tailnet nicht) und bekommt sofort eine Auftrags-ID.
Das Ergebnis holt er später über ``GET /api/jarvis/task/{id}`` ab. Zwei Engines:

- ``t3``: eigener T3-Thread pro Auftrag (gleiches binary wie die Anruf-Delegation, jarvis_t3),
  aber eigener Zustand in ``data/jarvis/voice-tasks.json`` — die Anruf-Mitschnitte bleiben
  unberührt.
- ``vibe``: headless Mistral Vibe CLI (``vibe -p … --output json --output-dir …``) im
  konfigurierten Arbeitsverzeichnis. Läuft mit ``--auto-approve``, weil niemand am Terminal
  sitzt — der Auftrag kommt über den schlüsselgeschützten Endpoint und (beim Anruf-Frontend)
  nach dem Sprechercheck. Ergebnis liegt im ``export.json`` des Runs.

Zustand: ``data/jarvis/voice-tasks.json`` (Liste, neueste zuerst, max. 100).
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

from . import jarvis_t3

log = logging.getLogger(__name__)

STATE_FILE = "voice-tasks.json"
MAX_TASKS_KEPT = 100
# Abschlusstext eines T3-Threads: längere Antworten werden gekürzt; der Rest steht im Thread
# (jarvis_thread_lesen). 1500 Zeichen reichten für eine Aufgabenliste mit Status nicht (03.12.).
RESULT_MAX = 6000
# Dem Thread mitgegeben, weil seine Antwort ein Sprach-Agent vorliest oder weitergibt.
ANTWORT_HINWEIS = (
    "\n\n---\nHinweis zur Antwort: Sie wird an einen Assistenten weitergegeben, der sie auswertet "
    "oder vorliest. Antworte am Ende kompakt — Fließtext oder kurze Liste, keine Tabellen, "
    "höchstens etwa 2500 Zeichen — und nenne das Wichtigste zuerst.")
ENGINES = ("t3", "vibe")
TERMINAL_STATES = jarvis_t3.TERMINAL_STATES


def _state_path(settings) -> Path:
    return settings.data_dir / "jarvis" / STATE_FILE


def load_tasks(settings) -> list[dict]:
    try:
        data = json.loads(_state_path(settings).read_text())
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def save_tasks(settings, entries: list[dict]) -> None:
    path = _state_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=2))
        tmp.replace(path)
    except OSError:
        log.warning("jarvis-tasks: Zustand konnte nicht gespeichert werden")


def public(entry: dict) -> dict:
    """Sicht für den externen Agenten: keine lokalen Pfade, keine PIDs, keine Secrets."""
    out = {k: entry.get(k, "") for k in
           ("id", "engine", "task", "status", "title", "link", "result", "started", "finished")}
    if entry.get("thread_id"):
        out["thread_id"] = entry["thread_id"]
    if entry.get("hinweis"):
        out["hinweis"] = entry["hinweis"]
    return out


def _norm_task(task: str) -> str:
    import re
    return re.sub(r"\s+", " ", task.lower()).strip()


# ------------------------------------------------------- Review-Pending (Auto-Feedback)
REVIEW_PENDING_FILE = "review-pending.json"


def _review_pending_path(settings) -> Path:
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


def _new_entry(task: str, engine: str) -> dict:
    return {"id": uuid.uuid4().hex, "engine": engine, "task": task[:2000],
            "status": "running", "title": task.splitlines()[0][:80],
            "link": "", "result": "", "started": round(time.time(), 3), "finished": 0.0,
            "thread_id": "", "run_dir": "", "pid": 0}


def _start_t3(settings, entry: dict, project: str) -> None:
    # kurzer, sprechbarer Titel fürs Thread (Voice-Agent nennt nie die lange threadId)
    import re
    title = re.sub(r"\s+", " ", entry["task"].splitlines()[0]).strip()[:60]
    out = jarvis_t3.run_t3(settings,
                           ["start", "--json", "--title", title,
                            project or jarvis_t3.project_arg(settings), "-"],
                           stdin=entry["task"] + ANTWORT_HINWEIS)
    thread = (out or {}).get("thread") or out or {}
    entry["thread_id"] = str(thread.get("threadId") or "")
    entry["link"] = str(thread.get("link") or "")
    if thread.get("title"):
        entry["title"] = str(thread["title"])[:80]
    if not entry["thread_id"]:
        entry["status"] = "failed"
        entry["result"] = "Thread konnte nicht gestartet werden"
        entry["finished"] = round(time.time(), 3)


def _start_vibe(settings, entry: dict, project: str) -> None:
    vibe_bin = getattr(settings, "jarvis_vibe_bin", "") or "vibe"
    if not shutil.which(vibe_bin):
        entry["status"] = "failed"
        entry["result"] = f"Vibe CLI nicht gefunden ({vibe_bin})"
        entry["finished"] = round(time.time(), 3)
        return
    workdir = project or settings.jarvis_workdir or "."
    run_dir = settings.data_dir / "jarvis" / "vibe-runs" / entry["id"]
    run_dir.mkdir(parents=True, exist_ok=True)
    entry["run_dir"] = str(run_dir)
    log_path = run_dir / "run.log"
    cmd = [vibe_bin, "-p", entry["task"], "--output", "json", "--output-dir", str(run_dir),
           "--workdir", workdir, "--auto-approve", "--max-turns", "40"]
    try:
        with log_path.open("ab") as logfile:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=logfile,
                                    stderr=subprocess.STDOUT, cwd=workdir)
    except OSError as exc:
        entry["status"] = "failed"
        entry["result"] = f"Vibe konnte nicht gestartet werden ({type(exc).__name__})"
        entry["finished"] = round(time.time(), 3)
        return
    entry["pid"] = proc.pid


def start_task(settings, task: str, engine: str = "t3", project: str = "") -> dict:
    """Auftrag an eine Engine übergeben; liefert den Zustandseintrag (sofort).

    project: Name („kompass“) oder Pfad des T3-Projekts; leer → wird aus dem
    Auftragstext erraten (Projektname als Wort), sonst das konfigurierte Default.
    """
    if engine not in ENGINES:
        raise ValueError(f"Unbekannte Engine: {engine!r} (erlaubt: {', '.join(ENGINES)})")
    # Duplikat-Schutz: gleicher Auftrag (normalisiert) läuft bereits seit < 5 min
    # → denselben Eintrag zurückgeben, statt einen neuen Thread zu starten.
    norm = _norm_task(task)
    for existing in load_tasks(settings):
        if (existing.get("engine") == engine and _norm_task(existing.get("task", "")) == norm
                and existing.get("status") not in TERMINAL_STATES
                and time.time() - float(existing.get("started") or 0) < 300):
            existing = dict(existing)
            existing["hinweis"] = "Dieser Auftrag läuft bereits (gleiche ID) — nicht erneut starten."
            return existing
    project = jarvis_t3.resolve_project(settings, project, task)
    entry = _new_entry(task, engine)
    entry["project"] = project
    if engine == "t3":
        _start_t3(settings, entry, project)
    else:
        _start_vibe(settings, entry, project)
    save_tasks(settings, ([entry] + load_tasks(settings))[:MAX_TASKS_KEPT])
    log.info("jarvis-tasks: Auftrag %s (%s) gestartet: %s", entry["id"], engine, entry["title"])
    return entry


def _t3_result(settings, entry: dict) -> bool:
    """T3-Thread-Status aktualisieren; True, wenn sich etwas geändert hat."""
    if entry.get("status") in TERMINAL_STATES or not entry.get("thread_id"):
        return False
    out = jarvis_t3.run_t3(settings, ["show", "--json", entry["thread_id"]])
    if not out:
        return False
    status = (out.get("thread") or {}).get("status")
    if status in TERMINAL_STATES:
        messages = [m for m in out.get("messages", []) if m.get("role") == "assistant"]
        text = (messages[-1].get("text", "") if messages else "").strip()
        entry["result"] = text[:RESULT_MAX]
        if len(text) > RESULT_MAX:
            entry["hinweis"] = (f"Ergebnis gekürzt ({RESULT_MAX} von {len(text)} Zeichen) — die "
                                "vollständige Antwort steht im Thread (jarvis_thread_lesen).")
        entry["status"] = status
        entry["finished"] = round(time.time(), 3)
        return True
    return False


def _vibe_result(entry: dict) -> bool:
    """Vibe-Lauf über PID und export.json aktualisieren; True bei Zustandswechsel."""
    if entry.get("status") in TERMINAL_STATES:
        return False
    pid = int(entry.get("pid") or 0)
    alive = False
    if pid:
        try:
            os.kill(pid, 0)
            alive = True
        except ProcessLookupError:
            alive = False
        except PermissionError:
            alive = True
    if alive:
        return False
    entry["status"] = "completed"
    entry["finished"] = round(time.time(), 3)
    export = Path(entry.get("run_dir") or "") / "export.json"
    try:
        data = json.loads(export.read_text())
        parts = [str(data.get("outcome") or ""), str(data.get("stop_reason") or "")]
        entry["result"] = " · ".join(p for p in parts if p)[:1500] or "Lauf beendet (siehe run.log)"
    except (OSError, ValueError):
        entry["result"] = "Lauf beendet, export.json fehlt oder ist kaputt (siehe run.log)"
    return True


def task_status(settings, task_id: str) -> dict | None:
    """Aktuellen Stand eines Auftrags liefern (aktualisiert den Zustand nebenbei)."""
    entries = load_tasks(settings)
    changed = False
    for entry in entries:
        if entry.get("id") != task_id:
            continue
        if entry.get("engine") == "t3":
            changed |= _t3_result(settings, entry)
        else:
            changed |= _vibe_result(entry)
        if changed:
            save_tasks(settings, entries)
        return entry
    return None
