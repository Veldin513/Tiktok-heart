"""Exercise only the log hooks in a temporary project. No worker run or online calls."""
import json
import os
import subprocess
import sys

import pytest

from tests import ROOT
from yara_app.log_events import classify_log_line, display_worker_line, latest_worker_lines, log_worker_detail
from yara_app.run_results import SAVE_WARNINGS
from yara_app.runtime_paths import worker_detail_logger

STAMP = '20.12.2026 10:11:12'


@pytest.mark.parametrize(('transport', 'label'), [('http', 'HTTP'), ('websocket', 'WebSocket'), ('private-key', '')])
def test_server_ack_includes_only_known_transport_and_local_warning(tmp_path, monkeypatch, transport, label):
    monkeypatch.delenv('YARA_WORKER_CAPTURED', raising=False)
    path = tmp_path / 'detail.log'
    logger = worker_detail_logger(path)
    data = dict(confirmation='server_ack', target='demo', transport=transport,
                server_message_id='private-id', message='private-text', url='https://private-url')
    log_worker_detail(logger, '1234abcd', 'target_result', {**data, 'reason': 'private-reason'})
    log_worker_detail(logger, '1234abcd', 'target_result', {**data, 'reason': 'guard_write_failed'})
    regular, warning = path.read_text('utf8').splitlines()
    expected = 'Подтверждение получено от сервера TikTok' + (' · ' + label if label else '')
    assert regular.endswith(expected) and '[INFO]' in regular
    assert warning.endswith(expected + ' · ' + SAVE_WARNINGS['guard_write_failed']) and '[WARNING]' in warning
    assert 'private-' not in regular + warning


def test_unfinished_step_and_missing_total_are_not_hidden_by_another_attempt(journal):
    adapter, read = journal
    path = adapter.log_files('alpha')['worker_stdout']
    lines = [STAMP + ' [INFO] ' + body for body in [
        '[phase:target_open_chat] start target=first method=list run=1234abcd',
        '[phase:target_open_chat] start target=second method=profile run=1234abce',
        '[phase:target_open_chat] finish 12ms ok=True run=1234abce',
        '#1234abce · Готово · 1 с · принято 1 · пропусков 0 · ошибок 0',
        '[lifecycle] worker_finish status=idle duration_seconds=1 success=1 run=1234abce',
        '[lifecycle] worker_finish status=failed duration_seconds=2 failed=1 run=1234abcd',
    ]]
    path.write_text('\n'.join(lines), encoding='utf8')
    page = read('name=worker_stdout&profile_key=alpha&include_filters=1')
    assert [r['text'] for r in page['raw_lines']] == lines
    assert [r['raw_index'] for r in page['lines']] == [0, 2, 3, 5]
    assert 'first · Переход в чат из списка · начало этапа' in page['lines'][0]['text']
    assert 'second · Переход в чат из профиля · 12 мс' in page['lines'][1]['text']
    assert page['lines'][-1]['kind'] == 'error' and 'ошибок 1' in page['lines'][-1]['text']


def test_only_adjacent_identical_records_of_one_attempt_collapse_in_the_table(journal):
    adapter, read = journal
    path = adapter.log_files('alpha')['worker_stdout']
    finish = STAMP + ' [INFO] [phase:target_open_chat] finish 12ms ok=True target=demo run=1234abcd'
    retry = STAMP + ' [INFO] [phase:target_open_chat] start target=demo run=1234abcd'
    translated = STAMP + ' [INFO] #1234abcd · demo · Переход в чат · 12 мс'
    other = translated.replace('#1234abcd', '#1234abce')
    lines = [finish, finish, retry, finish, translated, other, other, 'unscoped', 'unscoped']
    path.write_text('\n'.join(lines), encoding='utf8')
    page = read('name=worker_stdout&profile_key=alpha&include_filters=1')
    assert [r['text'] for r in page['raw_lines']] == lines
    assert [r['raw_index'] for r in page['lines']] == [0, 3, 5, 7, 8]
    assert [r['text'] for r in page['lines']] == [translated, translated, other, 'unscoped', 'unscoped']


