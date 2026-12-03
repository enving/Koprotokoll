"""Sprachgespräch im Browser. Jede Wortmeldung liefert einen eigenen Antwortstrom."""

from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import closing, suppress
from io import BytesIO
import json
import logging
import os
import queue
import re
import subprocess
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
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
# Gesprochenes Lebenszeichen, erst wenn die Antwort länger dauert (siehe call_events).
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
    """Markdown-Artefakte entfernen, bevor der Satz vorgelesen wird (Links, *, `, #, …).

    Bindestriche werden zu Leerzeichen: „folge-30-datenschutz-betriebsrat“ wurde vorgelesen
    als „folge minus 30 …“ — 30.11. hörte Tristan mehrfach „-30“."""
    cleaned = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", sentence)  # [Text](url) → Text
    cleaned = re.sub(r"[*_`#>~\[\]()]", "", cleaned)
    cleaned = cleaned.replace("-", " ")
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
        system = (
            f"{jarvis.SYSTEM_PROMPT}\n{jarvis.SPEAK_PROMPT}\n"
            "Du hast in diesem Anruf keine Werkzeuge für Arbeitsaufträge. "
            "Behaupte nie, einen Auftrag ausgeführt, gespeichert oder weitergeleitet zu haben. "
            # 30.11.: Tristan fand Antworten teils sarkastisch/unfreundlich.
            "Sei immer freundlich, hilfsbereit und aufmunternd — nie sarkastisch, nie spöttisch, "
            "nie belehrend. "
            # 30.11.: Antworten fingen immer mit „Hallo Tristan, ich höre dich gut“ an und
            # warfen ungefragt den ganzen Kompass-Stand in die Antwort.
            "Antworte direkt auf die Frage — keine Floskeln wie „ich höre dich“ am Anfang, und "
            "nicht in jeder Antwort wiederholen. Nenne offene Kompass-Punkte nur, wenn Tristan "
            "danach fragt oder es wirklich passt. Bei unklarer Frage kurz nachfragen statt raten."
        )
        for attempt in range(2):
            with closing(jarvis.chat_stream(llm, system, message)) as chunks:
                sentences = jarvis.iter_sentences(chunks)
                first = next(sentences, None)
                if first is not None:
                    if command.strip():
                        yield "Der Arbeitsassistent hat keine Rückmeldung geliefert. "
                    yield first
                    yield from sentences
                    return
            if attempt == 0:
                log.info("Jarvis-Anruf: leerer Modellstream, zweiter Versuch")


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


def finish_call_hook(settings, name: str, record: dict[str, object]) -> None:
    """Anruf-Ende: fürs Auto-Review vormerken + optional Webhook feuern (01.12.).

    Tristan will nicht jedes Gespräch zurückspielen — die Mitschnitte landen in
    data/jarvis/review-pending.json, ein Review-Lauf (POST /api/jarvis/review) wertet sie
    gesammelt aus. Webhook optional über KOPROTOKOLL_JARVIS_CALL_WEBHOOK (fire-and-forget).
    """
    from . import jarvis_review
    record = dict(record)
    jarvis_review.add_pending_review(settings, name, record)
    url = os.environ.get("KOPROTOKOLL_JARVIS_CALL_WEBHOOK", "").strip()
    if not url:
        return
    payload = json.dumps({"name": name, "ts": record.get("ts"),
                          "question": str(record.get("question", ""))[:1000],
                          "answer": str(record.get("answer", ""))[:1000],
                          "outcome": str(record.get("outcome", "done"))}).encode()

    def _post() -> None:
        try:
            req = urllib.request.Request(url, data=payload, method="POST",
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=5).close()
        except Exception as exc:  # noqa: BLE001 – Webhook darf den Anruf nie stören
            log.info("Jarvis-Call-Webhook fehlgeschlagen (%s)", type(exc).__name__)

    threading.Thread(target=_post, daemon=True).start()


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


def recent_call_history(settings, session: str = "", limit: int = 6) -> list[Exchange]:
    """Letzte beantwortete Wortmeldungen aus den Mitschnitten als Verlauf.

    30.11.: Tristan spricht durchgehend mit Jarvis — nach Seiten-Reload darf der Faden nicht
    reißen („neue Unterhaltung, kein Kontext“). Greift, wenn der Client keinen Verlauf mitsendet.
    Nur Mitschnitte derselben Sitzung (session), damit ein neues Gespräch frisch startet.
    """
    if not session:
        return []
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
        if data.get("session") != session:
            continue  # andere Sitzung → nicht in diesen Verlauf mischen
        question, answer = str(data.get("question", "")), str(data.get("answer", ""))
        if question and answer:
            out.append(Exchange(question=question[:1500], answer=answer[:1500]))
    out.reverse()
    return out


