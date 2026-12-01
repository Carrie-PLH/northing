#!/usr/bin/env python3
"""
deck-server.py: the deck builder's local helper.

A browser page cannot run Python, so on its own the deck builder can only save
files and ask you to double-click a .command. This small helper runs on your
Mac (127.0.0.1 only, never reachable from the network) and does those steps for
the page: when it is running, Generate and Save/Render in the deck builder build
the board, lint it, and render the video straight from the page, with progress
shown in the page itself.

  python3 scripts/deck-server.py            # listen on 127.0.0.1:8917
  python3 scripts/deck-server.py --port N

Endpoints (JSON):
  GET  /api/ping                 -> {ok, project, job}
  POST /api/generate {minutes, args}  build from settings, lint, render
  POST /api/save-board {name, board, render}  write board, optionally render
  GET  /api/job                  -> current/last job status + log tail
  POST /api/cancel               stop the running job
  POST /api/open-output          open the assembled-clip folder in Finder

Only one job runs at a time. Standard library only.
"""

import argparse, json, os, re, signal, subprocess, threading, time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BOARDS = ROOT / '90 media' / 'boards'
OUTPUT = ROOT / '90 media' / 'assembled clip'

# Pages allowed to drive the helper: the deck builder opened as a local file
# (Origin "null"), or served from this helper itself.
ALLOWED_ORIGINS = {'null'}


class Job:
    def __init__(self, kind, label):
        self.id = datetime.now().strftime('%Y%m%d-%H%M%S')
        self.kind, self.label = kind, label
        self.state = 'running'          # running | done | failed | cancelled
        self.phase = 'starting'
        self.started = time.time()
        self.finished = None
        self.log = []
        self.board = None
        self.output = None
        self.error = None
        self.proc = None
        self.cancelled = False

    def add(self, line):
        line = line.rstrip('\n')
        if line:
            self.log.append(line)
            del self.log[:-400]

    def view(self):
        return {'id': self.id, 'kind': self.kind, 'label': self.label,
                'state': self.state, 'phase': self.phase,
                'elapsed': round((self.finished or time.time()) - self.started),
                'board': self.board and os.path.relpath(self.board, ROOT),
                'output': self.output and os.path.relpath(self.output, ROOT),
                'error': self.error, 'log': self.log[-60:]}


LOCK = threading.Lock()
JOB = None


def run_step(job, phase, cmd):
    """Run one command, streaming its output into the job log. Returns (rc, stdout_lines)."""
    job.phase = phase
    job.add(f'--- {phase} ---')
    p = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, bufsize=1, start_new_session=True)
    job.proc = p
    lines = []
    for line in p.stdout:
        lines.append(line.rstrip('\n'))
        job.add(line)
    rc = p.wait()
    job.proc = None
    if job.cancelled:
        raise RuntimeError('cancelled')
    return rc, lines


def render_board(job, board):
    job.board = board
    rc, lines = run_step(job, 'checking the board', ['python3', 'scripts/lint-board.py', str(board)])
    if rc != 0:
        bad = [l for l in lines if '[x]' in l]
        raise RuntimeError('The board has a problem that would break the video: '
                           + ('; '.join(bad[:4]) if bad else 'see the log'))
    purpose = 'long'
    try:
        purpose = (json.loads(Path(board).read_text()).get('generator') or {}).get('purpose') or 'long'
    except Exception:
        pass
    size = ['--width', '1080', '--height', '1920'] if purpose in ('ig', 'short') \
        else ['--width', '1920', '--height', '1080']
    rc, lines = run_step(job, 'rendering the video', ['python3', 'scripts/assemble.py', str(board), *size])
    if rc != 0:
        raise RuntimeError('The render hit a problem; see the log.')
    for l in lines:
        m = re.match(r'assembled:\s*(.+)$', l.strip())
        if m:
            job.output = m.group(1).strip()


def generate_job(job, minutes, args):
    BOARDS.mkdir(parents=True, exist_ok=True)
    req = {'minutes': minutes, 'args': args, 'saved': datetime.now().isoformat()}
    (BOARDS / '.generate-request.json').write_text(json.dumps(req, indent=2))
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    out = BOARDS / f'hour-{stamp}.json'
    rc, _ = run_step(job, 'building the sequence',
                     ['python3', 'scripts/shuffle-board.py', '--minutes', str(minutes),
                      *[str(a) for a in args], '--out', str(out)])
    if rc != 0 or not out.exists():
        raise RuntimeError("Couldn't build the sequence; see the log.")
    render_board(job, out)


