"""Optionaler Assistent-Hook („Jarvis“): Triggerwort im Transkript erkennen, Frage an das
lokalen Harness oder das konfigurierte LLM beantworten, optional per TTS vorlesen.

Aus per Default (KOPROTOKOLL_JARVIS=0): kein Feature setzt eine Cloud voraus. Antwort-LLM ist
der bereits konfigurierte Anbieter (llm_base_url/llm_model/llm_api_key, lokal default Ollama);
externe Anbieter brauchen wie überall die bestehende Bestätigung (llm_external_confirmed).
Optionaler Zusatzkontext kommt aus einem lokalen Kommando (jarvis_context_cmd, z. B. ein
Wissensgraph-CLI), das nur lokal konfiguriert wird. TTS nur mit jarvis_voice_id.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import shlex
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

from .config import Settings
from .summarize import LLM, NoRedirect

log = logging.getLogger(__name__)

# Event-Bus für SSE-Clients (GET /api/jarvis/stream/{meeting_id}): pro Meeting eine Liste
# (Event-Loop, Queue). publish() ist aus dem Pipeline-Thread aufrufbar (call_soon_threadsafe).
_subs: dict[int, list] = {}
_subs_lock = threading.Lock()


def subscribe(meeting_id: int, loop, queue) -> None:
    with _subs_lock:
        _subs.setdefault(meeting_id, []).append((loop, queue))


def unsubscribe(meeting_id: int, loop, queue) -> None:
    with _subs_lock:
        subs = _subs.get(meeting_id)
        if subs and (loop, queue) in subs:
            subs.remove((loop, queue))
            if not subs:
                _subs.pop(meeting_id, None)


def publish(meeting_id: int, event: dict) -> None:
    """Event an alle SSE-Wartenden eines Meetings; aus jedem Thread sicher aufrufbar."""
    with _subs_lock:
        subs = list(_subs.get(meeting_id, ()))
    for loop, queue in subs:
        try:
            loop.call_soon_threadsafe(queue.put_nowait, event)
        except RuntimeError:
            pass  # Loop bereits geschlossen (Client weg)


SYSTEM_PROMPT = (
    "Du bist ein persönlicher Sprachassistent. Antworte kurz, direkt und auf Deutsch. "
    "Wenn der Kontext aus einem Wissensgraph stammt, nutze ihn, zitiere aber keine internen "
    "Pfade. Wenn du etwas nicht weißt, sag es ehrlich."
)

# Live-Anruf (Telefonat): Die Antwort wird vorgelesen — deshalb reiner Fließtext ohne Markdown.
SPEAK_PROMPT = (
    "Du sprichst gerade live mit Tristan am Telefon. Antworte auf Deutsch (Tristans Sprache) "
    "und spoken-tauglich: nur kurze Sätze, reiner Fließtext, keine Markdown-Formatierung "
    "(keine **, *, -, #, Klammern, Links), keine Aufzählungen oder Tabellen — nur das, was "
    "man gut vorlesen kann."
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


def command_answer(cmd: str, message: str, timeout: float, cwd: str | None = None) -> str:
    """Lokal konfigurierten Harness ohne Shell aufrufen; Fehler erlauben den LLM-Rückfall.

    cwd ist das Startverzeichnis des Harness (KOPROTOKOLL_JARVIS_WORKDIR), falls gesetzt."""
    if not cmd.strip():
        return ""
    try:
        result = subprocess.run(
            shlex.split(cmd), input=message, capture_output=True, text=True,
            encoding="utf-8", timeout=timeout, check=False,
            cwd=cwd or None,
        )
    except subprocess.TimeoutExpired:
        failure = "Zeitlimit"
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        failure = type(exc).__name__
    else:
        if result.returncode == 0:
            answer = result.stdout.strip()
            if answer:
                return answer
            failure = "leere Ausgabe"
        else:
            failure = f"Exit-Code {result.returncode}"
    # Weder Kommando noch stderr/Exception ausgeben: Sie könnten Schlüssel enthalten.
    log.warning("jarvis: Antwort-Kommando fehlgeschlagen (%s)", failure)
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
    """Antwort per TTS (audio/speech) speichern. Stimme ODER lokales Referenz-Audio.

    Ohne stream=true antwortet Voxtral als JSON {"audio_data": base64} — unabhängig vom
    Accept-Header. Das JSON wird dekodiert, sonst landet JSON-Rohtext im Audio-File."""
    body = build_tts_body(answer, settings, _ref_audio_b64(settings))
    req = urllib.request.Request(
        settings.llm_base_url.rstrip("/") + "/audio/speech",
        data=json.dumps(body).encode(), headers=_tts_headers(settings, "audio/mpeg"), method="POST",
    )
    with urllib.request.build_opener(NoRedirect).open(req, timeout=settings.jarvis_timeout) as r:
        data = r.read()
        ctype = r.headers.get("Content-Type", "")
    if "json" in ctype.lower() or data[:1] == b"{":
        data = base64.b64decode(json.loads(data)["audio_data"])
    out_path.write_bytes(data)
    return out_path


def tts_speech_stream(answer: str, settings: Settings, out_path: Path, append: bool = False,
                      on_chunk=None) -> Path:
    """TTS mit stream=true (SSE): speech.audio.delta-Events chunkweise in out_path schreiben,
    nach jedem Chunk flushen. append=True hängt an eine wachsende Datei (satzweises Streaming).
    on_chunk(bytes) wird nach jedem geschriebenen Audio-Chunk gefeuert (SSE-Event-Bus)."""
    body = build_tts_body(answer, settings, _ref_audio_b64(settings))
    body["stream"] = True
    req = urllib.request.Request(
        settings.llm_base_url.rstrip("/") + "/audio/speech",
        data=json.dumps(body).encode(), headers=_tts_headers(settings, "text/event-stream"), method="POST",
    )
    mode = "ab" if append else "wb"
    with urllib.request.build_opener(NoRedirect).open(req, timeout=settings.jarvis_timeout) as r, \
            open(out_path, mode) as f:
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
                chunk = base64.b64decode(ev["audio_data"])
                f.write(chunk)
                f.flush()
                if on_chunk:
                    on_chunk(chunk)
    return out_path


def realtime_tts(llm: LLM, system: str, user: str, settings: Settings, out_path: Path,
                 on_text=None, on_audio=None):
    """Voxtral Realtime-WS: LLM-Antwort streamen, pro Satz input_text.append+flush, Audio-Deltas
    sammeln und als wav (mit Header) schreiben. Liefert (answer, first_audio_s).
    on_text(satz)/on_audio(bytes) feuern pro Chunk (SSE-Event-Bus)."""
    import asyncio
    import wave

    try:
        import websockets
    except ImportError as e:
        raise RuntimeError("Realtime-WS braucht das optionale Paket 'websockets' "
                           "(pip install websockets)") from e

    async def run():
        base = settings.llm_base_url.replace("https://", "wss://").replace("http://", "ws://").rstrip("/")
        url = f"{base}/audio/speech/realtime?model={settings.jarvis_tts_model}"
        headers = {}
        if settings.llm_api_key and settings.llm_api_key != "local":
            headers["Authorization"] = f"Bearer {settings.llm_api_key}"
        t0 = time.time()
        first = None
        parts = []
        pcm = bytearray()
        try:
            # websockets >= 14: additional_headers; ältere Versionen: extra_headers
            connector = websockets.connect(url, additional_headers=headers, open_timeout=30)
        except TypeError:
            connector = websockets.connect(url, extra_headers=headers, open_timeout=30)
        async with connector as ws:
            msg = json.loads(await ws.recv())
            if msg.get("type") != "session.created":
                raise RuntimeError(f"WS: unerwartet {msg.get('type')}")
            sess = {"response_format": "pcm"}
            if settings.jarvis_voice_id:
                sess["voice"] = settings.jarvis_voice_id
            elif _ref_audio_b64(settings):
                sess["ref_audio"] = _ref_audio_b64(settings)
            await ws.send(json.dumps({"type": "session.update", "session": sess}))
            msg = json.loads(await ws.recv())
            if msg.get("type") == "error":
                raise RuntimeError(msg["error"].get("message", "session.update abgelehnt"))
            for satz in iter_sentences(chat_stream(llm, system, user)):
                parts.append(satz)
                if on_text:
                    on_text(satz)
                await ws.send(json.dumps({"type": "input_text.append", "text": satz}))
                await ws.send(json.dumps({"type": "input_text.flush"}))
                while True:
                    m = json.loads(await ws.recv())
                    if m["type"] == "speech.audio.delta":
                        data = base64.b64decode(m["audio_data"])
                        if first is None:
                            first = time.time() - t0
                        pcm += data
                        if on_audio:
                            on_audio(data)
                    elif m["type"] == "speech.audio.done":
                        break
                    elif m["type"] == "error":
                        raise RuntimeError(m["error"].get("message", "TTS-Fehler"))
            await ws.send(json.dumps({"type": "input_text.end"}))
        with wave.open(str(out_path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(24000)  # Voxtral-Default
            w.writeframes(bytes(pcm))
        return "".join(parts), first

    return asyncio.run(run())


def meeting_text(db, meeting_id: int) -> str:
    return " ".join(s.get("text", "") for s in db.get_segments(meeting_id)).strip()


def iter_sentences(chunks) -> "object":
    """Text-Chunks zu Sätzen puffern (Satzende . ! ? …); Rest am Ende."""
    buf = ""
    for chunk in chunks:
        buf += chunk
        while True:
            m = re.search(r"[.!?…]\s", buf)
            if not m:
                break
            yield buf[: m.end()]
            buf = buf[m.end():]
    if buf.strip():
        yield buf


def chat_stream(llm: LLM, system: str, user: str):
    """LLM-Antwort als SSE streamen (chat/completions stream=true), liefert Text-Chunks."""
    body = {
        "model": llm.s.llm_model,
        "temperature": 0.2,
        "stream": True,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    }
    req = urllib.request.Request(
        llm.s.llm_base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(), headers={**llm._headers(), "Accept": "text/event-stream"},
        method="POST",
    )
    with urllib.request.build_opener(NoRedirect).open(req, timeout=llm.s.llm_timeout) as r:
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
            delta = (ev.get("choices") or [{}])[0].get("delta", {})
            if delta.get("content"):
                yield delta["content"]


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
    answer = command_answer(settings.jarvis_answer_cmd, message, settings.jarvis_timeout,
                            cwd=settings.jarvis_workdir or None)
    tts_on = bool(settings.jarvis_voice_id or settings.jarvis_ref_audio)
    if not answer and settings.jarvis_stream and tts_on and isinstance(llm, LLM):
        # Streaming: LLM-Antwort chunkweise, Audio wächst mit — erstes Audio nach ~1 s.
        # Jeder Chunk geht zusätzlich als Event an SSE-Clients (GET /api/jarvis/stream/{id}).
        def audio_ev(data: bytes) -> dict:
            return {"type": "audio", "b64": base64.b64encode(data).decode()}

        ext = settings.jarvis_tts_format if settings.jarvis_tts_format in ("mp3", "wav") else "wav"
        audio_path = out_dir / f"{meeting_id}.{ext}"
        result = {"meeting_id": meeting_id, "status": "streaming", "trigger": hit,
                  "question": question, "answer": "", "audio": audio_path.name,
                  "streamed": True, "realtime": False, "ts": time.time()}
        (out_dir / f"{meeting_id}.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
        publish(meeting_id, {"type": "start", "meeting_id": meeting_id,
                             "realtime": bool(settings.jarvis_realtime)})
        if settings.jarvis_realtime:
            try:
                answer, first_audio = realtime_tts(llm, SYSTEM_PROMPT, message, settings, audio_path,
                                                   on_text=lambda t: publish(meeting_id, {"type": "text", "text": t}),
                                                   on_audio=lambda b: publish(meeting_id, audio_ev(b)))
                result["realtime"] = True
                result["first_audio_s"] = round(first_audio, 2) if first_audio else None
            except Exception as e:  # noqa: BLE001 – Fallback auf satzweises HTTP-Streaming
                log.warning("jarvis: Realtime-WS fehlgeschlagen, Fallback HTTP-Stream: %s", e)
                publish(meeting_id, {"type": "info",
                                     "message": "Realtime-WS nicht erreichbar, Fallback auf HTTP-Streaming"})
                answer = None
        else:
            answer = None
        if answer is None:
            parts = []
            for satz in iter_sentences(chat_stream(llm, SYSTEM_PROMPT, message)):
                parts.append(satz)
                publish(meeting_id, {"type": "text", "text": satz})
                tts_speech_stream(satz, settings, audio_path, append=True,
                                  on_chunk=lambda b: publish(meeting_id, audio_ev(b)))
            answer = "".join(parts)
        result["answer"] = answer
        result["status"] = "ok"
        (out_dir / f"{meeting_id}.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
        if meeting is not None:
            db.update_meeting(meeting_id, meta={**meeting["meta"], "jarvis": result})
        publish(meeting_id, {"type": "done", **result})
        return result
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
        publish(meeting_id, {"type": "error", "error": str(e)[:300]})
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


def find_job(out_dir: Path, meeting_id: int) -> dict | None:
    return next((j for j in list_jobs(out_dir) if j.get("meeting_id") == meeting_id), None)
