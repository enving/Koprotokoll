"""Sprachgespräch im Browser. Jede Wortmeldung liefert einen eigenen Antwortstrom."""

from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import closing
from io import BytesIO
import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated
import wave

from pydantic import BaseModel, Field, TypeAdapter

from . import jarvis
from .speech import Transcriber
from .summarize import LLM
from .transcriptions import transcribe_upload

log = logging.getLogger(__name__)
MAX_AUDIO_BYTES = 6 * 1024 * 1024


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


def call_sentences(llm: LLM, message: str) -> Iterator[str]:
    settings = llm.s
    answer = jarvis.command_answer(settings.jarvis_answer_cmd, message, settings.jarvis_timeout)
    if answer:
        yield from jarvis.iter_sentences([answer])
    elif settings.llm_enabled:
        with closing(jarvis.chat_stream(llm, jarvis.SYSTEM_PROMPT, message)) as chunks:
            yield from jarvis.iter_sentences(chunks)


def call_events(data: bytes, transcriber: Transcriber, llm: LLM,
                history: list[Exchange]) -> Iterator[str]:
    settings = llm.s
    tmp_root = settings.data_dir / "tmp"
    try:
        words, _ = transcribe_upload(BytesIO(data), ".wav", transcriber, tmp_root)
        question = " ".join(word.text for word in words).strip()
        if not question:
            yield event("error", message="Ich habe keine Sprache erkannt. Sprich noch einmal.")
            return
        yield event("question", text=question)
        conversation = "\n".join(f"Du: {turn.question}\nJarvis: {turn.answer}" for turn in history)
        message = f"{conversation}\n\nAktuelle Frage: {question}" if conversation else question

        with TemporaryDirectory(prefix="anruf-", dir=tmp_root) as tmp:
            audio_path = Path(tmp) / "antwort"
            spoken = False
            voice_failed = False
            with closing(call_sentences(llm, message)) as sentences:
                for sentence in sentences:
                    yield event("text", text=sentence)
                    spoken = True
                    if voice_failed:
                        continue
                    try:
                        jarvis.tts_speech_stream(sentence, settings, audio_path)
                        audio = audio_path.read_bytes()
                        if not audio:
                            raise ValueError("Leere Sprachausgabe")
                    except Exception as exc:  # noqa: BLE001 – die Textantwort bleibt lesbar
                        log.warning("Jarvis-Anruf: Sprachausgabe fehlgeschlagen (%s)", type(exc).__name__)
                        voice_failed = True
                        yield event("warning", message="Die Sprachausgabe ist gerade nicht erreichbar.")
                    else:
                        yield event("audio", b64=base64.b64encode(audio).decode("ascii"))
            if spoken:
                yield event("done")
            else:
                yield event("error", message="Jarvis hat keine Antwort geliefert.")
    except Exception as exc:  # noqa: BLE001 – keine Providerdetails oder Inhalte an den Browser geben
        log.warning("Jarvis-Anruf fehlgeschlagen (%s)", type(exc).__name__)
        yield event("error", message="Jarvis konnte diese Frage nicht beantworten. Versuche es noch einmal.")
