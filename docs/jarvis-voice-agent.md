# Externer Voice-Agent (Mistral Studio) an Koprotokoll auf dem Mac

**Stand 03.12.2026 — Jarvis-Aufträge sind umgezogen.** Die Weitergabe von Arbeitsaufträgen an
T3-Threads und Vibe-Läufe liegt seit dem 03.12. im eigenen Dienst
[jarvis-bruecke](../../jarvis-bruecke/README.md) (eigenes Repo unter `werkzeuge/`, eigener
MCP-Endpunkt `https://jarvis-bruecke.holladiewaldfee.party/mcp/`, eigenes Token). Koprotokoll
behält: den Browser-Anruf mit Spracherkennung und Stimme (`anruf.html`, `jarvis_call.py`), Fragen
zu einem Meeting (`jarvis.py`) und den MCP-Server mit den Meeting-Werkzeugen unter `/mcp/`.

Zielbild: Ein fertiger Voice-Agent bei Mistral (Studio Voice Agents / Voxtral 3 — STT, TTS,
VAD, Barge-in, Telephony) ist das Sprach-Frontend. Meeting-Fragen beantwortet er über Koprotokoll;
Arbeit auf dem Mac delegiert er über die Jarvis-Brücke und holt das Ergebnis per Status-Abruf.

```
Mistral Voice Agent (Cloud: Voxtral STT/TTS, VAD, Telefonie)
        │  MCP-Connector → https://jarvis.holladiewaldfee.party/mcp/      (Meetings, Bearer kp_…)
        │  MCP-Connector → https://jarvis-bruecke.holladiewaldfee.party/mcp/  (Aufträge, Bearer jb_…)
        ▼
Mac: Koprotokoll (Port 8000)  ·  Jarvis-Brücke (Port 8010) ──►  T3-Thread oder vibe -p …
```

## Voraussetzungen

- Koprotokoll läuft auf dem Mac (`python -m koprotokoll --port 8000` bzw. launchd-Dienst).
- **Public URL**: Mistral-Cloud erreicht das Tailnet nicht. `KOPROTOKOLL_PUBLIC_URL` muss auf
  eine öffentlich erreichbare Adresse des Mac zeigen (Reverse Proxy / Tunnel), und der Port muss
  von außen erreichbar sein.
- **API-Schlüssel**: eigenes Schlüsselpaar anlegen, z. B. `POST /api/keys` mit
  `{"name": "jarvis-voice-agent"}` → `kp_…`. *Caveat:* Schlüssel haben aktuell keinen
  Pfad-Scope — ein geleakter Key hat vollen API-Zugriff. Nicht weitergeben, nur im Voice-Agent
  hinterlegen, bei Missbrauch löschen (`DELETE /api/keys/{id}`).

## MCP-Connector für die Meeting-Werkzeuge

Koprotokoll serviert seinen MCP-Server (streamable HTTP) auf `/mcp/` der Haupt-App — gleiche Auth
wie `/api/…` (Bearer `kp_…`; lokal/Tailnet ohne Key). Der Tunnel muss auf Port 8000 zeigen.

```bash
curl -X POST https://api.mistral.ai/v1/connectors \
  -H "Authorization: Bearer $MISTRAL_API_KEY" -H 'Content-Type: application/json' \
  -d '{"name":"koprotokoll-mac","description":"Meetings auf dem Mac (Koprotokoll)",
       "server":"https://<public-url>/mcp/","visibility":"private",
       "auth_methods":[{"method_type":"bearer"}]}'
# Bearer-Credentials hinterlegen (einmalig, Token liegt nur bei Mistral):
#   SDK: client.beta.connectors.create_credentials(connector_id_or_name=<id>, consumer_scope="user",
#         name="koprotokoll", is_default=True, credentials={"bearer_token": "kp_…"})
# Tools: list_meetings, search_meetings, get_summary, get_transcript, ask_meeting, send_bot
```

Die Jarvis-Werkzeuge (`jarvis_auftrag`, `jarvis_auftrag_status`, `jarvis_threads`,
`jarvis_thread_antwort`, `jarvis_thread_lesen`), die Projektwahl aus dem Auftragstext und die Regeln
für Sprach-Agenten (ID nicht vorlesen, kompakte Antworten, Ergebnisgrenze 6000 Zeichen) stehen seit
dem 03.12. im Repo jarvis-bruecke — dort als Werkzeuge `jarvis_*` mit Token `jb_…`.

**Voice-Agent anlegen** (Studio oder `client.audio.agents.create`):

