"""Durable, owner-scoped suspension. No hardware commands are sent here."""
import copy
import time
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

from . import instrument_lock as lease
from .access_queue import promote
from .client import MODE_FILE_NAMES
from .locking import InterProcessFileLock
from .batch_workflow import write_json_atomic


def transition(controller, *, action, batch_id, student_id, session_id,
               experiment_name, expected_updated_at, confirmed=False, **credentials):
    if action not in {'pause', 'resume'} or confirmed is not True:
        raise RuntimeError('请明确确认暂停或继续测量。')
    with controller._lock(), ExitStack() as stack:
        for mode, (command, _) in sorted(MODE_FILE_NAMES.items()):
            for suffix in ('workflow.lock', 'lock'):
                stack.enter_context(InterProcessFileLock(
                    controller.settings.command_dir / f'.shimadzu_uvvis_{mode}.{suffix}', timeout=.2))
            if ((controller.settings.command_dir / command).exists() or
                    (controller.settings.command_dir / f'.shimadzu_uvvis_{mode}.recovery.json').exists()):
                raise RuntimeError('仪器命令仍在处理或结果不明确，请先核对，不能暂停或继续。')
        m = controller._read_json(controller._manifest_path(batch_id))
        controller._validate_batch_owner(m, student_id=student_id,
            session_id=session_id, experiment_name=experiment_name)
        path = lease._lock_path()
        with lease._file_mutex(path):
            r = lease._read(path)
            # A repeated pause after a lost response must not release the next owner.
            if action == 'pause' and (m.get('state') == 'PAUSED' or m.get('between_stage_paused')) and r.get('batch_id') != batch_id:
                return controller._status(m)
            lease._validate_owner_and_tokens(r, student_id=student_id, session_id=session_id,
                batch_id=batch_id if action == 'pause' else '', **credentials)
            if action == 'resume' and r.get('batch_id') not in {'', batch_id}:
                raise RuntimeError('请先完成当前占用的另一个批次。')
            if not expected_updated_at or m.get('updated_at_utc') != expected_updated_at:
                raise RuntimeError('批次状态已变化，请刷新。')
            if m.get('pending_remeasurement'):
                raise RuntimeError('已有重测结果待确认。')
            samples = m.get('samples', [])
            index = int(m.get('next_sample_index', 0))
            between = m.get('state') == 'COMPLETED'
            if not (0 <= index < len(samples) or (between and index == len(samples) and bool(samples))) or any(s.get('status') != 'COMPLETED' for s in samples[:index]):
                raise RuntimeError('已测样品进度不完整，不能继续。')
            for s in samples[index:]:
                if s.get('status') != 'PENDING' or s.get('result') or s.get('completed_segments'):
                    raise RuntimeError('未测样品存在结果证据，请先核对，不能重复测量。')
                paths = s.get('paths', {})
                artifacts = [paths.get(k) for k in ('raw_data_file', 'result_json_file', 'merged_csv_file')]
                artifacts += paths.get('raw_data_files', [])
                if any(p and Path(p).exists() for p in artifacts):
                    raise RuntimeError('未测样品已有文件，请先核对。')
            stamp = datetime.now(timezone.utc).isoformat()
            if action == 'pause':
                if m.get('state') not in {'WAITING_FOR_BLANK', 'WAITING_FOR_SAMPLE', 'PAUSED', 'COMPLETED'}:
                    raise RuntimeError('只能在等待空白或样品时暂停。')
                if m.get('state') != 'PAUSED':
                    if not between:
                        controller._require_active(m)
                    elif controller.active_batch_path.exists():
                        active = controller._read_json(controller.active_batch_path)
                        if active.get('batch_id') != batch_id:
                            raise RuntimeError('另一批次已开始，不能暂停旧阶段。')
                    m['paused_reservation_scope'] = {k:copy.deepcopy(r.get(k)) for k in
                        ('required_step_ids', 'completed_step_ids', 'current_step_id')}
                    m.setdefault('pause_history', []).append(dict(at_utc=stamp,
                        previous_state=m['state'], baseline=copy.deepcopy(m.get('baseline'))))
                    if between:
                        m['between_stage_paused'] = True
                    else:
                        m['state'] = 'PAUSED'
                    m.setdefault('events', []).append(dict(type='batch_paused', at_utc=stamp))
                controller._write_manifest(m)
                controller._clear_active(batch_id)
                r.update(state='FREE', student_id='', session_id='', device_id='', owner_label='',
                    batch_id='', batch_state='', mode='', phase='', results_persisted=False,
                    instrument_job_id='', lease_id='', fencing_token='', lease_token='',
                    required_step_ids=[], completed_step_ids=[], current_step_id='', remaining_step_ids=[],
                    released_at=time.time(), version=int(r.get('version', 0))+1)
                r['last_pause'] = dict(batch_id=batch_id, session_id=session_id, at_utc=stamp)
                promote(r)
                lease._write(path, r)
            else:
                if m.get('state') != 'PAUSED' and not m.get('between_stage_paused'):
                    raise RuntimeError('当前批次不是暂停状态，请刷新。')
                if controller.active_batch_path.exists():
                    active = controller._read_json(controller.active_batch_path)
                    if active.get('batch_id') != batch_id:
                        raise RuntimeError('另一批次仍在运行，不能恢复。')
                if between:
                    # Completed measurements stay terminal; never reopen or rescan them.
                    m['between_stage_paused'] = False
                    m['between_stage_resumed'] = True
                    m.setdefault('events', []).append(dict(type='between_stage_resumed', at_utc=stamp))
                    scope = m.get('paused_reservation_scope') or {}
                    for key in ('required_step_ids', 'completed_step_ids'):
                        r[key] = list(dict.fromkeys([*(r.get(key) or []), *(scope.get(key) or [])]))
                    r['remaining_step_ids'] = [s for s in r['required_step_ids'] if s not in r['completed_step_ids']]
                    r.update(batch_id=batch_id, batch_state='COMPLETED', phase='ACTIVE', results_persisted=True)
                    lease._write(path, r)
                    m['updated_at_utc'] = stamp
                    write_json_atomic(controller._manifest_path_for_record(m), m)
                    return controller._status(m)
                controller._validate_methods(m)
                # Release permits another user/method/runtime to change the baseline.
                # Reload this exact saved method and require a fresh confirmed blank.
                m['baseline'] = dict(policy='new', status='PENDING')
                m['preparation'] = dict(status='RELOAD_REQUIRED')
                m['state'] = 'WAITING_FOR_BLANK'
                m['resume_requires_runtime_prepare'] = True
                m.setdefault('events', []).append(dict(type='batch_resumed', at_utc=stamp,
                    next_sample_index=index, baseline_reason='instrument_released'))
                r.update(batch_id=batch_id, batch_state='WAITING_FOR_BLANK', mode=m['mode'],
                    phase='ACTIVE', results_persisted=False)
                scope = m.get('paused_reservation_scope') or {}
                for key in ('required_step_ids', 'completed_step_ids'):
                    r[key] = list(dict.fromkeys([*(r.get(key) or []), *(scope.get(key) or [])]))
                r['current_step_id'] = scope.get('current_step_id') or r.get('current_step_id', '')
                r['remaining_step_ids'] = [s for s in r['required_step_ids'] if s not in r['completed_step_ids']]
                # Bind the new fencing tokens first; a failed write leaves a retryable
                # PAUSED manifest, never a free running batch.
                lease._write(path, r)
                controller._set_active(m)
                # Do not claim this mode is already loaded. Another user's
                # completed mode may still be open; the confirmed blank action
                # performs the existing guarded mode switch before reloading.
                m['updated_at_utc'] = stamp
                write_json_atomic(controller._manifest_path_for_record(m), m)
            return controller._status(m)
