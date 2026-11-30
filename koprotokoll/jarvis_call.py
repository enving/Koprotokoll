"""Sprachgespräch im Browser. Jede Wortmeldung liefert einen eigenen Antwortstrom."""

from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import closing, suppress
from io import BytesIO
import json
import logging
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import uuid
from typing import Annotated
import wave

from pydantic import BaseModel, Field, TypeAdapter

from . import jarvis
from . import jarvis_t3
from .speech import Transcriber
from .summarize import LLM
from .transcriptions import transcribe_upload

log = logging.getLogger(__name__)
MAX_AUDIO_BYTES = 6 * 1024 * 1024
# Gesprochenes Lebenszeichen direkt nach der Frage (siehe call_events).
ACK_TEXT = "Einen Moment, ich schaue mir das an."


class Exchange(BaseModel):
    question: str = Field(min_length=1, max_length=1500)
    answer: str = Field(min_length=1, max_length=1500)


CALL_HISTORY = TypeAdapter(Annotated[list[Exchange], Field(max_length=6)])


def validate_audio(data: bytes) -> None:
    """Das Browser-Format für kurze Wortmeldungen prüfen."""
    try:
        with wave.open(BytesIO(data), "rb") as source:
            if (source.getnchannels() == 1 and source.getsampwidth() == 2
                    and 8000 <= source.getframerate() <= 96000
                    and 0 < source.getnframes() <= 30 * source.getframerate()):
                return
    except (wave.Error, EOFError):
        pass
    raise ValueError("Erwartet wird eine kurze Mono-WAV-Aufnahme (16 Bit, bis zu 30 Sekunden).")


def event(kind: str, **values) -> str:
    payload = json.dumps({"type": kind, **values}, ensure_ascii=False)
    return f"data: {payload}\n\n"


def speech_text(sentence: str) -> str:
    """Markdown-Artefakte entfernen, bevor der Satz vorgelesen wird (Links, *, `, #, …)."""
    cleaned = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", sentence)  # [Text](url) → Text
    cleaned = re.sub(r"[*_`#>~\[\]()]", "", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def call_sentences(llm: LLM, message: str) -> Iterator[str]:
    settings = llm.s
    command = settings.call_answer_cmd
    command_message = message
    if settings.jarvis_workdir:
        command_message += f"\n\nArbeitsverzeichnis dieses Gesprächs: {settings.jarvis_workdir}"
    answer = jarvis.command_answer(command, command_message, settings.jarvis_timeout,
                                   cwd=settings.jarvis_workdir or None)
    if answer:
        yield from jarvis.iter_sentences([answer])
    elif settings.llm_enabled:
        if command.strip():
            yield "Der Arbeitsassistent hat keine Rückmeldung geliefert. "
        system = (
            f"{jarvis.SYSTEM_PROMPT}\n{jarvis.SPEAK_PROMPT}\n"
            "Du hast in diesem Anruf keine Werkzeuge für Arbeitsaufträge. "
            "Behaupte nie, einen Auftrag ausgeführt, gespeichert oder weitergeleitet zu haben. "
            # 30.11.: Tristan fand Antworten teils sarkastisch/unfreundlich.
            "Sei immer freundlich, hilfsbereit und aufmunternd — nie sarkastisch, nie spöttisch, "
            "nie belehrend."
        )
        with closing(jarvis.chat_stream(llm, system, message)) as chunks:
            yield from jarvis.iter_sentences(chunks)


def condition_wav(path: Path) -> None:
    """Antwort-Audio fürs Telefon aufbereiten: Voxtral liefert ~-26 LUFS (zu leise für
    Telefonlautsprecher) — auf -14 LUFS normalisieren, Brummen unter 100 Hz entfernen,
    hart limitieren. Bei Fehler bleibt die Originaldatei liegen."""
    tmp = path.with_suffix(".cond.wav")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(path),
             "-af", "highpass=f=100,loudnorm=I=-14:TP=-1.5:LRA=11,alimiter=limit=-1.5dB",
             "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le", str(tmp)],
            check=True, capture_output=True, timeout=20)
        tmp.replace(path)
    except (OSError, subprocess.SubprocessError):
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        log.warning("Jarvis-Anruf: Audio-Conditioning fehlgeschlagen, sende Original")


