#!/usr/bin/env python3
"""Stateless validation worker for the hybrid Mac/ds81 auto-research setup.

Runs on ds81. Receives candidate JSON over localhost HTTP (reached through an
SSH localhost tunnel from the Mac), executes validator.validate_strategy_captured
inside an isolated child subprocess per job (no pipeline.db/macro DB writes,
real main-thread SIGALRM timeouts, hard process-group SIGKILL on outer timeout,
and non-interleaved logging), and returns the captured validation events.
The Mac process remains the single writer and replays the events locally.
"""
import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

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
_SLOTS = threading.BoundedSemaphore(CONCURRENCY)
_LOG_LOCK = threading.Lock()
_BOOT_VALIDATOR_HASH = None


def _worker_boot_hash() -> str:
    global _BOOT_VALIDATOR_HASH
    if _BOOT_VALIDATOR_HASH is None:
        import validator as _v
        _BOOT_VALIDATOR_HASH = _v._BOOT_VALIDATOR_HASH
    return _BOOT_VALIDATOR_HASH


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


def _emit_job_log(sid: str, text: str) -> None:
    """Write a completed job's captured output atomically so slots never interleave."""
    if not text or not text.strip():
        return
    with _LOG_LOCK:
        sys.stderr.write(f'[worker job {sid}] --- begin ---\n')
        sys.stderr.write(text)
        if not text.endswith('\n'):
            sys.stderr.write('\n')
        sys.stderr.write(f'[worker job {sid}] --- end ---\n')
        sys.stderr.flush()


def _run_validation_subprocess(candidate: dict, timeout: Optional[float] = None) -> dict:
    """Run validate_strategy_captured(candidate) in an isolated child process.

    Spawning one child per validation gives each job:
      - its own main thread so pipeline_utils._strategy_timeout() (SIGALRM) works,
      - a hard outer timeout enforced via process-group SIGKILL so infinite loops
        or hung C calls can never permanently wedge a worker slot,
      - isolated interpreter state and non-interleaved stdout/stderr capture.
    """
    eff_timeout = JOB_TIMEOUT if timeout is None else float(timeout)
    sid = str(candidate.get('strategy_id') or candidate.get('instrument') or 'unknown')
    res_fd, res_path = tempfile.mkstemp(prefix='rw_res_', suffix='.json')
    os.close(res_fd)
    log_fd, log_path = tempfile.mkstemp(prefix='rw_log_', suffix='.log')
    os.close(log_fd)

    child_env = os.environ.copy()
    child_env['RESEARCH_WORKER_READONLY'] = '1'
    child_env['PYTHONUNBUFFERED'] = '1'

    cmd = [
        sys.executable, '-u', str(Path(__file__).resolve()),
        '--exec-one', '--result-file', res_path,
    ]
    payload_bytes = json.dumps(candidate).encode('utf-8')
    proc = None
    try:
        with open(log_path, 'wb') as log_fh:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                cwd=str(ROOT),
                env=child_env,
                start_new_session=True,
            )
        try:
            assert proc.stdin is not None
            proc.stdin.write(payload_bytes)
            proc.stdin.close()
        except BrokenPipeError:
            pass
        try:
            proc.wait(timeout=eff_timeout)
        except subprocess.TimeoutExpired:
            _kill_process_group(proc)
            _emit_job_log(sid, _read_tail_bytes(log_path))
            raise TimeoutError(f'validation subprocess exceeded {eff_timeout}s timeout')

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
        return result
    finally:
        if proc is not None:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            if proc.poll() is None:
                _kill_process_group(proc)
        for p in (res_path, res_path + '.tmp', log_path):
            try:
                os.unlink(p)
            except OSError:
                pass


def _exec_one_cli(result_file: str) -> int:
    """Child entrypoint: read candidate JSON on stdin, validate, write result JSON."""
    try:
        from env_loader import load_env
        load_env(ROOT / '.env')
    except Exception:
        pass
    os.environ['RESEARCH_WORKER_READONLY'] = '1'
    try:
        raw = sys.stdin.buffer.read()
        candidate = json.loads(raw.decode('utf-8'))
        if not isinstance(candidate, dict):
            raise ValueError('candidate payload must be a JSON object')
        import validator as _v
        result = _v.validate_strategy_captured(candidate)
        result['validator_hash'] = _v._BOOT_VALIDATOR_HASH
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
                'validator_hash': _worker_boot_hash(),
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
            if 'validator_hash' not in result:
                result['validator_hash'] = _worker_boot_hash()
            self._send(200, result)
        except TimeoutError as e:
            with _LOG_LOCK:
                sys.stderr.write(f'[worker] timeout: {e}\n')
                sys.stderr.flush()
            self._send(504, {'error': str(e)})
        except Exception as e:
            with _LOG_LOCK:
                sys.stderr.write(f'[worker] error: {e}\n{traceback.format_exc()}\n')
                sys.stderr.flush()
            self._send(500, {'error': str(e)})


def main():
    global PORT, TOKEN, CONCURRENCY, MAX_BODY_BYTES, JOB_TIMEOUT, _SLOTS, _BOOT_VALIDATOR_HASH
    try:
        from env_loader import load_env
        load_env(ROOT / '.env')
    except Exception:
        pass
    # Force read-only mode after .env load so worker DB reads never execute DDL
    # or write FRED updates even if .env overrides RESEARCH_WORKER_READONLY.
    os.environ['RESEARCH_WORKER_READONLY'] = '1'
    PORT = int(os.getenv('RESEARCH_WORKER_PORT', '20229'))
    TOKEN = os.getenv('RESEARCH_WORKER_TOKEN', '')
    CONCURRENCY = max(1, int(os.getenv('RESEARCH_WORKER_CONCURRENCY', '2')))
    MAX_BODY_BYTES = int(os.getenv('RESEARCH_WORKER_MAX_BODY', str(2 * 1024 * 1024)))
    JOB_TIMEOUT = max(5, int(os.getenv('RESEARCH_WORKER_JOB_TIMEOUT', '540')))
    _SLOTS = threading.BoundedSemaphore(CONCURRENCY)
    # Pre-import validator at startup so _BOOT_VALIDATOR_HASH freezes the exact
    # code loaded into this process before any subsequent rsync can touch disk.
    import validator as _v
    _BOOT_VALIDATOR_HASH = _v._BOOT_VALIDATOR_HASH
    srv = ThreadingHTTPServer(('127.0.0.1', PORT), Handler)
    srv.daemon_threads = True
    sys.stderr.write(
        f'[worker] listening on 127.0.0.1:{PORT} concurrency={CONCURRENCY} '
        f'job_timeout={JOB_TIMEOUT}s hash={_BOOT_VALIDATOR_HASH}\n'
    )
    sys.stderr.flush()
    srv.serve_forever()


if __name__ == '__main__':
    if len(sys.argv) >= 2 and sys.argv[1] == '--exec-one':
        parser = argparse.ArgumentParser()
        parser.add_argument('--exec-one', action='store_true')
        parser.add_argument('--result-file', required=True)
        ns = parser.parse_args()
        sys.exit(_exec_one_cli(ns.result_file))
    main()
