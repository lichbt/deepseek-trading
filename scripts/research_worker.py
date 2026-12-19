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

try:
    from env_loader import load_env
    load_env(ROOT / '.env')
except Exception:
    pass

PORT = int(os.getenv('RESEARCH_WORKER_PORT', '20229'))
TOKEN = os.getenv('RESEARCH_WORKER_TOKEN', '')
CONCURRENCY = max(1, int(os.getenv('RESEARCH_WORKER_CONCURRENCY', '2')))
_SLOTS = threading.BoundedSemaphore(CONCURRENCY)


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
            self._send(200, {'ok': True, 'concurrency': CONCURRENCY})
        else:
            self._send(404, {'error': 'not found'})

    def do_POST(self):
        if self.path.split('?')[0] != '/validate':
            self._send(404, {'error': 'not found'})
            return
        if TOKEN and self.headers.get('X-Worker-Token', '') != TOKEN:
            self._send(403, {'error': 'forbidden'})
            return
        try:
            raw = self.rfile.read(int(self.headers.get('Content-Length', '0')))
            data = json.loads(raw.decode('utf-8'))
            candidate = data.get('candidate')
            if not isinstance(candidate, dict):
                self._send(400, {'error': 'candidate object required'})
                return
            from validator import validate_strategy_captured
            with _SLOTS:
                result = validate_strategy_captured(candidate)
            self._send(200, result)
        except Exception as e:
            sys.stderr.write(f'[worker] error: {e}\n{traceback.format_exc()}\n')
            sys.stderr.flush()
            self._send(500, {'error': str(e)})


def main():
    srv = ThreadingHTTPServer(('127.0.0.1', PORT), Handler)
    srv.daemon_threads = True
    sys.stderr.write(f'[worker] listening on 127.0.0.1:{PORT} concurrency={CONCURRENCY}\n')
    sys.stderr.flush()
    srv.serve_forever()


if __name__ == '__main__':
    main()
