"""FastAPI-Server: REST-API + Weboberfläche."""

from __future__ import annotations

from contextlib import asynccontextmanager
import io
import json
import logging
import os
import re
import secrets
import shutil
import time
import threading
import urllib.parse
from hashlib import sha256
from dataclasses import asdict
from pathlib import Path

import numpy as np

from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, UploadFile, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from pydantic import AliasChoices, BaseModel, Field, ValidationError

from . import auth
from . import cli_llm
from .activity import SILENCE_SECONDS, SilenceTimer, SpeechDetector
from .bot.platforms import SUPPORTED, detect_platform, find_meeting_url, link_hint
from .caldav_source import CalDavCalendarSource, CalDavError, normalize_server_url
from .calendar_source import CalendarEvent
from .capture import HardwareRecorder
from .config import CALDAV_PRESETS, Settings, external_llm
from .db import Database
from .labels import LabelSet, LabelSetError, resolve_label_set
from .classify import (Classifier, KeywordClassifier, LocalModelClassifier, build_handoff,
                      classify_meeting)
from .drafts import draft_targets, open_draft, recap_eml
from .events import EVENTS, EventBus
from .export import export
from .google import GoogleCalendarSource, GoogleClient, GoogleError
from .ics_source import IcsCalendarSource, IcsError
from .microsoft import MicrosoftCalendarSource, MicrosoftClient, MicrosoftError
from .mail import MailError, MailService
from .outlook import OutlookComCalendarSource, OutlookError, outlook_available
from typing import Literal
from .pipeline import Pipeline, meeting_payload
from .recap import RecapMailer
from .scheduler import CalendarScheduler
from .speech import (Diarizer, ModelUnavailable, SherpaDiarizer, Transcriber, build_utterances, create_transcriber,
                     language_mode, transcription_info)
from .summarize import LLM, ask, validate_model_name
from .transcriptions import FORMATS, render, transcribe_upload, title_from_transcript
from .tasks import TaskError, TaskExporter, meeting_tasks, tasks_ics

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"


class FreshStaticFiles(StaticFiles):
    """Oberflächendateien beim erneuten Laden stets beim Server abgleichen."""

    async def get_response(self, path: str, scope: dict) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response
ALLOWED_EXT = {".mp3", ".mp4", ".wav", ".m4a", ".webm", ".ogg", ".oga", ".opus", ".flac", ".aac", ".mov", ".mkv"}
# Zusätzliche Endungen, die OpenAI bei /v1/audio/transcriptions annimmt.
TRANSCRIBE_EXT = ALLOWED_EXT | {".mpeg", ".mpga"}


class CorrectionIn(BaseModel):
    enabled: bool = False
    model: str = ""
    vocabulary: list[str] = []


class JarvisSettingsIn(BaseModel):
    workdir: str = ""  # Startverzeichnis des Antwort-Harness; leer = nicht gesetzt


class JarvisTaskIn(BaseModel):
    # „auftrag" als Alias, weil Voice-Agenten das Feld gern so nennen (422 vermeiden)
    task: str = Field(min_length=1, max_length=2000, validation_alias=AliasChoices("task", "auftrag"))
    engine: Literal["t3", "vibe"] = "t3"  # vibe = headless Mistral Vibe CLI auf dem Mac
    project: str = Field("", max_length=500)  # optional: abweichendes Arbeitsverzeichnis


class TranscriptVersionIn(BaseModel):
    version: Literal["original", "corrected"]


class MeetingPatch(BaseModel):
    title: str | None = None
    speakers: dict[str, str] | None = None
    labels: list[str] | None = None  # None = unverändert, [] = Labels entfernen


class BulkDeleteIn(BaseModel):
    ids: list[int]


class ClassifyAllIn(BaseModel):
    """Backfill-Optionen: nur Meetings ohne bisherige Labels neu klassifizieren."""

    only_unlabeled: bool = False


class BookmarkIn(BaseModel):
    start: float
    end: float
    kind: str = "soundbite"
    note: str = ""


class CaptureStart(BaseModel):
    """Explizit gestartete, lokale Aufnahme eines Betriebssystem-Audioeingangs."""

    device: str
    title: str = ""
    num_speakers: int | None = None
    channels: int = 2
    sample_rate: int = 48_000
    language: str | None = None
    target: str = ""


class RetranscribeIn(BaseModel):
    language: str


class Question(BaseModel):
    question: str


class BotIn(BaseModel):
    meeting_url: str
    title: str | None = None
    join_at: float | None = None  # Unix-Zeit; leer = sofort
    platform: str | None = None   # automatisch erkannt; "web" = beliebige Webseite


class KeyIn(BaseModel):
    name: str


class WebhookIn(BaseModel):
    url: str
    events: list[str] = ["*"]
    secret: str | None = None


class CalendarSourceIn(BaseModel):
    """Neue gespeicherte Kalenderquelle: ICS (Expertenoption) oder CalDAV."""

    kind: str                     # "ics" oder "caldav"
    label: str = ""
    url: str = ""                 # ICS-Adresse/-Datei oder CalDAV-Kalender-Kollektion
    server_url: str = ""          # CalDAV-Server für die automatische Erkennung
    provider: str = ""            # Preset-Schlüssel aus config.CALDAV_PRESETS
    username: str = ""
    password: str = ""
    own_email: str = ""


class CalendarSourcePatch(BaseModel):
    label: str | None = None
    enabled: bool | None = None
    url: str | None = None
    server_url: str | None = None
    username: str | None = None
    password: str | None = None
    own_email: str | None = None


class GoogleClientIn(BaseModel):
    client_id: str
    client_secret: str


class GoogleSettingsIn(BaseModel):
    auto_join: bool | None = None
    send_recap: bool | None = None
    recap_to_attendees: bool | None = None


class MicrosoftClientIn(BaseModel):
    client_id: str
    client_secret: str = ""


class MicrosoftSettingsIn(BaseModel):
    auto_join: bool | None = None
    send_recap: bool | None = None
    recap_to_attendees: bool | None = None


class EmailSettingsIn(BaseModel):
    provider: str | None = None
    host: str | None = None
    port: int | None = None
    user: str | None = None
    password: str | None = None
    sender: str | None = None
    tls: str | None = None
    send_recap: bool | None = None
    recap_to_attendees: bool | None = None


class TaskExportIn(BaseModel):
    target: str


class ProviderIn(BaseModel):
    provider: str
    url: str
    api_key: str | None = None
    model: str
    timeout: float = 300
    external_confirmed: bool = False


class LocalModelIn(BaseModel):
    model: str
    max_tokens: int | None = None
    reasoning_effort: str | None = None
    compatible_parameters: bool = False


class PullIn(BaseModel):
    model: str


class CliImportIn(BaseModel):
    source: str
    external_confirmed: bool = False
    api_key: str | None = None


# Deutsche Anleitung für den Fall, dass kein lokaler LLM-Server läuft (Standard: Ollama).
OLLAMA_SETUP_STEPS = [
    {"title": "Ollama installieren",
     "text": "Gratis-Download für Mac, Windows und Linux unter",
     "link": "https://ollama.com/download", "link_label": "ollama.com/download"},
    {"title": "Ollama starten",
     "text": "Die Ollama-App öffnen oder „ollama serve“ im Terminal ausführen – "
             "der Server läuft dann lokal unter http://localhost:11434."},
    {"title": "Danach hier „Erneut prüfen“",
     "text": "Sobald der Server erreichbar ist, kann die App das Modell direkt laden "
             "(ca. 5 GB Download, bleibt auf diesem Rechner)."},
]


