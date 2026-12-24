"""Ruff gate on generated strategy code."""
import subprocess
import sys

import auto_research as ar


def test_ruff_error_missing_binary_is_skipped(monkeypatch, tmp_path):
    monkeypatch.setattr('shutil.which', lambda name: None)
    monkeypatch.setattr(sys, 'executable', str(tmp_path / 'python'))
    assert ar._ruff_error('x = missing\n') == ''


def test_ruff_error_finds_venv_sibling_when_not_on_path(monkeypatch, tmp_path):
    fake_ruff = tmp_path / 'ruff'
    fake_ruff.write_text('#!/bin/sh\n')
    fake_ruff.chmod(0o755)
    seen = []

    class P:
        returncode = 1
        stdout = 'F821 undefined name `bar`\n'

    monkeypatch.setattr('shutil.which', lambda name: None)
    monkeypatch.setattr(sys, 'executable', str(tmp_path / 'python'))
    monkeypatch.setattr(subprocess, 'run', lambda cmd, **k: (seen.append(cmd[0]), P())[1])
    assert 'F821' in ar._ruff_error('foo = bar + 1\n')
    assert seen == [str(fake_ruff)]


def test_ruff_error_returns_stdout_on_failure(monkeypatch):
    class P:
        returncode = 1
        stdout = 'F821 undefined name\n'

    monkeypatch.setattr('shutil.which', lambda name: '/usr/bin/ruff')
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: P())
    assert ar._ruff_error('x = missing\n') == 'F821 undefined name'


def test_ruff_error_ignores_f401_and_f841(monkeypatch):
    seen_cmd = []

    class P:
        returncode = 0
        stdout = ''

    monkeypatch.setattr('shutil.which', lambda name: '/usr/bin/ruff')
    monkeypatch.setattr(subprocess, 'run', lambda cmd, **k: (seen_cmd.extend(cmd), P())[1])
    assert ar._ruff_error('def f():\n    unused = 1\n    return 0\n') == ''
    idx = seen_cmd.index('--ignore')
    ignored = set(seen_cmd[idx + 1].split(','))
    assert {'F401', 'F841'}.issubset(ignored)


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
