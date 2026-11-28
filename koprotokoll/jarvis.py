"""Optionaler Assistent-Hook („Jarvis“): Triggerwort im Transkript erkennen, Frage an das
lokalen Harness oder das konfigurierte LLM beantworten, optional per TTS vorlesen.

Aus per Default (KOPROTOKOLL_JARVIS=0): kein Feature setzt eine Cloud voraus. Antwort-LLM ist
der bereits konfigurierte Anbieter (llm_base_url/llm_model/llm_api_key, lokal default Ollama);
externe Anbieter brauchen wie überall die bestehende Bestätigung (llm_external_confirmed).
Optionaler Zusatzkontext kommt aus einem lokalen Kommando (jarvis_context_cmd, z. B. ein
Wissensgraph-CLI), das nur lokal konfiguriert wird. TTS nur mit jarvis_voice_id.
"""

from __future__ import annotations

import json
import logging
import re
import shlex
import subprocess
import time
import urllib.request
from pathlib import Path

from .config import Settings
from .summarize import LLM, NoRedirect

log = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "Du bist ein persönlicher Sprachassistent. Antworte kurz, direkt und auf Deutsch. "
    "Wenn der Kontext aus einem Wissensgraph stammt, nutze ihn, zitiere aber keine internen "
    "Pfade. Wenn du etwas nicht weißt, sag es ehrlich."
)


def trigger_regex(trigger: str) -> re.Pattern:
    # ASR verschreibt das Triggerwort leicht („Javis“ statt „Jarvis“) — deshalb tolerant:
    # Wortanfang j + bis zu 4 Zeichen + „vis“ + Wortende (matcht jarvis, javis, jarwis …).
    if trigger.lower() == "jarvis":
        return re.compile(r"\b(?:hey\s+)?j\w{0,4}vis\w*\b", re.IGNORECASE)
    return re.compile(r"\b(?:hey\s+)?" + re.escape(trigger) + r"\b", re.IGNORECASE)


def detect_trigger(text: str, trigger: str = "jarvis") -> str | None:
    """Erkanntes Triggerwort (inkl. optionalem „hey“) oder None."""
    m = trigger_regex(trigger).search(text)
    return m.group(0) if m else None


def question_after(text: str, trigger: str = "jarvis") -> str:
    """Frage: alles nach dem Triggerwort, ohne führende Satzzeichen."""
    m = trigger_regex(trigger).search(text)
    rest = text[m.end():] if m else text
    return rest.lstrip(" ,:;.!?").strip()


def build_context(cmd: str, timeout: float) -> str:
    """Optionalen lokalen Kontext über ein Kommando holen (z. B. Wissensgraph-CLI)."""
    if not cmd:
        return ""
    try:
        out = subprocess.run(shlex.split(cmd), capture_output=True, text=True,
                             timeout=max(1.0, timeout), check=False)
        return out.stdout.strip()
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("jarvis: Kontext-Kommando fehlgeschlagen: %s", e)
        return ""


def build_user_message(question: str, context: str) -> str:
    if context:
        return f"Kontext (lokaler Wissensstand):\n{context}\n\nFrage: {question}"
    return f"Frage: {question}"


