#!/usr/bin/env python3
"""Sprachgespräch mit dem Mistral-Voice-Agenten „Jarvis (lokal)“ — direkt vom Mac.

Voraussetzungen:
    pip install 'mistralai[voice-agents]'     # im wanted venv
    brew install portaudio                    # System-Audio (Mikrofon/Lautsprecher)
    export MISTRAL_API_KEY=…                  # Keychain oder Umgebung

Aufruf:
    python scripts/jarvis_voice_session.py            # Default-Agent "Jarvis (lokal)"
    python scripts/jarvis_voice_session.py --list     # verfügbare Voice-Agenten
    python scripts/jarvis_voice_session.py --agent <id>

Der Agent nutzt den MCP-Connector jarvis_mac: Arbeitsaufträge starten als T3-Thread /
Vibe-Lauf auf diesem Mac (siehe docs/jarvis-voice-agent.md).
"""

import argparse
import asyncio
import os
import sys

DEFAULT_AGENT = "01a22d8e-ad37-7218-a143-b250d1e2fcc9"  # „Jarvis (lokal)", 30.11.2026


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", default=DEFAULT_AGENT, help="Voice-Agent-ID (Default: Jarvis lokal)")
    parser.add_argument("--list", action="store_true", help="Voice-Agenten auflisten und exit")
    args = parser.parse_args()

    if not os.environ.get("MISTRAL_API_KEY"):
        sys.exit("MISTRAL_API_KEY fehlt (Keychain: security find-generic-password -a MISTRAL_API_KEY -w).")

    from mistralai.client import Mistral

    async def run() -> None:
        async with Mistral() as client:
            if args.list:
                agents = await client.audio.agents.list_async()
                page = getattr(agents, "result", agents)
                items = page if isinstance(page, list) else (getattr(page, "data", None) or [])
                for a in items:
                    print(f"{a.id}  {a.name}  v{getattr(a, 'version', '?')}")
                return
            from mistralai.extra.voice_agents import DefaultAudioInterface

            session = await client.audio.sessions.init(
                agent_id=args.agent,
                audio_interface=DefaultAudioInterface(),
            )
            session.on("connected", lambda e: print(f"[session {e.session_id}] verbunden — sprich jetzt."))
            session.on("transcript", lambda e: print(f"{e.role}: {e.content}"))
            session.on("error", lambda e: print("[error]", e.model_dump_json()[:300]))
            print("Verbinde … (Mikrofon/Lautsprecher via PortAudio; Strg+C beendet)")
            async with session:
                await session.wait()

    asyncio.run(run())


if __name__ == "__main__":
    main()
