"""Authenticated loopback-only, in-memory drafting jobs for the existing local Ollama."""

from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'disciplinarios'))
from redaction import generate_synthesis, minimal_reports


class Jobs:
    def __init__(self):
        self.lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.items = {}

    def purge(self):
        for key, (created, _) in list(self.items.items()):
            if time.monotonic() - created > 900:
                self.items.pop(key, None)

    def start(self, reports):
        with self.lock:
            self.purge()
            if any(not future.done() for _, future in self.items.values()):
                return None
            if len(self.items) >= 50:
                oldest = min(self.items, key=lambda key: self.items[key][0])
                self.items.pop(oldest)
            key = secrets.token_urlsafe(24)
            self.items[key] = (time.monotonic(), self.pool.submit(generate_synthesis, reports))
            return key

    def get(self, key):
        with self.lock:
            self.purge()
            item = self.items.get(key)
        if item is None:
            return {'state': 'error', 'error': 'El borrador ha caducado. Vuelve a solicitarlo.'}
        future = item[1]
        if not future.done():
            return {'state': 'pending'}
        try:
            return {'state': 'ready', 'synthesis': future.result()}
        except ValueError as exc:
            return {'state': 'error', 'error': str(exc)}
        except Exception:
            return {'state': 'error', 'error': 'El motor no ha podido generar un borrador verificable. Revisa Ollama o prueba con menos partes.'}


def serve(config):
    token = config['token']
    jobs = Jobs()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send_json(self, status, value):
            data = json.dumps(value, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(data)

        def authorized(self):
            return secrets.compare_digest(self.headers.get('Authorization', '').encode(), ('Bearer ' + token).encode())

        def do_POST(self):
            self.connection.settimeout(10)
            if not self.authorized():
                return self.send_json(401, {'error': 'No autorizado.'})
            if self.path != '/jobs':
                return self.send_json(404, {})
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 256 * 1024:
                    raise ValueError
                data = json.loads(self.rfile.read(length))
                reports = minimal_reports(data['reports'])
            except (KeyError, TypeError, ValueError):
                return self.send_json(400, {'error': 'Selección no válida.'})
            key = jobs.start(reports)
            if key is None:
                return self.send_json(200, {'state': 'error', 'error': 'El motor está ocupado. Espera un momento y vuelve a intentarlo.'})
            self.send_json(202, {'job_id': key, 'state': 'pending'})

        def do_GET(self):
            if not self.authorized():
                return self.send_json(401, {'error': 'No autorizado.'})
            if self.path == '/health':
                return self.send_json(200, {'state': 'available'})
            if not self.path.startswith('/jobs/') or '/' in self.path[len('/jobs/'):]:
                return self.send_json(404, {})
            self.send_json(200, jobs.get(self.path[len('/jobs/'):]))

    ThreadingHTTPServer(('127.0.0.1', config.get('port', 11437)), Handler).serve_forever()


if __name__ == '__main__':
    serve(json.loads(Path(sys.argv[1]).read_text()))
