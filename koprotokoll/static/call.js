// Jarvis anrufen: Sprachgespräch im Browser gegen /api/jarvis/call.
// Der Browser erkennt Sprechpausen (Stimmaktivität), schickt jede Wortmeldung als
// kurzes Mono-WAV und spielt die Antwort satzweise ab, während sie entsteht.
// Redest du dazwischen, stoppt die Wiedergabe (Barge-in).
"use strict";

const KEY_STORE = "koprotokoll_api_key"; // gleicher Ablageort wie die Haupt-App
const KEY_COOKIE = "koprotokoll_api_key";
const COOKIE_MAX_AGE = 10 * 365 * 24 * 3600; // 10 Jahre: iOS Safari loescht localStorage nach 7 Tagen, First-Party-Cookies nicht
const $ = (sel) => document.querySelector(sel);

function readCookie(name) {
  const m = document.cookie.match(new RegExp("(?:^|; )" + name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "=([^;]*)"));
  return m ? decodeURIComponent(m[1]) : "";
}

function saveKey(value) {
  try { localStorage.setItem(KEY_STORE, value); } catch { /* Speicher voll: Cookie bleibt */ }
  document.cookie = `${KEY_COOKIE}=${encodeURIComponent(value)}; max-age=${COOKIE_MAX_AGE}; path=/; samesite=lax`;
}

// Stimmaktivität: Pegel-Schwellen (RMS), abgestimmt auf Mikrofone mit automatischer
// Verstärkung. Bewusst konservativ; fehlertolerant statt empfindlich.
// endMs bewusst großzügig: Denkpausen dürfen eine Wortmeldung nicht abschneiden
// (29.11.: Tristan wurde mitten im Satz abgeschnitten, weil er Luft holte). 30.11. von 2,2 s
// auf 1,5 s: die Pause addiert sich spürbar vor JEDER Antwort — Messwert offen: wie oft
// schneidet Jarvis ab vs. wie lange wartet Tristan auf die erste inhaltliche Antwort.
const VAD = {
  start: 0.013,       // Sprechbeginn: Pegel über …
  startFrames: 2,     // … in aufeinanderfolgenden Blöcken
  endMs: 1500,        // Sprechende: so lange Stille nach der letzten lauteren Block
  bargeFactor: 2.4,   // während Jarvis spricht: Schwelle = start × dieser Faktor
  bargeFrames: 5,
  preRollMs: 450,     // Audio vor dem erkannten Beginn mitnehmen
  maxTurnMs: 29000,   // harter Abschnitt vor der Servergrenze (30 s WAV)
};

const transcript = $("#transcript");
const statusEl = $("#call-status");
const callBtn = $("#btn-call");
const keyCard = $("#key-card");
const settingsCard = $("#settings-card");

let audioCtx = null;          // ein Kontext für Mikrofon und Wiedergabe
let replyAudio = null;        // ein Wiedergabeelement pro Gespräch
let micStream = null;
let processor = null;         // ScriptProcessor: breiteste Safari-Unterstützung, läuft im Takt der Blöcke
let state = "off";             // off | listen | capture | think | speak
let ring = [];                 // Vorlauf-Puffer (Float32-Blöcke vor Sprechbeginn)
let segment = [];              // aktueller Wortmelde-Puffer
let loudRun = 0;               // Blöcke in Folge über der Start-Schwelle
let quietSince = 0;            // Zeitstempel des letzten lauteren Blocks
let turnStarted = 0;
let speakAbort = null;         // Abbruch für Antwortstrom und Wiedergabe
let history = [];              // letzte Wortmeldungen für Rückfragen
let wakeLock = null;
let ready = false;
let pending = [];              // Warteschlange fertiger Wortmeldungen (30.11.: mehrere auf einmal)
let turnBusy = false;          // läuft gerade eine Antwort?
let noiseAvg = 0;              // geschätzter Ruhepegel (EMA) — AirPods liefern anderen Pegel als das eingebaute Mikrofon
let sessionId = "";            // Gesprächs-Sitzung: Verlauf bleibt serverseitig pro Sitzung (30.11.)

