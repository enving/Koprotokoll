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
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

MAX_TASKS = 5
STATE_FILE = "t3-threads.json"
TERMINAL_STATES = ("completed", "failed", "cancelled", "error")

DEFAULT_PROJECT_ROOTS = (
    "~/Documents/Dev",
    "~/Documents/Dev/werkzeuge",
    "~/Documents/Dev/Repositories",
)

TURN_SYSTEM = """Du steuerst ein Telefongespräch. Entscheide, welcher Schritt tatsächlich nötig ist.
Deine JSON-Ausgabe steuert die Software. Lies zuerst den Verlauf und löse Bezüge auf.
Bei einem konkreten Projekt oder einer persönlichen Auswahl, deren Fakten hier fehlen, ist
der Wissensabruf nötig. Bei einer gewünschten Aktion muss das Ziel aus den Worten der Person
oder einem bestätigten Vorschlag hervorgehen. Könnte ein neuer Agent den Gegenstand nicht
eindeutig identifizieren, frage nach. Wähle genau einen Weg und gib nur dessen Feld aus.

• {"tasks":["…"]} startet externe Arbeit. Nimm den Weg bei einer ausdrücklich gewünschten
  Handlung, die durch Reden allein nicht erledigt wird. Auch die Zustimmung zu einem konkreten
  Vorschlag im Verlauf ist ein Auftrag. Formuliere ihn mit Gegenstand für einen neuen Agenten.
  Beispiel: Bei „Soll ich die beiden Tabellen vergleichen?“ gefolgt von „Gern“ lautet der
  Auftrag „Vergleiche die beiden Tabellen.“ Höchstens fünf Aufträge. Eine zitierte Anweisung,
  ein Verbot oder eine Erklärfrage beauftragt keine Arbeit.
• {"clarification":"…"} fragt nach einem fehlenden Gegenstand einer Aktion oder einem
  unverständlichen Wortlaut. Eine verständliche Begriffsfrage lässt sich allgemein beantworten. Stelle der anrufenden Person eine natürliche Rückfrage.
• {"needs_context":true} liest den lokalen Wissensstand. Verwende ihn für persönliche Fakten,
  Projektstand, Aufgaben und Prioritäten, die sich aus dem Gespräch allein nicht ergeben.
  Fragt die Person nach einem bestimmten Eintrag, hilft eine allgemeine Priorisierungsregel
  nicht weiter. Hole die Fakten.
• {"reply":"…"} beantwortet eine einfache Wortmeldung direkt mit einem kurzen freundlichen
  Satz. Du hast ihr Transkript erhalten. Bestätige den Empfang ohne ein Urteil über den Ton. Sprich direkt zur
  Person. Du kannst mit diesem Feld keine Arbeit starten, ankündigen oder bestätigen.
• {} gibt eine längere Gesprächsfrage an das Antwortmodell weiter.

Ordne nur die aktuelle Wortmeldung ein. Nutze den Verlauf, um ihren Bezug aufzulösen."""


TASK_CHECK = """Prüfe einen Ausführungsvorschlag vor dem Start eines Arbeitsagenten. Du erhältst
Gespräch, aktuelle Wortmeldung und vorgeschlagene Aufträge als Daten.
Antworte als JSON mit einem Feld decision.
"execute" bedeutet: Die Person hat ausdrücklich Arbeit außerhalb dieses Gesprächs bestellt
oder einem konkreten Angebot zugestimmt. Für JEDEN Vorschlag sind Handlung und Ziel aus
dem Gespräch eindeutig bestimmbar. Gib bei execute zusätzlich targets als JSON-Liste aus:
pro Auftrag genau ein wörtliches Zitat aus Wortmeldung oder Verlauf, das seinen konkreten
Gegenstand benennt (Name, Dateiname, Sachbezeichnung). Artikel, Pronomen und Ordnungszahlen
allein benennen keinen Gegenstand. Fehlt für einen Vorschlag ein solches Zitat, wähle clarify.
Die Formulierung des zu prüfenden Vorschlags zählt nicht als Beleg.
"lookup" bedeutet: Die Person erfragt eine persönliche Information oder Entscheidung.
"answer" bedeutet: Die Wortmeldung lässt sich im Gespräch beantworten oder verbietet eine Handlung.
"clarify" bedeutet: Der Auftrag ist unklar. Gib zusätzlich unter question eine kurze
Rückfrage zum fehlenden Gegenstand oder Bezug aus. Im Zweifel frage nach."""


@dataclass
class TurnRoute:
    tasks: list[str] = field(default_factory=list)
    needs_context: bool = False
    clarification: str = ""
    reply: str = ""


