#!/usr/bin/env python3
"""Stateless validation worker for the hybrid Mac/ds81 auto-research setup.

Runs on ds81. Receives candidate JSON over localhost HTTP (reached through an
SSH localhost tunnel from the Mac), executes validator.validate_strategy_captured
inside an isolated child subprocess per job (no pipeline.db/macro DB writes,
real main-thread SIGALRM timeouts, hard process-group SIGKILL on outer timeout,
RLIMIT_FSIZE disk cap, and non-interleaved logging), and returns the captured
validation events. The Mac process remains the single writer and replays the
events locally.
"""
import argparse
import json
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PORT = int(os.getenv('RESEARCH_WORKER_PORT', '20229'))
TOKEN = os.getenv('RESEARCH_WORKER_TOKEN', '')
CONCURRENCY = max(1, int(os.getenv('RESEARCH_WORKER_CONCURRENCY', '2')))
MAX_BODY_BYTES = int(os.getenv('RESEARCH_WORKER_MAX_BODY', str(2 * 1024 * 1024)))
# Outer hard ceiling per validation subprocess (kept below Mac DS81_WORKER_TIMEOUT=600s
# so a hung job is killed cleanly and frees its slot before the client gives up).
JOB_TIMEOUT = max(5, int(os.getenv('RESEARCH_WORKER_JOB_TIMEOUT', '540')))
MAX_LOG_BYTES = 16384
# Cap any single file written by a validation child (notably its redirected log)
# so a runaway print loop cannot fill the shared ds81 root filesystem.
MAX_CHILD_FILE_BYTES = int(os.getenv('RESEARCH_WORKER_MAX_CHILD_FILE_BYTES', str(16 * 1024 * 1024)))
_FALLBACK_ENV_FILE = Path('/home/btl/deepseek-trading/.env')

_SLOTS = threading.BoundedSemaphore(CONCURRENCY)
_LOG_LOCK = threading.Lock()
_ACTIVE_LOCK = threading.Lock()
_ACTIVE_JOBS: Dict[int, Tuple[subprocess.Popen, str]] = {}
_STOPPING = threading.Event()


def _load_worker_env() -> Optional[Path]:
    """Load worker .env with fallback to the ds81 repo .env on worker-dir cutover."""
    candidates = []
    explicit = os.getenv('RESEARCH_WORKER_ENV_FILE', '').strip()
    if explicit:
        candidates.append(Path(explicit))
    candidates.append(ROOT / '.env')
    if _FALLBACK_ENV_FILE not in candidates:
        candidates.append(_FALLBACK_ENV_FILE)
    try:
        from env_loader import load_env
    except Exception:
        return None
    for path in candidates:
        if path.is_file():
            try:
                load_env(path)
                return path
            except Exception:
                return None
    return None


def _current_disk_validator_hash() -> str:
    """Hash of the on-disk validator files that the next child subprocess will load."""
    from pipeline_utils import validator_hash
    return validator_hash()


def _read_tail_bytes(path: str, limit: int = MAX_LOG_BYTES) -> str:
    """Read at most the last `limit` bytes of a job log file as UTF-8."""
    try:
        size = os.path.getsize(path)
        with open(path, 'rb') as fh:
            if size > limit:
                fh.seek(size - limit)
            raw = fh.read(limit)
        prefix = f'... (truncated {size - limit} bytes)\n' if size > limit else ''
        return prefix + raw.decode('utf-8', errors='replace')
    except OSError:
        return ''


def _kill_process_group(proc: subprocess.Popen) -> None:
    """Terminate a child subprocess and its entire process group."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, AttributeError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass


def _shutdown_active_jobs() -> None:
    """Kill all active child process groups and remove their job temp dirs."""
    with _ACTIVE_LOCK:
        items = list(_ACTIVE_JOBS.values())
        _ACTIVE_JOBS.clear()
    for proc, job_dir in items:
        _kill_process_group(proc)
        shutil.rmtree(job_dir, ignore_errors=True)


def _emit_job_log(sid: str, text: str) -> None:
    """Write a completed job's captured output atomically so slots never interleave."""
    if not text or not text.strip():
        return
    safe_sid = re.sub(r'[\r\n]+', ' ', str(sid))[:120]
    with _LOG_LOCK:
        sys.stderr.write(f'[worker job {safe_sid}] --- begin ---\n')
        sys.stderr.write(text)
        if not text.endswith('\n'):
            sys.stderr.write('\n')
        sys.stderr.write(f'[worker job {safe_sid}] --- end ---\n')
        sys.stderr.flush()


class WorkerJobTimeoutError(TimeoutError):
    """Subprocess timeout carrying the validator_hash captured at job launch."""

    def __init__(self, message: str, validator_hash: str):
        super().__init__(message)
        self.validator_hash = validator_hash