function apiKey() {
  const c = readCookie(KEY_COOKIE);
  if (c) return c;
  try { return localStorage.getItem(KEY_STORE) || ""; } catch { return ""; }
}

async function api(path, opts = {}) {
  const headers = Object.assign({}, opts.headers || {});
  if (apiKey()) headers.Authorization = `Bearer ${apiKey()}`;
  return fetch(path, Object.assign({}, opts, { headers }));
}

function say(role, text, who) {
  const el = document.createElement("div");
  el.className = `turn ${role}`;
  el.innerHTML = `<div class="who"></div>`;
  el.firstChild.textContent = who;
  const body = document.createElement("span");
  body.textContent = text;
  el.appendChild(body);
  transcript.appendChild(el);
  transcript.scrollTop = transcript.scrollHeight;
  return body;
}

function notice(text, alert = false) {
  const el = document.createElement("div");
  el.className = "notice";
  if (alert) el.setAttribute("role", "alert");
  el.textContent = text;
  transcript.appendChild(el);
  transcript.scrollTop = transcript.scrollHeight;
}

function setStatus(text) { statusEl.textContent = text; }

// ---------------------------------------------------------------- Bereitschaft & Schlüssel
async function checkReady() {
  setStatus("Verbinde …");
  try {
    const res = await api("/api/jarvis/call");
    if (res.status === 401) { ready = false; callBtn.disabled = true; askKey(); return; }
    loadJarvisConfig();
    if (res.ok) { ready = true; keyCard.hidden = true; callBtn.disabled = false; setStatus("Bereit"); return; }
    const data = await res.json().catch(() => ({}));
    setStatus("Nicht bereit");
    notice(data.detail || `Server antwortet mit ${res.status}.`, true);
    return;
  } catch {
    setStatus("Offline");
    $("#jarvis-config-info").textContent = "Konfiguration nicht erreichbar.";
  }
  ready = false;
  callBtn.disabled = true;
}

function askKey() {
  keyCard.hidden = false;
  setStatus("API-Schlüssel nötig");
  $("#jarvis-config-info").textContent = "Gib den API-Schlüssel ein, um das Startverzeichnis zu laden.";
}

$("#key-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const value = $("#key-input").value.trim();
  if (!value) return;
  saveKey(value);
  if (!readCookie(KEY_COOKIE)) {
    // Safari blockiert Cookies ("Alle Cookies blockieren"): Fallback als Lesezeichen mit ?key=
    notice("Cookie konnte nicht gespeichert werden (Safari blockiert Cookies?). " +
      "Lösung: speichere diese URL als Lesezeichen: " + `${location.origin}${location.pathname}?key=${encodeURIComponent(value)}`, true);
    return;
  }
  checkReady();
});

// ---------------------------------------------------------------- Einstellungen (workdir, Stimme)
async function loadJarvisConfig() {
  const info = $("#jarvis-config-info");
  try {
    const res = await api("/api/jarvis/config", { cache: "no-store" });
    if (!res.ok) throw new Error(String(res.status));
    const cfg = await res.json();
    $("#workdir-input").value = cfg.workdir || "";
    const voice = cfg.voice?.type === "ref_audio" ? `Referenz-Audio ${cfg.voice.file}`
      : cfg.voice?.type === "voice_id" ? `Stimmen-ID ${cfg.voice.id}` : "keine";
    info.textContent = `Stimme: ${voice} · Kontext-Kommando: ${cfg.context_cmd_set ? "gesetzt" : "nein"} · ` +
      `Antwort-Kommando: ${cfg.answer_cmd_set ? "gesetzt" : "nein (Sprachmodell)"}`;
  } catch {
    info.textContent = "Konfiguration nicht erreichbar.";
  }
}

settingsCard.addEventListener("toggle", () => {
  if (settingsCard.open && keyCard.hidden) loadJarvisConfig();
});

$("#workdir-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const input = $("#workdir-input");
  try {
    const res = await api("/api/jarvis/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ workdir: input.value.trim() }),
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error(data.detail || `Server antwortet mit ${res.status}.`);
    }
    const saved = await res.json();
    input.value = saved.workdir || "";
    notice("Startverzeichnis gespeichert.");
  } catch (err) {
    notice(err.message || "Speichern fehlgeschlagen.", true);
  }
});

