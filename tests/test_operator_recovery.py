import copy
import json
import tempfile
from pathlib import Path
import pytest
import test_batch_workflow as fixtures
from shimadzu_uvvis.batch_workflow import SpectrumBatchController, SpectrumBatchError
from shimadzu_uvvis.configuration import load_settings


@pytest.fixture
def batch():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        fixture = fixtures.SpectrumBatchControllerTests()
        config, _ = fixture._fixture(root)
        client = fixtures.FakeSpectrumClient(root / 'export')
        client.command_path = root / 'control' / 'command.txt'
        client.recovery_path = root / 'control' / 'recovery.json'
        controller = SpectrumBatchController(load_settings(config), client_factory=lambda: client,
            runtime_manager_factory=lambda: fixtures.FakeRuntimeManager(root / 'control'))
        owner = fixture._owner()
        controller.start(fixture._plan(config, 'recovery', owned=True, mode='photometric'), execution_confirmed=True)
        controller.correct_baseline('recovery', blank_loaded_confirmed=True, **owner)
        path = controller._manifest_path('recovery')
        yield controller, client, path, owner


def prepare(controller, path, owner, **kw):
    return controller.prepare_operator_recovery('recovery', recovery_confirmed=True,
        expected_updated_at=json.loads(path.read_text('utf-8'))['updated_at_utc'], **{**owner, **kw})


def failed(controller, path, kind='LabSolutionsCommandError'):
    manifest = json.loads(path.read_text('utf-8'))
    manifest['state'] = 'RECOVERY_REQUIRED'
    sample = manifest['samples'][manifest['next_sample_index']]
    sample['status'] = 'FAILED'
    manifest['last_error'] = {'type': kind, 'operation': 'measure:'+sample['sample_id'],
        'message': 'LabSolutions command 311 failed with Return=-3202: Measurement failed'}
    controller._write_manifest(manifest)
    controller._set_active(manifest)
    return manifest


def test_retry_preserves_completed_samples_and_requires_new_blank(batch):
    controller, client, path, owner = batch
    controller.measure_next('recovery', sample_id='001_sample_a', sample_loaded_confirmed=True, **owner)
    before = failed(controller, path)
    saved = copy.deepcopy(before['samples'][0])
    commands = list(client.commands)
    result = prepare(controller, path, owner)
    assert result['state'] == 'WAITING_FOR_BLANK'
    after = json.loads(path.read_text('utf-8'))
    assert after['samples'][0] == saved
    assert after['next_sample_index'] == 1
    assert client.commands == commands
    assert after['samples'][1]['paths']['raw_data_file'] != before['samples'][1]['paths']['raw_data_file']
    with pytest.raises(SpectrumBatchError):
        controller.measure_next('recovery', sample_id='002_sample_b', sample_loaded_confirmed=True, **owner)
    controller.correct_baseline('recovery', blank_loaded_confirmed=True, **owner)
    assert [n for n, _ in client.commands[len(commands):]][:2] == [300, 21]
    result = controller.measure_next('recovery', sample_id='002_sample_b', sample_loaded_confirmed=True, **owner)
    assert result['state'] == 'COMPLETED'


@pytest.mark.parametrize('blocker', ['unknown', 'raw', 'command', 'recovery', 'owner', 'stale'])
def test_recovery_never_discards_unknown_or_saved_results(batch, blocker):
    controller, client, path, owner = batch
    manifest = failed(controller, path, 'LabSolutionsTimeoutError' if blocker == 'unknown' else 'LabSolutionsCommandError')
    if blocker == 'raw': Path(manifest['samples'][0]['paths']['raw_data_file']).write_bytes(b'preserve')
    if blocker == 'command': client.command_path.write_text('Command=311')
    if blocker == 'recovery': client.recovery_path.write_text('{}')
    before = path.read_bytes()
    calls = list(client.commands)
    with pytest.raises(SpectrumBatchError):
        if blocker == 'stale':
            controller.prepare_operator_recovery('recovery', recovery_confirmed=True, expected_updated_at='old', **owner)
        else:
            prepare(controller, path, owner, **({'session_id':'other'} if blocker == 'owner' else {}))
    assert path.read_bytes() == before and client.commands == calls


def test_unsaved_baseline_preparation_is_saved_without_acquisition(batch, monkeypatch):
    controller, client, path, owner = batch
    prepare(controller, path, owner)
    original = client.send_command
    pending = [True]
    def send(command, **kw):
        if command == 320:
            client.commands.append((command, kw))
            client.data_file.write_bytes(b'EMPTY PREPARATION')
            return fixtures.Feedback(command=320, return_code=0, error='', fields={})
        if command == 321 and pending[0]:
            pending[0] = False
            client.commands.append((command, kw))
            raise fixtures.LabSolutionsCommandError(fixtures.Feedback(
                command=321, return_code=-1603, error='Unsaved', fields={}))
        return original(command, **kw)
    monkeypatch.setattr(client, 'send_command', send)
    count = len(client.commands)
    result = controller.correct_baseline('recovery', blank_loaded_confirmed=True, **owner)
    assert result['state'] == 'WAITING_FOR_SAMPLE'
    assert [c for c, _ in client.commands[count:]] == [300, 21, 321, 320, 321]


@pytest.mark.parametrize('valid', [True, False])
def test_recover_old_unsaved_preparation_requires_successful_blank(batch, valid, monkeypatch):
    controller, client, path, owner = batch
    original = client.send_command
    def send(command, **kw):
        if command == 320:
            client.commands.append((command, kw))
            client.data_file.write_bytes(b'EMPTY PREPARATION')
            return fixtures.Feedback(command=320, return_code=0, error='', fields={})
        return original(command, **kw)
    monkeypatch.setattr(client, 'send_command', send)
    manifest = json.loads(path.read_text('utf-8'))
    manifest['state'] = 'RECOVERY_REQUIRED'
    manifest['preparation']['status'] = 'OPEN'
    manifest['commands'].append({'phase':'baseline_correction','command':21,'return_code':0 if valid else -1001})
    manifest['last_error'] = {'type':'LabSolutionsCommandError','operation':'correct_baseline',
        'message':'LabSolutions command 321 failed with Return=-1603: Unsaved',
        'feedback':{'command':321,'return_code':-1603}}
    controller._write_manifest(manifest)
    controller._set_active(manifest)
    count = len(client.commands)
    if not valid:
        with pytest.raises(SpectrumBatchError): prepare(controller, path, owner)
        assert len(client.commands) == count
        return
    prepare(controller, path, owner)
    assert len(client.commands) == count
    result = controller.correct_baseline('recovery', blank_loaded_confirmed=True, **owner)
    assert result['state'] == 'WAITING_FOR_SAMPLE'
    assert [c for c, _ in client.commands[count:]] == [320, 321, 300, 21, 321]
