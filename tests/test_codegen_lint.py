"""Ruff gate on generated strategy code."""
import subprocess

import auto_research as ar


def test_ruff_error_missing_binary_is_skipped(monkeypatch):
    monkeypatch.setattr('shutil.which', lambda name: None)
    assert ar._ruff_error('x = 1\n') == ''


def test_ruff_error_returns_stdout_on_failure(monkeypatch):
    class P:
        returncode = 1
        stdout = 'F821 undefined name\n'

    monkeypatch.setattr('shutil.which', lambda name: '/usr/bin/ruff')
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: P())
    assert ar._ruff_error('x = missing\n') == 'F821 undefined name'


def test_validate_code_rejects_lint_error(monkeypatch):
    monkeypatch.setattr(ar, '_ruff_error', lambda code: 'F821 undefined name `foo`')
    code = (
        "import pandas as pd\nimport numpy as np\n"
        "def generate_signals(df, params):\n"
        "    foo = bar + 1\n"
        "    return df['close'].astype(int)\n"
    )
    err, _ = ar._validate_code(code)
    assert err is not None and 'ruff lint' in err
