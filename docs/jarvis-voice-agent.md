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

## Tool-Schema für den Voice-Agent

Als Webhook-/HTTP-Tool im Mistral Studio anlegen ( Feldnamen an das Studio-Schema anpassen,
URL und Key einsetzen — hier Platzhalter):

```json
{
  "name": "jarvis_auftrag",
  "description": "Startet einen Arbeitsauftrag auf Tristans Mac (T3-Thread oder Vibe-CLI-Lauf) und gibt sofort eine Auftrags-ID zurück. Ergebnis später mit jarvis_auftrag_status abholen.",
  "method": "POST",
  "url": "https://<public-url>/api/jarvis/task",
  "headers": {
    "Authorization": "Bearer kp_PLATZHALTER",
    "Content-Type": "application/json"
  },
  "body": {
    "task": "{{task}}",
    "engine": "t3"
  }
}
```

Zugehöriges Status-Tool:

```json
{
  "name": "jarvis_auftrag_status",
  "description": "Liefert status (running/completed/failed/…) und result eines Auftrags von jarvis_auftrag.",
  "method": "GET",
  "url": "https://<public-url>/api/jarvis/task/{{task_id}}",
  "headers": { "Authorization": "Bearer kp_PLATZHALTER" }
}
```

## System-Prompt-Vorschlag (Deutsch)

> Du bist Jarvis, Tristans persönlicher Assistent. Antworte kurz und freundlich auf Deutsch.
> Für eine konkrete Handlung, die du nicht selbst erledigen kannst, rufe jarvis_auftrag mit
> einer klaren, in sich verständlichen Aufgabe auf (wer, was, wo — z. B. Repo-Pfad). Bestätige
> den Start mit der Auftrags-ID. Frage nicht ständig nach; hole das Ergebnis mit
> jarvis_auftrag_status ab, sobald es da ist, und fasse es in einem Satz zusammen.

## Engines

| Engine | Was passiert | Config |
|---|---|---|
| `t3` (Default) | `t3 thread start --json <projekt> -` pro Auftrag, eigener Zustand in `data/jarvis/voice-tasks.json` | `KOPROTOKOLL_JARVIS_T3_BIN` (default `t3`, z. B. `~/.t3/bin/t3`), Projekt: `project` im Body oder `KOPROTOKOLL_JARVIS_T3_PROJECT`/`KOPROTOKOLL_JARVIS_WORKDIR` |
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