def save_call_turn(path: Path, record: dict[str, object]) -> None:
    """Die Wortmeldung atomar speichern, während die API die Datei lesen kann."""
    temporary = path.with_suffix(".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.touch(mode=0o600, exist_ok=True)
        temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2))
        temporary.replace(path)
    except OSError:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
        log.warning("Jarvis-Anruf: Wortmeldung konnte nicht gespeichert werden")


def recent_call_history(settings, limit: int = 6) -> list[Exchange]:
    """Letzte beantwortete Wortmeldungen aus den Mitschnitten als Verlauf.

    30.11.: Tristan spricht durchgehend mit Jarvis — nach Seiten-Reload darf der Faden nicht
    reißen („neue Unterhaltung, kein Kontext“). Greift, wenn der Client keinen Verlauf mitsendet.
    """
    calls_dir = settings.data_dir / "jarvis" / "calls"
    out: list[Exchange] = []
    try:
        paths = sorted(calls_dir.glob("*.json"), reverse=True)
    except OSError:
        return out
    for path in paths:
        if len(out) >= limit:
            break
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        question, answer = str(data.get("question", "")), str(data.get("answer", ""))
        if question and answer:
            out.append(Exchange(question=question[:1500], answer=answer[:1500]))
    out.reverse()
    return out


