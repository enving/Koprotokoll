<p align="center">
  <img src="docs/assets/banner.svg" alt="Koprotokoll – Dein Meeting-Assistent. Auf Deutsch. Lokal. Open Source." width="100%">
</p>

<p align="center">
  <a href="https://pinokio.co/apps/github-com-bogotrax-koprotokoll-pinokio"><img alt="Mit Pinokio installieren – 1-Klick" src="https://img.shields.io/badge/%E2%9A%A1_Mit_Pinokio_installieren-1--Klick-FF6C37?labelColor=1a1a1a"></a>
  <a href="LICENSE"><img alt="Lizenz: MIT" src="https://img.shields.io/badge/Lizenz-MIT-6c3ce1"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-3776ab">
  <img alt="Spracherkennung: NVIDIA Parakeet" src="https://img.shields.io/badge/ASR-NVIDIA%20Parakeet-76b900">
  <img alt="Läuft lokal" src="https://img.shields.io/badge/l%C3%A4uft-lokal-0e8f7e">
  <a href="CONTRIBUTING.md"><img alt="Beiträge willkommen" src="https://img.shields.io/badge/Beitr%C3%A4ge-willkommen-d9480f"></a>
</p>

<p align="center">
  <a href="#-schnellstart">Schnellstart</a> ·
  <a href="#-funktionen">Funktionen</a> ·
  <a href="docs/einrichtung.md">Einrichtung</a> ·
  <a href="docs/api.md">API</a> ·
  <a href="docs/architektur.md">Architektur</a> ·
  <a href="docs/plan.md">Plan</a> ·
  <a href="CONTRIBUTING.md">Mitmachen</a> ·
  <a href="AGENTS.md">Für Coding-Agenten</a>
</p>

---

