"""iPhone-Kurzbefehl für die Assistent-Antwort erzeugen, ohne Zugangsdaten einzubetten."""

import argparse
import plistlib
import uuid
from pathlib import Path
from urllib.parse import urlsplit


def create_shortcut(endpoint: str) -> dict:
    """Neueste Audio-Antwort per GET laden und abspielen; API-Schlüssel erst beim Import abfragen."""
    url = urlsplit(endpoint)
    if url.scheme != 'https' or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValueError('Eine HTTPS-Adresse ohne Zugangsdaten, Suchparameter oder Fragment angeben.')

    def uid():
        return str(uuid.uuid4()).upper()

    key_id, dl_id = uid(), uid()

    def text(value):
        return {'WFSerializationType': 'WFTextTokenString', 'Value': {'string': value}}

    def output(identifier, name):
        return {'WFSerializationType': 'WFTextTokenAttachment',
                'Value': {'Type': 'ActionOutput', 'OutputUUID': identifier, 'OutputName': name}}

    def field(name, value, kind=0):
        return {'WFKey': text(name), 'WFItemType': kind, 'WFValue': value}

    def dictionary(items):
        return {'WFSerializationType': 'WFDictionaryFieldValue',
                'Value': {'WFDictionaryFieldValueItems': items}}

    def action(identifier, parameters):
        return {'WFWorkflowActionIdentifier': 'is.workflow.actions.' + identifier,
                'WFWorkflowActionParameters': parameters}

    headers = text('Bearer \ufffc')
    headers['Value']['attachmentsByRange'] = {'{7, 1}': output(key_id, 'Text')['Value']}
    actions = [
        action('gettext', {'UUID': key_id, 'WFTextActionText': 'API-SCHLUESSEL-BEIM-IMPORT-EINTRAGEN'}),
        action('downloadurl', {'UUID': dl_id, 'WFURL': endpoint, 'WFHTTPMethod': 'GET',
                              'WFHTTPHeaders': dictionary([field('Authorization', headers)])}),
        # Quick Look statt playaudio: playaudio erscheint in aktuellen iOS-Versionen als
        # „Unbekannte Aktion“; Quick Look spielt Medien (auch mp3) stabil ab.
        action('quicklook', {'UUID': dl_id + 'QL', 'WFInput': output(dl_id, 'Inhalte von URL')}),
    ]
    return {
        'WFWorkflowClientVersion': '4110.0.1', 'WFWorkflowMinimumClientVersion': 900,
        'WFWorkflowMinimumClientVersionString': '900', 'WFWorkflowName': 'Jarvis-Antwort abspielen',
        'WFWorkflowIcon': {'WFWorkflowIconStartColor': 4282601983, 'WFWorkflowIconGlyphNumber': 61440},
        'WFWorkflowTypes': [], 'WFWorkflowInputContentItemClasses': [],
        'WFWorkflowActions': actions,
        'WFWorkflowImportQuestions': [{'Category': 'Parameter', 'ActionIndex': 0,
                                       'ParameterKey': 'WFTextActionText',
                                       'Text': 'API-Schlüssel aus Koprotokoll eintragen. Er bleibt in deinem Kurzbefehl.',
                                       'DefaultValue': ''}],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--endpoint', required=True,
                        help='z. B. https://mac.example.ts.net:8444/api/jarvis/audio/latest')
    parser.add_argument('--output', default='Jarvis-Antwort-abspielen.shortcut')
    args = parser.parse_args()
    Path(args.output).write_bytes(plistlib.dumps(create_shortcut(args.endpoint)))
    print(args.output)


if __name__ == '__main__':
    main()
