# Externer Voice-Agent (Mistral Studio) an Koprotokoll auf dem Mac

Zielbild: Ein fertiger Voice-Agent bei Mistral (Studio Voice Agents / Voxtral 3 — STT, TTS,
VAD, Barge-in, Telephony) ist das Sprach-Frontend. Die eigentliche Arbeit bleibt lokal auf dem
Mac: Der Agent ruft per Tool-Call einen schlüsselgeschützten Endpoint in Koprotokoll, der den
Auftrag als T3-Thread oder headless Vibe-CLI-Lauf startet. Das Ergebnis holt der Agent später
per Status-Abruf ab.

```
Mistral Voice Agent (Cloud: Voxtral STT/TTS, VAD, Telefonie)
        │  Tool-Call: POST https://<public-url>/api/jarvis/task   (Authorization: Bearer kp_…)
        ▼
Koprotokoll auf dem Mac  ──►  T3-Thread  oder  vibe -p … (headless, --auto-approve)
        │                        Zustand: data/jarvis/voice-tasks.json, vibe-runs/<id>/
        ▼  GET /api/jarvis/task/{id}
Ergebnis (status + result) zurück an den Voice-Agenten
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

## Tool-Schema für den Voice-Agent: MCP-Connector (empfohlen, aufgebaut 30.11.)

Der Voice-Agent bekommt die Aufträge nicht als HTTP-Webhook, sondern als **MCP-Connector**:
Koprotokoll serviert den MCP-Server (streamable HTTP) selbst auf `/mcp/` der Haupt-App —
gleiche Auth wie `/api/…` (Bearer `kp_…`; lokal/tailnet ohne Key). Der Tunnel muss auf den
Port der Haupt-App (8000) zeigen.

```bash
# Connector registrieren (Mistral API, MISTRAL_API_KEY):
curl -X POST https://api.mistral.ai/v1/connectors \
  -H "Authorization: Bearer $MISTRAL_API_KEY" -H 'Content-Type: application/json' \
  -d '{"name":"jarvis-mac","description":"Tristans Mac: Koprotokoll-MCP (Meetings + Jarvis-Aufträge als T3/Vibe-Tasks)",
       "server":"https://<public-url>/mcp/","visibility":"private",
       "auth_methods":[{"method_type":"bearer"}]}'
