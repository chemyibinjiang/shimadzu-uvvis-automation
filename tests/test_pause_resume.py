"""Real controller + simulated protocol; all state and results in temporary dirs."""
import copy
import json
import pytest
import test_batch_workflow as helpers
from test_batch_workflow import FakeSpectrumClient, FakeRuntimeManager
from shimadzu_uvvis.batch_workflow import SpectrumBatchController
from shimadzu_uvvis.configuration import load_settings
from shimadzu_uvvis import instrument_lock as lease
from shimadzu_uvvis.access_queue import request_access, cancel_wait
from shimadzu_uvvis.pause import transition


@pytest.fixture(params=['spectrum', 'photometric', 'time_course'])
def rig(tmp_path, monkeypatch, request):
    monkeypatch.setenv('AI_TUTOR_DATA_ROOT', str(tmp_path))
    monkeypatch.setenv('SHIMADZU_UVVIS_INSTRUMENT_ID', 'test')
    helper = helpers.SpectrumBatchControllerTests()
    config, _ = helper._fixture(tmp_path)
    fake = FakeSpectrumClient(tmp_path/'export')
    settings = load_settings(config)
    c = SpectrumBatchController(settings, client_factory=lambda: fake,
        runtime_manager_factory=lambda: FakeRuntimeManager(tmp_path/'control'))
    owner = helper._owner()
    if request.param == 'time_course':
        from shimadzu_uvvis.mcp_server import build_uvvis_sample_batch_plan
        plan=build_uvvis_sample_batch_plan(settings,batch_id='pause_test',mode='time_course',
            samples=[{'sample_name':'sample A','sample_id':'sample_a'},
                     {'sample_name':'sample B','sample_id':'sample_b'}],
            reference_name='blank',wavelength_nm=400,interval_seconds=60,duration_seconds=2040,**owner)
    else:
        plan=helper._plan(config,'pause_test',owned=True,mode=request.param)
    c.start(plan, execution_confirmed=True)
    def claim():
        return request_access(student_id=owner['student_id'],session_id=owner['session_id'],
            required_step_ids=['measurement'], current_step_id='measurement')
    def credentials():
        r=lease._read(lease._lock_path())
        return {**{k:r[k] for k in ('instrument_job_id','lease_id','fencing_token')},
            'request_id':'test', 'idempotency_key':'test'}
    claim()
    r=lease._read(lease._lock_path());r.update(batch_id='pause_test',batch_state='WAITING_FOR_BLANK')
    lease._write(lease._lock_path(),r)
    def manifest(): return c._read_json(c._manifest_path('pause_test'))
    def act(action, **kw):
        return transition(c, action=action, batch_id='pause_test', **owner,
            expected_updated_at=kw.pop('expected_updated_at', manifest()['updated_at_utc']),
            confirmed=True, **{**credentials(), **kw})
    return c,fake,owner,claim,manifest,act


def test_partial_resume_keeps_files_and_never_repeats_first_sample(rig):
    c,f,owner,claim,m,act=rig
    c.correct_baseline('pause_test',blank_loaded_confirmed=True,**owner)
    c.measure_next('pause_test',sample_id='001_sample_a',sample_loaded_confirmed=True,**owner)
    first=copy.deepcopy(m()['samples'][0])
    files={str(p):p.read_bytes() for p in c._manifest_path('pause_test').parent.rglob('*')
        if p.is_file() and p.name!='batch-manifest.json'}
    count=len(f.commands)
    paused=act('pause')
    assert paused['state']=='PAUSED' and paused['completed_sample_count']==1
    assert lease._read(lease._lock_path())['state']=='FREE'
    assert not c.active_batch_path.exists()
    assert act('pause')['state']=='PAUSED'  # lost response is harmless
    claim()
    assert act('resume')['state']=='WAITING_FOR_BLANK'
    assert len(f.commands)==count  # neither pause nor resume sends commands
    assert m()['samples'][0]==first and m()['next_sample_index']==1
    from pathlib import Path
    assert all(Path(p).read_bytes()==data for p,data in files.items())
    with pytest.raises(Exception):
        c.measure_next('pause_test',sample_id='002_sample_b',sample_loaded_confirmed=True,**owner)
    c.correct_baseline('pause_test',blank_loaded_confirmed=True,**owner)
    with pytest.raises(Exception):
        c.measure_next('pause_test',sample_id='001_sample_a',sample_loaded_confirmed=True,**owner)
    result=c.measure_next('pause_test',sample_id='002_sample_b',sample_loaded_confirmed=True,**owner)
    assert result['state']=='COMPLETED'
    assert m()['samples'][0]==first
    assert len([x for x in f.commands if x[0] in (111,311,411)])==2