// ---------------------------------------------------------------- WAV (Mono, 16 Bit)
function encodeWav(blocks, sampleRate) {
  const frames = blocks.reduce((n, b) => n + b.length, 0);
  const buffer = new ArrayBuffer(44 + frames * 2);
  const view = new DataView(buffer);
  const write = (offset, text) => { for (let i = 0; i < text.length; i++) view.setUint8(offset + i, text.charCodeAt(i)); };
  write(0, "RIFF"); view.setUint32(4, 36 + frames * 2, true); write(8, "WAVE");
  write(12, "fmt "); view.setUint32(16, 16, true); view.setUint16(20, 1, true); view.setUint16(22, 1, true);
  view.setUint32(24, sampleRate, true); view.setUint32(28, sampleRate * 2, true);
  view.setUint16(32, 2, true); view.setUint16(34, 16, true); write(36, "data"); view.setUint32(40, frames * 2, true);
  let offset = 44;
  for (const block of blocks) {
    for (let i = 0; i < block.length; i++) {
      const s = Math.max(-1, Math.min(1, block[i]));
      view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7fff, true);
      offset += 2;
    }
  }
  return new Uint8Array(buffer);
}

// ---------------------------------------------------------------- Stimmaktivität
function rms(block) {
  let sum = 0;
  for (let i = 0; i < block.length; i++) sum += block[i] * block[i];
  return Math.sqrt(sum / block.length);
}

// Sprechbeginn-Schwelle relativ zum gemessenen Ruhepegel: 30.11. mit AirPods kam kein
// POST mehr an — der AirPods-Mikrofonpegel liegt unter der festen Schwelle, die VAD
// erkannte keine Sprache und schickte nichts.
function vadStart() {
  return Math.max(VAD.start, noiseAvg * 3.5);
}

function onAudio(block) {
  const level = rms(block);
  const now = performance.now();
  ring.push(block);
  const keep = Math.ceil(VAD.preRollMs / (block.length / audioCtx.sampleRate * 1000));
  while (ring.length > keep + 1) ring.shift();

  if (state === "listen" || state === "think") {
    // Ruhpegel mitlernen (nur leise Blöcke), damit die Schwelle zum Mikrofon passt.
    if (level < VAD.start * 2) noiseAvg = noiseAvg * 0.9 + level * 0.1;
    const start = vadStart();
    loudRun = level >= start ? loudRun + 1 : 0;
    // think: Reden wird NICHT abgebrochen, sondern als nächste Wortmeldung in die
    // Warteschlange gestellt (30.11.: mehrere Dinge auf einmal, ohne minutenlange Pause).
    if (loudRun >= VAD.startFrames) startCapture(now);
  } else if (state === "speak") {
    // Barge-in: deutlich lauter und anhaltend, sonst stoppt jedes Echo die Antwort.
    loudRun = level >= VAD.start * VAD.bargeFactor ? loudRun + 1 : 0;
    if (loudRun >= VAD.bargeFrames) { stopSpeaking(true); startCapture(now); }
  } else if (state === "capture") {
    segment.push(block);
    if (level >= vadStart()) quietSince = now;
    // iOS suspendiert das Mikrofon, wenn der Bildschirm ausgeht (Track stumm/ended):
    // Diese Stille ist kein Satzende — sonst landet eine unvollständige Aufnahme als
    // Wortmeldung und die Transkription fehlen Teile (30.11.).
    if (micSuspended()) { quietSince = now; return; }
    if (now - quietSince >= VAD.endMs || now - turnStarted >= VAD.maxTurnMs) finishTurn();
  }
}

// Alle Mikrofone stumm oder beendet (iOS sperrt die Aufnahme im Hintergrund).
function micSuspended() {
  const tracks = micStream ? micStream.getAudioTracks() : [];
  return tracks.length > 0 && tracks.every((t) => t.muted || t.readyState === "ended");
}

function startCapture(now) {
  state = "capture";
  segment = ring.slice();
  turnStarted = now;
  quietSince = now;
  loudRun = 0;
  setStatus("Hört zu …");
  callBtn.classList.add("listening");
}

