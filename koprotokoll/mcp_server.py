"""MCP-Server: Meetings für KI-Assistenten (Claude, Cursor …) verfügbar machen.

Spricht die REST-API eines laufenden Koprotokoll-Servers an:
``KOPROTOKOLL_URL`` (Standard http://127.0.0.1:8000) und optional ``KOPROTOKOLL_API_KEY``.

Beispiel (Claude Code):  claude mcp add koprotokoll -- python -m koprotokoll mcp
"""

from __future__ import annotations

import json
import os
import subprocess
import urllib.parse
import urllib.request

from mcp.server.mcpserver import MCPServer

from .summarize import fmt_time

server = MCPServer("koprotokoll", instructions=(
    "Zugriff auf lokal aufgezeichnete Meetings: Suche, Transkripte, Zusammenfassungen, "
    "Action Items und einen Bot, der Online-Meetings als Teilnehmer beitritt."))


def _call(method: str, path: str, body: dict | None = None):
    base = os.environ.get("KOPROTOKOLL_URL", "http://127.0.0.1:8000").rstrip("/")
    headers = {"Content-Type": "application/json"}
    if os.environ.get("KOPROTOKOLL_API_KEY"):
        headers["Authorization"] = f"Bearer {os.environ['KOPROTOKOLL_API_KEY']}"
    req = urllib.request.Request(base + path, method=method, headers=headers,
                                 data=json.dumps(body).encode() if body is not None else None)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


@server.tool()
def list_meetings(limit: int = 20) -> list[dict]:
    """Die neuesten Meetings (id, Titel, Datum, Dauer, Status)."""
    return _call("GET", "/api/meetings")[:limit]


@server.tool()
def search_meetings(query: str) -> list[dict]:
    """Volltextsuche über alle Transkripte; liefert Meeting, Sprecher, Zeitpunkt und Textausschnitt."""
    hits = _call("GET", "/api/search?" + urllib.parse.urlencode({"q": query}))
    return [{"meeting_id": h["meeting_id"], "meeting": h["title"], "speaker": h["speaker_name"],
             "time": fmt_time(h["start"]), "text": h["snippet"].replace("[[", "").replace("]]", "")}
            for h in hits]


@server.tool()
def get_summary(meeting_id: int) -> dict:
    """Zusammenfassung eines Meetings: Überblick, Stichwörter, Gliederung, Action Items, Entscheidungen."""
    m = _call("GET", f"/api/meetings/{meeting_id}")
    return {"title": m["title"], "duration": m["duration"], "speakers": m["speakers"], "summary": m["summary"]}


@server.tool()
def get_transcript(meeting_id: int) -> str:
    """Vollständiges Transkript mit Zeitmarken und Sprechernamen."""
    m = _call("GET", f"/api/meetings/{meeting_id}")
    names = m["speakers"]
    return "\n".join(f"[{fmt_time(s['start'])}] {names.get(s['speaker'], s['speaker'])}: {s['text']}"
                     for s in m["segments"])


@server.tool()
def ask_meeting(meeting_id: int, question: str) -> str:
    """Eine Frage zu einem Meeting beantworten lassen (lokales LLM, sonst passende Transkriptstellen)."""
    return _call("POST", f"/api/meetings/{meeting_id}/ask", {"question": question})["answer"]


@server.tool()
def send_bot(meeting_url: str, title: str = "") -> dict:
    """Den Koprotokoll-Bot jetzt in ein Online-Meeting (z. B. Google Meet) schicken."""
    return _call("POST", "/api/bots", {"meeting_url": meeting_url, "title": title or None})


@server.tool()
def jarvis_auftrag(task: str = "", engine: str = "t3", project: str = "", auftrag: str = "") -> dict:
    """Arbeitsauftrag an Tristans Mac: startet sofort einen T3-Thread (engine "t3", Default)
    oder einen headless Vibe-CLI-Lauf (engine "vibe") und gibt die Auftrags-ID zurück.
    Der Text steht in task ODER auftrag (Alias — eins von beiden genügt).
    project: T3-Projekt als Name (z. B. "kompass", "koprotokoll") oder Pfad — bei leer wird
    der Projektname aus dem Auftragstext erraten. Ergebnis später mit jarvis_auftrag_status
    abholen (task_id "latest" = neuester Auftrag)."""
    task = (task or auftrag).strip()
    if not task:
        return {"error": "Feld task (oder auftrag) fehlt", "status": "error"}
    body = {"task": task, "engine": engine}
    if project:
        body["project"] = project
    return _call("POST", "/api/jarvis/task", body)


@server.tool()
def jarvis_auftrag_status(task_id: str) -> dict:
    """Status und Ergebnis eines Auftrags aus jarvis_auftrag (status: running, completed,
    failed, cancelled, error; result enthält den Abschlusstext, link den T3-Thread).
    task_id "latest" = neuester Auftrag (falls die ID aus dem Start-Call fehlt)."""
    return _call("GET", f"/api/jarvis/task/{task_id}")


