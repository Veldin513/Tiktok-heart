import json


def write(path, *lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('\n'.join(lines) + '\n', encoding='utf8')
    return path


def history(app, key, *events):
    path = app._bot_profile_root(key) / 'artifacts/run_history.jsonl'
    write(path, *(json.dumps({'profile_name': key, 'run_id': 'same_id', **event}) for event in events))
