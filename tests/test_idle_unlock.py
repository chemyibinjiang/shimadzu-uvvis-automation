import json
import time
from types import SimpleNamespace

import pytest

from shimadzu_uvvis import instrument_lock as lease
from shimadzu_uvvis.locking import InterProcessFileLock
from shimadzu_uvvis.unlock import unlock_idle


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    monkeypatch.setenv('AI_TUTOR_DATA_ROOT', str(tmp_path))
    monkeypatch.setenv('SHIMADZU_UVVIS_INSTRUMENT_ID', 'test')
    controller = SimpleNamespace(settings=SimpleNamespace(command_dir=tmp_path/'commands'),
        active_batch_path=tmp_path/'active.json',
        _lock=lambda: InterProcessFileLock(tmp_path/'controller.lock', timeout=.1))
    record = dict(state='HELD', session_id='old', student_id='old', phase='RESERVED',
                  version=7, batch_id='', batch_state='', lease_id='old-secret', queue=[])
    lease._write(lease._lock_path(), record)
    def run(**kw):
        return unlock_idle(controller, student_id='new', session_id='new',
                           expected_version=kw.get('version', 7), confirmed=kw.get('confirmed', True))
    return controller, record, run


def test_unbound_reservation_is_cleared_and_audited(scenario):
    _, _, run = scenario
    result = run()
    assert result['state'] == 'FREE'
    assert not result['lease_id']
    assert result['last_manual_unlock']['previous_session_id'] == 'old'


@pytest.mark.parametrize('kind', ['queue', 'running', 'pending_command', 'recovery', 'unsaved', 'revision', 'confirmation'])
def test_refuses_unsafe_unlock_without_changing_lease(scenario, kind):
    controller, record, run = scenario
    kwargs = {}
    if kind == 'queue': record['queue'] = [dict(student_id='other', session_id='other', last_seen_at=time.time())]
    if kind == 'running': controller.active_batch_path.write_text(json.dumps(dict(state='RUNNING')))
    if kind in {'pending_command', 'recovery'}:
        controller.settings.command_dir.mkdir()
        name = 'SPC_CMD.txt' if kind == 'pending_command' else '.shimadzu_uvvis_spectrum.recovery.json'
        (controller.settings.command_dir/name).write_text('{}')
    if kind == 'unsaved': record.update(batch_id='b', batch_state='COMPLETED', results_persisted=False)
    if kind == 'revision': kwargs['version'] = 6
    if kind == 'confirmation': kwargs['confirmed'] = False
    lease._write(lease._lock_path(), record)
    before = lease._lock_path().read_bytes()
    with pytest.raises((RuntimeError, ValueError)):
        run(**kwargs)
    assert lease._lock_path().read_bytes() == before


def test_current_waiter_keeps_place_with_new_fencing_token(scenario):
    _, record, run = scenario
    record['queue'] = [dict(student_id='new', session_id='new', last_seen_at=time.time())]
    lease._write(lease._lock_path(), record)
    result = run()
    assert result['owned_by_current_session']
    assert result['lease_id'] != 'old-secret'
    assert not result['queue']


def test_completed_saved_reservation_can_be_unlocked(scenario):
    _, record, run = scenario
    record.update(batch_id='b', batch_state='COMPLETED', results_persisted=True)
    lease._write(lease._lock_path(), record)
    assert run()['state'] == 'FREE'


def test_busy_controller_cannot_be_unlocked(scenario):
    controller, _, run = scenario
    with controller._lock(), pytest.raises(TimeoutError):
        run()


@pytest.mark.parametrize('variant', ['valid', 'running', 'wrong_batch', 'wrong_owner', 'missing_abort', 'missing_manifest'])
def test_aborted_batch_requires_manifest_and_preserves_results(scenario, tmp_path, variant):
    controller, record, run = scenario
    record.update(batch_id='cancelled-batch', batch_state='ABORTED', phase='ACTIVE', results_persisted=False)
    lease._write(lease._lock_path(), record)
    path = tmp_path/'batch-manifest.json'
    manifest = dict(batch_id='cancelled-batch', state='ABORTED', session_id='old',
                    aborted_at_utc='2026-11-09T00:00:00Z', results=[{'artifact': 'retained'}])
    if variant == 'running': manifest['state'] = 'RUNNING'
    if variant == 'wrong_batch': manifest['batch_id'] = 'another'
    if variant == 'wrong_owner': manifest['session_id'] = 'another'
    if variant == 'missing_abort': manifest.pop('aborted_at_utc')
    path.write_text(json.dumps(manifest))
    controller._manifest_path = lambda _: path
    controller._read_json = lambda p: json.loads(p.read_text())
    before = path.read_bytes()
    if variant == 'missing_manifest': path.unlink()
    lease_before = lease._lock_path().read_bytes()
    if variant == 'valid':
        assert run()['state'] == 'FREE'
    else:
        with pytest.raises(RuntimeError): run()
        assert lease._lock_path().read_bytes() == lease_before
    if path.exists(): assert path.read_bytes() == before

@pytest.mark.parametrize('state', ['WAITING_FOR_BLANK', 'WAITING_FOR_SAMPLE'])
@pytest.mark.parametrize('invalid', ['', 'owner', 'active_id', 'pending'])
def test_idle_waiting_batch_aborted_without_losing_results(scenario, tmp_path, state, invalid):
    c, record, run = scenario
    record.update(batch_id='b', batch_state=state)
    lease._write(lease._lock_path(), record)
    c.active_batch_path.write_text(json.dumps(dict(batch_id='other' if invalid=='active_id' else 'b', state=state)))
    p=tmp_path/'manifest.json'
    p.write_text(json.dumps(dict(batch_id='b',session_id='wrong' if invalid=='owner' else 'old',state=state,results=[{'retained':True}],events=[])))
    c._manifest_path=lambda _:p
    c._read_json=lambda p:json.loads(p.read_text())
    c._require_active=lambda m:None
    c._write_manifest=lambda m:p.write_text(json.dumps(m))
    c._clear_active=lambda _:c.active_batch_path.unlink()
    if invalid=='pending':
        c.settings.command_dir.mkdir()
        (c.settings.command_dir/'SPC_CMD.txt').write_text('pending')
    before=p.read_bytes()
    if invalid:
        with pytest.raises(RuntimeError):run()
        assert p.read_bytes()==before
    else:
        assert run()['state']=='FREE'
        m=json.loads(p.read_text())
        assert m['state']=='ABORTED' and m['results']==[{'retained':True}]
        assert not c.active_batch_path.exists()