async function finishTurn() {
  const blocks = segment;
  segment = [];
  ring = [];
  loudRun = 0;
  pending.push(encodeWav(blocks, audioCtx.sampleRate));
  if (turnBusy) {
    // Eine Antwort läuft noch: nahtlos weiterhören und die nächste Wortmeldung anhängen.
    state = "listen";
    callBtn.classList.remove("listening");
    setStatus(pending.length > 1
      ? `Bereit — ${pending.length} Wortmeldungen in Warteschlange`
      : "Bereit — 1 Wortmeldung in Warteschlange");
  } else {
    state = "think";
    setStatus("Überlegt …");
  }
  pump();
}

// Warteschlange abarbeiten: immer nur eine Antwort gleichzeitig (saubere Wiedergabe),
// aber beliebig viele Wortmeldungen können währenddessen eingereiht werden.
async function pump() {
  if (turnBusy || !pending.length || state === "off") return;
  turnBusy = true;
  const wav = pending.shift();
  try {
    await answerTurn(wav);
  } finally {
    turnBusy = false;
    pump();
  }
}

// ---------------------------------------------------------------- Antwortstrom
function stopSpeaking(bargeIn) {
  speakAbort?.abort();
  if (bargeIn) {
    pending = [];  // Unterbrechen räumt die Warteschlange — sonst redet Jarvis trotz Stoppen weiter (30.11.)
    setStatus("Hört zu …");
  }
}