def _t3(args: list[str], timeout: float = 60) -> object:
    """`t3 thread …` headless ausführen (Binary via KOPROTOKOLL_T3_BIN, Default `t3`).

    Damit kann ein externer Agent (z. B. Mistral Voice Agent) laufende T3-Threads sehen
    und Nachrichten senden — `t3 thread send` gibt die Nachricht als nächsten Turn des
    Threads weiter (Exit 2 von --wait heißt „wartet auf Antwort“). Offene Nutzerfragen
    (pendingRequestCount > 0) beantwortet `send` nicht; die bleiben im T3-UI offen.
    """
    binary = os.environ.get("KOPROTOKOLL_T3_BIN", "t3")
    cwd = os.environ.get("KOPROTOKOLL_JARVIS_WORKDIR") or None
    try:
        result = subprocess.run([binary, "thread", *args], capture_output=True, text=True,
                                timeout=timeout, cwd=cwd)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except ValueError:
        return result.stdout.strip() or None


@server.tool()
def jarvis_threads(nur_offene_fragen: bool = True) -> list[dict]:
    """T3-Threads auf dem Mac. Default: nur laufende Threads mit offenen Nutzerfragen
    (pendingRequestCount > 0) — dort wartet ein Agent auf eine Antwort. Felder: threadId,
    title, status, link, pendingRequestCount."""
    out = _t3(["list", "--json"])
    threads = out if isinstance(out, list) else []
    result = []
    for t in threads:
        if not isinstance(t, dict):
            continue
        if t.get("status") != "running" and nur_offene_fragen:
            continue
        pending = t.get("pendingRequestCount")
        if pending is None and t.get("status") == "running":
            # list --json kann das Feld auslassen — show liefert es zuverlässig.
            detail = _t3(["show", "--json", str(t.get("threadId"))])
            thread = (detail or {}).get("thread") if isinstance(detail, dict) else None
            pending = (thread or {}).get("pendingRequestCount", 0)
        pending = int(pending or 0)
        if nur_offene_fragen and pending <= 0:
            continue
        result.append({k: t.get(k) for k in
                       ("threadId", "title", "status", "link")} | {"pendingRequestCount": pending})
    return result


@server.tool()
def jarvis_thread_antwort(thread_id: str, antwort: str) -> dict:
    """Antwort an einen T3-Thread (headless `t3 thread send`): die Antwort geht als
    nächster Turn an den Agenten. Hat der Thread eine offene Nutzerfrage
    (pendingRequestCount > 0), wird die Antwort NICHT direkt zugestellt — die Frage
    muss im T3-UI-Eingabefeld beantwortet werden; die Antwort bleibt als nächster Turn
    in der Warteschlange. Liefert deshalb Status und pendingRequestCount zurück."""
    out = _t3(["send", "--json", thread_id, antwort], timeout=20)
    status = None
    pending = None
    detail = _t3(["show", "--json", thread_id], timeout=15)
    if isinstance(detail, dict) and isinstance(detail.get("thread"), dict):
        status = detail["thread"].get("status")
        pending = detail["thread"].get("pendingRequestCount")
    result = {"threadId": thread_id, "gesendet": out is not None,
              "antwort": antwort[:500], "status": status, "pendingRequestCount": pending}
    if isinstance(pending, int) and pending > 0:
        result["hinweis"] = ("Thread wartet auf eine Nutzerfrage im T3-UI — dort im "
                             "Eingabefeld beantworten; die gesendete Antwort läuft danach als nächster Turn.")
    return result


def main(http: bool = False, port: int = 8001) -> None:
    if not http:
        server.run("stdio")
        return
    # Streamable-HTTP für externe Agenten (z. B. Mistral Voice Agent als MCP-Connector über
    # einen Tunnel). Nur Loopback; der Tunnel reicht die Anfragen mit X-Forwarded-For weiter.
    # Auth: KOPROTOKOLL_MCP_KEY als Bearer — ohne gesetzte Variable nur lokaler Zugriff.
    import uvicorn
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import JSONResponse

    want = os.environ.get("KOPROTOKOLL_MCP_KEY", "")

    class BearerAuth(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            # Authorization UND X-API-Key akzeptieren — Cloudflare-Quick-Tunnels (trycloudflare.com)
            # lehnen Requests mit Authorization-Header ab (421), daher X-API-Key als Alternative.
            got = (request.headers.get("authorization") == f"Bearer {want}"
                   or request.headers.get("x-api-key") == want)
            if want and not got:
                return JSONResponse({"detail": "Token erforderlich (Authorization: Bearer … oder X-API-Key)"},
                                    status_code=401)
            return await call_next(request)

    app = server.streamable_http_app()
    app.add_middleware(BearerAuth)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
