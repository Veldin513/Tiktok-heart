from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

pytest_plugins = ['tests.support.desktop']

_TEST_RUNTIME = Path(tempfile.mkdtemp(prefix="yara_pytest_"))
os.environ["YARA_BASE_DIR"] = str(_TEST_RUNTIME)
os.environ["TG_DISABLE_NOTIFICATIONS"] = "1"
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")


def pytest_sessionfinish(session, exitstatus):  # noqa: ANN001, ARG001
    del exitstatus
    shutil.rmtree(_TEST_RUNTIME, ignore_errors=True)
