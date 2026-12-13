"""Der Anruf-Kurzbefehl öffnet nur die Seite — ohne Zugangsdaten in der Datei."""
import importlib.util
from pathlib import Path
import plistlib

import pytest

spec = importlib.util.spec_from_file_location('iphone_call_shortcut',
                                              Path(__file__).parents[1] / 'scripts/create_iphone_call_shortcut.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


@pytest.mark.parametrize('endpoint', ['http://example.com/anruf.html',
                                     'https://user:password@example.com/anruf.html',
                                     'https://example.com/anruf.html#key=geheim',
                                     'keine-url'])
def test_kurzbefehl_lehnt_unsichere_adressen_ab(endpoint):
    with pytest.raises(ValueError):
        module.create_shortcut(endpoint)


def test_kurzbefehl_oeffnet_die_anrufseite_ohne_schluessel():
    workflow = plistlib.loads(plistlib.dumps(
        module.create_shortcut('https://mac.example.ts.net:8444/anruf.html')))
    assert workflow['WFWorkflowName'] == 'Jarvis anrufen'
    actions = workflow['WFWorkflowActions']
    assert len(actions) == 1
    assert actions[0]['WFWorkflowActionIdentifier'] == 'is.workflow.actions.openurl'
    # iOS bildet nur WFURL auf das URL-Feld ab (nicht WFXMLink — sonst "Keine URL angegeben").
    link = actions[0]['WFWorkflowActionParameters']['WFURL']
    assert link['WFSerializationType'] == 'WFTextTokenString'
    assert link['Value']['string'] == 'https://mac.example.ts.net:8444/anruf.html'
    # Kein Schlüssel und keine Aufnahmeaktion: alles Empfindliche bleibt in der Seite.
    assert 'kp_' not in plistlib.dumps(workflow).decode()
    assert not any('recordaudio' in a['WFWorkflowActionIdentifier'] or 'dictate' in a['WFWorkflowActionIdentifier']
                  for a in actions)