def _run_validation_subprocess(candidate: dict, timeout: Optional[float] = None) -> dict:
    """Run validate_strategy_captured(candidate) in an isolated child process.

    Spawning one child per validation gives each job:
      - its own main thread so pipeline_utils._strategy_timeout() (SIGALRM) works,
      - a hard outer timeout enforced via process-group SIGKILL so infinite loops
        or hung C calls can never permanently wedge a worker slot,
      - file-backed candidate/result/log IPC inside a private 0700 temp dir so
        payloads >64KB can never deadlock on a pipe buffer and temp files never leak,
      - isolated interpreter state and non-interleaved stdout/stderr capture.
    """
    eff_timeout = JOB_TIMEOUT if timeout is None else float(timeout)
    sid = str(candidate.get('strategy_id') or candidate.get('instrument') or 'unknown')
    job_dir = tempfile.mkdtemp(prefix='rw_job_')
    cand_path = os.path.join(job_dir, 'candidate.json')
    res_path = os.path.join(job_dir, 'result.json')
    log_path = os.path.join(job_dir, 'job.log')

    child_env = os.environ.copy()
    child_env['RESEARCH_WORKER_READONLY'] = '1'
    child_env['PYTHONUNBUFFERED'] = '1'

    cmd = [
        sys.executable, '-u', str(Path(__file__).resolve()),
        '--exec-one', '--candidate-file', cand_path, '--result-file', res_path,
    ]
    launch_hash = _current_disk_validator_hash()
    proc = None
    try:
        with open(cand_path, 'w', encoding='utf-8') as cf:
            json.dump(candidate, cf)
        with open(log_path, 'wb') as log_fh:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                cwd=str(ROOT),
                env=child_env,
                start_new_session=True,
            )
        with _ACTIVE_LOCK:
            if _STOPPING.is_set():
                _kill_process_group(proc)
                raise RuntimeError('worker shutting down')
            _ACTIVE_JOBS[proc.pid] = (proc, job_dir)
        try:
            proc.wait(timeout=eff_timeout)
        except subprocess.TimeoutExpired:
            _kill_process_group(proc)
            _emit_job_log(sid, _read_tail_bytes(log_path))
            raise WorkerJobTimeoutError(
                f'validation subprocess exceeded {eff_timeout}s timeout',
                validator_hash=launch_hash,
            )

        tail = _read_tail_bytes(log_path)
        _emit_job_log(sid, tail)
        if proc.returncode != 0:
            last_line = tail.strip().splitlines()[-1] if tail.strip() else ''
            raise RuntimeError(
                f'validation subprocess exited rc={proc.returncode}'
                + (f': {last_line}' if last_line else '')
            )
        with open(res_path, 'r', encoding='utf-8') as rf:
            result = json.load(rf)
        if not isinstance(result, dict):
            raise RuntimeError('validation subprocess returned non-dict result')
        if not isinstance(result.get('validator_hash'), str) or not result['validator_hash']:
            raise RuntimeError('validation subprocess result missing validator_hash')
        return result
    finally:
        if proc is not None:
            with _ACTIVE_LOCK:
                _ACTIVE_JOBS.pop(proc.pid, None)
            # Reap any lingering grandchildren in the child's process group even
            # after a normal exit.
            _kill_process_group(proc)
        shutil.rmtree(job_dir, ignore_errors=True)


def _exec_one_cli(candidate_file: str, result_file: str) -> int:
    """Child entrypoint: read candidate JSON file, validate, write result JSON."""
    _load_worker_env()
    os.environ['RESEARCH_WORKER_READONLY'] = '1'
    try:
        # Cap individual file writes (including redirected stdout/stderr log) so
        # a runaway print loop cannot fill the host disk.
        soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
        cap = MAX_CHILD_FILE_BYTES
        if hard != resource.RLIM_INFINITY:
            cap = min(cap, hard)
        resource.setrlimit(resource.RLIMIT_FSIZE, (cap, hard))
    except (ValueError, OSError):
        pass
    try:
        with open(candidate_file, 'r', encoding='utf-8') as cf:
            candidate = json.load(cf)
        if not isinstance(candidate, dict):
            raise ValueError('candidate payload must be a JSON object')
        import validator as _v
        result = _v.validate_strategy_captured(candidate)
        tmp = result_file + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(result, fh)
        os.replace(tmp, result_file)
        return 0
    except Exception as e:
        sys.stderr.write(f'[worker-child] error: {e}\n{traceback.format_exc()}\n')
        sys.stderr.flush()
        return 1