def test_queue_precedes_resuming_owner(rig):
    c,f,owner,claim,m,act=rig
    request_access(student_id='other',session_id='other')
    act('pause')
    assert lease._read(lease._lock_path())['session_id']=='other'
    assert not claim()['owned_by_current_session']
    with pytest.raises(Exception):act('resume')
    assert m()['state']=='PAUSED'
    cancel_wait(student_id='other',session_id='other')
    assert claim()['owned_by_current_session']
    assert act('resume')['state']=='WAITING_FOR_BLANK'


@pytest.mark.parametrize('fault',['running','pending','stale','tokens','partial_result','method_changed'])
def test_unsafe_pause_or_resume_never_changes_progress(rig,fault):
    c,f,owner,claim,m,act=rig
    kw={}
    action='pause'
    if fault=='running':
        v=m();v['state']='MEASURING';c._write_manifest(v)
    if fault=='pending':(c.settings.command_dir/'SPC_CMD.txt').write_text('pending')
    if fault=='stale':kw['expected_updated_at']='old'
    if fault=='tokens':kw['fencing_token']='stale'
    if fault=='partial_result':
        v=m();v['samples'][0]['completed_segments']=[{'unconfirmed':True}];c._write_manifest(v)
    if fault=='method_changed':
        act('pause');claim();action='resume'
        from pathlib import Path
        Path(m()['method_files'][0]).write_bytes(b'changed')
    before=c._manifest_path('pause_test').read_bytes()
    with pytest.raises(Exception):act(action,**kw)
    assert c._manifest_path('pause_test').read_bytes()==before


def test_resume_after_process_reconstruction_and_lease_write_failure(rig,monkeypatch):
    c,f,owner,claim,m,act=rig
    write=lease._write
    def fail(*a,**k):raise OSError('simulated disk failure')
    monkeypatch.setattr(lease,'_write',fail)
    with pytest.raises(OSError):act('pause')
    assert m()['state']=='PAUSED'
    monkeypatch.setattr(lease,'_write',write)
    act('pause')
    claim()
    # Fresh controller reads durable state; no reliance on in-memory progress.
    fresh=SpectrumBatchController(c.settings)
    r=lease._read(lease._lock_path())
    result=transition(fresh,action='resume',batch_id='pause_test',**owner,
        expected_updated_at=m()['updated_at_utc'],confirmed=True,
        **{k:r[k] for k in ('instrument_job_id','lease_id','fencing_token')},
        request_id='new',idempotency_key='new')
    assert result['state']=='WAITING_FOR_BLANK'


def test_other_mode_can_run_between_pause_and_resume(rig):
    c,f,owner,claim,m,act=rig
    original_mode=m()['mode']
    act('pause')
    helper=helpers.SpectrumBatchControllerTests()
    other_mode='photometric' if original_mode=='spectrum' else 'spectrum'
    plan=helper._plan(c.settings.config_path,'other_batch',owned=True,mode=other_mode)
    c.start(plan,execution_confirmed=True)
    c.correct_baseline('other_batch',blank_loaded_confirmed=True,**owner)
    for sample in ('001_sample_a','002_sample_b'):
        c.measure_next('other_batch',sample_id=sample,sample_loaded_confirmed=True,**owner)
    claim()
    act('resume')
    assert c._read_json(c.runtime_mode_path)['batch_id']=='other_batch'
    c.correct_baseline('pause_test',blank_loaded_confirmed=True,**owner)
    assert c._read_json(c.runtime_mode_path)['mode']==original_mode
    assert m()['next_sample_index']==0


def test_failure_after_resume_lease_binding_is_retryable(rig,monkeypatch):
    c,f,owner,claim,m,act=rig
    act('pause');claim()
    original=c._set_active
    def fail(*a):raise OSError('simulated interruption')
    monkeypatch.setattr(c,'_set_active',fail)
    with pytest.raises(OSError):act('resume')
    assert m()['state']=='PAUSED'
    monkeypatch.setattr(c,'_set_active',original)
    assert act('resume')['state']=='WAITING_FOR_BLANK'


def test_completed_prior_stages_survive_pause_and_final_auto_release(rig):
    c,f,owner,claim,m,act=rig
    r=lease._read(lease._lock_path())
    r.update(required_step_ids=['scan','measurement'],completed_step_ids=['scan'])
    lease._write(lease._lock_path(),r)
    act('pause');claim();act('resume')
    r=lease._read(lease._lock_path())
    assert r['completed_step_ids']==['scan']
    assert r['remaining_step_ids']==['measurement']
    c.correct_baseline('pause_test',blank_loaded_confirmed=True,**owner)
    for sample in ('001_sample_a','002_sample_b'):
        c.measure_next('pause_test',sample_id=sample,sample_loaded_confirmed=True,**owner)
    args={**{k:r[k] for k in ('student_id','session_id','batch_id','instrument_job_id','lease_id','fencing_token')},
        'request_id':'completed','idempotency_key':'completed'}
    lease.update_lease_state(**args,batch_state='COMPLETED',mode=m()['mode'])
    lease.mark_results_persisted(**args,completed_step_id='measurement')
    assert lease.release_lease(**args)['state']=='FREE'