```python
configuration = {
    "llm": {"model": "mistral-small-latest"},
    "tts": {"voice_id": "<eigene Klon-Stimme, z. B. Tristan-neu>"},
    "turn": {"allow_interruptions": True},
    "instructions": "Du bist Jarvis, Tristans persönlicher Assistent. Antworte kurz, freundlich, "
                    "auf Deutsch. Für Handlungen außerhalb des Gesprächs: Tool jarvis_auftrag mit "
                    "klarer Aufgabe aufrufen, Start mit Auftrags-ID bestätigen, Ergebnis später "
                    "mit jarvis_auftrag_status abholen und in einem Satz zusammenfassen.",
    "tools": [{"type": "connector", "connector_id": "<connector-id>"}],
}
```

Aufgebaut am 30.11.2026: Connector `jarvis_mac_e14d` (id `01a22d8b-…`), Agent „Jarvis (lokal)“
(id `01a22d8e-…`, v1, tts = Stimme „Tristan-neu“). Smoke-Test: `call_tool jarvis_auftrag` →
T3-Thread auf dem Mac → `completed`, result „ok“.

**Aufträge ohne MCP:** Die Jarvis-Brücke stellt dieselben Funktionen zusätzlich als
REST bereit (`POST /api/jarvis/task` auf Port 8010, Bearer `jb_…`); MCP ist vorzuziehen,
weil der Agent Status-Abfragen und Folge-Werkzeuge sauber über ein Protokoll bekommt.

Caveat Tunnel: Quick Tunnels (`trycloudflare.com`) sind vergänglich (neue URL je Neustart, die
alte URL stirbt mit dem Prozess — 01.12. passiert genau das) und ignorieren MCP's
DNS-Rebinding-Schutz — deshalb hängt `/mcp/` an der Haupt-App und die Rebinding-Prüfung ist dort
abgeschaltet (Auth über Key bleibt). Für Dauerbetrieb besser einen festen Hostnamen im benannten
Tunnel (z. B. `*.holladiewaldfee.party`) auf Port 8000 legen.