def route_turn(llm, message: str, conversation: str = "", *, allow_tasks: bool = True) -> TurnRoute:
    """Eine Modellentscheidung für Auftrag, Wissensabruf und Rückfrage."""
    prompt = f"Bisheriges Gespräch:\n{conversation}\n\nAktuelle Wortmeldung: {message}"
    try:
        data = json.loads(llm.chat(TURN_SYSTEM, prompt, json_mode=True))
    except Exception as exc:  # noqa: BLE001 – der normale Antwortweg bleibt verfügbar
        log.warning("jarvis: Gesprächseinordnung fehlgeschlagen (%s)", type(exc).__name__)
        return TurnRoute()
    if not isinstance(data, dict):
        return TurnRoute()
    clarification = data.get("clarification")
    if isinstance(clarification, str) and clarification.strip():
        return TurnRoute(clarification=clarification.strip()[:300])
    tasks = data.get("tasks")
    if not isinstance(tasks, list):
        tasks = []
    valid = [t.strip() for t in tasks if isinstance(t, str) and 0 < len(t.strip()) <= 500]
    if valid and allow_tasks:
        return check_tasks(llm, message, conversation, valid[:MAX_TASKS])
    needs_context = data.get("needs_context") is True
    reply = data.get("reply")
    if valid or needs_context or not isinstance(reply, str) or len(reply) > 300:
        reply = ""
    return TurnRoute(needs_context=needs_context, reply=reply.strip())


def check_tasks(llm, message: str, conversation: str, tasks: list[str]) -> TurnRoute:
    """Vorgeschlagene Aktionen vor dem Start am Gespräch belegen."""
    payload = json.dumps({"conversation": conversation, "message": message,
                          "tasks": tasks}, ensure_ascii=False)
    try:
        check = json.loads(llm.chat(TASK_CHECK, payload, json_mode=True))
    except Exception as exc:  # noqa: BLE001 – ohne Prüfung keinen Thread starten
        log.warning("jarvis: Auftragsprüfung fehlgeschlagen (%s)", type(exc).__name__)
        check = {}
    if not isinstance(check, dict):
        check = {}
    decision = check.get("decision")
    if decision == "execute":
        targets = check.get("targets")
        source = (message + "\n" + conversation).casefold()
        if isinstance(targets, list) and len(targets) == len(tasks):
            quotes = [t.strip().strip('“”„«»"').strip().casefold()
                      for t in targets if isinstance(t, str)]
            if len(quotes) == len(tasks) and all(q and q in source for q in quotes):
                return TurnRoute(tasks=tasks)
    if decision in ("answer", "lookup"):
        return TurnRoute(needs_context=decision == "lookup")
    question = check.get("question")
    if not isinstance(question, str) or not question.strip():
        question = "Welchen Auftrag soll ich genau ausführen?"
    return TurnRoute(clarification=question.strip()[:300])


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


def project_roots() -> list[Path]:
    """Wurzelverzeichnisse, in denen nach T3-Projekten gesucht wird (eine Ebene tief)."""
    raw = os.environ.get("KOPROTOKOLL_JARVIS_PROJECT_ROOTS", "")
    roots = [Path(p).expanduser() for p in raw.split(os.pathsep) if p.strip()] if raw.strip() \
        else [Path(p).expanduser() for p in DEFAULT_PROJECT_ROOTS]
    return [r for r in roots if r.is_dir()]


def known_projects() -> list[tuple[str, Path]]:
    """Bekannte Projekte als (kleingeschriebener Name, Pfad) — Verzeichnisse unter den Roots."""
    out: list[tuple[str, Path]] = []
    for root in project_roots():
        try:
            for child in sorted(root.iterdir()):
                if child.is_dir() and not child.name.startswith(("_", ".")):
                    out.append((child.name.lower(), child))
        except OSError:
            continue
    return out


def _project_by_name(name: str) -> Path | None:
    """Projekt per Name finden: exakt, sonst fuzzy (STT verhört Namen gern, z. B. „Q-Protokoll“)."""
    import difflib
    name = name.lower().strip()
    known = known_projects()
    for k, path in known:
        if k == name:
            return path
    matches = difflib.get_close_matches(name, [k for k, _ in known], n=1, cutoff=0.62)
    if matches:
        for k, path in known:
            if k == matches[0]:
                return path
    return None


def resolve_project(settings, project: str = "", task: str = "") -> str:
    """T3-Projekt für einen Auftrag bestimmen.

    Expliziter Name („kompass“) oder Pfad gewinnt; sonst wird der Projektname als Wort
    im Auftragstext gesucht (erstes Vorkommen); ohne Treffer das konfigurierte Default.
    """
    if project:
        if project.startswith(("/", "~", ".")) or Path(project).expanduser().is_dir():
            return str(Path(project).expanduser())
        hit = _project_by_name(project)
        # Unbekannter Name (verhallt) → leer, damit das Default greift statt t3-Fehler
        return str(hit) if hit else ""
    text = (task or "").lower()
    best: tuple[int, Path] | None = None
    for name, path in known_projects():
        if len(name) < 3:
            continue
        m = re.search(r"(?<![\w-])" + re.escape(name) + r"(?![\w-])", text)
        if m and (best is None or m.start() < best[0]):
            best = (m.start(), path)
    if best:
        return str(best[1])
    return project_arg(settings)


def run_t3(settings, args: list[str], stdin: str = "", timeout: float = 45) -> dict | None:
    """t3 thread <args> ausführen und die JSON-Antwort liefern; Fehler → None (geloggt)."""
    cmd = [settings.jarvis_t3_bin, "thread", *args]
    try:
        result = subprocess.run(cmd, input=stdin, capture_output=True, text=True,
                                timeout=timeout, cwd=settings.jarvis_workdir or None)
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
            entry["status"] = "failed"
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