# Referenz-Stimme für den Sprechercheck — Embedding pro Prozess cachen.
_ref_embedding_cache: dict[str, object] = {}


def _embedding(settings, wav_bytes: bytes):
    """Sprecher-Embedding einer Aufnahme (16 kHz mono float32), Modell lokal (eres2net)."""
    import numpy as np
    import sherpa_onnx
    from .audio import load_wav, to_wav16k

    emb_model = settings.data_dir / "models" / "speaker-embedding-eres2net.onnx"
    if not emb_model.exists():
        return None
    with TemporaryDirectory(prefix="spk-", dir=settings.data_dir / "tmp") as tmp:
        src = Path(tmp) / "in.wav"
        src.write_bytes(wav_bytes)
        dst = Path(tmp) / "a16.wav"
        to_wav16k(src, dst)
        audio = load_wav(dst)
    extractor = sherpa_onnx.SpeakerEmbeddingExtractor(
        sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(emb_model)))
    stream = extractor.create_stream()
    stream.accept_waveform(16000, audio)
    stream.input_finished()
    vec = np.array(extractor.compute(stream), dtype=np.float64)
    norm = float(np.linalg.norm(vec))
    return vec / norm if norm else None


def reference_voices(settings) -> list[Path]:
    """Alle Referenzstimmen: konfigurierte Ref + AirPods-Referenz (gleiche Aufnahmekette).

    30.11.: gegen die alte Memo-Referenz kamen AirPods-Anrufe nur auf 0,08–0,40 (falsch
    abgelehnt); gegen eine AirPods-Referenz aus einem echten Anruf 0,40–1,0."""
    refs = []
    if settings.jarvis_ref_audio:
        refs.append(Path(settings.jarvis_ref_audio))
    airpods = settings.data_dir / "jarvis-stimme-airpods.wav"
    if airpods.is_file():
        refs.append(airpods)
    if not refs:
        fallback = settings.data_dir / "jarvis-stimme.wav"
        if fallback.is_file():
            refs.append(fallback)
    return refs


def speaker_score(settings, wav_bytes: bytes) -> float | None:
    """Beste Kosinus-Ähnlichkeit über alle Referenzstimmen; None = Check nicht möglich.

    Kalibriert 30.11.: eigene Stimme 0,4–1,0 (AirPods-Ref), fremde Stimme (TTS) 0,05.
    Fail-open: bei Fehlern None (Check aus)."""
    refs = reference_voices(settings)
    if not settings.jarvis_speaker_check or not refs:
        return None
    try:
        import numpy as np
        cur = _embedding(settings, wav_bytes)
        if cur is None:
            return None
        best = -1.0
        for ref in refs:
            mtime = ref.stat().st_mtime
            cache_key = f"{ref}:{mtime}"
            if cache_key not in _ref_embedding_cache:
                _ref_embedding_cache[cache_key] = _embedding(settings, ref.read_bytes())
            ref_emb = _ref_embedding_cache.get(cache_key)
            if ref_emb is not None:
                best = max(best, float(np.dot(ref_emb, cur)))
        return best if best >= 0 else None
    except Exception as exc:  # noqa: BLE001 – Check darf den Anruf nie brechen
        log.warning("Jarvis-Anruf: Sprechercheck fehlgeschlagen (%s)", type(exc).__name__)
        return None


def normalize_for_asr(data: bytes, tmp_root: Path) -> bytes:
    """Aufnahme fürs ASR normalisieren (leise AirPods-Aufnahmen sonst Murks, 30.11.).

    ffmpeg loudnorm auf -20 LUFS + Hochpass; bei Fehler Original zurückgeben."""
    try:
        with TemporaryDirectory(prefix="norm-", dir=tmp_root) as tmp:
            src = Path(tmp) / "in.wav"
            src.write_bytes(data)
            dst = Path(tmp) / "out.wav"
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-i", str(src),
                 "-af", "highpass=f=80,loudnorm=I=-20:TP=-1.5:LRA=11",
                 "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(dst)],
                check=True, capture_output=True, timeout=20)
            return dst.read_bytes()
    except (OSError, subprocess.SubprocessError):
        return data