def create_app(settings: Settings | None = None, transcriber: Transcriber | None = None,
               diarizer: Diarizer | None = None, llm: LLM | None = None,
               google: GoogleClient | None = None, background: bool = True,
               classifier: Classifier | None = None) -> FastAPI:
    s = settings or Settings()
    s.ensure_dirs()
    db = Database(s.db_path)
    auth.ensure_stable_api_key(db)  # iPhone/Tunnel-Key persistent im Schlüsselbund (01.12.)
    custom_transcriber = transcriber is not None
    default_mode = language_mode(None, s.asr_language)
    if transcriber is None:
        transcriber = create_transcriber(s)
    engines = {}
    engines_lock = threading.Lock()

    def select_transcriber(language: str | None = None) -> Transcriber:
        mode = language_mode(language, default_mode)
        if custom_transcriber:
            return pipeline.transcriber
        candidate = create_transcriber(s, mode)
        info = candidate.asr_info
        key = (info["model"], info["model_path"], info["quantization"])
        with engines_lock:
            return engines.setdefault(key, candidate)

    if not custom_transcriber:
        info = transcriber.asr_info
        engines[(info["model"], info["model_path"], info["quantization"])] = transcriber
    if diarizer is None and s.diarization:
        diarizer = SherpaDiarizer(s.models_dir, s.diarization_threshold)
    if llm is None:
        llm = LLM(s)
    if classifier is None:
        # Lokales ONNX-Modell (Issue #61), wenn unter <data_dir>/models/classifier vorhanden,
        # sonst Keyword-Heuristik.
        classifier = LocalModelClassifier.default(s.data_dir) or KeywordClassifier()
    events = EventBus(db)
    pipeline = Pipeline(db, s.media_dir, transcriber, diarizer, llm, events,
                        select_transcriber=None if custom_transcriber else select_transcriber,
                        default_language=default_mode, dominant_share=s.dominant_speaker_share,
                        classifier=classifier, labels_file=s.labels_file)
    capture = HardwareRecorder(s.data_dir / "captures")
    capture_lock = threading.RLock()
    speech_detector = SpeechDetector(Path(s.asr_vad_path).expanduser() if s.asr_vad_path
                                     else s.models_dir / "silero-vad-onnx")
    google = google or GoogleClient(s, db)
    microsoft = MicrosoftClient(s, db)
    mail = MailService(s, db, google, microsoft)
    task_exporter = TaskExporter(db, microsoft)
    events.subscribe(RecapMailer(mail, s.public_url))
    from .bot.runner import BotManager

    bots = BotManager(s, db, pipeline, events, tick_seconds=5.0 if background else 3600)

    def stored_source(row: dict):
        """Gespeicherte Quelle aus der Datenbank als CalendarSource-Objekt."""
        cfg = row["config"]
        if row["kind"] == "ics":
            return IcsCalendarSource(f"ics-{row['id']}", row["label"], cfg.get("url", ""),
                                     own_email=cfg.get("own_email", ""), enabled=row["enabled"],
                                     base_dir=s.data_dir)
        if row["kind"] == "outlook":
            return OutlookComCalendarSource(f"outlook-{row['id']}", row["label"], enabled=row["enabled"])
        return CalDavCalendarSource(f"caldav-{row['id']}", row["label"],
                                    server_url=cfg.get("server_url", ""),
                                    calendar_url=cfg.get("url", ""),
                                    username=cfg.get("username", ""),
                                    password=cfg.get("password", ""),
                                    own_email=cfg.get("own_email", ""),
                                    enabled=row["enabled"])

    def build_sources() -> list:
        sources: list = [GoogleCalendarSource(google), MicrosoftCalendarSource(microsoft)]
        for row in db.list_calendar_sources():
            sources.append(stored_source(row))
        return sources

    def refresh_sources() -> None:
        """Quellenliste des Schedulers nach Änderungen neu aufbauen."""
        calendar.sources = build_sources()

    calendar = CalendarScheduler(db, build_sources(), s.calendar_poll_seconds, s.jitsi_hosts, s.bbb_hosts)
    if background:
        calendar.start()

    # Nach einem Neustart unterbrochene Jobs erneut einreihen.
    for m in db.list_meetings():
        if m["status"] not in ("done", "error"):
            pipeline.submit(m["id"])

    # MCP über streamable HTTP auf /mcp/ — für externe Agenten (z. B. Mistral Voice Agent als
    # MCP-Connector hinter einem Tunnel). DNS-Rebinding-Schutz aus, weil der Host über den Tunnel
    # nicht localhost ist; Auth läuft über die Middleware unten (gleiche Regeln wie /api).
    from .mcp_server import server as mcp_server
    from mcp.server.transport_security import TransportSecuritySettings
    mcp_asgi = mcp_server.streamable_http_app(
        streamable_http_path="/",
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # Mounts bekommen kein eigenes Lifespan — den Session-Manager des MCP-Servers hier starten.
        async with mcp_server.session_manager.run():
            yield

    app = FastAPI(
        title="Koprotokoll API",
        description="Lokaler Meeting-Assistent: Bots, Transkripte (Parakeet), Zusammenfassungen, Suche, "
                    "Webhooks und Google-Integration. Authentifizierung: `Authorization: Bearer kp_…` "
                    "(lokale Anfragen ohne Proxy brauchen keinen Schlüssel). MCP-Endpunkt: `/mcp/`.",
        version="2.0",
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def mcp_auth(request: Request, call_next):
        if request.url.path.startswith("/mcp"):
            try:
                auth.require_auth(request)
            except HTTPException as exc:
                return JSONResponse({"detail": exc.detail}, status_code=exc.status_code,
                                    headers=getattr(exc, "headers", None))
        return await call_next(request)
    app.state.db, app.state.pipeline, app.state.settings, app.state.capture = db, pipeline, s, capture
    app.state.speech_detector = speech_detector
    app.state.capture_request = {}
    app.state.last_capture = {}
    app.state.capture_clock = time.monotonic
    app.state.capture_stop_event = threading.Event()

    def check_capture_silence(request: dict) -> bool:
        with capture_lock:
            if app.state.capture_request is not request:
                return False
            speech = None
            try:
                tracks = capture.speech_audio()
                if tracks and all(track is not None for track in tracks):
                    speech = any(speech_detector.has_speech(track) for track in tracks)
                    app.state.capture_warning = None
            except Exception as exc:
                app.state.capture_warning = f"Automatischer Stopp nicht verfügbar: {exc}"
            if app.state.capture_timer.check(speech, app.state.capture_clock()):
                try:
                    save_hardware_capture("silence")
                except HTTPException as exc:
                    app.state.last_capture = {"error": exc.detail}
                return False
            return True

    app.state.check_capture_silence = check_capture_silence
    app.state.events, app.state.bots, app.state.google, app.state.calendar = events, bots, google, calendar
    api = APIRouter(dependencies=[Depends(auth.require_auth)])
    public = APIRouter()

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error: RequestValidationError):
        if request.url.path in ("/api/llm/provider", "/api/integrations/email", "/api/integrations/microsoft/client", "/api/integrations/google/client"):
            details = [{key: value for key, value in item.items() if key not in ("input", "ctx")}
                       for item in error.errors()]
            return JSONResponse(status_code=422, content={"detail": details})
        return await request_validation_exception_handler(request, error)

    @api.get("/api/integrations/email", tags=["email"])
    def email_status():
        return mail.status()

    @api.put("/api/integrations/email", tags=["email"])
    def email_settings(body: EmailSettingsIn):
        try:
            return mail.update(body.model_dump(exclude_none=True))
        except MailError as e:
            raise HTTPException(400, str(e)) from e

    @api.post("/api/integrations/email/test", tags=["email"])
    def email_test():
        try:
            own = mail.own_email()
            if not own:
                raise MailError("Eigene E-Mail-Adresse fehlt. Bitte den Mailweg einrichten.")
            mail.send([own], "Koprotokoll: Test-Mail", "Der Mailversand funktioniert.",
                      "<p>Der Mailversand funktioniert.</p>")
        except (MailError, GoogleError, MicrosoftError, OSError) as e:
            raise HTTPException(400, str(e)) from e
        return {"ok": True}

    def meeting_or_404(meeting_id: int) -> dict:
        m = db.get_meeting(meeting_id)
        if m is None:
            raise HTTPException(404, "Meeting nicht gefunden")
        return m

    def _delete_meeting_files(m: dict) -> None:
        """Datenbankzeile und Audiodateien eines Meetings entfernen (nur media_dir)."""
        db.delete_meeting(m["id"])
        files = list(s.media_dir.glob(f"{m['id']}.*"))
        if m["audio_path"]:
            files.append(Path(m["audio_path"]))
        for p in files:
            if p.resolve().parent == s.media_dir.resolve():
                p.unlink(missing_ok=True)

    def safe_download_name(title: str, suffix: str) -> str:
        """Dateiname für Downloads: Umlaute aufschreiben, Sonderzeichen ersetzen."""
        name = title or "aufnahme"
        for umlaut, ascii_ersatz in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"),
                                     ("Ä", "Ae"), ("Ö", "Oe"), ("Ü", "Ue"), ("ß", "ss")):
            name = name.replace(umlaut, ascii_ersatz)
        name = re.sub(r"[^\w.-]+", "_", name).strip("._")[:80] or "aufnahme"
        return f"{name}{suffix}"

    def audio_file(meeting_id: int, m: dict) -> Path | None:
        """Audiodatei eines Meetings: bevorzugt die WAV-Fassung, sonst die Originaldatei."""
        wav = s.media_dir / f"{meeting_id}.wav"
        if wav.is_file():
            return wav
        path = Path(m.get("audio_path") or "")
        return path if path.is_file() else None

    def finished_meeting(meeting_id: int) -> dict:
        meeting = meeting_or_404(meeting_id)
        if meeting["status"] != "done":
            raise HTTPException(409, "Das Meeting muss zuerst fertig ausgewertet sein.")
        return meeting

    def tasks_for(meeting_id: int) -> list[dict]:
        meeting = finished_meeting(meeting_id)
        try:
            return meeting_tasks(meeting, db.get_segments(meeting_id), s.public_url, db.task_namespace())
        except TaskError as e:
            raise HTTPException(400, str(e)) from e

    @api.get("/api/tasks/targets", tags=["tasks"])
    def task_targets():
        return task_exporter.targets()

    @api.get("/api/meetings/{meeting_id}/aufgaben.ics", tags=["tasks"])
    def download_tasks(meeting_id: int):
        return Response(tasks_ics(tasks_for(meeting_id)), media_type="text/calendar",
                        headers={"Content-Disposition": f'attachment; filename="meeting-{meeting_id}-aufgaben.ics"'})

    @api.post("/api/meetings/{meeting_id}/tasks/export", tags=["tasks"])
    def write_tasks(meeting_id: int, body: TaskExportIn):
        tasks = tasks_for(meeting_id)
        try:
            return task_exporter.export(body.target, tasks)
        except (TaskError, CalDavError, MicrosoftError) as e:
            raise HTTPException(400, str(e)) from e
        except Exception:
            raise HTTPException(400, "Aufgabenexport fehlgeschlagen. Bereits angelegte Aufgaben bleiben erhalten; Verbindung prüfen und erneut exportieren.") from None

    @api.get("/api/integrations/email/drafts", tags=["email"])
    def email_draft_targets(request: Request):
        return {"targets": draft_targets(auth.is_local(request))}

    @api.get("/api/meetings/{meeting_id}/recap.eml", tags=["email"])
    def download_recap_eml(meeting_id: int):
        try:
            content = recap_eml(finished_meeting(meeting_id), s.public_url, mail.own_email())
        except MailError as e:
            raise HTTPException(400, str(e)) from e
        return Response(content, media_type="message/rfc822",
                        headers={"Content-Disposition": f'attachment; filename="meeting-{meeting_id}.eml"'})

    @api.post("/api/meetings/{meeting_id}/recap/draft", tags=["email"])
    def create_recap_draft(meeting_id: int, request: Request, ziel: str):
        if not auth.is_local(request):
            raise HTTPException(403, "Native Mailprogramme können nur direkt am Server geöffnet werden. EML-Datei herunterladen.")
        try:
            open_draft(ziel, finished_meeting(meeting_id), s.public_url, s.data_dir)
        except MailError as e:
            raise HTTPException(400, str(e)) from e
        return {"ok": True}

    @api.get("/api/transcript-correction")
    def correction_settings():
        return db.correction_settings()

    @api.put("/api/transcript-correction")
    def save_correction_settings(body: CorrectionIn):
        if (body.enabled and not body.model.strip()) or len(body.model) > 200:
            raise HTTPException(400, "Bitte ein Korrekturmodell angeben.")
        if len(body.vocabulary) > 200 or any(not word.strip() or len(word) > 100 for word in body.vocabulary):
            raise HTTPException(400, "Wortliste: höchstens 200 Begriffe mit je 100 Zeichen.")
        db.set_kv("transcript_correction", {**body.model_dump(), "model": body.model.strip()})
        return db.correction_settings()

    @api.put("/api/meetings/{meeting_id}/transcript-version")
    def select_transcript(meeting_id: int, body: TranscriptVersionIn):
        if db.get_meeting(meeting_id) is None:
            raise HTTPException(404, "Meeting nicht gefunden.")
        db.select_transcript(meeting_id, body.version)
        return {"ok": True}

    @api.put("/api/llm/provider")
    def save_provider(body: ProviderIn):
        from urllib.parse import urlsplit
        from .config import external_llm
        import math
        url = body.url.strip().rstrip("/")
        try:
            parsed = urlsplit(url)
            parsed.port
        except ValueError:
            raise HTTPException(400, "Ungültige Basis-URL.")
        if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username
                or parsed.password or parsed.query or parsed.fragment):
            raise HTTPException(400, "Bitte eine HTTP(S)-Basis-URL ohne Zugangsdaten eingeben.")
        if body.provider not in ("ollama", "openai", "mistral", "other") or not body.model.strip():
            raise HTTPException(400, "Anbieter und Modellname prüfen.")
        if not math.isfinite(body.timeout) or not 0.01 <= body.timeout <= 3600:
            raise HTTPException(400, "Timeout muss zwischen 0,01 und 3600 Sekunden liegen.")
        effective = os.environ.get("KOPROTOKOLL_LLM_URL", url)
        if external_llm(effective) and not body.external_confirmed:
            raise HTTPException(400, "Transkripttext wird an diesen Dienst gesendet. Bitte ausdrücklich bestätigen.")
        values = dict(provider=body.provider, url=url, model=body.model.strip(), timeout=body.timeout,
                      confirmed_url=effective if body.external_confirmed else None)
        if body.api_key is not None:
            if any(ord(c) < 32 or ord(c) > 126 for c in body.api_key):
                raise HTTPException(400, "API-Schlüssel enthält ungültige Zeichen.")
            values["api_key"] = body.api_key
        s.save_provider(values)
        return {"ok": True}

    @api.post("/api/llm/test")
    def test_provider():
        state = local_model()
        if state.get("model_present"):
            try:
                llm.chat("Antworte kurz.", "Antworte mit OK.")
                state["inference"] = "erfolgreich"
            except Exception:
                state["inference"] = "fehlgeschlagen (Antwort, Zugang oder Timeout prüfen)"
        return state

    @api.get("/api/llm")
    def local_model():
        state = llm.status() if isinstance(llm, LLM) else dict(models=[], model=s.llm_model, url=s.llm_base_url, available=llm.available(), message="Modellstatus nicht verfügbar.")
        from .config import external_llm
        return {**state, "provider": s.llm_provider, "timeout": s.llm_timeout,
                "api_key_set": bool(s.llm_api_key), "external": external_llm(s.llm_base_url),
                "external_confirmed": s.llm_external_confirmed,
                "env_overrides": [key for key, attr, env in s.llm_fields() if env in os.environ],
                "model_env_override": "KOPROTOKOLL_LLM_MODEL" in os.environ,
                "max_tokens": s.llm_max_tokens, "reasoning_effort": s.llm_reasoning_effort}

    @api.put("/api/llm")
    def select_local_model(body: LocalModelIn):
        if body.model not in llm.status()["models"]:
            raise HTTPException(400, "Bitte ein vorhandenes Modell auswählen.")
        if body.max_tokens is not None and not 1 <= body.max_tokens <= 32768:
            raise HTTPException(400, "Ausgabelimit muss zwischen 1 und 32768 liegen.")
        if body.reasoning_effort not in (None, "none", "low", "medium", "high"):
            raise HTTPException(400, "Ungültige Thinking-Einstellung.")
        if (body.max_tokens is not None or body.reasoning_effort is not None) and not body.compatible_parameters:
            raise HTTPException(400, "Unterstützung der optionalen Parameter für Server und Modell bestätigen.")
        s.save_llm(body.model, body.max_tokens, body.reasoning_effort)
        return local_model()

    # ---------------------------------------------- Sprachmodell einrichten
    pull_lock = threading.Lock()
    pull_state: dict = {"running": False, "model": None, "status": "", "total": 0, "completed": 0,
                        "done": False, "error": None, "cancel": None}

    def pull_snapshot() -> dict:
        with pull_lock:
            return {k: v for k, v in pull_state.items() if k != "cancel"}

    def _pull_progress(model: str, status_text: str, total: int, completed: int) -> None:
        with pull_lock:
            pull_state.update(running=True, model=model, status=status_text, total=total,
                              completed=completed, done=False, error=None)

    def _run_pull(model: str) -> None:
        cancel = threading.Event()
        with pull_lock:
            pull_state.update(running=True, model=model, status="gestartet", total=0, completed=0,
                              done=False, error=None, cancel=cancel)
        try:
            llm.pull_model(model, progress=lambda st, t, c: _pull_progress(model, st, t, c), cancel=cancel)
            with pull_lock:
                pull_state.update(running=False, status="success", done=True)
        except Exception as e:  # noqa: BLE001 – ein abgebrochener/fehlerhafter Download darf den Server nicht stoppen
            with pull_lock:
                pull_state.update(running=False, done=True,
                                  status="abgebrochen" if cancel.is_set() else "fehler",
                                  error=None if cancel.is_set() else str(e)[:300])
        finally:
            with pull_lock:
                pull_state["cancel"] = None

    @api.get("/api/llm/setup")
    def llm_setup():
        """Was fehlt, damit ein lokales Sprachmodell läuft – und welcher Schritt als Nächstes ansteht."""
        if isinstance(llm, LLM):
            state = llm.status()
        else:
            state = dict(models=[], model=s.llm_model, url=s.llm_base_url, available=False, enabled=True,
                         reason="unavailable", server_reachable=False, model_present=False,
                         message="Modellstatus nicht verfügbar.")
        supported = isinstance(llm, LLM) and llm.pull_supported()
        reason = state.get("reason")
        from .config import external_llm
        if reason in ("disabled", "external_blocked", "unavailable"):
            step = "disabled"
        elif not state.get("server_reachable"):
            # Ohne lokalen Server: Ollama-Anleitung; externer Endpunkt: Verbindung prüfen.
            step = "install_server" if not external_llm(s.llm_base_url) else "check_endpoint"
        elif not state.get("model_present"):
            step = "pull_model" if supported else "select_model"
        else:
            step = "ready"
        return {**state, "provider": s.llm_provider, "pull_supported": supported, "setup_step": step,
                "suggested_model": s.llm_model, "size_hint": "ca. 5 GB",
                "instructions": OLLAMA_SETUP_STEPS if step == "install_server" else []}

    @api.post("/api/llm/pull", status_code=201)
    def start_pull(body: PullIn):
        """Lädt das Modell über die lokale Ollama-API; Fortschritt siehe GET /api/llm/pull."""
        if not isinstance(llm, LLM) or not llm.pull_supported():
            raise HTTPException(400, "Modell-Download wird nur für einen lokalen Ollama-Server unterstützt "
                                     "(Anbieter „ollama“, lokale URL).")
        try:
            model = validate_model_name(body.model)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        with pull_lock:
            if pull_state["running"]:
                raise HTTPException(409, "Es läuft bereits ein Modell-Download.")
            pull_state.update(running=True, model=model, status="gestartet", total=0, completed=0,
                              done=False, error=None)
        threading.Thread(target=_run_pull, args=(model,), name="llm-pull", daemon=True).start()
        return pull_snapshot()

    @api.get("/api/llm/pull")
    def pull_progress():
        return {**pull_snapshot(), "supported": isinstance(llm, LLM) and llm.pull_supported()}

    @api.post("/api/llm/pull/cancel")
    def cancel_pull():
        with pull_lock:
            running = pull_state["running"]
            cancel = pull_state.get("cancel")
        if not running or cancel is None:
            raise HTTPException(409, "Es läuft gerade kein Download.")
        cancel.set()
        if isinstance(llm, LLM):
            llm.cancel_pull()
        return {"cancelled": True}

    @api.get("/api/llm/cli-sources")
    def llm_cli_sources():
        """Gefundene Coding-CLI-Quellen (z. B. Vibe) – ohne Schlüsselmaterial."""
        return {"sources": cli_llm.cli_sources()}

    @api.post("/api/llm/cli-import")
    def llm_cli_import(body: CliImportIn):
        """Übernimmt Endpunkt und Modell aus der Coding CLI; Schlüssel bleibt lokal (0600)."""
        from .config import external_llm
        try:
            imported = cli_llm.import_cli_source(body.source)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        model = imported["model"].strip()
        if not model or len(model) > 200:
            raise HTTPException(400, "Modellname aus der CLI-Konfiguration ist ungültig.")
        key = (body.api_key or "").strip() or imported["api_key"] or ""
        if not key:
            raise HTTPException(400, "In der CLI wurde kein API-Schlüssel gefunden (Umgebung "
                                     "MISTRAL_API_KEY oder macOS-Schlüsselbund). Bitte einmal direkt eintragen.")
        if not cli_llm.valid_api_key(key):
            raise HTTPException(400, "API-Schlüssel enthält ungültige Zeichen.")
        effective = os.environ.get("KOPROTOKOLL_LLM_URL", imported["url"])
        if external_llm(effective) and not body.external_confirmed:
            raise HTTPException(400, "Transkripttext wird an diesen Dienst gesendet. Bitte ausdrücklich bestätigen.")
        s.save_provider(dict(provider=imported["provider"], url=imported["url"], model=model,
                             timeout=s.llm_timeout, api_key=key,
                             confirmed_url=effective if body.external_confirmed else None))
        return local_model()

    @api.get("/api/status")
    def status():
        return {
            "asr_model": transcription_info(transcriber, default_mode)["model"],
            "asr": transcription_info(transcriber, default_mode),
            "diarization": diarizer is not None,
            "jarvis_call": s.jarvis_enabled,
            "llm": llm.status() if isinstance(llm, LLM) else {"available": llm.available(), "model": s.llm_model, "url": s.llm_base_url},
        }

    def call_model() -> LLM:
        if not s.jarvis_enabled:
            raise HTTPException(503, "Jarvis ist deaktiviert (KOPROTOKOLL_JARVIS=0).")
        if not (s.jarvis_voice_id or s.jarvis_ref_audio):
            raise HTTPException(503, "Für Jarvis ist noch keine Stimme eingerichtet.")
        if not isinstance(llm, LLM) or not (s.llm_enabled or s.call_answer_cmd):
            raise HTTPException(503, "Für Jarvis ist noch keine Antwort-Konfiguration eingerichtet.")
        source = llm.snapshot()
        if external_llm(source.s.llm_base_url) and not source.s.llm_external_confirmed:
            raise HTTPException(403, "Bitte bestätige zuerst in Koprotokoll die Übertragung an den Sprachdienst.")
        return source

    @api.get("/api/jarvis/call", tags=["jarvis"])
    def jarvis_call_status():
        """Prüfen, ob auf diesem Server ein Browsergespräch möglich ist."""
        call_model()
        return {"ready": True}

    @api.post("/api/jarvis/call", tags=["jarvis"])
    def jarvis_call(file: UploadFile = File(...), history: str = Form("[]", max_length=24000),
                    session: str = Form("", max_length=64)):
        """Eine Wortmeldung beantworten. Die Antwort kommt satzweise als Ereignisstrom."""
        from .jarvis_call import CALL_HISTORY, MAX_AUDIO_BYTES, call_events, validate_audio

        source = call_model()
        data = file.file.read(MAX_AUDIO_BYTES + 1)
        if len(data) > MAX_AUDIO_BYTES:
            raise HTTPException(413, "Die Aufnahme ist zu groß. Sprich in kürzeren Abschnitten.")
        try:
            conversation = CALL_HISTORY.validate_json(history)
        except ValidationError as exc:
            raise HTTPException(400, "Ungültiger Gesprächsverlauf.") from exc
        try:
            validate_audio(data)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        # Anruf ist deutsch: Parakeet v3 (auto) gab deutsches Gesprochenes teils als Englisch
        # aus (Mitschnitt 29.11.: „…keinen Zugang zu meinen Repositories“ → „I don't ask the two
        # bouts to mine repositories“). Deshalb im Auto-Modus Primeline (de) fürs Gespräch;
        # eine explizit konfigurierte Sprache (KOPROTOKOLL_ASR_LANGUAGE) gewinnt.
        call_language = "de" if s.asr_language == "auto" else None
        return StreamingResponse(call_events(data, select_transcriber(call_language), source,
                                             conversation, session=session.strip()[:64]),
                                 media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @api.get("/api/jarvis/config", tags=["jarvis"])
    def jarvis_config():
        """Anruf-Konfiguration ohne Schlüsselmaterial: Stimme, Kontext, Startverzeichnis."""
        # gleiche Priorität wie build_tts_body: voice_id gewinnt vor ref_audio
        if s.jarvis_voice_id:
            voice = {"type": "voice_id", "id": s.jarvis_voice_id}
        elif s.jarvis_ref_audio:
            voice = {"type": "ref_audio", "file": s.jarvis_ref_audio}
        else:
            voice = {"type": "none"}
        return {"workdir": s.jarvis_workdir,
                "context_cmd_set": bool(s.jarvis_context_cmd),
                "answer_cmd_set": bool(s.call_answer_cmd),
                "tts_model": s.jarvis_tts_model,
                "voice": voice}

    @api.post("/api/jarvis/settings", tags=["jarvis"])
    def jarvis_save_settings(body: JarvisSettingsIn):
        """Startverzeichnis (workdir) für den Antwort-Harness setzen; bleibt gespeichert."""
        workdir = (body.workdir or "").strip()
        if workdir:
            path = Path(workdir).expanduser()
            if not path.is_dir():
                raise HTTPException(400, "Der Pfad existiert nicht oder ist kein Verzeichnis.")
            workdir = str(path)
        s.save_jarvis_settings({"workdir": workdir})
        return {"workdir": s.jarvis_workdir}

    @api.get("/api/jarvis/calls", tags=["jarvis"])
    def jarvis_calls():
        """Gespeicherte Anruf-Wortmeldungen (neueste zuerst, max. 50)."""
        calls_dir = s.data_dir / "jarvis" / "calls"
        out = []
        if calls_dir.is_dir():
            for path in sorted(calls_dir.glob("*.json"), reverse=True)[:50]:
                try:
                    record = json.loads(path.read_text())
                except (OSError, ValueError):
                    continue
                out.append({"name": path.name, "ts": record.get("ts"),
                            "question": record.get("question", ""), "answer": record.get("answer", "")})
        return {"calls": out}

    @api.get("/api/jarvis/calls/{name}", tags=["jarvis"])
    def jarvis_call_read(name: str):
        """Eine gespeicherte Anruf-Wortmeldung komplett lesen."""
        if not re.fullmatch(r"[0-9A-Za-z-]+\.json", name):
            raise HTTPException(400, "Ungültiger Name.")
        path = s.data_dir / "jarvis" / "calls" / name
        if not path.is_file():
            raise HTTPException(404, "Nicht gefunden.")
        return json.loads(path.read_text())

    @api.post("/api/jarvis/task", tags=["jarvis"])
    def jarvis_task_start(body: JarvisTaskIn):
        """Arbeitsauftrag für einen externen Voice-Agenten (Tool-Call) annehmen.

        Startet sofort einen T3-Thread oder einen headless Vibe-Lauf und antwortet mit der
        Auftrags-ID; das Ergebnis holt der Agent später über GET /api/jarvis/task/{id} ab.
        """
        from . import jarvis_tasks
        try:
            entry = jarvis_tasks.start_task(s, body.task.strip(), engine=body.engine,
                                            project=body.project.strip())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return jarvis_tasks.public(entry)

    @api.get("/api/jarvis/tasks", tags=["jarvis"])
    def jarvis_tasks_list():
        """Letzte Voice-Agent-Aufträge (neueste zuerst, max. 50)."""
        from . import jarvis_tasks
        return {"tasks": [jarvis_tasks.public(e) for e in jarvis_tasks.load_tasks(s)[:50]]}

    @api.get("/api/jarvis/review", tags=["jarvis"])
    def jarvis_review_pending():
        """Anrufe, die noch kein Review gesehen haben (Auto-Feedback, siehe review-pending.json)."""
        from . import jarvis_tasks
        pending = jarvis_tasks.load_pending_review(s)
        return {"count": len(pending), "pending": pending}

    @api.post("/api/jarvis/review", tags=["jarvis"])
    def jarvis_review_start():
        """Startet EINEN Review-Auftrag (T3-Thread im Projekt kompass), der alle pending
        Anrufe aus data/jarvis/calls/ auswertet: wiederkehrende Probleme finden, Verbesserungen
        für den Voice-Agenten (STT-Bias, Instructions, Tools) vorschlagen und im Kompass
        (ideen/jarvis-wake-word-pipeline.md) eintragen. Leert danach die Pending-Liste."""
        from . import jarvis_tasks
        pending = jarvis_tasks.load_pending_review(s)
        if not pending:
            raise HTTPException(404, "Keine pending Anrufe vorhanden.")
        names = ", ".join(e["name"] for e in pending)
        task = (
            "Review der Jarvis-Sprachanrufe (Auto-Feedback-Schleife). Lies die Mitschnitte "
            f"data/jarvis/calls/{names} (JSON mit question/answer/outcome) im Koprotokoll-Repo. "
            "Finde wiederkehrende Probleme und Verbesserungen für den Voice-Agenten „Jarvis (lokal)“ "
            "bei Mistral (STT context_bias, Instructions, MCP-Tools in koprotokoll/mcp_server.py). "
            "Trage konkrete, begründete Vorschläge in ~/Documents/Dev/kompass/ideen/"
            "jarvis-wake-word-pipeline.md ein (neuer datierter Abschnitt). Ändere nichts an der "
            "Agent-Konfig oder am Code selbst — nur Analyse und Vorschläge im Kompass."
        )
        entry = jarvis_tasks.start_task(s, task, engine="t3", project="kompass")
        jarvis_tasks.clear_pending_review(s)
        return jarvis_tasks.public(entry)

    @api.get("/api/jarvis/task/{task_id}", tags=["jarvis"])
    def jarvis_task_read(task_id: str):
        """Stand/Ergebnis eines Voice-Agent-Auftrags (aktualisiert den Zustand nebenbei).
        task_id „latest" liefert den neuesten Auftrag — praktisch für Agenten, die die ID
        aus einem earlier Tool-Call verloren haben."""
        from . import jarvis_tasks
        if task_id == "latest":
            entries = jarvis_tasks.load_tasks(s)
            if not entries:
                raise HTTPException(404, "Noch kein Auftrag vorhanden.")
            entry = jarvis_tasks.task_status(s, entries[0]["id"])
            return jarvis_tasks.public(entry) if entry else jarvis_tasks.public(entries[0])
        if not re.fullmatch(r"[0-9a-f]{32}", task_id):
            raise HTTPException(400, "Ungültige Auftrags-ID.")
        entry = jarvis_tasks.task_status(s, task_id)
        if entry is None:
            raise HTTPException(404, "Auftrag nicht gefunden.")
        return jarvis_tasks.public(entry)

    @api.get("/api/jarvis", tags=["jarvis"])
    def jarvis_jobs():
        """Alle gespeicherten Assistent-Jobs (neueste zuletzt)."""
        from . import jarvis
        return {"enabled": s.jarvis_enabled, "jobs": jarvis.list_jobs(s.data_dir / "jarvis")}

    @api.get("/api/jarvis/latest", tags=["jarvis"])
    def jarvis_latest():
        from . import jarvis
        job = jarvis.latest_job(s.data_dir / "jarvis")
        if job is None:
            raise HTTPException(404, "Kein Assistent-Job vorhanden")
        return job

    @api.post("/api/jarvis/run/{meeting_id}", tags=["jarvis"])
    def jarvis_run(meeting_id: int):
        """Assistent für ein fertiges Meeting manuell auslösen."""
        from . import jarvis
        if not s.jarvis_enabled:
            raise HTTPException(400, "Assistent-Hook ist deaktiviert (KOPROTOKOLL_JARVIS=0)")
        if not isinstance(llm, LLM):
            raise HTTPException(400, "Kein LLM konfiguriert")
        result = jarvis.maybe_run(db, meeting_id, llm, s, s.data_dir / "jarvis")
        if result is None:
            raise HTTPException(400, "Hook nicht aktiv")
        return result

    @api.get("/api/jarvis/audio/latest", tags=["jarvis"])
    def jarvis_audio_latest(wait: int = 0, partial: int = 0):
        """Neueste Audio-Antwort. wait>0: long-poll bis neuer Job (ts >= Request-Start). partial=1:
        liefert die Datei sofort, sobald sie (auch unfertig, status streaming) existiert."""
        import time as _time
        from . import jarvis
        t0 = _time.time()
        deadline = t0 + min(max(wait, 0), 300)
        while True:
            job = jarvis.latest_job(s.data_dir / "jarvis")
            if job and job.get("audio") and (partial or job.get("ts", 0) >= t0 - 2):
                mt = "audio/wav" if job["audio"].endswith(".wav") else "audio/mpeg"
                return FileResponse(s.data_dir / "jarvis" / job["audio"], media_type=mt)
            if _time.time() >= deadline:
                raise HTTPException(404, "Noch keine neue Audio-Antwort")
            _time.sleep(2)

    @api.get("/api/jarvis/audio/{meeting_id}", tags=["jarvis"])
    def jarvis_audio(meeting_id: int, wait: int = 0, partial: int = 0):
        """Audio-Antwort zu einem Meeting; wait>0: long-poll bis fertig; partial=1: sofort
        liefern, sobald die Datei existiert (auch unfertig)."""
        import time as _time
        from . import jarvis
        deadline = _time.time() + min(max(wait, 0), 300)
        while True:
            job = next((j for j in jarvis.list_jobs(s.data_dir / "jarvis") if j.get("meeting_id") == meeting_id), None)
            if job and job.get("audio") and (partial or job.get("status") == "ok"):
                mt = "audio/wav" if job["audio"].endswith(".wav") else "audio/mpeg"
                return FileResponse(s.data_dir / "jarvis" / job["audio"], media_type=mt)
            if _time.time() >= deadline:
                raise HTTPException(404, "Keine Audio-Antwort für dieses Meeting")
            _time.sleep(2)

    @api.get("/api/jarvis/stream/{meeting_id}", tags=["jarvis"])
    async def jarvis_stream(meeting_id: int, wait: int = 300):
        """SSE-Stream der Assistent-Antwort zu einem Meeting (Realtime-Modus): Events
        start → text/audio (pro Chunk) → done (bzw. error/timeout). Ist der Job schon fertig,
        kommt sofort ein done-Event mit dem gespeicherten Ergebnis. wait: maximale Wartezeit
        in Sekunden (max 300), danach timeout-Event; alle 15 s ein Ping-Kommentar."""
        import asyncio
        import json as _json
        from . import jarvis
        if not s.jarvis_enabled:
            raise HTTPException(400, "Assistent-Hook ist deaktiviert (KOPROTOKOLL_JARVIS=0)")
        out_dir = s.data_dir / "jarvis"

        async def events():
            loop = asyncio.get_running_loop()
            q = asyncio.Queue()
            jarvis.subscribe(meeting_id, loop, q)
            try:
                job = jarvis.find_job(out_dir, meeting_id)
                if job is not None and job.get("status") != "streaming":
                    # Lauf bereits beendet (oder nie gestartet): gespeichertes Ergebnis sofort.
                    yield f"data: {_json.dumps({'type': 'done', **job}, ensure_ascii=False)}\n\n"
                    return
                deadline = loop.time() + min(max(wait, 1), 300)
                while True:
                    try:
                        ev = await asyncio.wait_for(q.get(), timeout=15)
                    except asyncio.TimeoutError:
                        if loop.time() >= deadline:
                            yield f"data: {_json.dumps({'type': 'timeout'}, ensure_ascii=False)}\n\n"
                            return
                        yield ": ping\n\n"
                        continue
                    yield f"data: {_json.dumps(ev, ensure_ascii=False)}\n\n"
                    if ev.get("type") in ("done", "error", "timeout"):
                        return
            finally:
                jarvis.unsubscribe(meeting_id, loop, q)

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @api.get("/api/labels", tags=["classification"])
    def get_labels():
        """Aktives Klassifikations-Label-Set (JSON-Quelle, Schwelle, Labels)."""
        try:
            ls = resolve_label_set(s.data_dir, s.labels_file)
        except LabelSetError as e:
            raise HTTPException(400, str(e))
        return {
            "source": ls.source,
            "threshold": ls.threshold,
            "labels": [{"name": l.name, "description": l.description, "examples": l.examples}
                       for l in ls.labels],
        }

    @api.get("/api/meetings")
    def list_meetings(label: str | None = None, nolabel: str | None = None):
        """Meeting-Liste; `label` filtert auf Meetings mit diesem Label, `nolabel` ohne dieses."""
        previews = db.meeting_previews()
        out = []
        for m in db.list_meetings(label=label or None, nolabel=nolabel or None):
            row = {k: m[k] for k in ("id", "title", "created_at", "duration", "status", "progress", "error")}
            row["preview"] = previews.get(m["id"], "")
            row["target"] = (m.get("meta") or {}).get("target")
            row["target_repo"] = (m.get("meta") or {}).get("target_repo")
            row["labels"] = (m.get("meta") or {}).get("labels", [])
            out.append(row)
        return out

    @api.get("/api/capture/devices", tags=["recording"])
    def capture_devices():
        """Lokale Hardware-/Loopback-Eingänge; der Server ändert kein Audiogerät."""
        try:
            return capture.devices()
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc

    @api.get("/api/capture", tags=["recording"])
    def capture_status():
        with capture_lock:
            result = capture.status()
            if not result["active"]:
                result.update(app.state.last_capture)
            if getattr(app.state, "capture_warning", None):
                result["warning"] = app.state.capture_warning
            return result

    @api.post("/api/capture/activity", tags=["recording"])
    def speech_activity(file: UploadFile = File(...)):
        """Kurzen PCM-Ausschnitt lokal auf Sprache prüfen, ohne ihn zu speichern."""
        data = file.file.read(64002)
        if not 16000 <= len(data) <= 64000 or len(data) % 2:
            raise HTTPException(400, "Erwartet werden 0,5–2 Sekunden PCM16-Mono mit 16 kHz.")
        try:
            speech = speech_detector.has_speech(np.frombuffer(data, dtype='<i2').astype(np.float32) / 32768)
        except Exception as exc:
            raise HTTPException(503, f"Sprachaktivität konnte nicht geprüft werden: {exc}") from exc
        return {"speech": speech, "silence_seconds": SILENCE_SECONDS}

    @api.post("/api/capture/start", tags=["recording"])
    def start_hardware_capture(body: CaptureStart):
        if body.num_speakers is not None and body.num_speakers < 1:
            raise HTTPException(400, "Die Sprecherzahl muss positiv sein")
        try:
            mode = language_mode(body.language, default_mode)
            select_transcriber(mode)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        with capture_lock:
            try:
                state = capture.start(body.device, body.channels, body.sample_rate)
            except (RuntimeError, ValueError) as exc:
                raise HTTPException(409, str(exc)) from exc
            state["title"] = body.title.strip()
            state["num_speakers"] = body.num_speakers
            state["asr_language"] = mode
            state["target"] = body.target.strip()
            app.state.capture_request = state
            app.state.last_capture = {}
            app.state.capture_warning = None
            app.state.capture_timer = SilenceTimer(app.state.capture_clock())
            stopped = threading.Event()
            app.state.capture_stop_event = stopped
            if background:
                def watch():
                    while not stopped.wait(1):
                        if not check_capture_silence(state):
                            break
                threading.Thread(target=watch, name="capture-silence", daemon=True).start()
        return state

    @api.post("/api/capture/stop", status_code=201, tags=["recording"])
    def stop_hardware_capture():
        with capture_lock:
            return save_hardware_capture()

    def save_hardware_capture(reason: str | None = None):
        app.state.capture_stop_event.set()
        try:
            path, duration, device = capture.stop()
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        request = getattr(app.state, "capture_request", {})
        title = request.get("title") or f"Hardwareaufnahme {time.strftime('%Y-%m-%d %H:%M')}"
        speakers = request.get("num_speakers")
        target = (request.get("target") or "").strip() or None
        meeting_id = db.create_meeting(title, path.stem, speakers,
                                       meta={"source": "hardware", "device": device,
                                             **({"stop_reason": reason} if reason else {}),
                                             "asr_language": request.get("asr_language", default_mode),
                                             **({"target": target, "target_source": "manual"} if target else {})})
        original = s.media_dir / f"{meeting_id}.original.wav"
        shutil.move(str(path), original)
        db.update_meeting(meeting_id, audio_path=str(original), duration=round(duration, 2))
        pipeline.submit(meeting_id)
        app.state.capture_request = {}
        app.state.last_capture = {"meeting_id": meeting_id, "stop_reason": reason}
        return db.get_meeting(meeting_id)

    @api.post("/api/meetings", status_code=201)
    def upload(file: UploadFile = File(...), title: str = Form(""), num_speakers: int | None = Form(None),
               language: str | None = Form(None), stop_reason: str | None = Form(None),
               target: str | None = Form(None), labels: str | None = Form(None),
               jarvis: str | None = Form(None)):
        name = Path(file.filename or "aufnahme.webm").name
        ext = Path(name).suffix.lower()
        if ext not in ALLOWED_EXT:
            raise HTTPException(400, f"Dateityp {ext or '?'} wird nicht unterstützt")
        if stop_reason not in (None, "silence"):
            raise HTTPException(400, "Unbekannter Grund für das Aufnahmeende.")
        try:
            mode = language_mode(language, default_mode)
            select_transcriber(mode)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        target = (target or "").strip() or None
        label_list = sorted({l.strip() for l in (labels or "").split(",") if l.strip()})
        meeting_id = db.create_meeting(title.strip() or Path(name).stem, Path(name).stem,
                                       num_speakers if num_speakers and num_speakers > 0 else None,
                                       meta={"asr_language": mode, **({"stop_reason": stop_reason} if stop_reason else {}),
                                             **({"target": target, "target_source": "manual"} if target else {}),
                                             **({"labels": label_list} if label_list else {}),
                                             **({"jarvis_force": True} if (jarvis or "").strip() not in ("", "0", "false") else {})})
        dst = s.media_dir / f"{meeting_id}{ext}"
        with dst.open("wb") as out:
            shutil.copyfileobj(file.file, out)
        db.update_meeting(meeting_id, audio_path=str(dst))
        pipeline.submit(meeting_id)
        return db.get_meeting(meeting_id)

    @api.get("/api/meetings/{meeting_id}")
    def get_meeting(meeting_id: int):
        m = meeting_or_404(meeting_id)
        audio = audio_file(meeting_id, m)
        m["audio"] = ({"suffix": audio.suffix.lower() or ".wav", "bytes": audio.stat().st_size}
                      if audio else None)
        m.pop("audio_path", None)
        m["labels"] = (m.get("meta") or {}).get("labels", [])
        m["target_repo"] = (m.get("meta") or {}).get("target_repo")
        m["segments"] = db.get_segments(meeting_id)
        m["bookmarks"] = db.list_bookmarks(meeting_id)
        m["talk_time"] = talk_time(m["segments"])
        return m

    @api.post("/api/meetings/{meeting_id}/retranscribe", status_code=201)
    def retranscribe(meeting_id: int, body: RetranscribeIn):
        """Audio erneut erkennen; die bisherige Fassung bleibt als eigenes Meeting erhalten."""
        m = meeting_or_404(meeting_id)
        if m["status"] not in ("done", "error"):
            raise HTTPException(409, "Die Aufnahme wird noch verarbeitet. Bitte warten.")
        try:
            mode = language_mode(body.language, default_mode)
            select_transcriber(mode)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        source = Path(m["audio_path"] or "")
        if not source.is_file():
            raise HTTPException(404, "Audio nicht vorhanden; bitte die Aufnahme erneut hochladen.")
        labels = {"de": "Deutsch", "en": "Englisch", "auto": "Automatisch"}
        new_id = db.create_meeting(f"{m['title']} ({labels[mode]})", m["source_name"], m["num_speakers"],
                                   meta={"asr_language": mode, "retranscribed_from": meeting_id})
        destination = s.media_dir / f"{new_id}.original{source.suffix}"
        try:
            shutil.copyfile(source, destination)
        except OSError as exc:
            destination.unlink(missing_ok=True)
            db.delete_meeting(new_id)
            raise HTTPException(500, "Die Aufnahme konnte nicht kopiert werden. Bitte erneut versuchen.") from exc
        db.update_meeting(new_id, audio_path=str(destination), duration=m["duration"])
        pipeline.submit(new_id)
        return db.get_meeting(new_id)

    @api.patch("/api/meetings/{meeting_id}")
    def patch_meeting(meeting_id: int, patch: MeetingPatch):
        m = meeting_or_404(meeting_id)
        fields: dict = {}
        if patch.title is not None and patch.title.strip():
            fields["title"] = patch.title.strip()
        if patch.speakers is not None:
            db.merge_speaker_names(meeting_id, {k: v.strip() for k, v in patch.speakers.items() if v.strip()},
                                   manual=True)
        if patch.labels is not None:
            fields["meta"] = {**m["meta"],
                              "labels": sorted({l.strip() for l in patch.labels if l.strip()})}
        db.update_meeting(meeting_id, **fields)
        return {"ok": True}

    @api.delete("/api/meetings/{meeting_id}")
    def delete_meeting(meeting_id: int):
        m = meeting_or_404(meeting_id)
        _delete_meeting_files(m)
        return {"ok": True, "id": m["id"]}

    @api.post("/api/meetings/bulk-delete")
    def bulk_delete_meetings(body: BulkDeleteIn):
        """Mehrere Meetings auf einmal löschen; unbekannte IDs werden übersprungen."""
        deleted = []
        for mid in dict.fromkeys(body.ids):
            m = db.get_meeting(mid)
            if m is None:
                continue
            _delete_meeting_files(m)
            deleted.append(mid)
        return {"ok": True, "deleted": deleted}

    def _label_set_or_400() -> LabelSet:
        try:
            return resolve_label_set(s.data_dir, s.labels_file)
        except LabelSetError as e:
            raise HTTPException(400, str(e)) from e

    @api.post("/api/meetings/classify-all")
    def classify_all_meetings(body: ClassifyAllIn | None = None):
        """Backfill: alle fertigen Meetings (erneut) klassifizieren – Labels additiv, ohne Datenverlust."""
        only_unlabeled = bool(body and body.only_unlabeled)
        label_set = _label_set_or_400()
        classified, skipped = [], 0
        for m in db.list_meetings():
            if m["status"] not in ("done", "error"):
                skipped += 1
                continue
            if only_unlabeled and (m["meta"].get("labels") or []):
                skipped += 1
                continue
            r = classify_meeting(db, m["id"], classifier, label_set)
            classified.append({"id": r["id"], "labels": r["labels"]})
        return {"ok": True, "classified": len(classified), "skipped": skipped, "meetings": classified}

    @api.post("/api/meetings/{meeting_id}/classify")
    def classify_one_meeting(meeting_id: int):
        """Ein einzelnes Meeting nachträglich klassifizieren (Backfill)."""
        m = meeting_or_404(meeting_id)
        if m["status"] not in ("done", "error"):
            raise HTTPException(409, "Die Aufnahme wird noch verarbeitet. Bitte warten.")
        return classify_meeting(db, meeting_id, classifier, _label_set_or_400())

    @api.get("/api/meetings/{meeting_id}/handoff", tags=["classification"])
    def get_handoff(meeting_id: int):
        """Übergabe-Text auf Deutsch – inkl. erkanntem Ziel-Repo, wenn ‚aufgabe‘ vergeben ist."""
        meeting_or_404(meeting_id)
        return build_handoff(db, meeting_id, _label_set_or_400())

    @api.post("/api/meetings/{meeting_id}/single-speaker")
    def single_speaker(meeting_id: int):
        meeting_or_404(meeting_id)
        try:
            db.set_single_speaker(meeting_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"ok": True}

    @api.delete("/api/meetings/{meeting_id}/single-speaker")
    def restore_speakers(meeting_id: int):
        meeting_or_404(meeting_id)
        try:
            db.set_single_speaker(meeting_id, restore=True)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"ok": True}

    @api.get("/api/meetings/{meeting_id}/audio")
    def audio(meeting_id: int, download: bool = False):
        m = meeting_or_404(meeting_id)
        path = audio_file(meeting_id, m)
        if path is None:
            raise HTTPException(404, "Audio nicht vorhanden")
        if download:
            suffix = path.suffix.lower() or ".wav"
            return FileResponse(path, filename=safe_download_name(m["title"], suffix))
        return FileResponse(path)

    @api.post("/api/meetings/{meeting_id}/summarize")
    def resummarize(meeting_id: int):
        meeting_or_404(meeting_id)
        return pipeline.resummarize(meeting_id)

    @api.post("/api/meetings/{meeting_id}/ask")
    def ask_meeting(meeting_id: int, q: Question):
        m = meeting_or_404(meeting_id)
        hits = db.search(q.question, meeting_id, limit=10, any_word=True)
        return ask(q.question, db.get_segments(meeting_id), m["speakers"], llm, hits)

    @api.post("/api/meetings/{meeting_id}/bookmarks", status_code=201)
    def add_bookmark(meeting_id: int, b: BookmarkIn):
        meeting_or_404(meeting_id)
        bid = db.add_bookmark(meeting_id, b.start, max(b.end, b.start), b.kind, b.note)
        return {"id": bid}

    @api.delete("/api/meetings/{meeting_id}/bookmarks/{bookmark_id}")
    def delete_bookmark(meeting_id: int, bookmark_id: int):
        if not db.delete_bookmark(meeting_id, bookmark_id):
            raise HTTPException(404, "Markierung nicht gefunden")
        return {"ok": True}

    @api.get("/api/meetings/{meeting_id}/export")
    def export_meeting(meeting_id: int, format: str = "md"):
        m = meeting_or_404(meeting_id)
        m.pop("audio_path", None)
        try:
            body, mime = export(m, db.get_segments(meeting_id), db.list_bookmarks(meeting_id), format)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        filename = safe_download_name(m["title"], f".{format}")
        return Response(body, media_type=mime,
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    @api.get("/api/search")
    def search(q: str, meeting_id: int | None = None, label: str | None = None):
        """Volltextsuche; `label` schränkt auf Meetings mit diesem Klassifikations-Label ein."""
        return db.search(q, meeting_id, label=label)

    # -- OpenAI-kompatible Transkription (z. B. für Kodiktat) ------------------------------
    @api.post("/v1/audio/transcriptions", tags=["openai"])
    def openai_transcribe(file: UploadFile = File(...), model: str = Form(""), language: str | None = Form(None),
                          prompt: str = Form(""), response_format: str = Form("json"),
                          temperature: float | None = Form(None), save_meeting: bool = Form(False),
                          num_speakers: int | None = Form(None), jarvis: str | None = Form(None)):
        # model, prompt und temperature bleiben Kompatibilitätsfelder; language wählt den Modus.
        if response_format not in FORMATS:
            raise HTTPException(400, f"Unbekanntes response_format: {response_format} "
                                     f"(erlaubt: {', '.join(FORMATS)})")
        ext = Path(file.filename or "aufnahme.wav").suffix.lower() or ".wav"
        if ext not in TRANSCRIBE_EXT:
            raise HTTPException(400, f"Dateityp {ext} wird nicht unterstützt")
        if save_meeting and num_speakers is not None and num_speakers < 1:
            raise HTTPException(400, "Die Sprecherzahl muss positiv sein")
        try:
            mode = language_mode(language, default_mode)
            selected = select_transcriber(mode)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        raw = file.file.read()
        try:
            words, duration = transcribe_upload(io.BytesIO(raw), ext, selected, s.data_dir / "tmp")
        except ModelUnavailable as e:
            raise HTTPException(503, str(e)) from e
        except RuntimeError as e:
            raise HTTPException(400, str(e)) from e
        except Exception as e:
            log.exception("Lokale Transkription fehlgeschlagen (%s)", selected)
            raise HTTPException(503, f"Lokale Transkription fehlgeschlagen: {type(e).__name__}: {e}") from e
        info = transcription_info(selected, mode)
        meeting_id = None
        if save_meeting:
            # Schlank ablegen: Audio nach data/media, Segmente direkt aus der
            # ohnehin berechneten Transkription übernehmen – die Pipeline läuft
            # nicht erneut (kein zweites Transkribieren, keine Sprechererkennung).
            # Zusammenfassung lokal per Heuristik (siehe unten).
            text = " ".join(w.text for w in words).strip()
            meeting_id = db.create_meeting(title_from_transcript(text), Path(file.filename or "aufnahme").stem,
                                           num_speakers,
                                           meta={"asr_language": mode, "source": "api-transcription", "asr": info,
                                                 **({"jarvis_force": True} if (jarvis or "").strip() not in ("", "0", "false") else {})})
            dst = s.media_dir / f"{meeting_id}{ext}"
            dst.write_bytes(raw)
            segments = build_utterances(words, [])
            db.replace_segments(meeting_id, segments)
            diarization = ({"status": "fixed", "speaker_count": 1, "requested_speakers": 1, "source": "setting"}
                           if num_speakers == 1 else {"status": "disabled"})
            db.merge_speaker_names(meeting_id, {s["speaker"]: f"Sprecher {s['speaker'][1:]}" for s in segments},
                                   diarization=diarization)
            db.update_meeting(meeting_id, audio_path=str(dst), duration=duration,
                              status="done", progress=1.0, error=None)
            # Übersicht füllen: lokale Heuristik-Zusammenfassung (kein LLM-Call beim Upload).
            # Ohne summary zeigt die Übersicht dauerhaft den Platzhalter „erscheint, sobald
            # die Verarbeitung abgeschlossen ist“ – auch wenn das Meeting längst done ist.
            from .summarize import summarize
            stored = db.get_meeting(meeting_id)
            summary = summarize(db.get_segments(meeting_id), stored["speakers"], None)
            summary.pop("warning", None)  # „kein Sprachmodell konfiguriert“ stimmt hier nicht
            db.update_meeting(meeting_id, summary=summary)
            if isinstance(llm, LLM):
                from . import jarvis
                jarvis.maybe_run(db, meeting_id, llm, s, s.data_dir / "jarvis")
            events.emit("meeting.completed", meeting_payload(db.get_meeting(meeting_id)))
        body, mime = render(words, duration, response_format, None)
        headers = {"X-Koprotokoll-ASR-Model": info["model"], "X-Koprotokoll-ASR-Mode": mode,
                   "X-Koprotokoll-ASR-Backend": info["backend"]}
        if meeting_id is not None:
            headers["X-Koprotokoll-Meeting"] = str(meeting_id)
        if isinstance(body, dict):
            body["asr"] = info
            return JSONResponse(body, headers=headers)
        return Response(body, media_type=mime, headers=headers)

    # -- Bots (Teilnehmer in Online-Meetings) -------------------------------------------
    @api.post("/api/bots", status_code=201, tags=["bots"])
    def create_bot(b: BotIn):
        url = b.meeting_url.strip()
        platform = b.platform or detect_platform(url, s.jitsi_hosts, s.bbb_hosts)
        if not url.startswith(("http://", "https://")):
            raise HTTPException(400, "meeting_url muss mit http:// oder https:// beginnen")
        if platform is None:
            raise HTTPException(400, link_hint(url) or "Unbekannter Meeting-Link – für beliebige Webseiten platform='web' setzen")
        if platform not in SUPPORTED:
            raise HTTPException(400, f"Plattform {platform} wird vom Bot noch nicht unterstützt "
                                     f"(unterstützt: {', '.join(sorted(SUPPORTED))})")
        bot_id = db.create_bot(url, platform, (b.title or "").strip() or "Meeting", b.join_at or time.time())
        bots.dispatch_due()
        return db.get_bot(bot_id)

    @api.get("/api/bots", tags=["bots"])
    def list_bots():
        return db.list_bots()

    @api.get("/api/bots/{bot_id}", tags=["bots"])
    def get_bot(bot_id: int):
        bot = db.get_bot(bot_id)
        if bot is None:
            raise HTTPException(404, "Bot nicht gefunden")
        return bot

    @api.delete("/api/bots/{bot_id}", tags=["bots"])
    def stop_bot(bot_id: int):
        if not bots.stop(bot_id):
            raise HTTPException(404, "Kein aktiver oder geplanter Bot mit dieser ID")
        return {"ok": True}

    # -- API-Schlüssel ---------------------------------------------------------------------
    @api.get("/api/keys", tags=["admin"])
    def list_keys():
        return db.list_api_keys()

    @api.get("/api/tokens", tags=["admin"])
    def check_token():
        """Schlüsselprüfung für Kodiktat: 200 mit gültigem Schlüssel, sonst 401."""
        return {"ok": True}

    @api.post("/api/keys", status_code=201, tags=["admin"])
    def create_key(k: KeyIn):
        return auth.create_key(db, k.name.strip() or "API-Schlüssel")

    @api.delete("/api/keys/{key_id}", tags=["admin"])
    def delete_key(key_id: int):
        if not db.delete_api_key(key_id):
            raise HTTPException(404, "Schlüssel nicht gefunden")
        return {"ok": True}

    # -- Webhooks -------------------------------------------------------------------------------
    @api.get("/api/webhooks", tags=["webhooks"])
    def list_webhooks():
        return [{**h, "secret": h["secret"][:6] + "…"} for h in db.list_webhooks()]

    @api.post("/api/webhooks", status_code=201, tags=["webhooks"])
    def add_webhook(w: WebhookIn):
        if not w.url.startswith(("http://", "https://")):
            raise HTTPException(400, "Webhook-URL muss mit http:// oder https:// beginnen")
        unknown = [e for e in w.events if e != "*" and e not in EVENTS]
        if unknown:
            raise HTTPException(400, f"Unbekannte Ereignisse: {unknown}; erlaubt: {list(EVENTS)}")
        secret = w.secret or secrets.token_urlsafe(24)
        return {"id": db.add_webhook(w.url, secret, w.events or ["*"]), "secret": secret}

    @api.delete("/api/webhooks/{webhook_id}", tags=["webhooks"])
    def delete_webhook(webhook_id: int):
        if not db.delete_webhook(webhook_id):
            raise HTTPException(404, "Webhook nicht gefunden")
        return {"ok": True}

    @api.post("/api/webhooks/{webhook_id}/test", tags=["webhooks"])
    def test_webhook(webhook_id: int):
        hook = next((h for h in db.list_webhooks() if h["id"] == webhook_id), None)
        if hook is None:
            raise HTTPException(404, "Webhook nicht gefunden")
        return {"delivered": events.deliver(hook, "test", {"message": "Hallo vom Koprotokoll"})}

    # -- Google (Kalender + Gmail) ----------------------------------------------------------------
    @api.get("/api/integrations/google", tags=["google"])
    def google_status():
        return {**google.status(), "last_sync": calendar.last_sync}

    @api.put("/api/integrations/google/client", tags=["google"])
    def google_client(c: GoogleClientIn):
        google.set_client(c.client_id, c.client_secret)
        return google.status()

    @api.get("/api/integrations/google/connect", tags=["google"])
    def google_connect():
        try:
            return RedirectResponse(google.auth_url())
        except GoogleError as e:
            raise HTTPException(400, str(e)) from e

    @public.get("/api/integrations/google/callback", include_in_schema=False)
    def google_callback(code: str = "", state: str = "", error: str = ""):
        if error:
            return RedirectResponse("/#integrations?" + urllib.parse.urlencode({"google_error": error[:100]}))
        try:
            google.exchange(code, state)
        except (GoogleError, OSError) as e:
            raise HTTPException(400, str(e)) from e
        return RedirectResponse("/")

    @api.patch("/api/integrations/google/settings", tags=["google"])
    def google_settings(g: GoogleSettingsIn):
        return google.update_settings(**g.model_dump(exclude_none=True))

    @api.post("/api/integrations/google/sync", tags=["google"])
    def google_sync():
        try:
            created = calendar.sync()
        except GoogleError as e:
            raise HTTPException(400, str(e)) from e
        bots.dispatch_due()
        return {"created": [db.get_bot(b) for b in created]}

    @api.delete("/api/integrations/google", tags=["google"])
    def google_disconnect():
        google.disconnect()
        return {"ok": True}

    # -- Microsoft (Kalender + Mail) ------------------------------------------------------
    @api.get("/api/integrations/microsoft", tags=["microsoft"])
    def microsoft_status():
        return {**microsoft.status(), "last_sync": calendar.last_sync}

    @api.put("/api/integrations/microsoft/client", tags=["microsoft"])
    def microsoft_client(c: MicrosoftClientIn):
        microsoft.set_client(c.client_id, c.client_secret)
        return microsoft.status()

    @api.get("/api/integrations/microsoft/connect", tags=["microsoft"])
    def microsoft_connect():
        try:
            return RedirectResponse(microsoft.auth_url())
        except MicrosoftError as e:
            raise HTTPException(400, str(e)) from e

    @api.post("/api/integrations/microsoft/device", tags=["microsoft"])
    def microsoft_device_start(tasks: bool = False):
        try:
            return microsoft.start_device(include_tasks=tasks)
        except (MicrosoftError, OSError) as e:
            raise HTTPException(400, str(e)) from e

    @api.post("/api/integrations/microsoft/device/poll", tags=["microsoft"])
    def microsoft_device_poll():
        try:
            return microsoft.poll_device()
        except (MicrosoftError, OSError) as e:
            raise HTTPException(400, str(e)) from e

    @public.get("/api/integrations/microsoft/callback", include_in_schema=False)
    def microsoft_callback(code: str = "", state: str = "", error: str = ""):
        if error:
            return RedirectResponse("/#integrations?" + urllib.parse.urlencode({"microsoft_error": error[:100]}))
        try:
            microsoft.exchange(code, state)
        except (MicrosoftError, OSError) as e:
            raise HTTPException(400, str(e)) from e
        return RedirectResponse("/")

    @api.patch("/api/integrations/microsoft/settings", tags=["microsoft"])
    def microsoft_settings(m: MicrosoftSettingsIn):
        return microsoft.update_settings(**m.model_dump(exclude_none=True))

    @api.delete("/api/integrations/microsoft", tags=["microsoft"])
    def microsoft_disconnect():
        microsoft.disconnect()
        return {"ok": True}

    # -- Gespeicherte Kalender-Quellen (ICS-Expertenoption + CalDAV) --------------------------
    def source_out(row: dict) -> dict:
        cfg = dict(row["config"])
        has_password = bool(cfg.pop("password", ""))
        return {"id": row["id"], "kind": row["kind"], "label": row["label"],
                "enabled": row["enabled"], **cfg, "password": "", "password_set": has_password}

    def source_or_404(source_id: int) -> dict:
        row = db.get_calendar_source(source_id)
        if row is None:
            raise HTTPException(404, "Kalenderquelle nicht gefunden")
        return row

    def check_ics_url(url: str) -> str:
        if "://" in url and not url.startswith(("http://", "https://")):
            raise HTTPException(400, "ICS-Adresse muss mit http:// oder https:// beginnen "
                                     "(oder ein Pfad zu einer .ics-Datei sein)")
        return url

    @api.get("/api/calendars/presets", tags=["calendars"])
    def calendar_presets():
        return [{"id": key, **value} for key, value in CALDAV_PRESETS.items()]

    @api.get("/api/calendars/capabilities", tags=["calendars"])
    def calendar_capabilities():
        return {"outlook": outlook_available()}

    @api.get("/api/calendars", tags=["calendars"])
    def calendar_sources():
        return [source_out(row) for row in db.list_calendar_sources()]

    @api.post("/api/calendars", status_code=201, tags=["calendars"])
    def add_calendar_source(c: CalendarSourceIn):
        kind = (c.kind or "").strip().lower()
        if kind not in ("ics", "caldav", "outlook"):
            raise HTTPException(400, f"Unbekannte Quellen-Art „{c.kind}“; erlaubt: ics, caldav, outlook")
        label = (c.label or "").strip()
        if kind == "outlook":
            if not outlook_available():
                raise HTTPException(400, "Outlook lokal benötigt Windows, klassisches Outlook und pywin32.")
            if any(row["kind"] == "outlook" for row in db.list_calendar_sources()):
                raise HTTPException(409, "Der lokale Outlook-Standardkalender ist bereits verbunden.")
            source_id = db.add_calendar_source(kind, label or "Outlook (lokal)", {})
            refresh_sources()
            return source_out(db.get_calendar_source(source_id))
        if kind == "ics":
            url = check_ics_url((c.url or "").strip())
            if not url:
                raise HTTPException(400, "ICS-Adresse oder Pfad zur .ics-Datei fehlt")
            config = {"url": url, "own_email": (c.own_email or "").strip().lower()}
            label = label or "ICS-Kalender"
        else:
            provider = (c.provider or "").strip().lower()
            preset_server = CALDAV_PRESETS.get(provider, {}).get("server", "")
            server_url = normalize_server_url(provider, (c.server_url or "").strip() or preset_server)
            calendar_url = (c.url or "").strip()
            if not server_url and not calendar_url:
                raise HTTPException(400, "Kein Server bekannt – Anbieter wählen oder die "
                                         "Server-URL unter „Erweiterte Einstellungen“ eintragen")
            if not (c.password or "").strip():
                raise HTTPException(400, "Passwort fehlt – bei den meisten Anbietern ist ein "
                                         "App-Passwort nötig")
            if calendar_url and not calendar_url.startswith(("http://", "https://")):
                raise HTTPException(400, "Kalender-URL muss mit http:// oder https:// beginnen")
            config = {"provider": provider, "server_url": server_url, "url": calendar_url,
                      "username": (c.username or "").strip(), "password": c.password,
                      "own_email": (c.own_email or "").strip().lower()}
            label = label or f"CalDAV ({config['username'] or provider or 'Kalender'})"
            # Verbindungstest: Fehlgeschlagene Erkennung soll sofort eine Meldung
            # liefern, damit die erweiterten Einstellungen die Rettung bieten.
            probe = stored_source({"id": 0, "kind": kind, "label": label,
                                   "config": config, "enabled": True})
            try:
                probe.events(time.time() - 86400, time.time() + 86400)
            except (CalDavError, IcsError) as e:
                raise HTTPException(400, f"{e} – bei Bedarf Server- und Kalender-URL unter "
                                         "„Erweiterte Einstellungen“ eintragen.") from e
        source_id = db.add_calendar_source(kind, label, config)
        refresh_sources()
        return source_out(db.get_calendar_source(source_id))

    @api.post("/api/calendars/sync", tags=["calendars"])
    def sync_calendar_sources():
        refresh_sources()
        created = calendar.sync()
        return {"created": [db.get_bot(bot_id) for bot_id in created],
                "last_sync": calendar.last_sync}

    @api.get("/api/calendars/{source_id}/test", tags=["calendars"])
    @api.post("/api/calendars/{source_id}/test", tags=["calendars"])
    def test_calendar_source(source_id: int):
        row = source_or_404(source_id)
        source = stored_source(row)
        try:
            found = source.events(time.time() - 86400, time.time() + 30 * 86400)
        except (CalDavError, IcsError, OutlookError) as e:
            raise HTTPException(400, str(e)) from e
        return {"events": [asdict(e) for e in found]}

    @api.patch("/api/calendars/{source_id}", tags=["calendars"])
    def patch_calendar_source(source_id: int, p: CalendarSourcePatch):
        row = source_or_404(source_id)
        fields: dict = {}
        config = dict(row["config"])
        for key, value in p.model_dump(exclude_none=True).items():
            if key in ("label", "enabled"):
                fields[key] = value
            elif key == "password":
                config[key] = value
            else:
                config[key] = value.strip()
        if "url" in p.model_fields_set and row["kind"] == "ics":
            check_ics_url(config.get("url", ""))
        fields["config"] = config
        db.update_calendar_source(source_id, **fields)
        refresh_sources()
        return source_out(db.get_calendar_source(source_id))

    @api.delete("/api/calendars/{source_id}", tags=["calendars"])
    def delete_calendar_source(source_id: int):
        source_or_404(source_id)
        db.delete_calendar_source(source_id)
        refresh_sources()
        return {"ok": True}

    # -- Kommende Termine (Anzeige) --------------------------------------------------------
    @api.get("/api/upcoming", tags=["calendars"])
    def upcoming(days: int = 7):
        """Termine der nächsten Tage aus allen Kalenderquellen, inkl. Link-Erkennung.

        Anzeigefenster: 7 Tage (Entscheidung 2026-10-17). Die Bot-Einplanung bleibt
        wie gehabt auf ~15 Minuten vor Terminbeginn beschränkt.
        """
        days = max(1, min(days, 30))
        now = time.time()
        out: list[dict] = []
        for source in build_sources():
            try:
                source_events = source.events(now, now + days * 86400)
            except Exception:  # noqa: BLE001 – nicht verbundene/defekte Quellen nicht anzeigen
                continue
            for e in source_events:
                found = find_meeting_url(
                    {"location": e.location, "description": e.description,
                     "meeting_url": e.meeting_url or ""}, s.jitsi_hosts, s.bbb_hosts)
                url, platform = found or ("", "")
                will_join = bool(found and platform in SUPPORTED and source.enabled()
                                 and not e.all_day and e.self_response != "declined")
                if will_join:
                    reason = ""
                elif e.self_response == "declined":
                    reason = "abgelehnt – kein Bot"
                elif e.all_day:
                    reason = "ganztägig – kein Bot"
                elif not found:
                    reason = "kein Meeting-Link erkannt"
                elif platform not in SUPPORTED:
                    reason = f"„{platform}“ wird noch nicht unterstützt"
                else:
                    reason = "Auto-Join ist deaktiviert"
                out.append({
                    "id": e.id, "title": e.title, "start": e.start, "end": e.end,
                    "all_day": e.all_day, "source": source.name, "label": source.label,
                    "meeting_url": url, "platform": platform,
                    "self_response": e.self_response,
                    "will_join": will_join, "reason": reason,
                })
        out.sort(key=lambda x: x["start"])
        return out

    @public.get("/login", include_in_schema=False)
    def login(request: Request, next: str = "/"):
        """Setzt den stabilen API-Key als 10-Jahres-Cookie und leitet weiter (01.12.).

        Nur aus Loopback/eigenem Tailnet — sonst könnte ein fremder Link den Key
        als Cookie setzen. Ein Safari-Lesezeichen auf /login genügt dann auf Mac und
        iPhone (iCloud-Sync), der Key muss nie eingegeben werden.
        """
        if not auth.is_local(request):
            return HTMLResponse(
                "<h1>Nicht im eigenen Tailnet</h1>"
                "<p>Dieses Gerät ist für Koprotokoll nicht als eigenes Gerät erkannt. "
                "Bitte über die Tailnet-Adresse öffnen: <code>https://mac.taile015c0.ts.net/login</code> "
                "(Tailscale auf dem iPhone verbunden?)</p>"
                f"<p style='color:#888'>Client: {request.client.host if request.client else '?'}, "
                f"X-Forwarded-For: {request.headers.get('x-forwarded-for', '-')}</p>",
                status_code=403, headers={"Cache-Control": "no-store"})
        auth.ensure_stable_api_key(db)
        key = auth.keychain_key()
        if not key:
            raise HTTPException(500, "Kein API-Schlüssel im Schlüsselbund.")
        target = next if next.startswith("/") and not next.startswith("//") else "/"
        resp = RedirectResponse(target, status_code=303)
        secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
        resp.set_cookie("koprotokoll_api_key", key, max_age=10 * 365 * 24 * 3600,
                        path="/", samesite="lax", secure=secure, httponly=True)
        return resp

    @public.get("/anruf", include_in_schema=False)
    def anruf_redirect():
        return RedirectResponse("/anruf.html", status_code=303)

    @public.get("/status", include_in_schema=False)
    def status_page(request: Request):
        """Diagnose-Seite fürs iPhone: zeigt, als was der Server das Gerät sieht."""
        host = request.client.host if request.client else "?"
        fwd = request.headers.get("x-forwarded-for", "-")
        trusted = auth.is_local(request)
        has_cookie = bool(request.cookies.get("koprotokoll_api_key"))
        # Nur eigenes Tailnet sieht den fertigen Lesezeichen-Link mit Key — nie an Fremde.
        bookmark = ""
        if trusted:
            auth.ensure_stable_api_key(db)
            key = auth.keychain_key() or ""
            base = f"{request.url.scheme}://{request.headers.get('host', request.url.netloc)}"
            bookmark = (f'<li>Lesezeichen (Key in URL, ueberlebt Cookie-Blockade): '
                        f'<a href="{base}/?key={key}">{base}/?key=kp_…</a> '
                        f'<code style="word-break:break-all">{base}/?key={key}</code></li>')
        html = f"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Koprotokoll Status</title><body style="font-family:system-ui;max-width:34em;margin:2em auto;padding:0 1em">
<h1>Status</h1><ul>
<li>Client-IP: <code>{host}</code></li>
<li>X-Forwarded-For: <code>{fwd}</code></li>
<li>eigenes Gerät (Tailnet/Loopback): <b>{'ja' if trusted else 'NEIN'}</b></li>
<li>Login-Cookie gesetzt: <b>{'ja' if has_cookie else 'nein'}</b></li>
{bookmark}
</ul><p><a href="/login">Login (Cookie setzen)</a> · <a href="/">Hauptseite</a> · <a href="/anruf.html">Jarvis anrufen</a></p>
<p id="jscheck" style="font-size:13px;color:#888">JS-Check lädt …</p>
</body>""" + """
<script>
(function(){var c=(document.cookie.match(/(?:^|; )koprotokoll_api_key=([^;]*)/)||[])[1]||"";
var l="";try{l=localStorage.getItem("koprotokoll_api_key")||""}catch(e){l="(blockiert)"}
document.getElementById("jscheck").textContent=
"neues app.js geladen: "+(typeof saveKey==="function"?"ja":"NEIN (Cache!)")+
" · Cookie lesbar: "+(c?"ja":"nein")+" · localStorage-Key: "+(l?l.slice(0,6)+"…":"nein");})();
</script>"""
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    @public.get("/", include_in_schema=False)
    @public.get("/index.html", include_in_schema=False)
    def index_html():
        """Inhaltsabhängige Asset-Adressen verhindern eine veraltete Browseransicht."""
        content = (STATIC / "index.html").read_text(encoding="utf-8")
        for filename in ("app.js", "style.css"):
            version = sha256((STATIC / filename).read_bytes()).hexdigest()[:12]
            content = content.replace(f'"{filename}"', f'"{filename}?v={version}"')
        return HTMLResponse(content, headers={"Cache-Control": "no-cache"})

    app.include_router(public)
    app.include_router(api)
    app.mount("/mcp", mcp_asgi, name="mcp")
    app.mount("/", FreshStaticFiles(directory=STATIC, html=True), name="static")
    return app


def talk_time(segments: list[dict]) -> dict[str, float]:
    out: dict[str, float] = {}
    for seg in segments:
        out[seg["speaker"]] = round(out.get(seg["speaker"], 0.0) + seg["end"] - seg["start"], 2)
    return out