def test_legacy_step_does_not_inherit_recipient_across_process_start(journal):
    adapter, read = journal
    lines = [STAMP + ' [INFO] ' + body for body in [
        '[phase:target_open_chat] start target=first method=list',
        '#1234abcd · Старт процесса · PID 1 · профиль alpha',
        '[phase:target_open_chat] finish 12ms ok=True',
    ]]
    adapter.log_files('alpha')['worker_stdout'].write_text('\n'.join(lines), encoding='utf8')
    records = read('name=worker_stdout&profile_key=alpha')['lines']
    assert len(records) == 3 and 'first' in records[0]['text']
    assert records[-1]['text'].endswith('[INFO] Переход в чат · 12 мс')


@pytest.mark.parametrize('captured', [False, True])
def test_steps_written_once_without_payload_or_summary_copies(tmp_path, captured):
    (tmp_path / 'control').mkdir()
    (tmp_path / 'control/profiles.json').write_text('{"alpha":[]}', encoding='utf8')
    log_dir = tmp_path / 'profiles/alpha/logs'
    log_dir.mkdir(parents=True)
    technical = log_dir / 'tiktok_worker.out.log'
    code = """
import sys
sys.path.insert(0, sys.argv.pop(1))
def offline(event, args):
    if event in ('socket.connect', 'subprocess.Popen'):
        raise AssertionError('external call')
sys.addaudithook(offline)
from yara_app import tiktok_checker as worker
worker.RUN_ID = '1234abcd' * 4
worker.logger.info('summary only')
worker.log_lifecycle('worker_start', profile='alpha', pid=42, cookie='private-cookie')
worker.log_lifecycle('dispatch_start', profile='alpha', ready_targets=1, dry_run=True)
with worker.timed_phase('internet_check'):
    pass
try:
    with worker.timed_phase('target_open_chat', target='Test Name', method='list',
                            message='private-text', token='private-token', receipt_id='private-id'):
        raise RuntimeError('private-error')
except RuntimeError:
    pass
worker.log_lifecycle('worker_finish', profile='alpha', status='failed', reason='offline',
                     success=0, skipped=0, failed=1, duration_seconds=0.1)
"""
    env = {**os.environ, 'YARA_BASE_DIR': str(tmp_path), 'YARA_WORKER_CAPTURED': '1' if captured else '0',
           'TG_TOKEN': '', 'TG_CHAT_IDS': '', 'TG_DISABLE_NOTIFICATIONS': '1'}
    with technical.open('ab') as stream:
        result = subprocess.run(
            [sys.executable, '-I', '-B', '-X', 'utf8', '-u', '-c', code,
             str(ROOT), 'alpha'],
            env=env, cwd=tmp_path, timeout=10, stdout=stream if captured else subprocess.PIPE,
            stderr=subprocess.PIPE, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    assert result.returncode == 0, result.stderr.decode('utf8', errors='replace')
    lines = technical.read_text('utf8').splitlines()
    assert len(lines) == 7
    assert all(line.endswith(' run=1234abcd') and 'private-' not in line for line in lines)
    assert '[lifecycle] worker_start profile=alpha pid=42 ' in lines[0]
    assert '[lifecycle] dispatch_start profile=alpha ready_targets=1 dry_run=True ' in lines[1]
    assert '[phase:internet_check] start ' in lines[2]
    assert '[phase:internet_check] finish ' in lines[3] and 'ms ok=True ' in lines[3]
    assert '[phase:target_open_chat] start target=Test Name method=list ' in lines[4]
    assert 'ms ok=False target=Test Name method=list ' in lines[5]
    assert '[lifecycle] worker_finish profile=alpha status=failed reason=offline ' in lines[6]
    visible = list(filter(None, map(display_worker_line, lines)))
    assert len(visible) == 4 and all('#1234abcd · ' in line for line in visible)
    assert '[WARNING] #1234abcd · Test Name · Переход в чат из списка · ' in visible[-1]
    assert visible[-1].endswith('мс · этап прерван')
    assert 'summary only' not in '\n'.join(lines)
    summary, = (log_dir / 'tiktok_bot.log').read_text('utf8').splitlines()
    assert summary.endswith('summary only')
    history = log_dir.parent / 'artifacts/run_history.jsonl'
    assert [json.loads(line)['event'] for line in history.read_text('utf8').splitlines()] == [
        'lifecycle', 'lifecycle', 'phase_timing', 'phase_timing', 'lifecycle']


def test_archived_and_translated_lines_keep_their_own_run_boundary():
    old = STAMP + ' [INFO] [lifecycle] worker_start profile=old name pid=234'
    current = STAMP + ' [INFO] #a1b2c3d4 · Старт процесса · PID 456 · профиль main'
    raw = old + ' run=abcde123'
    assert display_worker_line(old) == STAMP + ' [INFO] Старт процесса · PID 234 · профиль old name'
    assert display_worker_line(current) == current
    assert display_worker_line(STAMP + ' [INFO] [phase:target_open_chat] start target=user') is None
    assert display_worker_line(STAMP + ' [INFO] [phase:target_open_chat] finish 5.3ms ok=True') == (
        STAMP + ' [INFO] Переход в чат · 5.3 мс')
    assert display_worker_line('Traceback (most recent call last):') == 'Traceback (most recent call last):'
    for boundary in (old, current, raw, display_worker_line(old), display_worker_line(raw)):
        assert latest_worker_lines(['old error', boundary, 'next']) == [boundary, 'next']


@pytest.mark.parametrize(('stage', 'expected'), [
    ('worker_failed_offline', 'Нет соединения'), ('worker_failed_auth', 'подтвердить вход'),
    ('worker_skip_paused', 'общая пауза'), ('worker_skip_all_cooldown', 'интервал отправки'),
    ('worker_finish', 'успешно 2 · пропусков 1 · ошибок 0'),
])
def test_archived_reasons_are_only_suppressed_when_a_separate_result_exists(stage, expected):
    line = (f'{STAMP} [INFO] [lifecycle] {stage} profile=Имя профиля success=2 skipped=1 failed=0 '
            'duration_seconds=12.4 message=private-text')
    old = display_worker_line(line)
    assert expected in old and 'принято' not in old and 'private-' not in old
    assert display_worker_line(line + ' run=abcde123') is None


def test_unrecognized_old_stage_does_not_expose_payload():
    line = STAMP + ' [INFO] [lifecycle] unknown_event token=private-key message=private-text'
    assert display_worker_line(line) == STAMP + ' [INFO] Служебное событие процесса'


def test_archived_skip_with_zero_successes_does_not_count_as_success():
    line = STAMP + ' [INFO] [lifecycle] worker_finish status=skipped success=0 skipped=1 failed=0 duration_seconds=1'
    assert classify_log_line(display_worker_line(line)) == 'info'


def test_technical_step_filters_private_fields_before_writing(tmp_path, monkeypatch):
    monkeypatch.delenv('YARA_WORKER_CAPTURED', raising=False)
    path = tmp_path / 'tiktok_worker.out.log'
    detail = worker_detail_logger(path)
    log_worker_detail(detail, 'ab123456' * 4, 'phase_timing', {
        'phase': 'target_open_chat', 'elapsed_ms': 12, 'ok': False,
        'target': 'Example\nsessionid=private-secret', 'method': 'private-method',
        'error': 'private-error', 'message': 'private-text', 'password': 'private-password',
    })
    log_worker_detail(detail, 'ab123456' * 4, 'lifecycle', {
        'stage': 'worker_start', 'profile': '12345678:' + 'private-token' * 3, 'pid': 42,
    })
    raw = path.read_text('utf8')
    assert len(raw.splitlines()) == 2 and 'private-' not in raw
    assert raw.count(' run=ab123456') == 2
