# API, Webhooks & MCP

[← zurück zum README](../README.md)

Vollständige, interaktive Doku: **http://127.0.0.1:8000/docs** (OpenAPI unter `/openapi.json`).

Anfragen direkt vom eigenen Rechner brauchen keinen Schlüssel. Von anderen Rechnern, hinter
einem Reverse-Proxy oder aus Tools wie n8n/Zapier/Make: API-Schlüssel in der Oberfläche oder per
`python -m koprotokoll create-key n8n` erzeugen und mitsenden. Mit `KOPROTOKOLL_REQUIRE_KEY=1` gilt
die Schlüsselpflicht auch lokal.

Ändernde Browser-Anfragen mit fremdem `Origin` oder `Sec-Fetch-Site: cross-site`
werden abgewiesen. CLI-Aufrufe ohne diese Browser-Header bleiben möglich.

```bash
KEY=kp_…
# Bot in ein Meeting schicken
curl -X POST http://localhost:8000/api/bots -H "Authorization: Bearer $KEY" \
     -H "Content-Type: application/json" -d '{"meeting_url": "https://meet.google.com/abc-defg-hij"}'
# Meetings, Transkript, Suche, Export
curl -H "Authorization: Bearer $KEY" http://localhost:8000/api/meetings
curl -H "Authorization: Bearer $KEY" http://localhost:8000/api/meetings/1
curl -H "Authorization: Bearer $KEY" "http://localhost:8000/api/search?q=budget"
curl -H "Authorization: Bearer $KEY" "http://localhost:8000/api/meetings/1/export?format=md"
curl -H "Authorization: Bearer $KEY" -o aufnahme.wav "http://localhost:8000/api/meetings/1/audio?download=1"
```

| Bereich | Endpunkte |
|---|---|
| Meetings | `GET/POST /api/meetings`, `GET/PATCH/DELETE /api/meetings/{id}`, `POST /api/meetings/bulk-delete` (`{"ids": […]}` löscht mehrere auf einmal), `…/audio` (`?download=1` als Datei), `…/export`, `…/summarize`, `…/ask`, `…/bookmarks` |
| Suche | `GET /api/search?q=` (optional `&label=…` schränkt auf Meetings mit diesem Label ein) |
| Klassifikation | `GET /api/labels`, `POST /api/meetings/{id}/classify`, `POST /api/meetings/classify-all`, `GET /api/meetings/{id}/handoff` |
| Bots | `POST/GET /api/bots`, `GET/DELETE /api/bots/{id}` |
| Webhooks | `GET/POST /api/webhooks`, `DELETE /api/webhooks/{id}`, `POST /api/webhooks/{id}/test` |
| Transkription (OpenAI-kompatibel) | `POST /v1/audio/transcriptions` |
| Assistent-Hook („Jarvis“) | `GET /api/jarvis`, `GET /api/jarvis/latest`, `POST /api/jarvis/run/{id}`, `GET /api/jarvis/audio/latest`, `GET /api/jarvis/audio/{id}`, `GET /api/jarvis/stream/{id}` (SSE), `GET/POST /api/jarvis/call`, `GET /api/jarvis/config`, `POST /api/jarvis/settings`, `GET /api/jarvis/calls`, `GET /api/jarvis/calls/{name}` (Browser-Anruf), `POST /api/jarvis/task`, `GET /api/jarvis/tasks`, `GET /api/jarvis/task/{id}` (externe Voice-Agenten, siehe [jarvis-voice-agent.md](jarvis-voice-agent.md)) |
| Schlüssel | `GET/POST /api/keys`, `DELETE /api/keys/{id}`, `GET /api/tokens` (Schlüssel prüfen) |
| Google | `GET/DELETE /api/integrations/google`, `PUT …/client`, `GET …/connect`, `PATCH …/settings`, `POST …/sync` |
| Kalender-Quellen | `GET/POST /api/calendars`, `GET /api/calendars/presets`, `PATCH/DELETE /api/calendars/{id}`, `GET/POST /api/calendars/{id}/test`, `POST /api/calendars/sync` |

`GET /api/meetings` liefert pro Meeting `id`, `title`, `created_at`, `duration`, `status`,
`progress`, `error` und zusätzlich `preview` – die ersten gesprochenen Wörter des Transkripts
(max. 10 Wörter, leer solange die Aufnahme noch verarbeitet wird), die die Oberfläche in der
Meeting-Liste anzeigt – sowie `labels` (Klassifikations-Labels des Meetings). Mit
`?label=meeting` liefert die Liste nur Meetings mit diesem Label, `?nolabel=privat` alle
ohne dieses Label. `GET /api/meetings/{id}` liefert `labels` ebenfalls auf oberster Ebene
und das letzte Klassifikations-Protokoll unter `meta.classification`.

`GET /api/labels` liefert das aktive Klassifikations-Label-Set: `source` (Dateipfad oder
`standard`), `threshold` und `labels` (je `name`, `description`, `examples`). Ein
ungültiges Label-Set liefert `400` mit deutscher Fehlermeldung. Schema und Anleitung:
docs/einrichtung.md („Eigene Klassifikation“).

## Diktieren: `/v1/audio/transcriptions` (OpenAI-kompatibel)

Für kurze Aufnahmen – etwa aus **Kodiktat** oder jedem Programm, das die OpenAI-Transkriptions-API
spricht. Standardmäßig wird **kein Meeting angelegt**, keine Sprechererkennung und keine
Zusammenfassung gemacht; die Datei liegt nur während der Anfrage in `data/tmp` und wird danach
gelöscht. Mit `save_meeting=1` wird die Aufnahme zusätzlich als Meeting gespeichert (siehe unten).

