"""Tests for scripts/ds81_report_db_sync.sh."""
import os
import shutil
import sqlite3
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / 'scripts' / 'ds81_report_db_sync.sh'


def test_script_syntax_and_executable():
    assert SCRIPT.is_file()
    assert os.access(SCRIPT, os.X_OK), 'ds81_report_db_sync.sh must be executable'
    res = subprocess.run(['bash', '-n', str(SCRIPT)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


@pytest.mark.parametrize('var,bad_val', [
    ('DS81_HOST', 'ds81; rm -rf /'),
    ('DS81_WORKER_DIR', '/tmp/foo bar'),
    ('DS81_REPO_DIR', '/tmp/$(id)'),
])
def test_rejects_unsafe_env_args(tmp_path, var, bad_val):
    env = os.environ.copy()
    env[var] = bad_val
    env['DS81_REPORT_SYNC_LOCK'] = str(tmp_path / 'sync.lock')
    res = subprocess.run(['bash', str(SCRIPT)], env=env, capture_output=True, text=True)
    assert res.returncode == 1
    assert f'unsafe {var}' in res.stderr


def test_syncs_dbs_and_window_keys_preserving_secrets_and_mode(tmp_path):
    """End-to-end test with local stub ssh/rsync binaries."""
    # Stage a fake repo layout containing a copy of the script, DBs, and .env
    fake_root = tmp_path / 'local_repo'
    (fake_root / 'scripts').mkdir(parents=True)
    staged_script = fake_root / 'scripts' / 'ds81_report_db_sync.sh'
    shutil.copy2(SCRIPT, staged_script)
    staged_script.chmod(0o755)

    for db_name, val in [('pipeline.db', 'strat_1'), ('trials.db', 'trial_1')]:
        conn = sqlite3.connect(fake_root / db_name)
        conn.execute('CREATE TABLE items (name TEXT)')
        conn.execute('INSERT INTO items VALUES (?)', (val,))
        conn.commit()
        conn.close()

    (fake_root / '.env').write_text(
        '# local config\n'
        'SECRET_KEY=local-secret\n'
        'RESEARCH_WINDOW=22:00-07:00\n'
        'WEEKEND_FULL_DAY=0\n'
        'FULL_DAY_DATES=2027-01-01,2027-01-02,2027-01-03\n'
    )

    remote_worker = tmp_path / 'remote_worker'
    remote_repo = tmp_path / 'remote_repo'
    remote_worker.mkdir()
    remote_repo.mkdir()

    for rdir in (remote_worker, remote_repo):
        env_file = rdir / '.env'
        env_file.write_text(
            '# ds81 header\n'
            'CTRADER_SECRET=keep-me\n'
            'RESEARCH_WINDOW=01:00-01:00\n'
            'WEEKEND_FULL_DAY=1\n'
        )
        os.chmod(env_file, 0o600)

    # Stub ssh & rsync that operate locally on tmp_path
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()

    ssh_stub = bin_dir / 'ssh'
    ssh_stub.write_text(
        '#!/bin/bash\n'
        'set -euo pipefail\n'
        'while [ "$#" -gt 0 ]; do\n'
        '  case "$1" in\n'
        '    -o) shift 2 ;;\n'
        '    -*) shift ;;\n'
        '    *) break ;;\n'
        '  esac\n'
        'done\n'
        'host="$1"; shift\n'
        'eval "$*"\n'
    )
    ssh_stub.chmod(0o755)

    rsync_stub = bin_dir / 'rsync'
    rsync_stub.write_text(
        '#!/bin/bash\n'
        'set -euo pipefail\n'
        'args=()\n'
        'while [ "$#" -gt 0 ]; do\n'
        '  case "$1" in\n'
        '    -e) shift 2 ;;\n'
        '    -*) shift ;;\n'
        '    *) args+=("$1"); shift ;;\n'
        '  esac\n'
        'done\n'
        'src="${args[0]}"\n'
        'dst="${args[1]#*:}"\n'
        'cp "$src" "$dst"\n'
    )
    rsync_stub.chmod(0o755)

    env = os.environ.copy()
    env['PATH'] = f'{bin_dir}:{env["PATH"]}'
    env['DS81_HOST'] = 'ds81test'
    env['DS81_WORKER_DIR'] = str(remote_worker)
    env['DS81_REPO_DIR'] = str(remote_repo)
    env['DS81_REPORT_SYNC_LOCK'] = str(tmp_path / 'sync.lock')

    res = subprocess.run(['bash', str(staged_script)], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr

    # Verify DBs arrived intact
    for db_name, expected in [('pipeline.db', 'strat_1'), ('trials.db', 'trial_1')]:
        conn = sqlite3.connect(remote_worker / db_name)
        rows = conn.execute('SELECT name FROM items').fetchall()
        conn.close()
        assert rows == [(expected,)]

    # Verify .env files updated only window keys, kept secrets/comments, and kept 0600 mode
    for rdir in (remote_worker, remote_repo):
        env_file = rdir / '.env'
        assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
        text = env_file.read_text()
        assert '# ds81 header\n' in text
        assert 'CTRADER_SECRET=keep-me\n' in text
        assert 'SECRET_KEY=local-secret' not in text
        assert 'RESEARCH_WINDOW=22:00-07:00\n' in text
        assert 'WEEKEND_FULL_DAY=0\n' in text
        assert 'FULL_DAY_DATES=2027-01-01,2027-01-02,2027-01-03\n' in text

    # Removing FULL_DAY_DATES locally should remove it remotely on the next sync
    (fake_root / '.env').write_text(
        'RESEARCH_WINDOW=22:00-07:00\n'
        'WEEKEND_FULL_DAY=0\n'
    )
    res2 = subprocess.run(['bash', str(staged_script)], env=env, capture_output=True, text=True)
    assert res2.returncode == 0, res2.stderr
    for rdir in (remote_worker, remote_repo):
        text = (rdir / '.env').read_text()
        assert 'FULL_DAY_DATES' not in text
        assert 'CTRADER_SECRET=keep-me\n' in text
