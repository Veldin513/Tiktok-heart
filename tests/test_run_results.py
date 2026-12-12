import pytest

from yara_app.run_results import outcome


@pytest.mark.parametrize(('record', 'expected'), [
    ({'event': 'run_finished'}, 'finished'),
    ({'status': 'stopped', 'confirmed_count': 1}, 'partial'),
    ({'status': 'failed', 'confirmed_count': 1}, 'partial'),
    ({'status': 'success', 'confirmed_count': 1, 'skipped_count': 1}, 'partial'),
    ({'success_count': 1, 'confirmed_count': 1, 'results': [{'success': True}]}, 'unknown'),
    ({'event': 'run_finished', 'status': 'failed'}, 'failed'),
    ({'event': 'run_finished', 'status': 'success', 'success_count': 1}, 'unknown'),
    ({'success': True}, 'unknown'),
    ({'success': True, 'confirmation': 'server_ack'}, 'accepted'),
    ({'status': 'partial', 'success_count': 1, 'confirmed_count': 1, 'failed_count': 1}, 'partial'),
    ({'reason': 'send_rejected', 'success': False}, 'rejected'),
    ({'status': 'stopped'}, 'stopped'),
    ({'status': 'running', 'success_count': 1}, 'running'),
    ({'reason': 'send_failed'}, 'unknown'),
    ({'skipped': True}, 'skipped'),
])
def test_outcomes_never_equate_process_completion_with_delivery(record, expected):
    assert outcome(record)['code'] == expected


@pytest.mark.parametrize(('status', 'reason', 'label'), [
    ('skipped', '', 'Проверка без отправки'),
    ('failed', 'offline', 'Проверка не выполнена'),
    ('stopped', 'stop_requested', 'Проверка остановлена'),
    ('skipped', 'delivery_unconfirmed', 'Не удалось подтвердить отправку'),
])
def test_dry_run_keeps_its_mode_in_summary_and_history(status, reason, label):
    from yara_app.ttbot.models import RunSummary

    summary = RunSummary(profile_name='alpha', total_targets=1, dry_run=True)
    if not reason:
        summary.add_result(target='alice', success=False, skipped=True, reason='dry_run')
    saved = summary.to_dict()
    assert saved['dry_run'] is True
    result = outcome({**saved, 'status': status, 'reason': reason})
    history = outcome({'event': 'run_finished', 'dry_run': True, 'status': status, 'reason': reason})
    assert result['label'] == history['label'] == label
    assert result['confirmed_count'] == 0
