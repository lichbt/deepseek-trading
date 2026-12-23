#!/usr/bin/env python3
"""Stateless validation worker for the hybrid Mac/ds81 auto-research setup.

Runs on ds81. Receives candidate JSON over localhost HTTP (reached through an
SSH localhost tunnel from the Mac), runs validator.validate_strategy_captured
(no pipeline.db/macro DB writes), and returns the captured validation events.
The Mac process remains the single writer and replays the events locally.
"""
import json
import os
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PORT = int(os.getenv('RESEARCH_WORKER_PORT', '20229'))
TOKEN = os.getenv('RESEARCH_WORKER_TOKEN', '')
CONCURRENCY = max(1, int(os.getenv('RESEARCH_WORKER_CONCURRENCY', '2')))
MAX_BODY_BYTES = int(os.getenv('RESEARCH_WORKER_MAX_BODY', str(2 * 1024 * 1024)))
_SLOTS = threading.BoundedSemaphore(CONCURRENCY)
_BOOT_VALIDATOR_HASH = None


def _worker_boot_hash() -> str:
    global _BOOT_VALIDATOR_HASH
    if _BOOT_VALIDATOR_HASH is None:
        import validator as _v
        _BOOT_VALIDATOR_HASH = _v._BOOT_VALIDATOR_HASH
    return _BOOT_VALIDATOR_HASH


class Handler(BaseHTTPRequestHandler):
    server_version = 'research-worker/1'

    def log_message(self, fmt, *args):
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
            from validator import validate_strategy_captured
            with _SLOTS:
                result = validate_strategy_captured(candidate)
            result['validator_hash'] = _worker_boot_hash()
            self._send(200, result)
        except Exception as e:
            sys.stderr.write(f'[worker] error: {e}\n{traceback.format_exc()}\n')
            sys.stderr.flush()
            self._send(500, {'error': str(e)})


def main():
    global PORT, TOKEN, CONCURRENCY, MAX_BODY_BYTES, _SLOTS, _BOOT_VALIDATOR_HASH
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
    _SLOTS = threading.BoundedSemaphore(CONCURRENCY)
    # Pre-import validator at startup so _BOOT_VALIDATOR_HASH freezes the exact
    # code loaded into this process before any subsequent rsync can touch disk.
    import validator as _v
    _BOOT_VALIDATOR_HASH = _v._BOOT_VALIDATOR_HASH
    srv = ThreadingHTTPServer(('127.0.0.1', PORT), Handler)
    srv.daemon_threads = True
    sys.stderr.write(
        f'[worker] listening on 127.0.0.1:{PORT} concurrency={CONCURRENCY} '
        f'hash={_BOOT_VALIDATOR_HASH}\n'
    )
    sys.stderr.flush()
    srv.serve_forever()


if __name__ == '__main__':
    main()