# Bearer-Credentials hinterlegen (einmalig, Token liegt nur bei Mistral):
#   SDK: client.beta.connectors.create_credentials(connector_id_or_name=<id>, consumer_scope="user",
#         name="jarvis-voice-agent", is_default=True, credentials={"bearer_token": "kp_…"})
# Tools prüfen: client.beta.connectors.list_tools(connector_id_or_name=<id>, refresh=True)
#   -> list_meetings, search_meetings, get_summary, get_transcript, ask_meeting, send_bot,
#      jarvis_auftrag, jarvis_auftrag_status
```

Die beiden Jarvis-Tools (in `koprotokoll/mcp_server.py`):

| Tool | Macht |
|---|---|
| `jarvis_auftrag(task, engine="t3"\|"vibe", project="")` | POST `/api/jarvis/task` → sofort `{"id", "status": "running", …}` plus `hinweis`: ID nicht vorlesen, sofort Status abrufen. `project` als Name („kompass“) oder Pfad, bei leer wird der Projektname aus dem Auftragstext erraten |
| `jarvis_auftrag_status(task_id, warten=20)` | GET `/api/jarvis/task/{id}` → `status` + `result` (+ `thread_id`); läuft der Auftrag noch, wartet das Tool bis zu `warten` Sekunden — kurze Aufträge kommen mit einem Aufruf zurück |
| `jarvis_threads(nur_offene_fragen=True)` | T3-Threads auf dem Mac; Default nur laufende mit offenen Nutzerfragen (`pendingRequestCount > 0`) — dort wartet ein Agent auf Antwort |
| `jarvis_thread_antwort(thread_id, antwort)` | Headless `t3 thread send --json`; Antwort geht als nächster Turn ein. Offene Nutzerfrage (`pendingRequestCount > 0` in der Antwort) wird dadurch NICHT zugestellt — die muss im T3-UI-Eingabefeld beantwortet werden |
| `jarvis_thread_lesen(thread_id, max_chars=6000)` | Letzte Antwort eines T3-Threads (`t3 thread show --json`): `title`, `status`, `pendingRequestCount`, `antwort`, `gekuerzt` — nach `jarvis_thread_antwort` oder bei gekürztem Auftragsergebnis |

**Antworten für Sprach-Agenten (03.12., nach den ersten Tests mit der Mistral-Vibe-App):** Der
Agent las die 32-stellige Auftrags-ID vor, fragte nach, ob er den Status prüfen solle, und bei einer
Tabelle mit 13 Aufgaben war das Ergebnis nach 1500 Zeichen abgeschnitten (drei Nachfragen, zweiter
Thread). Deshalb: Ergebnisgrenze 6000 Zeichen mit Kürzungshinweis (`RESULT_MAX` in `jarvis_tasks.py`),
der T3-Thread bekommt den Auftrag mit der Aufforderung zu kompakter Antwort ohne Tabellen
(`ANTWORT_HINWEIS`), `jarvis_auftrag` liefert den Hinweis „ID nicht vorlesen, sofort Status abrufen“,
und `jarvis_auftrag_status` wartet bis zu 20 s auf das Ergebnis. Antworten aus bestehenden Threads
liest `jarvis_thread_lesen` — vorher behalf sich der Agent damit, den Thread eine Datei auf den
Schreibtisch schreiben zu lassen. Bilder aus Vibe nur als lokalen Dateipfad übergeben: die URL eines
erzeugten Bildes ist nicht öffentlich erreichbar (Azure „PublicAccessNotPermitted“).

Projektauswahl (30.11., Tristan: „immer im selben Projekt gelandet“): `start_task` löst
`project` über `jarvis_t3.resolve_project` auf — expliziter Name/Pfad gewinnt, sonst
Worttreffer eines bekannten Projektnamens (Verzeichnisse unter `~/Documents/Dev`,
`werkzeuge`, `Repositories`; konfigurierbar via `KOPROTOKOLL_JARVIS_PROJECT_ROOTS`)
im Auftragstext, sonst das konfigurierte Default. „kompass-code“ matcht nicht „kompass“.

Thread-Tools und offene Fragen: `jarvis_threads` zeigt Threads mit `pendingRequestCount > 0`.
Per Sprache kann der Voice-Agent eine solche Frage nicht im T3-UI beantworten —
`jarvis_thread_antwort` reicht die Antwort nur als nächsten Turn ein (Blockade bleibt bestehen,
siehe Screenshot „User Input needed“). Deshalb meldet das Tool jetzt `status`/`pendingRequestCount`/
`hinweis` zurück, und der Agent (v3, ab 01.12. v6) weist Tristan an, die Frage im T3-UI zu
beantworten. Verifiziert live 30.11.: `call_tool jarvis_threads` über den Mistral-Connector
lieferte die Threads. Agent „Jarvis (lokal)“ ist auf v5 (Projekt-Parameter, T3-UI-Hinweis,
Schreibweisen Enving/Hannes, STT-Auto + context_bias).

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

**Alternativ ohne MCP:** Nur-REST über `POST /api/jarvis/task` (Webhook-Tool mit
`Authorization: Bearer kp_…`) — siehe API-Abschnitt unten. MCP ist vorzuziehen, weil der Agent
Status-Abfragen und Folge-Tools sauber über ein Protokoll bekommt.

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
Ziel `http://127.0.0.1:8000`, in Cloudflare angelegt); der Quick Tunnel läuft nicht mehr. Der
Connector in der Mistral-Vibe-App zeigt auf diese Adresse, 11 Tools antworten darüber. Agent „Jarvis (lokal)“ ist auf **v6**: `stt.language=null` (auto) +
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

## Engines

| Engine | Was passiert | Config |
|---|---|---|
| `t3` (Default) | `t3 thread start --json <projekt> -` pro Auftrag, eigener Zustand in `data/jarvis/voice-tasks.json`; Projekt per Name/Pfad oder Textrate (s. oben) | `KOPROTOKOLL_JARVIS_T3_BIN` (default `t3`, z. B. `~/.t3/bin/t3`), Projekt: `project` im Body, `KOPROTOKOLL_JARVIS_PROJECT_ROOTS`, sonst `KOPROTOKOLL_JARVIS_T3_PROJECT`/`KOPROTOKOLL_JARVIS_WORKDIR` |
| `vibe` | `vibe -p <task> --output json --output-dir data/jarvis/vibe-runs/<id> --workdir <projekt> --auto-approve --max-turns 40` | `KOPROTOKOLL_JARVIS_VIBE_BIN` (default `vibe`) |

`--auto-approve` ist nötig, weil niemand am Terminal sitzt; der Auftrag kommt über den
schlüsselgeschützten Endpoint. Ergebnis des Vibe-Laufs: `export.json` im Run-Verzeichnis.

## API

- `POST /api/jarvis/task` — Body `{"task", "engine", "project"?}` → `{"id", "engine", "status",
  "title", "link", …}` (sofort, 32-stellige hex-ID)
- `GET /api/jarvis/task/{id}` — aktueller Stand, inkl. `result` nach Abschluss
- `GET /api/jarvis/tasks` — letzte 50 Aufträge

Details und Felder: [api.md](api.md) (Abschnitt „Anruf im Browser“ / „Externe Voice-Agenten“). Alle Endpunkte liegen auf dem
`api`-Router und verlangen von nicht-lokalen Clients einen gültigen API-Schlüssel.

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