def call_events(data: bytes, transcriber: Transcriber, llm: LLM,
                history: list[Exchange], session: str = "") -> Iterator[str]:
    settings = llm.s
    tmp_root = settings.data_dir / "tmp"
    call_path: Path | None = None
    record: dict[str, object] = {}
    answer_text = ""
    stop = threading.Event()  # GeneratorExit: Producer-Thread der Antwortvorbereitung stoppen
    try:
        # Leise Aufnahmen (AirPods-Pegel teils 0.005) normalisieren, sonst transkribiert das
        # ASR Murks (30.11.). Sprechercheck läuft auf denselben normalisierten Daten.
        data = normalize_for_asr(data, tmp_root)
        words, _ = transcribe_upload(BytesIO(data), ".wav", transcriber, tmp_root)
        question = " ".join(word.text for word in words).strip()
        if not question:
            yield event("error", message="Ich habe keine Sprache erkannt. Sprich noch einmal.")
            return
        # Sprechercheck (30.11.): nur Tristans Stimme darf Anweisungen geben — sonst geht
        # aus dem Hintergrund manchmal was rein. Unter Schwellenwert: nicht beantworten.
        score = speaker_score(settings, data)
        if score is not None and score < settings.jarvis_speaker_threshold:
            now = time.time()
            name = time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + f"-{uuid.uuid4().hex}.json"
            call_path = settings.data_dir / "jarvis" / "calls" / name
            record = {"ts": round(now, 3), "question": question, "answer": "",
                      "speaker_ok": False, "speaker_score": round(score, 3)}
            if session:
                record["session"] = session
            save_call_turn(call_path, record)
            log.info("Jarvis-Anruf: Sprechercheck %.3f < %.3f — ignoriere Wortmeldung",
                     score, settings.jarvis_speaker_threshold)
            yield event("question", text=question)
            yield event("error", message="Das klang nicht nach Tristan — ich höre nur auf seine Stimme.")
            return
        if score is not None:
            log.info("Jarvis-Anruf: Sprechercheck %.3f (Schwelle %.3f)", score,
                     settings.jarvis_speaker_threshold)
        now = time.time()
        name = time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + f"-{uuid.uuid4().hex}.json"
        call_path = settings.data_dir / "jarvis" / "calls" / name
        record = {"ts": round(now, 3), "question": question, "answer": ""}
        if session:
            record["session"] = session
        if score is not None:
            record["speaker_ok"] = True
            record["speaker_score"] = round(score, 3)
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
        if not history:
            history = recent_call_history(settings, session)
        conversation = "\n".join(f"Du: {turn.question}\nJarvis: {turn.answer}" for turn in history)
        user_text = f"{conversation}\n\nAktuelle Frage: {question}" if conversation else question

        # Antwort sofort im Hintergrund vorbereiten; das gesprochene Lebenszeichen erst, wenn
        # sie länger dauert (30.11.: davor lief der Ack vor JEDER Wortmeldung — auch vor
        # „Was ist zwei plus zwei?“ — und die Antwort rechnete erst danach). 29.11. blieb es
        # ohne Ack teils ~1 min still. Schwelle: KOPROTOKOLL_JARVIS_ACK_DELAY (0 = immer sofort).
        work: queue.Queue[tuple[str, str]] = queue.Queue()
        record_lock = threading.Lock()

        def note(**fields):
            with record_lock:
                record.update(fields)
                save_call_turn(call_path, record)

        def produce():
            try:
                # Ein lokales Antwortkommando erhält weiterhin seinen konfigurierten Kontext.
                # Im Modellpfad entscheidet dieselbe Einordnung über Wissensabruf und Delegation.
                route = jarvis_t3.TurnRoute(needs_context=bool(settings.call_answer_cmd))
                if settings.llm_enabled and (settings.jarvis_call_t3 or
                                            (settings.jarvis_context_cmd and not settings.call_answer_cmd)):
                    route = jarvis_t3.route_turn(llm, question, conversation,
                                                 allow_tasks=settings.jarvis_call_t3)
                delegated: list[dict] = []
                context = ""
                if settings.jarvis_call_t3 and route.tasks:
                    delegated = jarvis_t3.delegate(settings, route.tasks)
                    note(route="delegate",
                         t3=[{"id": e["id"], "title": e["title"], "status": e["status"]}
                             for e in delegated])
                elif route.clarification:
                    note(route="clarify")
                else:
                    note(route="answer")
                    if route.needs_context and settings.jarvis_context_cmd:
                        context = jarvis.build_context(settings.jarvis_context_cmd, settings.jarvis_timeout)
                    note(knowledge_context=bool(context))
                    if settings.jarvis_call_t3:
                        results = jarvis_t3.results_text(jarvis_t3.collect_results(settings))
                        context = "\n\n".join(part for part in (context, results) if part)
                # Spoken-Style-Hinweis steht in der Nachricht selbst, damit auch der Harness
                # (KOPROTOKOLL_JARVIS_ANSWER_CMD, bekommt die Nachricht auf stdin) Klartext liefert.
                message = jarvis.SPEAK_PROMPT + "\n\n" + jarvis.build_user_message(user_text, context)

                def answer_stream():
                    if route.clarification:
                        yield route.clarification
                    elif route.reply and not context and not settings.call_answer_cmd:
                        note(route="short_reply")
                        yield route.reply
                    elif delegated:
                        started = [e for e in delegated if e["id"]]
                        if started:
                            n = len(started)
                            titles = "; ".join(e["title"] for e in started)
                            unit = "Auftrag" if n == 1 else "Aufträge"
                            yield f"Ich habe {n} {unit} an T3 übergeben: {titles}. "
                        failed = [e["title"] for e in delegated if not e["id"]]
                        if failed:
                            yield "Für folgende Aufträge fehlt die Startbestätigung: " + "; ".join(failed) + "."
                    else:
                        yield from call_sentences(llm, message)

                with closing(answer_stream()) as sentences:
                    for sentence in sentences:
                        if stop.is_set():
                            return
                        work.put(("text", sentence))
                work.put(("end", ""))
            except Exception as exc:  # noqa: BLE001 – keine Providerdetails an den Browser
                log.warning("Jarvis-Anruf: Antwortvorbereitung fehlgeschlagen (%s)", type(exc).__name__)
                work.put(("error", ""))

        threading.Thread(target=produce, daemon=True).start()

        acked = False
        answered = False
        deadline = time.monotonic() + max(0.0, settings.jarvis_ack_delay)
        with TemporaryDirectory(prefix="anruf-", dir=tmp_root) as tmp:
            audio_path = Path(tmp) / "antwort"
            voice_failed = False
            while True:
                timeout = None
                if not acked and not answered:
                    timeout = max(0.0, deadline - time.monotonic())
                try:
                    kind, payload = work.get(timeout=timeout)
                except queue.Empty:
                    # Erste Antwort kam nicht rechtzeitig → Lebenszeichen nachreichen.
                    # Ack als eigener Event, landet nicht im Antwort-Verlauf.
                    acked = True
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
                    continue
                if kind == "text":
                    answered = True
                    answer_text += payload
                    yield event("text", text=payload)
                    if voice_failed:
                        continue
                    try:
                        jarvis.tts_speech_stream(speech_text(payload), settings, audio_path)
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
                elif kind == "end":
                    break
                else:  # Producer hat aufgegeben — outer handler meldet den Fehler ohne Details
                    raise RuntimeError("Antwortvorbereitung fehlgeschlagen")
            if answer_text:
                note(answer=answer_text)
                if call_path is not None:
                    finish_call_hook(settings, call_path.name, record)
                yield event("done")
            else:
                note(outcome="empty_answer")
                if call_path is not None:
                    finish_call_hook(settings, call_path.name, record)
                log.warning("Jarvis-Anruf: leere Antwort, der Antwort-Stream lieferte keinen Text")
                yield event("error", message="Jarvis hat keine Antwort geliefert.")
    except GeneratorExit:
        # Client-Abbruch (Auflegen, Barge-in, Seitenwechsel): Starlette beendet den Generator
        # per GeneratorExit am Yield — ohne Handler bliebe der Abbruch im Log unsichtbar und
        # der Mitschnitt unmarkiert (Befund Anruf 29.11., 22:03:07).
        stop.set()  # Producer-Thread der Antwortvorbereitung nicht weiterlaufen lassen
        if call_path is not None:
            if answer_text:
                record["answer"] = answer_text
            record["abgebrochen"] = True
            save_call_turn(call_path, record)
            finish_call_hook(settings, call_path.name, record)
        log.info("Jarvis-Anruf: clientseitig abgebrochen (Teilantwort: %d Zeichen)", len(answer_text))
        raise
    except Exception as exc:  # noqa: BLE001 – keine Providerdetails oder Inhalte an den Browser geben
        log.warning("Jarvis-Anruf fehlgeschlagen (%s)", type(exc).__name__)
        if call_path is not None:
            record["outcome"] = "error"
            save_call_turn(call_path, record)
            finish_call_hook(settings, call_path.name, record)
        yield event("error", message="Jarvis konnte diese Frage nicht beantworten. Versuche es noch einmal.")
