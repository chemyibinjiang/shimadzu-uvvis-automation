"""Explicit recovery of idle reservations; never sends instrument commands."""
import json
import time
from datetime import datetime, timezone
from contextlib import ExitStack

from . import instrument_lock as lease
from .access_queue import _same, _view, promote, WAIT_TTL_SECONDS
from .client import MODE_FILE_NAMES
from .locking import InterProcessFileLock


def unlock_idle(controller, *, student_id, session_id, expected_version, confirmed):
    if confirmed is not True or not student_id or not session_id:
        raise ValueError('请先确认现场无人使用仪器。')
    path = lease._lock_path()
    # Same controller and protocol locks as acquisition. Do not steal a busy lock.
    with controller._lock(), ExitStack() as stack:
        commands = controller.settings.command_dir
        for mode, (command, _) in sorted(MODE_FILE_NAMES.items()):
            for suffix in ('workflow.lock', 'lock'):
                stack.enter_context(InterProcessFileLock(
                    commands / f'.shimadzu_uvvis_{mode}.{suffix}', timeout=0.2))
            if (commands / command).exists() or (commands / f'.shimadzu_uvvis_{mode}.recovery.json').exists():
                raise RuntimeError('存在未完成或结果未确认的仪器命令，不能解锁。')
        with lease._file_mutex(path):
            if not path.exists():
                return _view({'state': 'FREE', 'queue': []}, student_id, session_id)
            record = json.loads(path.read_text(encoding='utf-8'))
            if int(record.get('version') or 0) != expected_version:
                raise RuntimeError('仪器占用已变化，请刷新后重新确认。')
            now = time.time()
            queue = [q for q in record.get('queue', [])
                     if now - float(q.get('last_seen_at') or 0) <= WAIT_TTL_SECONDS]
            if any(not _same(q, student_id, session_id) for q in queue):
                raise RuntimeError('还有其他人在排队，不能解除占用。')
            if controller.active_batch_path.exists():
                active = json.loads(controller.active_batch_path.read_text(encoding='utf-8'))
                if active.get('state') in {'WAITING_FOR_BLANK', 'WAITING_FOR_SAMPLE'}:
                    batch_id = record.get('batch_id')
                    if not batch_id or active.get('batch_id') != batch_id:
                        raise RuntimeError('等待批次与占用记录不一致，不能解锁。')
                    manifest = controller._read_json(controller._manifest_path(batch_id))
                    if (manifest.get('state') != active.get('state')
                            or manifest.get('batch_id') != batch_id
                            or manifest.get('session_id') != record.get('session_id')
                            or record.get('batch_state') != active.get('state')):
                        raise RuntimeError('等待批次状态不一致，不能解锁。')
                    # Already holding controller, protocol and lease locks. Finish
                    # only an idle human-waiting batch, preserving all results.
                    controller._require_active(manifest)
                    stamp = datetime.now(timezone.utc).isoformat()
                    manifest.update(state='ABORTED', aborted_at_utc=stamp,
                                    abort_reason='operator_confirmed_idle_unlock')
                    manifest.setdefault('events', []).append(dict(type='batch_aborted',
                        reason='operator_confirmed_idle_unlock', at_utc=stamp))
                    controller._write_manifest(manifest)
                    controller._clear_active(batch_id)
                    record['batch_state'] = 'ABORTED'
                    active = {'state': 'ABORTED'}
                if active.get('state') not in {'COMPLETED', 'ABORTED'}:
                    raise RuntimeError('存在尚未结束的测量批次，不能解锁；请先恢复或结束该批次。')
            if record.get('state', 'FREE') == 'FREE':
                return _view(record, student_id, session_id)
            if record.get('batch_id'):
                saved_completed = record.get('batch_state') == 'COMPLETED' and record.get('results_persisted')
                verified_aborted = False
                if record.get('batch_state') == 'ABORTED':
                    # A cancelled batch cannot ever become COMPLETED. Verify the
                    # authoritative manifest rather than trusting the lease flag.
                    # Keep the manifest and any partial results untouched.
                    try:
                        manifest = controller._read_json(controller._manifest_path(record['batch_id']))
                    except (OSError, ValueError, RuntimeError) as exc:
                        raise RuntimeError('无法核实已取消批次的记录，暂不能解锁。') from exc
                    verified_aborted = (
                        manifest.get('state') == 'ABORTED'
                        and manifest.get('batch_id') == record['batch_id']
                        and manifest.get('session_id') == record.get('session_id')
                        and bool(manifest.get('aborted_at_utc'))
                    )
                if not (saved_completed or verified_aborted):
                    raise RuntimeError('原批次尚未完成保存或确认取消，不能解除占用。')
            if not record.get('batch_id') and record.get('batch_state'):
                raise RuntimeError('批次状态不明确，不能解锁。')
            record['last_manual_unlock'] = dict(
                previous_session_id=record.get('session_id'), batch_id=record.get('batch_id'),
                requested_by_session=session_id, at=now, reason='operator_confirmed_idle')
            record.update(state='FREE', student_id='', session_id='', device_id='', owner_label='',
                batch_id='', batch_state='', mode='', phase='', results_persisted=False,
                instrument_job_id='', lease_id='', fencing_token='', lease_token='',
                required_step_ids=[], completed_step_ids=[], current_step_id='', remaining_step_ids=[],
                released_at=now, last_seen_at=now, version=expected_version + 1, queue=queue)
            promote(record, now)  # Preserve the requesting student's place, never bypass another waiter.
            lease._write(path, record)
            return _view(record, student_id, session_id)