> **Kurz gesagt: Wir bauen [Fireflies.ai](https://fireflies.ai/) nach – als Open Source, lokal und auf Deutsch.**

**Koprotokoll** schreibt deine Meetings mit, erkennt, wer spricht, fasst zusammen und sammelt die
Aufgaben ein – so wie Fireflies.ai, Otter oder tl;dv. Der Unterschied:
**Alles läuft auf deinem eigenen Rechner, auf Deutsch, und der Code ist offen.**
Kein Audio verlässt dein Gerät, kein Abo, keine Datenweitergabe an US-Clouds.

## 🎯 Ziel: Fireflies.ai als offene, lokale Alternative

Fireflies.ai ist unser Vorbild. Ziel ist, **den Funktionsumfang von Fireflies Schritt für Schritt
nachzubauen**: Bot, der Meetings beitritt, Transkript mit Sprechern, KI-Zusammenfassung,
Action Items, Suche, Fragen an Meetings („AskFred“), Kalender- und E-Mail-Anbindung,
Integrationen über API und Webhooks. Wie weit wir sind, zeigt die Gegenüberstellung in
**[docs/fireflies-analyse.md](docs/fireflies-analyse.md)**; was noch fehlt, steht im [Fahrplan](https://github.com/enving/Koprotokoll/issues/21).

Was wir **anders** machen als Fireflies:

- **lokal statt Cloud** – Audio und Transkripte bleiben auf deinem Gerät oder Server
- **Deutsch zuerst** – Oberfläche, Zusammenfassungen und ein deutsch trainiertes Sprachmodell
- **offen statt Abo** – MIT-Lizenz, selbst erweiterbar, auch für Behörden und Vereine nutzbar
- **dazu passend die [Ko-Familie](#-die-ko-familie)** – z. B. Kodiktat zum Diktieren mit demselben Modell

<sub>Koprotokoll ist ein unabhängiges Projekt und nicht mit Fireflies.ai verbunden. Wir bauen
Funktionen nach, übernehmen aber weder Code noch Texte, Logos oder Designs von Fireflies.
„Fireflies“ ist eine Marke ihres Inhabers.</sub>

## 💡 Warum dieses Projekt?

Meeting-Assistenten sind enorm praktisch. Die bekannten Dienste schicken aber jedes Wort
deiner Besprechungen in eine fremde Cloud. Für Kundengespräche, Betriebsratssitzungen, Arztpraxen,
Kanzleien, Behörden oder einfach vertrauliche Team-Meetings ist das oft ein No-Go.

| | Koprotokoll | typische Cloud-Dienste |
|---|---|---|
| Wo landet das Audio? | **auf deinem Rechner** | Server des Anbieters |
| Deutsch | **von Grund auf** (Oberfläche, Zusammenfassungen, Modell) | oft nachrangig |
| Kosten | **kostenlos**, Open Source (MIT) | monatliches Abo pro Person |
| Offline nutzbar | **ja**, nach dem einmaligen Modell-Download | nein |
| Anpassbar & erweiterbar | **ja** – Code, API, Webhooks, MCP | nur über vorgegebene Integrationen |
| DSGVO | Daten verlassen das Gerät nicht* | Auftragsverarbeitung, Drittlandtransfer |

<sub>* Ausnahme: Funktionen, die du bewusst einschaltest, z. B. Google Kalender/Gmail oder ein entferntes LLM.</sub>

## ✨ Funktionen

<table>
<tr>
<td width="50%" valign="top">

**🎙️ Aufnehmen**
- **Meeting-Bot** tritt Google Meet, Jitsi und Microsoft Teams als Teilnehmer bei – per Link oder automatisch aus dem Kalender
- Aufnahme im Browser: Mikrofon oder Ton eines Tabs (Zoom, Teams, Meet im Browser)
- Hardware-/Loopback-Aufnahme als WAV, unabhängig von Meeting-App und Browser ([Anleitung](docs/hardware-aufnahme.md))
- Mac-App mit Einstellungen für Audioquelle und Doppeltipp-Taste; standardmäßig Alt zweimal für Start/Stopp ([Starten](docs/hardware-aufnahme.md#mac-per-alt-doppeltipp-aufnehmen))
- Upload von MP3, MP4, WAV, M4A, WebM, OGG, FLAC …

**🧠 Verstehen**
- Transkription mit **NVIDIA Parakeet** (25 Sprachen inkl. Deutsch), läuft auf der CPU
- **Sprechererkennung** mit umbenennbaren Sprechern und Redeanteilen
- **Zusammenfassung**, Stichwörter, Gliederung, **Action Items**, Entscheidungen, offene Fragen
- **Klassifikation** mit konfigurierbaren Labels (JSON): neue Meetings automatisch, bestehende per Backfill („Alle neu klassifizieren“), **Label-Filter** in der Liste und in der API, dazu lokales ONNX-Modell auf CPU mit Few-shot-Head (`python scripts/download_models.py --classifier`, Issue [#61](https://github.com/enving/Koprotokoll/issues/61)), Ziel-Repo-Erkennung bei `aufgabe` und **Übergabe-Text** (`GET /api/meetings/{id}/handoff`)
- **„Frag das Meeting“** – Fragen in natürlicher Sprache

</td>
<td width="50%" valign="top">

**🔎 Wiederfinden**
- Volltextsuche über alle Meetings, Klick springt an die Stelle im Audio
- Player mit mitlaufendem Transkript
- **Originalaufnahme herunterladen** (Knopf zeigt Format und Dateigröße)
- Soundbites, Kommentare und Aufgaben-Markierungen mit Zeitstempel
- Export als Markdown, TXT, SRT-Untertitel oder JSON

**🔌 Anbinden**
- **Google Kalender** und **Microsoft/Outlook** (Auto-Join), **Gmail** (Zusammenfassung per Mail)
- **REST-API** mit API-Schlüsseln und OpenAPI-Doku
- **Webhooks** (HMAC-signiert) für n8n, Zapier, Make & Co.
- **MCP-Server** für Claude, Cursor und andere KI-Assistenten

</td>
</tr>
</table>

## 🖼️ So sieht's aus

<p align="center">
  <img src="docs/nachweise/assets/issue-31/transkript-realaufnahme.png" alt="Echte Hardwareaufnahme in Koprotokoll: Audioplayer und Transkript mit Zeitmarken und automatisch geschätzten Sprechergruppen" width="100%">
</p>

Echte Hardwareaufnahme mit 2:13 Minuten Laufzeit, lokal transkribiert und mit
Sprechergruppen versehen. [Prüfprotokoll und Grenzen des Nachweises](docs/nachweise/issue-31-lokale-audioaufnahme.md#fertige-auswertung-der-hardwareaufnahme).

<p align="center">
  <img src="docs/assets/screenshot-uebersicht.png" alt="Übersicht eines Meetings mit Zusammenfassung, Action Items und Redeanteilen" width="100%">
</p>

<table>
<tr>
<td width="50%"><img src="docs/assets/screenshot-transkript.png" alt="Transkript mit Sprechern und globaler Suche"></td>
<td width="50%"><img src="docs/assets/screenshot-integrationen.png" alt="Integrationen: Bot schicken, Google, API-Schlüssel, Webhooks, MCP"></td>
</tr>
<tr>
<td align="center"><sub>Transkript mit Sprechern und Suche über alle Meetings</sub></td>
<td align="center"><sub>Meeting-Bot, Google, API-Schlüssel, Webhooks, MCP</sub></td>
</tr>
</table>

## ⚙️ So funktioniert's

<p align="center">
  <img src="docs/assets/ablauf.svg" alt="Ablauf: Quellen → lokale Verarbeitung (ffmpeg, Parakeet, Sprechererkennung, LLM, Speicherung) → Ergebnisse" width="100%">
</p>

Mehr dazu in der [Architektur-Übersicht](docs/architektur.md).

## 🚀 Schnellstart

**Variante 1 – mit [Pinokio](https://desktop.pinokio.co/) (Community-Installer):**

<p align="center">
  <a href="https://pinokio.co/apps/github-com-bogotrax-koprotokoll-pinokio"><img alt="⚡ Mit Pinokio installieren – 1-Klick" src="https://img.shields.io/badge/%E2%9A%A1_Mit_Pinokio_installieren-1--Klick-FF6C37?style=for-the-badge&labelColor=1a1a1a" height="50"></a>
</p>

1. [Pinokio installieren](https://desktop.pinokio.co/download.html) (Windows, macOS, Linux) und öffnen.
2. [Koprotokoll in Pinokio öffnen](https://pinokio.co/apps/github-com-bogotrax-koprotokoll-pinokio) und **Installieren** klicken – Pinokio klont den Code, richtet die Python-Umgebung ein und installiert den Browser für den Meeting-Bot.
3. **Starten** klicken und über **Oberfläche öffnen** die Weboberfläche aufrufen (Standard: `http://127.0.0.1:8000`).

Pinokio läuft bereits? Dann [Koprotokoll direkt installieren](http://localhost:42000/pinokio/download?uri=https%3A%2F%2Fgithub.com%2FBogotrax%2Fkoprotokoll-pinokio&path=api).
Der Community-Installer lädt den [Fork von Bogotrax](https://github.com/Bogotrax/Koprotokoll).
Menü und Details: [koprotokoll-pinokio](https://github.com/Bogotrax/koprotokoll-pinokio).

**Variante 2 – manuell.** Voraussetzungen: **Python 3.11+** und **ffmpeg**. Eine Grafikkarte ist nicht nötig.

```bash
git clone https://github.com/enving/Koprotokoll.git
cd Koprotokoll
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium                        # nur für den Meeting-Bot
python scripts/download_models.py                  # Modelle einmalig vorbereiten
python -m koprotokoll                                # → http://127.0.0.1:8000
```

Der Standard `auto` transkribiert Deutsch und Englisch mit Parakeet v3 lokal auf der CPU.
Die ASR-Modelle werden vorab mit dem Download-Befehl vorbereitet, nicht während der
Transkription. Für die deutsche Primeline-Wahl zusätzlich
`python scripts/download_models.py --language de --asr-only` ausführen.
Sprachwahl, lokale Modellpfade und Migration: [Konfiguration](docs/einrichtung.md#konfiguration).

Bei deutschen Aufnahmen **Transkriptionssprache → Deutsch** wählen, auch in den
Einstellungen der Mac-Menüleisten-App. Bestehende Aufnahmen lassen sich im Tab
**Transkript** mit anderer Sprachwahl erneut transkribieren; die bisherige Fassung
bleibt erhalten. Für Gespräche mit mehreren Sprachen **Automatisch** wählen.
Aufnahmen stoppen und speichern sich nach **5 Minuten ohne erkannte Sprache**
automatisch; anschließend beginnt die Auswertung.
Für Monologe ist **Anzahl Sprecher → Nur ich (1 Person)** voreingestellt.
Für Gespräche 2–20 Personen oder **Automatisch erkennen** wählen. Die Auswahl
wird im Browser bzw. in der Mac-App für weitere Aufnahmen gespeichert. Fälschlich getrennte Stimmen lassen
sich in der Übersicht als eine Person zusammenführen und bei Bedarf wieder trennen.
Das Transkript und der Textexport zeigen **fortlaufenden Text ohne Zeitmarken**.
Notizen und Soundbites lassen sich im Tab **Markierungen** anlegen.

**Für richtig gute Zusammenfassungen** ein lokales Sprachmodell einrichten – am einfachsten
über den Knopf **„Sprachmodell einrichten“** (am Meeting-Ergebnis und unter
**Integrationen & API → Sprachmodell**): bei laufendem [Ollama](https://ollama.com) lädt die App
das Modell direkt (ca. 5 GB, bleibt lokal), sonst zeigt sie die Installationsschritte.
Manuell geht es mit `ollama pull qwen2.5:7b-instruct` – Koprotokoll findet es automatisch.
Ohne LLM gibt es eine einfache, rein lokale Auswertung; am Ergebnis steht dann, dass die
Zusammenfassung mit Regeln erstellt wurde. Unter **Integrationen & API → Sprachmodell**
kannst du deinen eigenen lokalen oder ausdrücklich bestätigten externen Anbieter eintragen –
zum Beispiel das Preset **Mistral API** (Schlüssel genügt) oder direkt die Konfiguration deiner
Coding CLI **Vibe** übernehmen („Sprachmodell einrichten“ → „Konfiguration übernehmen“)
([Einrichtung](docs/einrichtung.md#lokales-llm-für-zusammenfassungen-empfohlen)).

➡️ Alles Weitere – Meeting-Bot, Google Kalender & Gmail, Konfiguration – steht in
**[docs/einrichtung.md](docs/einrichtung.md)**, die API in **[docs/api.md](docs/api.md)**.

## 🧩 Technik

| Baustein | Projekt | Lizenz |
|---|---|---|
| Spracherkennung | Standard mehrsprachig: [NVIDIA Parakeet v3](https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3) über onnx-asr; gezielt Deutsch: [Parakeet primeline](https://huggingface.co/primeline/parakeet-primeline) von primeline, auf Basis von NVIDIA Parakeet, über sherpa-onnx | CC-BY-4.0 (Modelle; Namensnennung primeline und NVIDIA), Apache-2.0 / MIT (Laufzeit) |
| Sprachaktivität | [Silero VAD](https://github.com/snakers4/silero-vad) | MIT |
| Sprechererkennung | [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) mit pyannote-Segmentierung 3.0 und 3D-Speaker ERes2Net | Apache-2.0 / MIT |
| Zusammenfassung | beliebiges lokales LLM mit OpenAI-kompatibler API (Ollama, llama.cpp, LM Studio, vLLM) | – |
| Meeting-Bot | [Playwright](https://playwright.dev/) + Chromium | Apache-2.0 |
| Server & Speicher | FastAPI, SQLite mit FTS5 | MIT / Public Domain |

Die Analyse des Vorbilds Fireflies.ai mit [REA](https://github.com/morluto/rea) steht in
[docs/fireflies-analyse.md](docs/fireflies-analyse.md).

## 🗺️ Roadmap

- [x] Transkription, Sprecher, Zusammenfassung, Suche, Export
- [x] Meeting-Bot für Google Meet und Jitsi, Google Kalender & Gmail
- [x] REST-API, Webhooks, MCP-Server
- [x] Mehrsprachiger CPU-Standard **Parakeet v3** für `auto`/`en`; **Primeline** gezielt für `de`
- [ ] **Kostimme** als gemeinsamer Erkennungsdienst für **Kodiktat** (`/v1/audio/transcriptions`)
- [x] Kalender aus **Outlook/Microsoft** (auch Privatkonten) – Termine der nächsten 7 Tage auf der Startseite
- [x] **CalDAV** (Nextcloud, iCloud, Posteo, mailbox.org …) und **ICS-Abos** als weitere Kalenderquellen (nur lesen)
- [x] Recap per **SMTP** oder **Microsoft Graph**, Download als **.eml**
- [x] Native **Entwürfe** in Outlook/Thunderbird und **Aufgaben-Export** implementiert ([Prüfgrenzen](docs/einrichtung.md#aufgaben-exportieren))
- [ ] **Kodiktat** als Begleit-App für Teams-/Zoom-Apps und Telefonate
- [x] Meeting-Bot für **Microsoft Teams** (Web-Client, Gastbeitritt)
- [ ] Meeting-Bot für **BigBlueButton**: Adapter implementiert, echter Beitritt noch zu prüfen
- [ ] Meeting-Bot für **Zoom**
- [ ] **Live-Transkript** während des Meetings
- [ ] **Sprechernamen aus Meet**: automatische Zuordnung implementiert, echter Meet-Test steht aus
- [ ] Sprecher **wiedererkennen** über Meetings hinweg (Stimmprofile)
- [x] **Docker**-Image und Compose mit Ollama ([Einrichtung](docs/einrichtung.md#betrieb-mit-docker-und-ollama))
- [ ] Installer für Windows/macOS
- [ ] Mehrbenutzer-Betrieb mit Teams und Freigaben

Wie das umgesetzt werden soll – Outlook, Thunderbird, Nextcloud, Desktop-Meetings und das
Zusammenspiel mit Kodiktat – steht im
**[Plan](docs/plan.md)**, die einzelnen Aufgaben im **[Fahrplan](https://github.com/enving/Koprotokoll/issues/21)**. Ideen und Wünsche gerne als [Issue](https://github.com/enving/Koprotokoll/issues).

## 🧬 Die Ko-Familie

<p align="center">
  <img src="docs/assets/ko-familie.svg" alt="Die Ko-Familie: Koprotokoll, Kodiktat, Kostimme und Ideen wie Kopost und Kowissen" width="100%">
</p>

Koprotokoll ist Teil einer kleinen Familie lokaler, deutscher Open-Source-Werkzeuge. Alle tragen
die Vorsilbe **Ko** – wie *Kollege*, *kooperativ*, *Kontext* – und passen zusammen:
**Kodiktat** (Diktieren per Hotkey, heute noch [Dictate](https://github.com/enving/dictate) /
[deutsche-transkription](https://github.com/enving/deutsche-transkription)) und **Kostimme**
(gemeinsame deutsche Spracherkennung) teilen sich dasselbe Modell mit Koprotokoll.
Mehr dazu im [Plan](docs/plan.md#6-die-ko-familie).

## 🤝 Mitmachen

Jede Hilfe ist willkommen – Code, Tests mit echten Meetings, Übersetzungen, Doku, Ideen.
Wie das geht, steht in **[CONTRIBUTING.md](CONTRIBUTING.md)**. Kurz gesagt:

```bash
pip install -r requirements-dev.txt
pytest                  # läuft ohne Modelle und ohne Internet in Sekunden
```

**Du arbeitest mit einem Coding-Agenten** (Claude Code, Codex, Cursor, Copilot, Aider …)?
Dann zeig ihm **[AGENTS.md](AGENTS.md)** – dort steht alles, was ein Agent braucht, um sofort
loszulegen: Aufbau, Befehle, Konventionen und der Ablauf **Issue → Fork → Pull Request**.
Aufgaben, die ein Agent selbstständig umsetzen kann, haben das Label
[`agent-ready`](https://github.com/enving/Koprotokoll/issues?q=is%3Aissue+is%3Aopen+label%3Aagent-ready).

## ⚖️ Rechtliches & Verantwortung

Koprotokoll ist ein Werkzeug. Wer Gespräche aufzeichnet, braucht in Deutschland grundsätzlich
die **Einwilligung aller Beteiligten** (§ 201 StGB, DSGVO). Der Meeting-Bot tritt deshalb
sichtbar unter seinem Namen bei. Sag zu Beginn eines Meetings Bescheid, dass mitgeschrieben wird.

## 📄 Lizenz

[MIT](LICENSE) – nutzen, ändern, weitergeben, auch kommerziell. Die eingesetzten Modelle haben
eigene Lizenzen (siehe [Technik](#-technik)); Parakeet v3 verlangt bei Weitergabe eine Namensnennung (CC-BY-4.0).