class Handler(BaseHTTPRequestHandler):
    server_version = 'research-worker/2'

    def log_message(self, fmt, *args):
        with _LOG_LOCK:
            sys.stderr.write('[worker] ' + (fmt % args) + '\n')
            sys.stderr.flush()

    def _send(self, status, obj):
        body = json.dumps(obj).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.split('?')[0] == '/health':
            self._send(200, {
                'ok': True,
                'concurrency': CONCURRENCY,
                'validator_hash': _current_disk_validator_hash(),
            })
        else:
            self._send(404, {'error': 'not found'})

    def do_POST(self):
        if self.path.split('?')[0] != '/validate':
            self._send(404, {'error': 'not found'})
            return
        if TOKEN and self.headers.get('X-Worker-Token', '') != TOKEN:
            self._send(403, {'error': 'forbidden'})
            return
        raw_cl = self.headers.get('Content-Length')
        if raw_cl is None:
            self._send(400, {'error': 'missing Content-Length'})
            return
        try:
            content_len = int(raw_cl)
        except ValueError:
            self._send(400, {'error': 'invalid Content-Length'})
            return
        if content_len < 0:
            self._send(400, {'error': 'invalid Content-Length'})
            return
        if content_len > MAX_BODY_BYTES:
            self._send(413, {'error': f'payload too large ({content_len} > {MAX_BODY_BYTES})'})
            return
        try:
            raw = self.rfile.read(content_len)
            data = json.loads(raw.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            self._send(400, {'error': f'invalid JSON body: {e}'})
            return
        if not isinstance(data, dict):
            self._send(400, {'error': 'JSON object body required'})
            return
        candidate = data.get('candidate')
        if not isinstance(candidate, dict):
            self._send(400, {'error': 'candidate object required'})
            return
        try:
            with _SLOTS:
                result = _run_validation_subprocess(candidate)
        except WorkerJobTimeoutError as e:
            with _LOG_LOCK:
                sys.stderr.write(f'[worker] timeout: {e}\n')
                sys.stderr.flush()
            self._send(504, {
                'error': str(e),
                'timeout': True,
                'validator_hash': e.validator_hash,
            })
        except Exception as e:
            with _LOG_LOCK:
                sys.stderr.write(f'[worker] error: {e}\n{traceback.format_exc()}\n')
                sys.stderr.flush()
            self._send(500, {'error': str(e)})
        else:
            self._send(200, result)


def main():
    global PORT, TOKEN, CONCURRENCY, MAX_BODY_BYTES, JOB_TIMEOUT, MAX_CHILD_FILE_BYTES, _SLOTS
    env_loaded = _load_worker_env()
    # Force read-only mode after .env load so worker DB reads never execute DDL
    # or write FRED updates even if .env overrides RESEARCH_WORKER_READONLY.
    os.environ['RESEARCH_WORKER_READONLY'] = '1'
    PORT = int(os.getenv('RESEARCH_WORKER_PORT', '20229'))
    TOKEN = os.getenv('RESEARCH_WORKER_TOKEN', '')
    CONCURRENCY = max(1, int(os.getenv('RESEARCH_WORKER_CONCURRENCY', '2')))
    MAX_BODY_BYTES = int(os.getenv('RESEARCH_WORKER_MAX_BODY', str(2 * 1024 * 1024)))
    JOB_TIMEOUT = max(5, int(os.getenv('RESEARCH_WORKER_JOB_TIMEOUT', '540')))
    MAX_CHILD_FILE_BYTES = int(os.getenv('RESEARCH_WORKER_MAX_CHILD_FILE_BYTES', str(16 * 1024 * 1024)))
    _SLOTS = threading.BoundedSemaphore(CONCURRENCY)

    _STOPPING.clear()
    srv = ThreadingHTTPServer(('127.0.0.1', PORT), Handler)
    srv.daemon_threads = True

    def _stop_async():
        _shutdown_active_jobs()
        srv.shutdown()

    def _handle_stop(signum, _frame):
        if not _STOPPING.is_set():
            _STOPPING.set()
            threading.Thread(target=_stop_async, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    disk_hash = _current_disk_validator_hash()
    sys.stderr.write(
        f'[worker] listening on 127.0.0.1:{PORT} concurrency={CONCURRENCY} '
        f'job_timeout={JOB_TIMEOUT}s token={"set" if TOKEN else "unset"} '
        f'env={env_loaded or "none"} hash={disk_hash}\n'
    )
    sys.stderr.flush()
    try:
        srv.serve_forever()
    finally:
        _shutdown_active_jobs()
        srv.server_close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--exec-one', action='store_true')
    parser.add_argument('--candidate-file')
    parser.add_argument('--result-file')
    ns = parser.parse_args()
    if ns.exec_one:
        if not ns.candidate_file or not ns.result_file:
            parser.error('--exec-one requires --candidate-file and --result-file')
        sys.exit(_exec_one_cli(ns.candidate_file, ns.result_file))
    main()