**Tunnel neu starten + Connector aktualisieren (01.12. erprobt):**
```bash
cloudflared tunnel --no-autoupdate --url http://127.0.0.1:8000   # neue URL aus stderr lesen
# Connector-Server per PATCH, dann Credentials aktivieren, Tools prüfen:
curl -X PATCH https://api.mistral.ai/v1/connectors/<cid> -H "Authorization: Bearer $MISTRAL_API_KEY" \
  -H 'Content-Type: application/json' -d '{"server": "https://<neu>.trycloudflare.com/mcp/"}'
curl -X POST https://api.mistral.ai/v1/connectors/<cid>/user/credentials -H "Authorization: Bearer $MISTRAL_API_KEY" \
  -H 'Content-Type: application/json' -d '{"name":"jarvis-voice-agent","is_default":true,"credentials":{"bearer_token":"kp_…"}}'
curl -X POST https://api.mistral.ai/v1/connectors/<cid>/user/activate -H "Authorization: Bearer $MISTRAL_API_KEY"
curl "https://api.mistral.ai/v1/connectors/<cid>/tools?refresh=true" -H "Authorization: Bearer $MISTRAL_API_KEY"
```
Aktueller Stand 01.12.: Tunnel `https://processor-normal-mighty-eight.trycloudflare.com`, alle
10 Tools antworten darüber. **Abgelöst am 03.12.:** fester Hostname
`https://jarvis.holladiewaldfee.party/mcp/` (Public Hostname am benannten Tunnel `ki-stack`,
Ziel `http://127.0.0.1:8000`, in Cloudflare angelegt); der Quick Tunnel läuft nicht mehr. Diese
Adresse führt auf Koprotokoll und liefert die sechs Meeting-Werkzeuge; die Jarvis-Werkzeuge
liegen unter `https://jarvis-bruecke.holladiewaldfee.party/mcp/`. Agent „Jarvis (lokal)“ ist auf **v6**: `stt.language=null` (auto) +
`stt.context_bias` nur mit deutschen Eigen-/Fachwörtern (Jarvis, Kompass, Koprotokoll, Enving,
Hannes, T3, Thread, Aufgabe, Auftrag, …). **Vorsicht:** Sprachwörter (English/German/Dutch) im
Bias führen zu exactly dem Gegenteil — v5 transkribierte „Starte einen T3-Thread…" teilweise
als Hindi, und mit UI-Pin „Deutsch" kam englisches „I'm speaking English" als „Dutch" an.
Regel: Bias nur Eigennamen/Fachbegriffe der Zielsprache; im Anruf-UI Sprache passend zur
Gesprächssprache einstellen („Auto"/„Deutsch"/„English"). STT-Modell war durchgehend
`voxtral-mini-transcribe-realtime-3` (v2–v6), das Modell ist nicht das Problem.

**Modell-Wahl in der Le-Chat-Anruf-UI (01.12.):** Die UI-Auswahl gilt pro Anruf und überstimmt
die Server-Konfig. Verfügbar (Stand 01.12., `/v1/models`): STT `voxtral-mini-transcribe-realtime-3`
(= „Realtime 3.0", stabil, empfohlen), `…-realtime-3-0` und `…-realtime-2602` (neuere Preview-Builds —
„Vorsc…"-Umschalter in der UI, Qualität bei kurzen Äußerungen schlechter gesehen);
TTS `voxtral-mini-tts-latest` (empfohlen) vs. `…-tts-3`/`…-3-0`/`…-2603`. Empfehlung: UI auf
„Voxtral Mini Transcribe Realtime 3.0" (ohne Preview) + TTS „Voxtral Mini TTS latest" + Stimme
„Tristan-neu" stellen — das ist serverseitig (v10) ohnehin so konfiguriert. Plus: `task_id="latest"`
in `jarvis_auftrag_status` und Feld-Alias `auftrag` in `jarvis_auftrag` (Commit `b6036cd`), damit
der Agent eine verlorene Auftrags-ID nicht zum Gesprächsbruch eskaliert.

**Log-Analyse 01.12. ~10:40 (voice-tasks.json):** Voice-Call um 10:33–10:37 startete 5× fast
denselben Auftrag („Repository für Kobetriebssystem…“ — STT verhört „Kobetriebssystem“ zu
„Korruptionssysteme“, „Koprotokoll“ zu „Q-Protokoll“), weil der Agent die Antwort nicht verstand
und retrierte. Fixes (Agent v11 + Koprotokoll): (1) Duplikat-Schutz in `start_task` — gleicher
Auftrag (normalisiert) < 5 min laufend → gleiche ID + `hinweis: läuft bereits` zurück (live via
Tunnel verifiziert); (2) `t3 thread start --title <erste Zeile, max 60 Zeichen>` — der Thread trägt
einen sprechbaren Namen; (3) fuzzy Projekt-Matching (`Q-Protokoll` → `koprotokoll` via difflib);
(4) Agent-Instructions: nie Thread-IDs vorlesen, nur den kurzen Titel nennen; Repo-Namen
(Koprotokoll, Kodiktat, Kobetriebssystem, ghost_blogging, deck-studio, kompass) im STT-Bias.
**Wichtig:** Die Anruf-UI schreibt Modell-Wahl zurück in die Agent-Konfig (v10 hatte STT
`…-realtime-2602` Preview, LLM medium, Bias leer, Delay 400 — daher der Qualitätsabfall).
Bewusst in der UI nur stable „Realtime 3.0" wählen oder serverseitig setzen (PUT → v11).
Agent-Updates nur per **PUT** `/v1/audio/agents/<id>` (PATCH ist 405); PUT kann Connector-Credentials
kicken → danach `user/activate` + `tools?refresh=true` prüfen.

## System-Prompt-Vorschlag (Deutsch)

> Du bist Jarvis, Tristans persönlicher Assistent. Antworte kurz und freundlich auf Deutsch.
> Für eine konkrete Handlung, die du nicht selbst erledigen kannst, rufe jarvis_auftrag mit
> einer klaren, in sich verständlichen Aufgabe auf (wer, was, wo — z. B. Repo-Pfad). Bestätige
> den Start mit der Auftrags-ID. Frage nicht ständig nach; hole das Ergebnis mit
> jarvis_auftrag_status ab, sobald es da ist, und fasse es in einem Satz zusammen.

## Engines und API

Die Engines `t3` und `vibe`, die Endpunkte `POST /api/jarvis/task`, `GET /api/jarvis/task/{id}`,
`GET /api/jarvis/tasks` und der Zustand `data/jarvis/voice-tasks.json` gehören seit dem 03.12. zum
Dienst jarvis-bruecke. In Koprotokoll bleiben die Anruf-Endpunkte ([api.md](api.md), Abschnitt
„Anruf im Browser“) und `GET`/`POST /api/jarvis/review`; der Review-Thread läuft über die
Anruf-Delegation (`jarvis_t3.delegate`).

## Ausprobieren

1. **La Plateforme (Browser, Mikrofon):** https://console.mistral.ai → einloggen →
   Voice Agents → „Jarvis (lokal)“ (id `01a22d8e-…`) → Session starten und sprechen.
   Der Agent ruft bei Aufträgen selbstständig `jarvis_auftrag` auf dem Mac auf.
2. **Vom Mac per SDK (Terminal, Mikrofon/Lautsprecher):**
   ```bash
   pip install 'mistralai[voice-agents]' && brew install portaudio
   export MISTRAL_API_KEY=…   # Keychain: security find-generic-password -a MISTRAL_API_KEY -w
   python scripts/jarvis_voice_session.py           # spricht mit „Jarvis (lokal)“, Transkript im Terminal
   python scripts/jarvis_voice_session.py --list    # listet Voice-Agenten (getestet 30.11.)
   ```
3. **Text-only ohne Audio (Tool-Wiring prüfen):** Chat-Completion mit dem Connector als Tool,
   z. B. `POST /v1/chat/completions` mit `tools=[{"type":"connector","connector_id":"01a22d8b-…"}]`
   und „Starte einen Auftrag: …“ — oder direkt `POST /v1/connectors/{id}/call_tool`.
4. **Lokaler Vergleich:** Browser-Anruf `/anruf.html` (Tailnet: `https://mac.taile015c0.ts.net:8444/anruf.html`)
   läuft parallel weiter — gleicher Agent-Brain, aber lokales Parakeet statt Voxtral-STT.

Telefonie (eigene Nummer, Agent hebt ab) ist bei Mistral Enterprise-only, nicht self-serve.

## Auto-Feedback nach Anrufen (01.12.)

Tristan will Gespräche nicht zurückspielen müssen. Deshalb: Jeder beendete Anruf (normal,
abgebrochen, Fehler) wird in `data/jarvis/review-pending.json` vorgemerkt
(`jarvis_call.finish_call_hook`) und optional an einen Webhook gepostet
(`KOPROTOKOLL_JARVIS_CALL_WEBHOOK`, fire-and-forget, 5 s Timeout).

- `GET /api/jarvis/review` — Pending-Liste
- `POST /api/jarvis/review` — startet EINEN T3-Thread im Projekt kompass, der alle pending
  Mitschnitte (`data/jarvis/calls/*.json`) analysiert, Verbesserungen für den Voice-Agenten
  vorschlägt und im Kompass einträgt; leert danach die Liste. Gedacht für „einmal täglich“.
- **T3-Scheduled-Task „Jarvis-Tagesreview"** (`scheduled-task:ed33584f-…`, tägl. 20:00, Projekt
  koprotokoll): POSTet genau diesen Endpoint mit dem Key aus dem Schlüsselbund
  (`security find-generic-password -a KOPROTOKOLL_API_KEY -w`) — kein manuelles Anstoßen nötig.

**Stabiler API-Key fürs Handy (01.12.):** `auth.ensure_stable_api_key` läuft beim App-Start:
Key aus dem macOS-Schlüsselbund (Account `KOPROTOKOLL_API_KEY`) wird in die DB übernommen;
liegt keiner, wird EIN neuer erzeugt und in den Schlüsselbund geschrieben. Damit muss der Key
auf dem iPhone nie wieder neu angelegt werden — solange der Schlüsselbund-Eintrag lebt, ist der
Key nach jedem Neustart/DB-Verlust wieder da. Der aktuell gültige Key steht jetzt im Schlüsselbund.

## Offen / Caveats

- **Datenschutz/TKG**: gehosteter Voice-Dienst verarbeitet Sprachdaten bei Mistral — siehe
  Kompass-Aufgabe `tkg-pflichten-klaeren`. Sprechercheck und Mitschnitte bleiben lokal; ein
  gehosteter Agent müsste Transkripte zusätzlich zurück an Koprotokoll liefern, sonst fehlt
  die lokale Nachvollziehbarkeit.
- **ACP statt headless**: Statt `vibe -p` ließe sich die Vibe CLI als ACP-Agent fahren
  (acpRegistry-MCP, lokal `http://127.0.0.1:3773/mcp`) — mit Session-Resume und Events statt
  Polling. Folgepunkt, wenn der Prototyp steht.
- **Kosten/Abhängigkeit**: Mistral-API-Key, Volumen, Ausfall des Anbieters.
- Lokaler Browser-Anruf (`/anruf.html`) bleibt parallel nutzbar und meldet fertige
  T3-Ergebnisse weiterhin im Gespräch.
