"""iPhone-Kurzbefehl: die Jarvis-Anruf-Seite von Koprotokoll oeffnen.

Der Anrufmodus laeuft im Browser (Gespraechsseite /anruf.html): Sprechpausen werden
im Geraet erkannt, die Antwort kommt satzweise als Ton zurueck. Der Kurzbefehl ist
nur der Startknopf dafuer. Keine Zugangsdaten in der Datei: Der API-Schluessel wird
einmalig in der Seite selbst abgelegt (bleibt im Browser des Geraets).
"""

import argparse
import plistlib
import uuid
from pathlib import Path
from urllib.parse import urlsplit


def create_shortcut(call_url: str) -> dict:
    url = urlsplit(call_url)
    if url.scheme != 'https' or not url.hostname or url.username or url.password or url.fragment:
        raise ValueError('HTTPS-Adresse ohne Zugangsdaten oder Fragment angeben.')

    def action(identifier, parameters):
        return {'WFWorkflowActionIdentifier': 'is.workflow.actions.' + identifier,
                'WFWorkflowActionParameters': parameters}

    actions = [
        # Parameter heisst WFURL (wie bei downloadurl) — WFXMLink wird von iOS ignoriert
        # und liesse das URL-Feld der Aktion leer ("Keine URL angegeben").
        action('openurl', {'WFURL': {
            'WFSerializationType': 'WFTextTokenString',
            'Value': {'string': call_url},
        }}),
    ]
    return {
        'WFWorkflowClientVersion': '4110.0.1', 'WFWorkflowMinimumClientVersion': 900,
        'WFWorkflowMinimumClientVersionString': '900',
        'WFWorkflowName': 'Jarvis anrufen',
        'WFWorkflowIcon': {'WFWorkflowIconStartColor': 4282601983, 'WFWorkflowIconGlyphNumber': 61440},
        'WFWorkflowTypes': [], 'WFWorkflowInputContentItemClasses': [],
        'WFWorkflowActions': actions,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--call-url', required=True,
                        help='z. B. https://mac.example.ts.net:8444/anruf.html')
    parser.add_argument('--output', default='Jarvis-anrufen.shortcut')
    args = parser.parse_args()
    Path(args.output).write_bytes(plistlib.dumps(create_shortcut(args.call_url)))
    print(args.output)


if __name__ == '__main__':
    main()
