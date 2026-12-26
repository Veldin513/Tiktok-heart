"""Use only synthetic queue and scheduler records, never live profiles."""
from types import SimpleNamespace

import pytest

from scripts.start_worker_once import schedule_recorder
from yara_app.desktop_diagnostics import summarize_log
from yara_app.journal_feed import _file_event
from yara_app.journal_reader import read_journal
from yara_app.journal_writer import append_event
from yara_app.log_events import classify_log_line, display_worker_line


def _read(path, **filters):
    adapter = SimpleNamespace(common_log_files=lambda: {path.stem: path})
    params = {'name': [path.stem], 'include_filters': ['1']}
    return read_journal(adapter, {**params, **{k: [v] for k, v in filters.items()}}, 100)


def test_queue_profile_keys_are_searchable_without_becoming_outcomes(tmp_path):
    path = tmp_path / 'worker_queue.log'
    for msg in (
        'Профиль error добавлен в очередь. Место 1.',
        'Отменено заявок для профиля success: 1.',
        'Заявка профиля login-409 возвращена после входа. Место 1.',
        'Начат запуск профиля warning из очереди.',
        'Завершён запуск профиля successful. Итог сохранён.',
    ):
        append_event(path, msg)
    append_event(path, 'Запуск профиля critical отменён. Изменились права в Telegram.', 'WARNING')
    append_event(path, 'Профиль warning. Процесс завершился без сохранённого итога.', 'WARNING')
    append_event(path, 'Не удалось запустить профиль success. Проверьте настройки и вход.', 'ERROR')
    page = _read(path)
    assert page['counts'] == {'all': 8, 'important': 3, 'errors': 1, 'warnings': 2, 'success': 0}
    for row in page['lines']:
        assert _file_event(row['text'], 'worker_queue', '')['kind'] == row['kind']
    summary = summarize_log(path.read_text('utf-8').splitlines())
    assert (summary['errors'], summary['warnings'], summary['successes']) == (1, 2, 0)
    assert 'права в Telegram' in _read(path, filter='warnings', search='critical')['lines'][0]['text']
    assert _read(path, search='login-409')['lines'][0]['filters'] == []
    assert _read(path, filter='important', search='success: 1')['shown'] == 0


@pytest.mark.parametrize(('boot', 'profile'), [(True, 'error'), (False, 'success'), (True, 'captcha')])
def test_schedule_skip_preserves_level_after_restart(tmp_path, boot, profile):
    adapter = SimpleNamespace(common_logs_dir=tmp_path)
    record = schedule_recorder(adapter, {'active_profile': profile, 'dry_run': boot}, boot)
    record('skip_all_cooldown', next_ready_in_s=12)
    record('skip_recovered_queue_run')
    record('queue_resume_failed')
    page = _read(tmp_path / 'worker_scheduler.log')
    assert page['counts'] == {'all': 3, 'important': 2, 'errors': 1, 'warnings': 1, 'success': 0}
    assert [row['kind'] for row in page['lines']] == ['info', 'warning', 'error']


def test_technical_start_does_not_count_profile_as_result():
    line = '20.12.2026 10:00:00 [INFO] [lifecycle] worker_start profile=error pid=123 run=abcdef01'
    assert classify_log_line(line) == classify_log_line(display_worker_line(line)) == 'info'
    assert classify_log_line(line + ' error: stopped') == 'error'


@pytest.mark.parametrize('name', ['error', 'fatal', 'success', 'warning', 'Ошибка'])
def test_technical_recipient_does_not_change_phase_severity(name):
    line = f'20.12.2026 10:00:00 [INFO] [phase:target_open_chat] finish 9ms ok=True target={name} run=abcdef01'
    assert classify_log_line(line) == classify_log_line(display_worker_line(line)) == 'info'
    assert classify_log_line(display_worker_line(line.replace('ok=True', 'ok=False'))) == 'warning'


def test_archived_queue_warning_matches_feed_and_diagnostics(tmp_path):
    path = tmp_path / 'worker_queue.log'
    old = '20.12.2026 10:00:00 [WARN] Заявка сохранена. Нужен вход в профиль test.'
    path.write_text(old + '\n', encoding='utf-8')
    assert _file_event(old, 'worker_queue', '')['kind'] == 'warning'
    assert _read(path, filter='warnings')['shown'] == summarize_log([old])['warnings'] == 1