def command_answer(cmd: str, message: str, timeout: float) -> str:
    """Lokal konfigurierten Harness ohne Shell aufrufen; Fehler erlauben den LLM-Rückfall."""
    if not cmd.strip():
        return ""
    try:
        result = subprocess.run(
            shlex.split(cmd), input=message, capture_output=True, text=True,
            encoding="utf-8", timeout=timeout, check=False,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except (OSError, subprocess.SubprocessError, ValueError, UnicodeError):
        pass
    # Weder Kommando noch stderr/Exception ausgeben: Sie könnten Schlüssel enthalten.
    log.warning("jarvis: Antwort-Kommando fehlgeschlagen; verwende Sprachmodell")
    return ""


def build_tts_body(answer: str, settings: Settings, ref_audio_b64: str | None) -> dict:
    """TTS-Request-Body: gespeicherte Stimme (voice) oder lokales Referenz-Audio (ref_audio)."""
    if not settings.jarvis_voice_id and not ref_audio_b64:
        raise ValueError("weder jarvis_voice_id noch jarvis_ref_audio gesetzt")
    body = {"model": settings.jarvis_tts_model, "input": answer,
            "response_format": settings.jarvis_tts_format}
    if settings.jarvis_voice_id:
        body["voice"] = settings.jarvis_voice_id
    else:
        body["ref_audio"] = ref_audio_b64
    return body


def _tts_headers(settings: Settings, accept: str) -> dict:
    headers = {"Content-Type": "application/json", "Accept": accept}
    if settings.llm_api_key and settings.llm_api_key != "local":
        headers["Authorization"] = f"Bearer {settings.llm_api_key}"
    return headers


def _ref_audio_b64(settings: Settings) -> str | None:
    if not settings.jarvis_voice_id and settings.jarvis_ref_audio:
        import base64
        return base64.b64encode(Path(settings.jarvis_ref_audio).read_bytes()).decode()
    return None


def tts_speech(answer: str, settings: Settings, out_path: Path) -> Path:
    """Antwort per TTS (audio/speech) als mp3 speichern. Stimme ODER lokales Referenz-Audio."""
    body = build_tts_body(answer, settings, _ref_audio_b64(settings))
    req = urllib.request.Request(
        settings.llm_base_url.rstrip("/") + "/audio/speech",
        data=json.dumps(body).encode(), headers=_tts_headers(settings, "audio/mpeg"), method="POST",
    )
    with urllib.request.build_opener(NoRedirect).open(req, timeout=settings.jarvis_timeout) as r:
        out_path.write_bytes(r.read())
    return out_path


def tts_speech_stream(answer: str, settings: Settings, out_path: Path) -> Path:
    """TTS mit stream=true (SSE): speech.audio.delta-Events chunkweise als mp3 in out_path
    schreiben und nach jedem Chunk flushen — Datei ist ab dem ersten Chunk abspielbar."""
    import base64
    body = build_tts_body(answer, settings, _ref_audio_b64(settings))
    body["stream"] = True
    req = urllib.request.Request(
        settings.llm_base_url.rstrip("/") + "/audio/speech",
        data=json.dumps(body).encode(), headers=_tts_headers(settings, "text/event-stream"), method="POST",
    )
    with urllib.request.build_opener(NoRedirect).open(req, timeout=settings.jarvis_timeout) as r, \
            open(out_path, "wb") as f:
        for raw in r:
            line = raw.decode(errors="replace").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            try:
                ev = json.loads(payload)
            except ValueError:
                continue
            if ev.get("type") == "speech.audio.delta" and ev.get("audio_data"):
                f.write(base64.b64decode(ev["audio_data"]))
                f.flush()
    return out_path


def meeting_text(db, meeting_id: int) -> str:
    return " ".join(s.get("text", "") for s in db.get_segments(meeting_id)).strip()


def run_meeting(db, meeting_id: int, llm: LLM, settings: Settings, out_dir: Path) -> dict:
    """Trigger prüfen, Frage beantworten, optional TTS; Ergebnis in out_dir + Meeting-Meta."""
    out_dir.mkdir(parents=True, exist_ok=True)
    text = meeting_text(db, meeting_id)
    hit = detect_trigger(text, settings.jarvis_trigger)
    meeting = db.get_meeting(meeting_id)
    forced = bool(meeting and meeting.get("meta", {}).get("jarvis_force"))
    if not hit and not forced:
        return {"meeting_id": meeting_id, "status": "no_trigger"}
    # Erzwungen (z. B. eigener Kurzbefehl mit jarvis=1): gesamter Text ist die Frage.
    question = question_after(text, settings.jarvis_trigger) if hit else text
    context = build_context(settings.jarvis_context_cmd, settings.jarvis_timeout)
    message = build_user_message(question, context)
    answer = command_answer(settings.jarvis_answer_cmd, message, settings.jarvis_timeout)
    if not answer:
        answer = llm.chat(SYSTEM_PROMPT, message)
    result = {
        "meeting_id": meeting_id,
        "status": "ok",
        "trigger": hit,
        "question": question,
        "answer": answer,
        "audio": None,
        "ts": time.time(),
    }
    if settings.jarvis_voice_id or settings.jarvis_ref_audio:
        ext = settings.jarvis_tts_format if settings.jarvis_tts_format in ("mp3", "wav") else "wav"
        mp3 = out_dir / f"{meeting_id}.{ext}"
        result["audio"] = mp3.name
        result["status"] = "streaming"
        # JSON vor dem TTS schreiben, damit partial-Abrufe die wachsende Datei sofort liefern.
        (out_dir / f"{meeting_id}.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
        try:
            tts_speech_stream(answer, settings, mp3)
            result["streamed"] = True
        except Exception as e:  # noqa: BLE001 – Fallback auf non-streaming, dann ohne Audio
            log.warning("jarvis: TTS-Stream fehlgeschlagen, Fallback non-stream: %s", e)
            try:
                tts_speech(answer, settings, mp3)
                result["streamed"] = False
            except Exception as e2:  # noqa: BLE001
                log.warning("jarvis: TTS fehlgeschlagen: %s", e2)
                result["status"] = "ok_no_audio"
                result["tts_error"] = str(e2)[:300]
                result["audio"] = None
        if result.get("audio"):
            result["status"] = "ok"
    (out_dir / f"{meeting_id}.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    meeting = db.get_meeting(meeting_id)
    if meeting is not None:
        db.update_meeting(meeting_id, meta={**meeting["meta"], "jarvis": result})
    return result


def maybe_run(db, meeting_id: int, llm: LLM | None, settings: Settings, out_dir: Path) -> dict | None:
    """Hook nach der Transkription: nur aktiv, wenn KOPROTOKOLL_JARVIS=1 und ein LLM steht."""
    if not settings.jarvis_enabled or llm is None:
        return None
    try:
        return run_meeting(db, meeting_id, llm, settings, out_dir)
    except Exception as e:  # noqa: BLE001 – Pipeline darf nicht sterben
        log.warning("jarvis: Lauf fehlgeschlagen: %s", e)
        meeting = db.get_meeting(meeting_id)
        result = {"meeting_id": meeting_id, "status": "error", "error": str(e)[:300], "ts": time.time()}
        if meeting is not None:
            db.update_meeting(meeting_id, meta={**meeting["meta"], "jarvis": result})
        return result


def list_jobs(out_dir: Path) -> list[dict]:
    jobs = []
    if out_dir.is_dir():
        for p in sorted(out_dir.glob("*.json"), key=lambda p: p.stat().st_mtime):
            try:
                jobs.append(json.loads(p.read_text()))
            except (OSError, ValueError):
                continue
    return jobs


def latest_job(out_dir: Path) -> dict | None:
    jobs = list_jobs(out_dir)
    return jobs[-1] if jobs else None