function cleanText(s) {
  // Anzeige/Verlauf ohne Markdown — die Stimme liest ohnehin die bereinigte Fassung.
  return s.replace(/\[([^\]]*)\]\([^)]*\)/g, "$1").replace(/[*_`#>~[\]()]/g, "").replace(/\s+/g, " ").trim();
}

function primeReplyAudio() {
  // Wiedergabe direkt beim Startklick freigeben. Safari prüft das pro Audio-Element.
  const silence = encodeWav([new Float32Array(800)], 16000);
  const url = URL.createObjectURL(new Blob([silence], { type: "audio/wav" }));
  replyAudio = new Audio(url);
  replyAudio.play().catch(() => {}).finally(() => URL.revokeObjectURL(url));
}

async function playSentence(b64, signal) {
  const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
  // iOS Safari: Audio-Element mit Blob-URL statt decodeAudioData — das lieferte „Load failed“.
  const url = URL.createObjectURL(new Blob([bytes], { type: "audio/wav" }));
  const el = (replyAudio ??= new Audio());
  let stopPlayback, finishPlayback;
  try {
    await new Promise((resolve, reject) => {
      finishPlayback = resolve;
      el.onended = finishPlayback;
      el.onerror = () => reject(new Error("Audio nicht ladbar"));
      stopPlayback = () => {
        el.pause();
        resolve();
      };
      signal.addEventListener("abort", stopPlayback, { once: true });
      el.src = url;
      el.play().catch(reject);
    });
  } finally {
    signal.removeEventListener("abort", stopPlayback);
    if (el.onended === finishPlayback) el.onended = el.onerror = null;
    URL.revokeObjectURL(url);
  }
}

async function answerTurn(wav) {
  const form = new FormData();
  form.append("file", new Blob([wav], { type: "audio/wav" }), "meldung.wav");
  form.append("history", JSON.stringify(history.slice(-6)));
  if (sessionId) form.append("session", sessionId);
  speakAbort?.abort();
  const reply = new AbortController();
  speakAbort = reply;
  const { signal } = reply;
  let question = null, answerEl = null, audioFailed = false;
  try {
    const res = await api("/api/jarvis/call", { method: "POST", body: form, signal });
    if (signal.aborted) return;
    if (res.status === 401) { state = "listen"; askKey(); return; }
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error(data.detail || `Server antwortet mit ${res.status}.`);
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    while (!signal.aborted) {
      const { done, value } = await reader.read();
      if (done || signal.aborted) break;
      buffer += decoder.decode(value, { stream: true });
      let cut;
      while (!signal.aborted && (cut = buffer.indexOf("\n\n")) >= 0) {
        const chunkEvent = buffer.slice(0, cut);
        buffer = buffer.slice(cut + 2);
        const line = chunkEvent.split("\n").find((l) => l.startsWith("data:"));
        if (!line) continue;
        const ev = JSON.parse(line.slice(5).trim());
        if (ev.type === "question") { question = ev.text; say("user", ev.text, "Du"); }
        else if (ev.type === "ack") {
          // Sofortiges Lebenszeichen ("Einen Moment …") — eigene Blase, landet nicht im Verlauf.
          say("jarvis", cleanText(ev.text), "Jarvis");
        }
        else if (ev.type === "text") {
          if (!answerEl) answerEl = say("jarvis", "", "Jarvis");
          answerEl.textContent += cleanText(ev.text);
          transcript.scrollTop = transcript.scrollHeight;
        } else if (ev.type === "audio") {
          // Läuft gerade eine Aufnahme (Warteschlange), darf die Antwort den Zustand nicht
          // überschreiben — sonst würde die Capture-Regelung abgewürgt.
          if (state !== "capture") { state = "speak"; setStatus("Spricht …"); }
          try { await playSentence(ev.b64, signal); }
          catch {
            if (!signal.aborted && !audioFailed) {
              audioFailed = true;
              notice("Ein Audio-Satz konnte nicht abgespielt werden.", true);
            }
          }
          if (!signal.aborted && state !== "capture") {
            state = "think";
            setStatus("Überlegt …");
          }
        }
        else if (ev.type === "warning") notice(ev.message);
        else if (ev.type === "error") throw new Error(ev.message);
      }
    }
    if (!signal.aborted && question && answerEl) {
      history.push({ question, answer: answerEl.textContent });
      history = history.slice(-6);
    }
  } catch (err) {
    if (signal.aborted || err.name === "AbortError") return; // Barge-in oder Auflegen
    notice(err.message || "Jarvis konnte diese Wortmeldung nicht beantworten.", true);
  } finally {
    // Ein alter Strom darf weder eine neue Antwort noch Aufnahme oder Auflegen überschreiben.
    if (speakAbort === reply) {
      speakAbort = null;
      if (state === "think" || state === "speak") {
        state = "listen";
        callBtn.classList.remove("listening");
        setStatus(ready ? "Bereit — sprich einfach" : "Bereit");
      }
    }
  }
}

// ---------------------------------------------------------------- Start & Stopp
async function setupMic() {
  // noiseSuppression AUS: 30.11. mit AirPods lieferte WebKit-Processing (NS+AGC) so
  // verrauschte Aufnahmen, dass die ASR nur noch Murks lieferte („Abbiamo“ statt Deutsch);
  // die native Kurzbefehl-Aufnahme ohne WebKit-Processing klingt sauber. AGC bleibt.
  const base = { echoCancellation: true, noiseSuppression: false, autoGainControl: true };
  try {
    // 48 kHz anfordern: bessere ASR-Qualität als eine vom Gerät herunterskalierte Rate
    // (30.11.: Transkription im Anruf schlechter als über den Kurzbefehl). Safari wirft
    // OverconstrainedError, wenn es die Rate nicht kann — dann Fallback ohne sampleRate.
    micStream = await navigator.mediaDevices.getUserMedia({ audio: { ...base, sampleRate: 48000 } });
  } catch (err) {
    if (err && err.name === "OverconstrainedError") {
      micStream = await navigator.mediaDevices.getUserMedia({ audio: base });
    } else {
      throw err;
    }
  }
  audioCtx = new (window.AudioContext || window.webkitAudioContext)();
  await audioCtx.resume();
  const source = audioCtx.createMediaStreamSource(micStream);
  processor = audioCtx.createScriptProcessor(4096, 1, 1);
  const mute = audioCtx.createGain(); // Safari verlangt ein Ziel: stumm statt Mikrofon-Throughback
  mute.gain.value = 0;
  source.connect(processor);
  processor.connect(mute);
  mute.connect(audioCtx.destination);
  processor.onaudioprocess = (e) => onAudio(new Float32Array(e.inputBuffer.getChannelData(0)));
}

// Mikrofon nach App-Wechsel neu aufsetzen (iOS beendet backgrounded Tracks), Zustand bleibt.
async function restartMic() {
  try {
    if (processor) processor.onaudioprocess = null;
    processor?.disconnect();
    micStream?.getTracks().forEach((t) => t.stop());
    await audioCtx?.close().catch(() => {});
    await setupMic();
    notice("Mikrofon wieder aktiv.");
  } catch (err) {
    notice(`Mikrofon nach App-Wechsel nicht verfügbar: ${err.message || err}`, true);
  }
}

async function startCall() {
  primeReplyAudio();
  await setupMic();
  // MediaSession: iOS zeigt das Gespräch im Kontrollzentrum und pausiert nicht von selbst.
  if (navigator.mediaSession) {
    navigator.mediaSession.metadata = new MediaMetadata({
      title: "Jarvis anrufen", artist: "Koprotokoll", album: "Live-Gespräch",
    });
    navigator.mediaSession.setActionHandler("pause", () => stopSpeaking(false));
  }
  ring = []; segment = []; history = [];
  pending = []; turnBusy = false;
  noiseAvg = 0;              // Ruhepegel pro Gespräch neu kalibrieren (AirPods vs. eingebautes Mikrofon)
  // Neues Gespräch = neue Sitzung: serverseitiger Verlauf nur innerhalb derselben Sitzung.
  sessionId = "s-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
  try { localStorage.setItem("koprotokoll_call_session", sessionId); } catch { /* optional */ }
  state = "listen";
  callBtn.innerHTML = '<span class="call-dot" aria-hidden="true">●</span>Auflegen';
  callBtn.classList.remove("primary");
  setStatus("Bereit — sprich einfach");
  try { wakeLock = await navigator.wakeLock?.request("screen"); } catch { /* Nur Komfort */ }
}

function endCall() {
  stopSpeaking(false);
  pending = [];            // Warteschlange verwerfen
  replyAudio?.pause();
  replyAudio = null;
  state = "off";
  if (processor) processor.onaudioprocess = null;
  processor?.disconnect();
  processor = null;
  micStream?.getTracks().forEach((t) => t.stop());
  micStream = null;
  audioCtx?.close().catch(() => {});
  audioCtx = null;
  wakeLock?.release?.().catch(() => {});
  wakeLock = null;
  callBtn.innerHTML = '<span class="call-dot" aria-hidden="true">●</span>Gespräch starten';
  callBtn.classList.add("primary");
  callBtn.classList.remove("listening");
  setStatus("Beendet");
}

callBtn.addEventListener("click", async () => {
  if (state === "off") {
    try { await startCall(); }
    catch (err) { notice(`Mikrofon nicht verfügbar: ${err.message || err}`, true); }
  } else endCall();
});

// App-Wechsel: Gespräch soll im Hintergrund WEITERLAUFEN (Tristan, 29.11.: „Im Hintergrund
// weitermachen“). iOS spielt laufende Audio-Elemente im Hintergrund weiter — wir legen daher
// NICHT auf, sondern markieren nur den Zustand. Beim Zurückkommen wird das Mikrofon neu
// geholt, falls iOS die Tracks beendet hat (getUserMedia wird im Hintergrund suspendiert).
function onHidden() {
  if (document.hidden) {
    // Mikrofon und Wiedergabe sollen anbleiben wie bei einem normalen Anruf. iOS erlaubt
    // Seiten mit laufendem Audio das Weiterlaufen im Hintergrund — AudioContext aktiv halten.
    audioCtx?.resume().catch(() => {});
    if (state !== "off") setStatus("Im Hintergrund — Jarvis macht weiter");
  } else if (state !== "off") {
    if (micStream && micStream.getTracks().some((t) => t.readyState === "ended")) restartMic();
    audioCtx?.resume().catch(() => {});
    setStatus("Bereit — sprich einfach");
  }
}
document.addEventListener("visibilitychange", onHidden);
window.addEventListener("pagehide", onHidden);

// Sitzung nach Seiten-Reload wiederherstellen (Verlauf bleibt serverseitig pro Sitzung).
try { sessionId = localStorage.getItem("koprotokoll_call_session") || sessionId; } catch { /* ignore */ }

checkReady();