def call_events(data: bytes, transcriber: Transcriber, llm: LLM,
                history: list[Exchange]) -> Iterator[str]:
    settings = llm.s
    tmp_root = settings.data_dir / "tmp"
    call_path: Path | None = None
    record: dict[str, object] = {}
    answer_text = ""
    try:
        words, _ = transcribe_upload(BytesIO(data), ".wav", transcriber, tmp_root)
        question = " ".join(word.text for word in words).strip()
        if not question:
            yield event("error", message="Ich habe keine Sprache erkannt. Sprich noch einmal.")
            return
        now = time.time()
        name = time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + f"-{uuid.uuid4().hex}.json"
        call_path = settings.data_dir / "jarvis" / "calls" / name
        record = {"ts": round(now, 3), "question": question, "answer": ""}
        save_call_turn(call_path, record)
        # Aufnahme mitspeichern (lokal, gitignored) + Format/Pegel loggen: Diagnose AirPods
        # (30.11.: Transkription aus dem Anruf deutlich schlechter als über Kurzbefehl).
        try:
            call_path.with_suffix(".wav").write_bytes(data)
        except OSError:
            pass
        try:
            with wave.open(BytesIO(data), "rb") as w:
                rate, ch, frames = w.getframerate(), w.getnchannels(), w.getnframes()
                raw = w.readframes(frames)
            import array
            samples = array.array("h")
            samples.frombytes(raw)
            step = max(1, len(samples) // 4000)
            rms = (sum(s * s for s in samples[::step]) / max(1, len(samples[::step]))) ** 0.5 / 32768
            log.info("Jarvis-Anruf: Aufnahme %d Hz, %d Kanal, %.1f s, Pegel %.4f",
                     rate, ch, frames / rate, rms)
        except (wave.Error, EOFError):
            pass
        yield event("question", text=question)
        # Sofortiges Lebenszeichen, während die Antwort rechnet (LLM/Harness dauert Sekunden
        # bis über eine Minute) — sonst wirkt der Anruf tot. 29.11.: Tristan wartete ~1 min
        # ohne jede Rückmeldung. Ack als eigener Event, landet nicht im Antwort-Verlauf.
        yield event("ack", text=ACK_TEXT)
        try:
            ack_path = tmp_root / f"ack-{uuid.uuid4().hex[:8]}.wav"
            jarvis.tts_speech_stream(ACK_TEXT, settings, ack_path)
            condition_wav(ack_path)
            ack_audio = ack_path.read_bytes()
            ack_path.unlink(missing_ok=True)
            if ack_audio:
                yield event("audio", b64=base64.b64encode(ack_audio).decode("ascii"))
        except Exception:  # noqa: BLE001 – Ack ist best effort, die Antwort zählt
            log.warning("Jarvis-Anruf: Ack-Sprachausgabe fehlgeschlagen")
        if not history:
            history = recent_call_history(settings)
        conversation = "\n".join(f"Du: {turn.question}\nJarvis: {turn.answer}" for turn in history)
        user_text = f"{conversation}\n\nAktuelle Frage: {question}" if conversation else question
        context = (jarvis.build_context(settings.jarvis_context_cmd, settings.jarvis_timeout)
                   if settings.jarvis_context_cmd else "")
        # T3-Delegation (30.11.): fertige Thread-Ergebnisse in den Kontext heben, dann die
        # Wortmeldung in Aufträge zerlegen und als eigene Threads starten.
        delegated: list[dict] = []
        if settings.jarvis_call_t3:
            results = jarvis_t3.results_text(jarvis_t3.collect_results(settings))
            if results:
                context = f"{context}\n\n{results}" if context else results
            tasks = jarvis_t3.classify_tasks(llm, question)
            if tasks:
                delegated = jarvis_t3.delegate(settings, tasks)
                record["t3"] = [{"id": e["id"], "title": e["title"], "status": e["status"]}
                               for e in delegated]
                save_call_turn(call_path, record)
        # Spoken-Style-Hinweis steht in der Nachricht selbst, damit auch der Harness
        # (KOPROTOKOLL_JARVIS_ANSWER_CMD, bekommt die Nachricht auf stdin) Klartext liefert.
        message = jarvis.SPEAK_PROMPT + "\n\n" + jarvis.build_user_message(user_text, context)

        with TemporaryDirectory(prefix="anruf-", dir=tmp_root) as tmp:
            audio_path = Path(tmp) / "antwort"
            voice_failed = False

            def answer_stream():
                if delegated:
                    # Delegiert: sofort bestätigen, statt minutenlang zu warten.
                    n = len(delegated)
                    titles = "; ".join(e["title"] for e in delegated)
                    w = "Auftrag" if n == 1 else "Aufträge"
                    yield (f"Alles klar, ich habe {n} {w} an T3 übergeben: {titles}. "
                           "Die Ergebnisse hole ich ins Gespräch zurück, sobald sie da sind.")
                else:
                    yield from call_sentences(llm, message)

            with closing(answer_stream()) as sentences:
                for sentence in sentences:
                    answer_text += sentence
                    yield event("text", text=sentence)
                    if voice_failed:
                        continue
                    try:
                        jarvis.tts_speech_stream(speech_text(sentence), settings, audio_path)
                        condition_wav(audio_path)
                        audio = audio_path.read_bytes()
                        if not audio:
                            raise ValueError("Leere Sprachausgabe")
                    except Exception as exc:  # noqa: BLE001 – die Textantwort bleibt lesbar
                        log.warning("Jarvis-Anruf: Sprachausgabe fehlgeschlagen (%s)", type(exc).__name__)
                        voice_failed = True
                        yield event("warning", message="Die Sprachausgabe ist gerade nicht erreichbar.")
                    else:
                        yield event("audio", b64=base64.b64encode(audio).decode("ascii"))
            if answer_text:
                record["answer"] = answer_text
                save_call_turn(call_path, record)
                yield event("done")
            else:
                log.warning("Jarvis-Anruf: leere Antwort, der Antwort-Stream lieferte keinen Text")
                yield event("error", message="Jarvis hat keine Antwort geliefert.")
    except GeneratorExit:
        # Client-Abbruch (Auflegen, Barge-in, Seitenwechsel): Starlette beendet den Generator
        # per GeneratorExit am Yield — ohne Handler bliebe der Abbruch im Log unsichtbar und
        # der Mitschnitt unmarkiert (Befund Anruf 29.11., 22:03:07).
        if call_path is not None:
            if answer_text:
                record["answer"] = answer_text
            record["abgebrochen"] = True
            save_call_turn(call_path, record)
        log.info("Jarvis-Anruf: clientseitig abgebrochen (Teilantwort: %d Zeichen)", len(answer_text))
        raise
    except Exception as exc:  # noqa: BLE001 – keine Providerdetails oder Inhalte an den Browser geben
        log.warning("Jarvis-Anruf fehlgeschlagen (%s)", type(exc).__name__)
        yield event("error", message="Jarvis konnte diese Frage nicht beantworten. Versuche es noch einmal.")
