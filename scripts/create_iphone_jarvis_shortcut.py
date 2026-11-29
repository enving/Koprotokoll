"""Kombinierter iPhone-Kurzbefehl: Aufnahme -> Koprotokoll -> warten -> Audio-Antwort abspielen.

Damit laeuft Jarvis in einem normalen Gespraech ohne zweites Antippen. API-Schlüssel wird erst
beim Import abgefragt (nie in die Datei eingebettet). Abspielen ueber Quick Look (stabiler als
playaudio, das in aktuellen iOS-Versionen als unbekannte Aktion erscheint).
"""

import argparse
import plistlib
import uuid
from pathlib import Path
from urllib.parse import urlsplit


def create_shortcut(transcribe_endpoint: str, audio_endpoint: str, wait_seconds: int) -> dict:
    for ep in (transcribe_endpoint, audio_endpoint):
        url = urlsplit(ep)
        if url.scheme != 'https' or not url.hostname or url.username or url.password or url.fragment:
            raise ValueError('HTTPS-Adressen ohne Zugangsdaten oder Fragment angeben.')
    if not 1 <= wait_seconds <= 600:
        raise ValueError('wait-sekunden zwischen 1 und 600')

    def uid():
        return str(uuid.uuid4()).upper()

    key_id, audio_id, upload_id, reply_id, view_id = [uid() for _ in range(5)]
    # Long-Poll serverseitig: der Server haelt den GET bis zu wait_seconds offen und liefert
    # erst die waehrenddessen neu entstandene Audio-Antwort (oder 404 nach Timeout).
    audio_url = audio_endpoint + ('&' if '?' in audio_endpoint else '?') + f'wait={wait_seconds}'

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
    audio = {'WFSerializationType': 'WFTokenAttachmentParameterState',
             'Value': output(audio_id, 'Aufgenommenes Audio')}
    actions = [
        action('gettext', {'UUID': key_id, 'WFTextActionText': 'API-SCHLUESSEL-BEIM-IMPORT-EINTRAGEN'}),
        action('recordaudio', {'UUID': audio_id, 'WFRecordingStart': 'Immediately', 'WFRecordingEnd': 'On Tap'}),
        action('downloadurl', {'UUID': upload_id, 'WFURL': transcribe_endpoint, 'WFHTTPMethod': 'POST',
                              'WFHTTPHeaders': dictionary([field('Authorization', headers)]),
                              'WFHTTPBodyType': 'Form', 'WFFormValues': dictionary([
                                  field('file', audio, 5), field('language', text('de')),
                                  field('save_meeting', text('1')), field('num_speakers', text('1')),
                                  field('jarvis', text('1')),
                                  field('response_format', text('text'))])}),
        action('downloadurl', {'UUID': reply_id, 'WFURL': audio_url, 'WFHTTPMethod': 'GET',
                              'WFHTTPHeaders': dictionary([field('Authorization', headers)])}),
        # playsound = „Sound abspielen" (stabiler Identifier; playaudio/quicklook erscheinen
        # in aktuellen iOS-Versionen als „Unbekannte Aktion“).
        action('playsound', {'UUID': view_id, 'WFInput': output(reply_id, 'Inhalte von URL')}),
    ]
    return {
        'WFWorkflowClientVersion': '4110.0.1', 'WFWorkflowMinimumClientVersion': 900,
        'WFWorkflowMinimumClientVersionString': '900', 'WFWorkflowName': 'Jarvis (sprechen & anhoeren)',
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
    parser.add_argument('--transcribe-endpoint', required=True,
                        help='z. B. https://mac.example.ts.net:8444/v1/audio/transcriptions')
    parser.add_argument('--audio-endpoint', required=True,
                        help='z. B. https://mac.example.ts.net:8444/api/jarvis/audio/latest')
    parser.add_argument('--wait-seconds', type=int, default=60,
                        help='Long-Poll-Timeout serverseitig in Sekunden (Default 60; iOS bricht laengere Requests ab)')
    parser.add_argument('--output', default='Jarvis-sprechen-und-anhoeren.shortcut')
    args = parser.parse_args()
    Path(args.output).write_bytes(plistlib.dumps(
        create_shortcut(args.transcribe_endpoint, args.audio_endpoint, args.wait_seconds)))
    print(args.output)


if __name__ == '__main__':
    main()