def start(kind, label, fn, *a):
    global JOB
    with LOCK:
        if JOB and JOB.state == 'running':
            return None
        JOB = job = Job(kind, label)

    def runner():
        try:
            fn(job, *a)
            job.state, job.phase = 'done', 'finished'
        except Exception as e:
            if job.cancelled:
                job.state, job.phase, job.error = 'cancelled', 'cancelled', 'Stopped.'
            else:
                job.state, job.phase, job.error = 'failed', 'stopped', str(e)
            job.add(f'!!! {job.error}')
        finally:
            job.finished = time.time()

    threading.Thread(target=runner, daemon=True).start()
    return job


def safe_name(name):
    s = re.sub(r'[^\w-]+', '-', name or 'sequence').strip('-')
    return s or 'sequence'


class Handler(BaseHTTPRequestHandler):
    server_version = 'NorthingDeck/1'

    def log_message(self, *a):
        pass

    def origin_ok(self):
        o = self.headers.get('Origin')
        return o is None or o in ALLOWED_ORIGINS or o == f'http://127.0.0.1:{self.server.server_port}' \
            or o == f'http://localhost:{self.server.server_port}'

    def cors(self):
        o = self.headers.get('Origin')
        if o and self.origin_ok():
            self.send_header('Access-Control-Allow-Origin', o)
            self.send_header('Vary', 'Origin')
            self.send_header('Access-Control-Allow-Headers', 'Content-Type')
            self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
            self.send_header('Access-Control-Allow-Private-Network', 'true')

    def reply(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.cors()
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204 if self.origin_ok() else 403)
        self.cors()
        self.end_headers()

    def body(self):
        n = int(self.headers.get('Content-Length') or 0)
        return json.loads(self.rfile.read(n) or b'{}')

    def do_GET(self):
        if not self.origin_ok():
            return self.reply(403, {'error': 'origin not allowed'})
        if self.path == '/api/ping':
            return self.reply(200, {'ok': True, 'project': str(ROOT), 'job': JOB and JOB.view()})
        if self.path == '/api/job':
            return self.reply(200, {'job': JOB and JOB.view()})
        if self.path in ('/', '/sequence-deck-builder.html'):
            page = (ROOT / 'site' / 'sequence-deck-builder.html').read_bytes()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(page)))
            self.end_headers()
            return self.wfile.write(page)
        self.reply(404, {'error': 'not found'})

    def do_POST(self):
        if not self.origin_ok():
            return self.reply(403, {'error': 'origin not allowed'})
        try:
            data = self.body()
        except Exception:
            return self.reply(400, {'error': 'bad JSON'})

        if self.path == '/api/generate':
            minutes = float(data.get('minutes') or 60)
            args = [str(a) for a in (data.get('args') or [])]
            label = data.get('label') or f'{minutes:g}-minute sequence'
            job = start('generate', label, generate_job, minutes, args)
            if not job:
                return self.reply(409, {'error': 'A video is already being made.', 'job': JOB.view()})
            return self.reply(200, {'job': job.view()})

        if self.path == '/api/save-board':
            board = data.get('board')
            if not isinstance(board, (dict, list)):
                return self.reply(400, {'error': 'missing board'})
            BOARDS.mkdir(parents=True, exist_ok=True)
            name = safe_name(data.get('name')) + '.json'
            path = BOARDS / name
            path.write_text(json.dumps(board, indent=2) if not isinstance(board, str) else board)
            (BOARDS / '.render-target').write_text(name + '\n')
            if not data.get('render'):
                return self.reply(200, {'saved': os.path.relpath(path, ROOT)})
            job = start('render', name, render_board, path)
            if not job:
                return self.reply(409, {'saved': os.path.relpath(path, ROOT),
                                        'error': 'A video is already being made.', 'job': JOB.view()})
            return self.reply(200, {'saved': os.path.relpath(path, ROOT), 'job': job.view()})

        if self.path == '/api/cancel':
            if JOB and JOB.state == 'running':
                JOB.cancelled = True
                if JOB.proc:
                    try:
                        os.killpg(JOB.proc.pid, signal.SIGTERM)
                    except Exception:
                        pass
            return self.reply(200, {'job': JOB and JOB.view()})

        if self.path == '/api/open-output':
            target = OUTPUT
            if JOB and JOB.output and Path(JOB.output).exists():
                subprocess.Popen(['open', '-R', JOB.output])
            else:
                subprocess.Popen(['open', str(target)])
            return self.reply(200, {'ok': True})

        self.reply(404, {'error': 'not found'})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--port', type=int, default=8917)
    a = ap.parse_args()
    srv = ThreadingHTTPServer(('127.0.0.1', a.port), Handler)
    print(f'Northing deck helper on http://127.0.0.1:{a.port}  (project: {ROOT})', flush=True)
    srv.serve_forever()


if __name__ == '__main__':
    main()
