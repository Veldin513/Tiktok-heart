import pytest

from app_shell.server import AppShellHandler
from tests.support.project import setup_project, write_json


@pytest.fixture
def journal(tmp_path):
    adapter = setup_project(tmp_path, 'alpha')
    write_json(adapter.profiles_path, {'alpha': [], 'beta': [{'name': 'demo'}]})
    handler = object.__new__(AppShellHandler)
    handler.adapter = adapter
    replies = []
    handler._send_json = replies.append

    def read(query):
        handler._handle_get_logs(query)
        return replies.pop()['data']

    return adapter, read