| Feld (multipart) | Bedeutung |
|---|---|
| `file` | Pflicht. WAV (16 kHz wird direkt gelesen), sonst alles, was ffmpeg kann (mp3, m4a, ogg, webm …) |
| `response_format` | `json` (Standard, `{"text": …, "asr": …}`), `text`, `verbose_json` (mit `segments`, `start`/`end` in Sekunden), `srt`, `vtt` |
| `language` | optional: `auto`, `de`, `en`; wählt tatsächlich das lokale Backend gemäß [Sprachwahl](einrichtung.md#sprachwahl-und-cpu-modelle); ohne Angabe gilt der Serverstandard |
| `save_meeting` | optional: `1` speichert die Aufnahme dauerhaft als Meeting – Audio in `data/media`, Titel aus den ersten Worten des Transkripts. Schlank: Segmente kommen direkt aus dieser Transkription, die Pipeline läuft nicht erneut (kein zweites Transkribieren, keine Sprechererkennung, keine Zusammenfassung), Status sofort `done`. Antwort bleibt unverändert, Header `X-Koprotokoll-Meeting: <id>` |
| `num_speakers` | optional: Sprecherzahl nur für das gespeicherte Meeting; `1` deaktiviert die Sprechertrennung (Monolog) |
| `model`, `prompt`, `temperature` | Kompatibilitätsfelder ohne Wirkung; `model` überschreibt die Serverkonfiguration nicht |

```bash
curl http://localhost:8000/v1/audio/transcriptions -H "Authorization: Bearer $KEY" \
     -F file=@notiz.wav -F language=auto -F response_format=verbose_json
```

JSON-Antworten enthalten unter `asr` das ausgewählte `model`, `mode`, `backend`,
`model_path`, `quantization`, den CPU-Provider und `language_forced: false`.
Das Feld `language` in `verbose_json` bleibt leer: der verwendete Decoder liefert
hier keinen verlässlichen erkannten Sprachcode. `asr.mode` ist die angeforderte
Auswahl, keine Sprachmessung. Auch bei `language=en` entscheidet v3 selbst über
die Ausgabesprache; es gibt keine Spracherzwingung und keine Übersetzung.

Alle Erfolgsformate, auch Text/SRT/VTT, liefern die Header
`X-Koprotokoll-ASR-Model`, `X-Koprotokoll-ASR-Mode` und
`X-Koprotokoll-ASR-Backend`. Memo-Aufrufer können so das verwendete Modell
pro Antwort prüfen. `GET /api/status` zeigt unter `asr` die konfigurierte
Standardauswahl, ohne das Modell zu laden oder dessen Betriebsbereitschaft zu garantieren.
Fehlende Modelle liefern `503`, unbekannte Sprachmodi `400`; kein Cloud-Fallback.

### Meeting-Import mit Sprachwahl

`POST /api/meetings` nimmt zusätzlich das Multipart-Feld `language` an.
Es verwendet dieselben Modi und denselben Standard wie die Transkriptions-API:

```bash
curl http://localhost:8000/api/meetings -H "Authorization: Bearer $KEY" \
     -F file=@besprechung.wav -F language=en -F title="Testbesprechung"
```

Die Queue speichert den Modus unter `meta.asr_language`, die ausgewählte Engine
unter `meta.asr`. Sie stehen nach Verarbeitung über `GET /api/meetings/{id}` zur
Verfügung, auch bei einem Modellfehler zusammen mit `status=error` und `error`.
Sprechererkennung, Zeitmarken und Zusammenfassung laufen anschließend wie bisher.
Die Oberfläche bietet beim Hochladen und Aufnehmen `de`, `auto` und `en` an und
merkt sich die letzte Auswahl im Browser. Ohne gespeicherte Auswahl ist dort
Deutsch voreingestellt. API-Aufrufe ohne `language` und Bot-Aufnahmen verwenden
weiterhin den Serverstandard.

`POST /api/capture/start` akzeptiert das optionale JSON-Feld `language` mit denselben
Werten. Die Auswahl wird vor dem Aufnahmestart validiert und beim Stopp in die
Meeting-Metadaten übernommen. Die Mac-Menüleisten-App bietet dafür eine gespeicherte
Auswahl „Transkriptionssprache“ in ihren Einstellungen (Vorgabe: Deutsch).

### Ziel einer Aufnahme (manuell oder per Sprache)

`POST /api/meetings` und `POST /api/capture/start` nehmen das optionale Feld `target`
an (z. B. `Kompass`). Es landet als `meta.target` mit `meta.target_source="manual"` am
Meeting und steht in der Liste (`GET /api/meetings` liefert `target` pro Eintrag).
Wird kein Ziel angegeben, erkennt die Pipeline das Ziel aus den ersten gesprochenen
Wörtern (erste 20 Sekunden, z. B. „Kompass, …“) und setzt `target_source="voice"`.
Eigene Ziele konfiguriert `<Datenordner>/targets.json` als JSON-Liste von Texten
(Standard: `["Kompass"]`).

### Klassifikation: Labels, Backfill und Filter

Jedes Meeting kann Klassifikations-Labels tragen (`meta.labels`, z. B. `privat`, `notiz`,
`diktat`, `aufgabe`, `meeting` – das aktive Set siehe `GET /api/labels`). Beim Anlegen
akzeptiert `POST /api/meetings` das optionale Multipart-Feld `labels` (kommagetrennt),
`PATCH /api/meetings/{id}` setzt `labels` als JSON-Liste (`[]` räumt auf, `null` lässt sie
unverändert).

- `POST /api/meetings/{id}/classify` klassifiziert ein einzelnes fertiges Meeting neu
  (Backfill) und antwortet mit `{"id", "labels", "classification"}`. Noch laufende
  Aufnahmen liefern `409`, unbekannte IDs `404`.
- `POST /api/meetings/classify-all` klassifiziert alle fertigen Meetings auf einmal;
  optional `{"only_unlabeled": true}`, um bereits gelabelte zu überspringen. Antwort:
  `{"ok", "classified", "skipped", "meetings": [{"id", "labels"}, …]}`.
- Backfill ist **additiv**: bestehende Labels, Titel und Notizen bleiben erhalten, neue
  Labels werden ergänzt. Das Klassifikations-Protokoll (Engine, Zeitpunkt, Schwelle,
  Scores) landet in `meta.classification`.
- `GET /api/meetings/{id}/handoff` liefert einen **Übergabe-Text auf Deutsch** (`markdown`)
  mit Labels, erkanntem Ziel-Repo (`target_repo`, z. B. `enving/Koprotokoll`) und
  Transkript-Auszug – zur Weitergabe an ein anderes Repo oder einen Agenten.
- Bei Label `aufgabe` wird das angesprochene Repository automatisch erkannt
  (`owner/repo`-Nennung oder bekannter Ko-Repo-Name wie „kodiktat“) und in
  `meta.target_repo` gespeichert; in Listen- und Detailantworten als `target_repo`.
- **Klassifikator:** Liegt unter `<Datenordner>/models/classifier` ein ONNX-Modell
  (`python scripts/download_models.py --classifier` lädt multilingual-e5-small, quantized, CPU),
  arbeitet die Pipeline mit `LocalModelClassifier` (Embeddings per ONNX Runtime +
  Few-shot-Head aus den Label-Beispielen, Engine `onnx-embedding+few-shot`, nur numpy/onnxruntime,
  keine Cloud). Ohne Modell fällt sie auf die Keyword-Heuristik zurück.
- Neue Meetings werden nach Abschluss der Pipeline automatisch klassifiziert; Webhooks
  (`meeting.completed`) liefern `labels` im Payload.

Der Klassifizierer läuft lokal und ist austauschbar: bis das Modell aus Issue #61 steht,
greift eine Keyword-Heuristik (`engine: "keyword-heuristik"`). Die Oberfläche bietet
„Alle neu klassifizieren“ im Drop-down **⚙ Sortieren & Filtern** sowie „Neu klassifizieren“
im Schnellmenü und in der Meeting-Ansicht; der Label-Filter in der Liste deckt „nur Label“,
„alles außer Label“ und „ohne Label“ ab.

### Bestehende Aufnahme erneut transkribieren

`POST /api/meetings/{id}/retranscribe` mit `{"language":"de"}` erstellt eine neue
Meeting-Fassung samt eigener Audiokopie und antwortet mit `201` und dem neuen Meeting.
Die Queue führt die Erkennung, Sprecherzuordnung und Zusammenfassung erneut aus.
`meta.retranscribed_from` verweist auf die bisherige Fassung. Deren Transkript,
Markierungen und manuelle Sprechernamen bleiben erhalten; sie werden nicht in die
neue Fassung übernommen. Auch nach dem Löschen der bisherigen Fassung bleibt die
neue Audiokopie verfügbar. Ein Verarbeitungsfehler betrifft nur die neue Fassung.

Noch laufende Aufnahmen liefern `409`, fehlende Meetings oder Audiodateien `404`,
unbekannte Sprachmodi `400`. Fehlende Modelle werden wie beim Import als
Verarbeitungsfehler gemeldet. Die Oberfläche bietet den Vorgang im Tab **Transkript**
unter **Transkriptionssprache → Erneut transkribieren** an.

### Eine Stimme wurde irrtümlich als mehrere Sprecher erkannt

`POST /api/meetings/{id}/single-speaker` ordnet alle vorhandenen Äußerungen `S1`
zu und setzt `num_speakers=1`. Text, Wortzeiten, Äußerungs-IDs, Nachbesserungen,
Markierungen und Suchindex bleiben erhalten. Die bisherige Aufteilung samt Namen
wird als `meta.speaker_correction` gesichert. Wiederholte Aufrufe überschreiben
diese Sicherung nicht. `DELETE` auf demselben Pfad stellt die gesicherte Aufteilung
wieder her. Laufende Verarbeitung oder ein nicht mehr passendes Transkript liefern
`409`, fehlende Meetings `404`.

Die Übersicht bietet dafür unter **Sprecher & Redeanteil** „Alle als eine Person
zusammenführen“ und anschließend „Frühere Sprecheraufteilung wiederherstellen“ an.
Die Änderung löst keine neue Transkription oder Zusammenfassung aus. Ein Hinweis
erinnert daran, die Zusammenfassung bei Bedarf neu zu erstellen. Die Sicherung
der Sprecheraufteilung wird nicht in Webhooks versendet.

Bei neuen Aufnahmen mit `num_speakers=1` wird die automatische Sprechertrennung
übersprungen. Das Transkript erhält genau ein Sprecherlabel; Metadaten nennen
`diarization.status="fixed"` und `source="setting"`. Eine nachträgliche Korrektur
nennt `source="manual"`. Beide sind eine Vorgabe, keine gemessene Sprecherzahl.
Die Mac-Menüleisten-App speichert die Auswahl **Anzahl Sprecher** für Aufnahmen
per Tastenkürzel; Vorgabe bleibt Automatisch.

### Automatischer Stopp nach fünf Minuten ohne Sprache

Hardwareaufnahmen (einschließlich Mac-Tastenkürzel) überwacht der Server unabhängig
vom Browser. Lokales Silero-VAD prüft die laufenden Audiospuren. Nach fünf Minuten
ohne erkannte Sprache stoppt und sichert der Server die Aufnahme und startet die
Auswertung. `GET /api/capture` liefert danach `active=false`, `meeting_id` und
`stop_reason="silence"`; das Meeting erhält ebenfalls `meta.stop_reason="silence"`.
Eine neue Aufnahme setzt den Zustand zurück. Ein manueller Stopp bleibt jederzeit möglich.

Browseraufnahmen schicken kurze Ausschnitte an `POST /api/capture/activity`:
Multipart-Feld `file`, 0,5–2 Sekunden rohes PCM16-Mono, little endian, 16 kHz.
Antwort: `{"speech":false,"silence_seconds":300}`. Diese Ausschnitte werden nicht
gespeichert und an keinen externen Dienst gesendet. Beim automatischen Stopp lädt
der Browser die Aufnahme über `/api/meetings` mit `stop_reason=silence` hoch.

Fehlende/unlesbare Samples oder Detektorfehler zählen nicht als bestätigte Stille;
die Aufnahme läuft weiter und meldet bei Detektorfehlern eine Warnung. Silero-VAD
muss lokal installiert sein (Standardinstaller bzw. `--all-asr`). Browseraufnahme
braucht einen weiterlaufenden Tab; nach längerer Unterbrechung zählt die Wartezeit
neu. Musik, Rauschen oder sehr leise Sprache können die Erkennung beeinflussen.
Die Meeting-Bots behalten ihre eigene konfigurierte Stillegrenze.

`GET /api/tokens` antwortet mit `200`, wenn der Schlüssel gültig ist, sonst mit `401` – so prüft
Kodiktat die Verbindung.

**Kodiktat einrichten:** Anbieter „Heimserver“ wählen, als **Basis-URL** die Adresse des
Koprotokoll-Servers ohne `/v1` eintragen (z. B. `http://192.168.1.20:8000`) und als **Schlüssel**
einen API-Schlüssel aus „Integrationen & API“ (`kp_…`). Läuft Koprotokoll auf einem anderen
Rechner, ihn mit `--host 0.0.0.0` starten oder hinter einen Reverse-Proxy mit HTTPS stellen.

## Webhooks

Ereignisse `meeting.completed`, `meeting.failed`, `bot.status` werden als `POST` mit
`{"event", "created_at", "data"}` zugestellt. Prüfung der Signatur:

```python
import hmac, hashlib
expected = "sha256=" + hmac.new(secret.encode(), request_body, hashlib.sha256).hexdigest()
assert hmac.compare_digest(expected, request.headers["X-Koprotokoll-Signature"])
```

## MCP-Server (Claude, Cursor & Co.)

```bash
claude mcp add koprotokoll -- python -m koprotokoll mcp
# entfernter Server: KOPROTOKOLL_URL=https://… KOPROTOKOLL_API_KEY=kp_… python -m koprotokoll mcp
```

Werkzeuge: `list_meetings`, `search_meetings`, `get_summary`, `get_transcript`, `ask_meeting`, `send_bot`.

## E-Mail-Einstellungen

- `GET /api/integrations/email`: gewählter Versandweg, Recap-Optionen und SMTP-Konfiguration. Enthält nur `smtp.password_set`, niemals das gespeicherte Passwort.
- `PUT /api/integrations/email`: `provider` (`gmail`, `microsoft`, `smtp`, `none`), `host`, `port`, `tls`, `user`, `password`, `sender`, `send_recap`, `recap_to_attendees`. Fehlende Felder bleiben erhalten; `password: ""` löscht das Passwort. Umgebungsvariablen haben Vorrang.
- `POST /api/integrations/email/test`: Test-Mail an die eigene gespeicherte Adresse. Kein beliebiger Empfänger im Request.

Alle drei Endpunkte verwenden die normale API-Authentifizierung. SMTP und Gmail
verwenden dieselbe Text-/HTML-Vorlage aus `build_recap()`.

## E-Mail-Entwürfe

- `GET /api/integrations/email/drafts`: verfügbare `targets` (`eml`, lokal gegebenenfalls `thunderbird` und `outlook`).
- `GET /api/meetings/{id}/recap.eml`: fertiges Meeting als MIME-Mail mit Text, HTML und Empfängern aus `meta.attendees`.
- `POST /api/meetings/{id}/recap/draft?ziel=thunderbird` bzw. `ziel=outlook`: öffnet einen Entwurf, versendet nichts. Nur direkt vom Serverrechner ohne Proxy erlaubt; externer Zugriff erhält 403.

Unfertige Meetings liefern 409. Fehlende Mailprogramme liefern einen deutschen
Fehler mit Hinweis auf den EML-Ausweichweg. Alle Endpunkte benötigen die normale
API-Authentifizierung.

## Lokaler Outlook-Kalender

`GET /api/calendars/capabilities` meldet mit `outlook`, ob klassisches Outlook
unter Windows mit COM verfügbar ist. `POST /api/calendars` mit
`{"kind":"outlook"}` fügt dessen Standardkalender hinzu. Ein zweiter Eintrag
desselben Standardkalenders liefert 409. Test, Deaktivierung und Entfernen
verwenden die bestehenden `/api/calendars/{id}`-Endpunkte.

## Microsoft-Gerätecode

- `POST /api/integrations/microsoft/device`: startet nach Nutzeraktion eine Code-Anmeldung; liefert `user_code`, `verification_uri`, `expires_in`, `interval`. Der private Gerätecode bleibt lokal.
- `POST /api/integrations/microsoft/device/poll`: liefert `status: pending` mit Warteintervall oder `status: connected` mit bereinigtem Kontostatus. Zu frühe Abfragen gehen nicht an Microsoft; `slow_down` erhöht das Intervall. Abgelaufene oder abgelehnte Anmeldungen liefern einen deutschen 400-Fehler.

Beide Endpunkte benötigen die normale API-Authentifizierung. Die bestehende
Anmeldung mit Weiterleitung bleibt für Clients mit Secret verfügbar.

## Aufgaben

- `GET /api/meetings/{id}/aufgaben.ics`: Aufgaben eines fertig ausgewerteten Meetings als VTODO mit stabilen UIDs, Fälligkeit und Quellenlink.
- `GET /api/tasks/targets`: erreichbare Aufgabenlisten und gegebenenfalls Verbindungsfehler. CalDAV-Zugangsdaten werden nicht ausgegeben.
- `POST /api/meetings/{id}/tasks/export` mit `{"target":"<id aus targets>"}`: expliziter Export in die ausgewählte Liste, Antwort `created`/`skipped`. Wiederholungen überspringen dieselben Aufgaben.
- `POST /api/integrations/microsoft/device?tasks=1`: erneute Anmeldung mit ausdrücklich angeforderten `Tasks.ReadWrite`-Rechten für To Do.

Alle Endpunkte nutzen die normale Authentifizierung. Unfertige Meetings liefern
409. Exportiert wird ausschließlich in ein aktuell verbundenes Ziel. Bei einem
unterbrochenen Export lassen sich dieselben Aufgaben erneut übergeben.
Links `/#meeting={id}&t={Sekunden}` öffnen die zugehörige Player-Stelle.

### Lokales Textmodell

`GET /api/llm` liefert `models`, `model`, `url`, `enabled`, `server_reachable`,
`model_present`, `available`, `inference`, `message`, `reason`, `model_env_override`,
`max_tokens` und `reasoning_effort`. `available` bedeutet ausschließlich: aktiviert
und ausgewähltes Modell in der Serverliste vorhanden. `inference` bleibt bei dieser
reinen Listenprüfung „nicht geprüft“. `reason` nennt den konkreten Zustand:
`disabled`, `external_blocked`, `server_unreachable`, `server_error`, `model_missing`
oder `ok`; `message` nennt dabei URL bzw. Modellnamen. Das tatsächliche Ergebnis steht
im Meeting unter `summary.engine`; bei Heuristik übernimmt `summary.warning` denselben
konkreten Grund.

`PUT /api/llm` speichert zum Beispiel `{"model":"testmodell"}` lokal. Optionale
Felder: `max_tokens` (1–32768 oder null), `reasoning_effort` (null, `none`, `low`,
`medium`, `high`). Für gesetzte optionale Parameter muss
`compatible_parameters: true` ihre Unterstützung bestätigen. Unbekannte Modelle
oder ungültige Parameter ergeben 400; fehlerhafte Body-Typen 422.
Alle Endpunkte verwenden die bestehende API-Authentifizierung.

### Sprachmodell aus der App laden (nur lokaler Ollama)

- `GET /api/llm/setup`: Status plus `setup_step` (`install_server`, `pull_model`,
  `select_model`, `ready` oder `disabled`), `pull_supported`, `suggested_model`,
  `size_hint` („ca. 5 GB“) und bei `install_server` die deutschen `instructions`
  (Installationsschritte inklusive Link).
- `POST /api/llm/pull` mit `{"model":"qwen2.5:7b-instruct"}`: startet den Download
  über die Ollama-API (`POST /api/pull`, NDJSON). Antwort 201 mit Status-Snapshot.
  400 bei nicht lokalem Ollama-Server oder ungültigem Modellnamen, 422 bei falschem
  Body-Typ, 409 wenn bereits ein Download läuft.
- `GET /api/llm/pull`: `running`, `model`, `status`, `total`, `completed`, `done`,
  `error` und `supported` – Fortschritt in Bytes aus dem NDJSON-Stream.
- `POST /api/llm/pull/cancel`: bricht den laufenden Download ab; 409 wenn keiner läuft.

Nur lokale Ollama-Server (Anbieter „ollama“, lokale URL) werden angefragt; externe
Ziele und Umleitungen werden abgelehnt. Kein Cloud-Zwang: Ohne Modell bleibt die
Heuristik aktiv.

### Sprachmodell-Anbieter

`GET /api/llm` liefert Status, Modellliste, `provider`, `timeout`, `api_key_set`,
`env_overrides`, `external` und `external_confirmed`, niemals den Schlüssel.
`PUT /api/llm/provider` speichert `provider` (`ollama`, `mistral`, `openai`, `other`),
`url`, `model`, `timeout` (0,01–3600 Sekunden), optional `api_key` und `external_confirmed`.
Das Preset `mistral` füllt `https://api.mistral.ai/v1` als URL vor. Ein fehlender/null
Schlüssel bleibt erhalten, `""` löscht ihn. Externe URLs erfordern
`external_confirmed: true`. `POST /api/llm/test` prüft den gespeicherten Anbieter:
Erreichbarkeit, Modell vorhanden, kurzer Probeaufruf als getrennte Felder.

### Coding CLI als Sprachmodell-Quelle (z. B. Vibe)

- `GET /api/llm/cli-sources`: gefundene CLI-Quellen ohne Schlüsselmaterial, z. B.
  `{"sources":[{"source":"vibe","label":"Mistral Vibe CLI","provider":"mistral",
  "url":"https://api.mistral.ai/v1","model":"mistral-large-4-0","models":[…],
  "key_available":true,"key_source":"macOS-Schlüsselbund (ai.mistral.vibe)",
  "config":"…/.vibe/config.toml"}]}`. Quelle: `~/.vibe/config.toml` (überschreibbar
  mit `KOPROTOKOLL_VIBE_CONFIG`); Schlüssel aus `MISTRAL_API_KEY` oder macOS-Schlüsselbund.
- `POST /api/llm/cli-import` mit `{"source":"vibe","external_confirmed":true}` und
  optional `api_key` (manuell nachgetragen): übernimmt Endpunkt und Modell und speichert
  den Schlüssel lokal in `llm-settings.json` (0600). Antwort ist `GET /api/llm`
  (`api_key_set: true`, niemals der Schlüssel). 400 bei unbekannter Quelle, fehlendem
  oder ungültigem Schlüssel, ungültigem Modellnamen oder externer URL ohne
  `external_confirmed: true`. Ohne CLI-Konfiguration oder Schlüssel: manuelle Eingabe
  über `PUT /api/llm/provider`.

### Transkript-Nachbesserung

- `GET /api/transcript-correction`: gespeicherte Einstellungen; standardmäßig
  `{"enabled":false,"model":"","vocabulary":[]}`.
- `PUT /api/transcript-correction`: dieselben Felder speichern; bei Aktivierung ist ein
  Modellname erforderlich. Maximal 200 Wortlisteneinträge à 100 Zeichen, Modellname maximal
  200 Zeichen. Gilt beim nächsten Verarbeitungslauf, nutzt die bestehende Anbieterfreigabe.
- `PUT /api/meetings/{id}/transcript-version` mit `{"version":"original"}` oder
  `{"version":"corrected"}` wählt Anzeige-, Such- und Exportfassung. Ohne Korrektur wird
  Originaltext angezeigt. Unbekanntes Meeting: 404; ungültige Fassung: 422.

Meetingsegmente enthalten zusätzlich `original_text`, `corrected_text` (nullable) und
`word_times` (unveränderte ASR-Wörter; bei alten Daten leere Liste). `text` ist die gewählte
Fassung. `meta.transcript_version` speichert die Auswahl; `meta.correction` nennt Modell,
Dienstadresse, `external`, `status` (`completed`/`fallback`) und nullbasierte Indizes der
verworfenen Äußerungen in `rejected`. Es werden keine Modellfehlermeldungen mit möglicherweise
vertraulichen Antworten gespeichert. Die Schnittstellen unterliegen der vorhandenen API-Authentifizierung.

### iPhone-Kurzbefehl: auf dem Mac diktieren

`scripts/create_iphone_shortcut.py` erzeugt eine importierbare Vorlage. Der
Kurzbefehl nimmt Audio auf, sendet es an die Transkriptions-API und kopiert den
zurückgegebenen Text in die Zwischenablage. Diesen Text danach z. B. in T3 Code
einfügen. Beim Ausführen auf dem iPhone liegt er direkt in dessen Zwischenablage;
ein Ergebnisfenster muss nicht bestätigt werden. Die Spracherkennung des iPhones
wird dabei nicht verwendet. Die Vorlage sendet zusätzlich `save_meeting=1`:
Audio und Transkript landen dann dauerhaft als Meeting in Koprotokoll (Titel aus
den ersten Worten des Transkripts, Antwort-Header `X-Koprotokoll-Meeting`); dafür
muss der Server mindestens den Stand vom 25.11.2026 laufen.

```bash
python scripts/create_iphone_shortcut.py \
  --endpoint https://mac.example.ts.net:8444/v1/audio/transcriptions \
  --output mac-diktat.shortcut
shortcuts sign --mode anyone --input mac-diktat.shortcut --output Mac-Diktat-fuer-T3.shortcut
```

Die Signierung benötigt macOS. Apple erhält dabei nur die Vorlage mit einem
Platzhalter; der API-Schlüssel wird beim Import abgefragt. Den Schlüssel vorher
in Koprotokoll unter **Integrationen & API → API-Schlüssel** erzeugen. Importiert
man die Vorlage ohne Konfiguration, muss im ersten Textfeld der Platzhalter
anschließend durch den Schlüssel ersetzt werden. Keine Datei mit eingetragenem
Schlüssel veröffentlichen oder zur Signierung hochladen.

Der Mac muss erreichbar sein, beispielsweise über das eigene Tailscale-Netz mit
HTTPS-Weiterleitung zum lokalen Koprotokoll-Server. Am iPhone muss die Verbindung
zu diesem Netz aktiv sein. Externe Anfragen benötigen weiterhin den API-Schlüssel;
eine Portfreigabe am Router ist dafür nicht nötig. Im Kurzbefehl nur die selbst
kontrollierte HTTPS-Adresse verwenden. Die Vorlage wählt Deutsch; die verfügbaren
Sprachmodi beschreibt der Transkriptionsabschnitt oben.

Einmalig den Zugriff auf Mikrofon und eigenen Mac erlauben. Danach Kurzbefehl
starten, sprechen, die Aufnahme durch Antippen beenden und nach Abschluss in der
Ziel-App **Einfügen** wählen. Die Mikrofontaste der offiziellen T3-App bleibt ein
separater, unveränderter Eingabeweg.

Die Vorlage sendet `save_meeting=1` und `num_speakers=1`: Jede Aufnahme wird auf
dem Mac als Meeting gespeichert – Audiodatei dauerhaft in `data/media`, Titel aus
den ersten Worten des Transkripts (zum schnellen Wiedererkennen), Sprechertrennung
deaktiviert. In der Oberfläche erscheint sie in der Meeting-Liste, Audio und
Transkript sind dort erreichbar; der Text landet zusätzlich in der Zwischenablage.
In der Liste lassen sich mehrere Aufnahmen per Häkchen auswählen und über
„Ausgewählte löschen“ auf einmal entfernen.

Während der Aufnahme zeigt iOS in der Dynamic Island oben automatisch das orange
Mikrofon-Symbol an. Dieser Indikator ist bei jedem Mikrofonzugriff aktiv und lässt
sich nicht abschalten. Die Aufnahme-Aktion der Kurzbefehle legt sich während der
gesamten Aufnahme als Vollbild-Fenster über den Bildschirm („Tippe, um die
Aufnahme zu beenden“); der Bildschirm ist in dieser Zeit nicht nutzbar, egal ob der
Kurzbefehl aus der App, vom Home-Bildschirm oder per Back Tap gestartet wird.
Beendet wird die Aufnahme durch Antippen des Fensters; der Generator stellt das
fest auf „Bei Tippen“ ein (`WFRecordingEnd: 'On Tap'`). Ein Tap direkt auf die
Dynamic Island stoppt nur die systemseitige Bildschirmaufnahme (rote Anzeige); die
Bildschirmaufnahme lässt sich aus einem Kurzbefehl heraus weder starten noch
stoppen.

Wer den Bildschirm während der Aufnahme weiter nutzen will, zeichnet dafür in
**Sprachmemos** auf: Dort läuft die Aufnahme im Hintergrund weiter, während andere
Apps benutzbar bleiben, und das orange Symbol in der Dynamic Island zeigt sie an.
Beendet wird sie in der Sprachmemos-App. Die fertige m4a-Datei überträgt man per
AirDrop auf den Mac und lädt sie dort per API hoch
(`curl http://localhost:8000/v1/audio/transcriptions -H "Authorization: Bearer $KEY" -F file=@aufnahme.m4a`)
oder importiert sie in der Koprotokoll-Oberfläche. Ein automatisches Senden an den
Mac ist auf diesem Weg nicht möglich, weil Kurzbefehle nicht auf die
Sprachmemos-Mediathek zugreifen dürfen.

### Assistent-Hook: Triggerwort im Transkript → Antwort → Audio

Optional und **ausgeschaltet per Default** (`KOPROTOKOLL_JARVIS=0`): Sobald ein fertiges
Transkript ein Triggerwort enthält (default `jarvis`, auch `hey jarvis`), wird die Frage
nach dem Triggerwort an das konfigurierte Sprachmodell geschickt und das Ergebnis unter
`data/jarvis/<meeting_id>.json` abgelegt (plus `meta.jarvis` am Meeting). Mit
`KOPROTOKOLL_JARVIS_VOICE_ID` wird die Antwort zusätzlich per TTS (`/audio/speech`,
Modell `KOPROTOKOLL_JARVIS_TTS_MODEL`, default `voxtral-mini-tts-3-0`) als
`data/jarvis/<meeting_id>.mp3` gerendert.

Umgebungsvariablen: `KOPROTOKOLL_JARVIS` (0/1), `KOPROTOKOLL_JARVIS_TRIGGER`,
`KOPROTOKOLL_JARVIS_CONTEXT_CMD` (lokales Kommando für Zusatzkontext, z. B. ein
Wissensgraph-CLI; Ausgabe landet im Prompt), `KOPROTOKOLL_JARVIS_VOICE_ID` (gespeicherte
geklonte Stimme), `KOPROTOKOLL_JARVIS_REF_AUDIO` (lokaler Pfad zu einem Referenz-WAV;
Voice-Cloning on the fly, Datei wird nie committet), `KOPROTOKOLL_JARVIS_TTS_MODEL`
(default `voxtral-mini-tts-3-0`), `KOPROTOKOLL_JARVIS_TIMEOUT`. TTS braucht eins von
beiden: `voice` oder `ref_audio`.

Realtime-Streaming (beide Schalter **default aus** — kein Cloud-Zwang per Default):
`KOPROTOKOLL_JARVIS_STREAM=1` streamt die LLM-Antwort (`chat/completions` mit
`stream=true`) satzweise und hängt pro Satz die TTS-Chunks an die wachsende Audio-Datei;
`KOPROTOKOLL_JARVIS_REALTIME=1` füttert die Text-Deltas zusätzlich direkt in die
Voxtral-Realtime-WS (`wss://…/audio/speech/realtime`, Events `speech.audio.delta`) —
Audio beginnt, während der erste Satz noch generiert wird. Schlägt die WS fehl (z. B.
Endpunkt nicht erreichbar oder Paket `websockets` nicht installiert,
`pip install websockets`), greift automatisch der Fallback auf das satzweise
HTTP-Streaming. Beide Modi feuern pro Chunk Events an SSE-Clients (siehe unten).

Das Antwort-LLM ist der bereits konfigurierte Anbieter (`llm_base_url`/`llm_model`/
`llm_api_key`) — lokal default Ollama, extern nur mit bestehender Bestätigung
(`llm_external_confirmed`). Nichts setzt eine Cloud voraus.

Mit `KOPROTOKOLL_JARVIS_ANSWER_CMD` lässt sich stattdessen ein lokaler Harness
anschließen (Standard: leer). Das Kommando hat Vorrang vor dem Antwort-LLM. Es bekommt
dieselbe UTF-8-Textnachricht auf stdin: `Frage: …`, mit Zusatzkontext davor
`Kontext (lokaler Wissensstand):\n…\n\n`. stdout enthält ausschließlich den Antworttext;
Diagnosen gehören auf stderr. CLI-spezifische Adapter können dieses Format übersetzen.
Argumente werden mit `shlex.split` zerlegt, ohne Shell; Pipes und Umleitungen brauchen
ein lokal hinterlegtes Wrapper-Skript. Das Kommando stammt nur aus der lokalen
Konfiguration, niemals aus API-Anfragen oder Transkripttext.

Der Aufruf wartet bis zum Exit, begrenzt durch `KOPROTOKOLL_JARVIS_TIMEOUT` (Sekunden).
Bei Fehler, Timeout oder leerer Antwort greift der bisherige LLM-Pfad mit derselben
Frage und demselben Kontext. Der automatische Hook bleibt im bestehenden Pipeline-Thread;
Streaming und ein zusätzlicher Worker sind nicht Bestandteil dieser Erweiterung.
TTS verwendet weiterhin den konfigurierten Audio-Endpunkt. Welche lokalen Quellen und
Werkzeuge der Harness verwenden darf, legt dessen lokale Konfiguration fest.

Beispiel für Vibe mit stdin-Unterstützung (lokal am 28.11.2026 geprüft):

```bash
export KOPROTOKOLL_JARVIS_ANSWER_CMD='vibe -p --output text --max-turns 1 --time-limit 60 --workdir /pfad/zum/kontext'
```

Vibe verwendet sein konfiguriertes Modell; der lokale CLI-Aufruf allein bedeutet keine
lokale Modellrechnung. Im synthetischen Praxistest lieferte Vibe den nur im Zusatzkontext
enthaltenen Namen „Kupferfink“. Antwortdatei und Meeting-Metadaten enthielten dieselbe
Antwort; der direkte LLM-Fallback war für die Prüfung gesperrt. Geprüft wurde ein einzelner
Antwortlauf ohne Werkzeugaufrufe, TTS oder Zugriff auf persönliche Wissensquellen.

Endpunkte (alle mit API-Schlüssel): `GET /api/jarvis` (Liste), `GET /api/jarvis/latest`
(neuester Job), `POST /api/jarvis/run/{meeting_id}` (manuell auslösen),
`GET /api/jarvis/audio/latest` und `GET /api/jarvis/audio/{meeting_id}` (mp3). Beide mit
`?wait=<sek>` (max 300) als Long-Poll: `latest` liefert erst einen Job, der während des
Wartens neu entstanden ist, sonst 404 nach Timeout. Zusätzlich `?partial=1`: liefert die
mp3-Datei sofort, sobald sie existiert — sie wächst während des TTS (Streaming, siehe unten).
`GET /api/jarvis/stream/{meeting_id}` (SSE, `text/event-stream`) liefert die Antwort als
Event-Stream — siehe nächster Absatz.

**Streaming:** Die TTS-Antwort wird mit `stream=true` gegen `/v1/audio/speech` gerendert
(SSE-Events `speech.audio.delta`, base64-Chunks werden progressiv in die Datei geschrieben,
Fallback auf non-streaming bei Fehler). Der Job-JSON hat währenddessen `status: "streaming"`,
danach `status: "ok"` mit `streamed: true`. Gemessen: erstes Audio ca. 0,5 s nach TTS-Start.

**SSE-Stream der Antwort** (`GET /api/jarvis/stream/{meeting_id}?wait=<sek>`, max 300;
aktiviert mit `KOPROTOKOLL_JARVIS_STREAM=1` + TTS-Stimme): Während des Laufs feuert die
Pipeline pro Chunk ein `data:`-Event — `start`, `text` (fertiger Satz, Feld `text`),
`audio` (base64-Audio-Chunk, Feld `b64`), `info` (z. B. Fallback von Realtime-WS auf
HTTP-Streaming) und abschließend `done` (mit dem kompletten Job: `answer`, `audio`,
`streamed`, `realtime`, `first_audio_s`) bzw. `error`. Alle 15 s ein Ping-Kommentar
(`: ping`), nach `wait` Sekunden ohne `done` ein `timeout`-Event. Ist der Job beim
Verbinden schon fertig, kommt sofort ein `done`-Event mit dem gespeicherten Ergebnis.
Beispiel-Client: `curl -N -H "Authorization: Bearer $KEY"
http://localhost:8000/api/jarvis/stream/93`.

**Anruf im Browser** (`GET/POST /api/jarvis/call`): Die Seite `/anruf.html` ist ein
Sprachgespräch ohne neue Meetings. Der Browser erkennt die Sprechpausen, schickt jede
Wortmeldung als kurzes Mono-WAV (16 Bit, bis 30 s) an `POST /api/jarvis/call`
(Formularfelder: `file`, `history` als JSON mit den letzten Wortmeldungen
`[{"question": "…", "answer": "…"}]`, maximal 6) und spielt die Antwort satzweise ab,
während sie entsteht. Der Startklick gibt das Audioelement für das Gespräch frei.
Beim Dazwischenreden stoppt der Browser den laufenden Ton und
verwirft gepufferte Sätze dieser Antwort. Die Antwort kommt als SSE-Ereignisstrom mit
`question` (erkannte Frage, Feld `text`), `ack` (kurze Empfangsbestätigung, Feld `text` — erst,
wenn die Antwort länger dauert als `KOPROTOKOLL_JARVIS_ACK_DELAY` Sekunden, Default 4; 0 = immer
sofort), `text` (Antwortsatz,
Feld `text`), `audio` (WAV des Satzes, base64, Feld `b64`), `warning` (TTS gerade nicht
erreichbar — Text bleibt lesbar), `error` (deutsche Meldung ohne Details) und `done`.
**Transkription:** Der Anruf erzwingt Deutsch (`de`/Primeline), wenn `KOPROTOKOLL_ASR_LANGUAGE=auto`
— Parakeet v3 transkribierte im Auto-Modus deutsches Gesprochenes teils als Englisch
(belegter Mitschnitt 29.11.). Eine explizit konfigurierte Sprache gewinnt.
`GET /api/jarvis/call` prüft vorab die Bereitschaft: `{"ready": true}` oder 503/403 mit
dem Grund (Jarvis aus, keine Stimme eingerichtet, externe Übertragung nicht bestätigt).
Voraussetzungen wie beim Assistent-Hook: `KOPROTOKOLL_JARVIS=1`, Stimme
(`KOPROTOKOLL_JARVIS_VOICE_ID` oder `KOPROTOKOLL_JARVIS_REF_AUDIO`) und Antwort-Konfiguration
(LLM oder Antwort-Kommando). `KOPROTOKOLL_JARVIS_CALL_ANSWER_CMD` setzt das Kommando
für den Browseranruf. Ist die Variable leer, antwortet das konfigurierte Sprachmodell
direkt. Fehlt die Variable, gilt auch im Anruf `KOPROTOKOLL_JARVIS_ANSWER_CMD`.
Der API-Schlüssel wird einmalig in der Seite
abgelegt (Browser-Speicher, gleicher Ablageort wie die Haupt-Oberfläche). Nach erfolgreicher
Schlüsselprüfung und beim Öffnen der Einstellungen lädt die Anrufseite den gespeicherten Pfad.

**Kontext und Startverzeichnis im Anruf.** Im direkten Modellbetrieb entscheidet Jarvis anhand
der aktuellen Wortmeldung und des Gesprächsverlaufs, ob er den konfigurierten Wissensstand
(`KOPROTOKOLL_JARVIS_CONTEXT_CMD`) braucht. Bei aktivierter T3-Delegation ordnet dasselbe Modell
auch Arbeitsaufträge ein. Vor dem Start prüft ein zweiter Modellaufruf, ob die Person die
Handlung beauftragt hat und der Gegenstand aus dem Gespräch hervorgeht. Eine kurze Gesprächsantwort kann es im selben Aufruf liefern. Bei unklarem Bezug kann Jarvis eine Rückfrage stellen. Eine gesprochene
Übergabebestätigung setzt eine von T3 zurückgegebene Thread-ID voraus. Wer nur ein lokales
Antwortkommando verwendet, erhält weiterhin den konfigurierten Kontext.
Wenn der Modellstream ohne Text endet, versucht Jarvis die Textgenerierung einmal erneut.
Ein konfiguriertes Arbeitskommando läuft pro Wortmeldung höchstens einmal.
Das Startverzeichnis (`KOPROTOKOLL_JARVIS_WORKDIR`) gilt für das lokale Antwort-Kommando.
Die Anrufseite speichert es unter „Einstellungen“ in `data/jarvis/settings.json`.
Die Umgebungsvariable hat Vorrang. Das Kommando braucht eigene Werkzeuge und Berechtigungen
für Arbeiten an Repos und für das Weiterleiten an andere Threads.
Springt bei einem Ausfall das Sprachmodell ein, meldet Jarvis den Wechsel im Gespräch.
Das Serverlog nennt den Fehlertyp, das Zeitlimit oder den Rückgabecode des Kommandos.
Vor dem Vorlesen entfernt Jarvis Markdown. Der Browser wartet 1,5 Sekunden auf das Sprechende,
damit Denkpausen eine Wortmeldung nicht abschneiden (30.11. von 2,2 s verkürzt; Messwert offen:
Abschneide-Rate vs. Wartezeit). Das gesprochene Lebenszeichen (`ack`) wird erst nach
`KOPROTOKOLL_JARVIS_ACK_DELAY` Sekunden (Default 4) nachgereicht, wenn bis dahin kein
Antwortsatz kam.

**Gesprächsmitschnitt.** Jarvis speichert die Wortmeldung nach der Spracherkennung unter
`data/jarvis/calls/`. Das Feld `answer` bleibt leer, bis ein vollständiger Antworttext vorliegt.
Mit `GET /api/jarvis/calls` lassen sich die letzten 50 Einträge abrufen. `GET /api/jarvis/calls/{name}`
liefert einen Eintrag mit `question`, `answer` und `ts`. Für den serverseitigen Gesprächsverlauf
zählen nur Einträge mit derselben nichtleeren `session`. Ältere Clients können ihren bisherigen
Verlauf im Feld `history` mitsenden. Neuere Mitschnitte vermerken unter `route` den Antwortweg
(`answer`, `short_reply`, `clarify` oder `delegate`). Bei normalen Antworten gibt `knowledge_context` an,
ob der Wissensabruf Text beigesteuert hat. Ein endgültig leerer Antwortstrom erhält
`outcome: "empty_answer"`. Die Konfiguration steht unter
`GET /api/jarvis/config`. Das Startverzeichnis setzt `POST /api/jarvis/settings`
mit `{"workdir": "/pfad/zum/repo"}`.

**Externe Voice-Agenten (Tool-Call).** Ein gehosteter Voice-Agent (z. B. Mistral Studio Voice
Agent) kann Aufträge auf diesen Mac delegieren — Setup und Tool-Schema in
[jarvis-voice-agent.md](jarvis-voice-agent.md). `POST /api/jarvis/task` mit
`{"task": "…", "engine": "t3"|"vibe", "project": "optional"}` startet sofort einen T3-Thread
(Engine `t3`) oder einen headless Vibe-CLI-Lauf (Engine `vibe`, `KOPROTOKOLL_JARVIS_VIBE_BIN`)
und antwortet mit `{"id", "engine", "status", "link", …}`. `GET /api/jarvis/task/{id}` liefert
Aktualisierung und Ergebnis (`status` wechselt zu `completed`/`failed`/`cancelled`/`error`,
`result` enthält den letzten Abschlusstext), `GET /api/jarvis/tasks` die letzten 50 Aufträge.
Zustand: `data/jarvis/voice-tasks.json`, Vibe-Runs unter `data/jarvis/vibe-runs/<id>/`.
Alle drei Endpunkte brauchen wie der Rest von `/api/…` einen API-Schlüssel, sobald die Anfrage
nicht lokal ist.

**Stimme:** Ist `KOPROTOKOLL_JARVIS_REF_AUDIO` gesetzt, wird diese Datei per Voice-Cloning
(Voxtral, Modell `KOPROTOKOLL_JARVIS_TTS_MODEL`) als Stimme verwendet — die Stimme ist also
*die Stimme aus der Referenzdatei*, nicht eine eingebaute Mistral-Stimme. Ohne ref_audio
klingt `KOPROTOKOLL_JARVIS_VOICE_ID` (voreingestellte Stimme). Eigene Stimme: eine WAV mit
eigener Sprache als ref_audio eintragen (z. B. `data/anfang-16-verstaerkt.wav`) und im
Datenordner lassen — Ablage in `/tmp` überlebt keinen Neustart. Endpunkt ist
`POST {llm_base_url}/audio/speech` (bei Mistral TTS-Modelle `voxtral-mini-tts-3-0`/`-3`;
`voxtral-mini-tts-latest` kann keine voice-Profile, nur ref_audio). Gespeicherte Klonstimmen
listing: `GET {llm_base_url}/audio/voices` (Stimme per `id`, nicht per Name).
**Audio-Kette fürs Telefon:** Voxtral liefert ~-26 LUFS — zu leise für Telefonlautsprecher.
Jeder Antwortsatz wird serverseitig per ffmpeg auf -14 LUFS normalisiert (highpass 100 Hz,
Limiter), im Browser läuft die Wiedergabe über ein Audio-Element (iOS Safari; decodeAudioData
lieferte dort „Load failed“). **Spoken-Style:** Im Anruf bekommen sowohl der LLM-System-Prompt
als auch die Harness-Nachricht (stdin) den Hinweis, live am Telefon zu sprechen — kurze Sätze,
reiner Fließtext, kein Markdown; die Anzeige bereinigt Markdown clientseitig zusätzlich.

Start vom iPhone: `python scripts/create_iphone_call_shortcut.py --call-url
https://<mac>.ts.net:8444/anruf.html --output Jarvis-anrufen.shortcut` — der Kurzbefehl
öffnet nur die Anrufseite (keine Zugangsdaten in der Datei). In die Kurzbefehle-App
importiert, synchronisiert er über iCloud auf das iPhone. Im Kurzbefehl läuft nichts
empfindlich: Sprechen, Sprachausgabe und Unterbrechen macht die Seite selbst.

Rückweg aufs iPhone: `python scripts/create_iphone_play_shortcut.py --endpoint
https://<mac>.ts.net:8444/api/jarvis/audio/latest --output Jarvis-Antwort-abspielen.shortcut`
erzeugt einen Kurzbefehl, der die neueste Audio-Antwort lädt und per **Quick Look** abspielt
(`playaudio` erscheint in aktuellen iOS-Versionen als „Unbekannte Aktion“). Schlüssel wird
beim Import abgefragt, wie beim Diktat-Kurzbefehl. Für ein normales Gespräch ohne zweites
Antippen: `python scripts/create_iphone_jarvis_shortcut.py --transcribe-endpoint
https://<mac>.ts.net:8444/v1/audio/transcriptions --audio-endpoint
https://<mac>.ts.net:8444/api/jarvis/audio/latest --wait-seconds 240` — Aufnahme, Upload, dann long-poll auf die Audio-Antwort
(`?wait=240`), dann automatisch anhören. Ohne Antippen via Siri: Kurzbefehl öffnen →
Teilen → „Zu Siri hinzufügen" → Phrase z. B. „Hey Siri, Jarvis“.

Hinweis Audio-Format: TTS rendert default **wav** (`KOPROTOKOLL_JARVIS_TTS_FORMAT`), weil
Mistral-mp3 ohne Xing/ID3-Header von iOS „Sound abspielen“ nicht zuverlässig abgespielt wird;
wav hat immer einen sauberen Header (ffprobe liest die Dauer sauber).
