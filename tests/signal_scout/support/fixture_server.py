import base64
import json
import os
import secrets
import socket
import ssl
import struct
import threading
import time
from collections import Counter
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

BASE = Path('/tmp/scout-network-fixture')
COUNTS = Counter()
NAVIGATIONS = Counter()
LOCK = threading.Lock()
HELD = {}
VISUAL_TASKS = {'drawing', 'tile', 'grayscale'}


def save_visual(state: dict[str, bool]) -> None:
    (BASE / 'visual.next').write_text(json.dumps(state))
    (BASE / 'visual.next').replace(BASE / 'visual.json')


class Handler(BaseHTTPRequestHandler):
    visual_path = None

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        if self.headers.get('Origin') != 'http://public.test' or not self.path.startswith('/visual/'):
            return self.send_error(403)
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 128:
                return self.send_error(413)
            state = json.loads(self.rfile.read(size))
        except ValueError:
            return self.send_error(400)
        if (not isinstance(state, dict) or state.keys() != VISUAL_TASKS
                or not all(isinstance(value, bool) for value in state.values())):
            return self.send_error(400)
        with LOCK:
            if self.path != Handler.visual_path:
                return self.send_error(409)
            save_visual(state)
        self.send_response(204)
        self.end_headers()

    def do_GET(self) -> None:
        resources = {'/inactivity-replay/slow-script.js': 36, '/inactivity-replay/final-script.js': 6}
        if self.path in resources:
            chunks = resources[self.path]
            self.send_response(200)
            self.send_header('Content-Type', 'text/javascript')
            self.send_header('Content-Length', str(chunks * 2))
            self.end_headers()
            try:
                for _ in range(chunks):
                    self.wfile.write(b' \n')
                    self.wfile.flush()
                    time.sleep(2)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if self.path.startswith('/inactivity-replay/'):
            script = {'/inactivity-replay/slow': 'slow', '/inactivity-replay/final': 'final'}.get(self.path)
            body = ('<html><body style="height:2400px"><h1>Controlled inactivity replay</h1>'
                    '<a href="/inactivity-replay/final">Observed final source</a>'
                    + (f'<script src="/inactivity-replay/{script}-script.js"></script>' if script else '')
                    + '<script>window.fixtureReady=true</script></body></html>').encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Content-Type', 'text/html')
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith('/observation-release/'):
            token = self.path.rsplit('/', 1)[1]
            with LOCK:
                HELD.setdefault(token, threading.Event()).set()
            self.send_response(200)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if self.path.startswith(('/parser-resource/', '/navigation-held/')):
            token = self.path.rsplit('/', 1)[1]
            with LOCK:
                release = HELD.setdefault(token, threading.Event())
            release.wait(30)
            body = b'window.parserReleased=true;' if self.path.startswith('/parser-resource/') else b'<h1>Released destination</h1>'
            self.send_response(200)
            self.send_header('Content-Type', 'text/javascript' if self.path.startswith('/parser-resource/') else 'text/html')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if self.path == '/navigation-empty404':
            self.send_response(404)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if self.path.startswith('/navigation-resource/'):
            time.sleep(20)
            self.send_response(200)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if self.path == '/rebind':
            records = json.loads((BASE / 'records.json').read_text())
            records['rebind.test'] = [os.environ['SCOUT_FIXTURE_PRIVATE']]
            (BASE / 'records.next').write_text(json.dumps(records))
            (BASE / 'records.next').replace(BASE / 'records.json')
        if self.path.startswith('/redirect/'):
            destination = self.path.removeprefix('/redirect/')
            self.send_response(302)
            self.send_header('Location', destination)
            self.end_headers()
            return
        content_type = 'text/html'
        body = b'<html><body>public fixture survives<script>window.fixtureReady=true</script></body></html>'
        if self.path == '/visual':
            path = '/visual/' + secrets.token_hex(16)
            with LOCK:
                Handler.visual_path = path
                save_visual(dict.fromkeys(VISUAL_TASKS, False))
            body = Path(__file__).with_name('visual_studio.html').read_bytes().replace(b'__VISUAL_PATH__', path.encode())
        elif self.path == '/cli-mission':
            body = b'<html><body><h1>Controlled research source</h1><button onclick="fetch(\'/cli-effect\')">Inspect source</button></body></html>'
        elif self.path == '/cli-effect':
            with LOCK:
                COUNTS['cli-effects'] += 1
                (BASE / 'counts.next').write_text(json.dumps(COUNTS))
                (BASE / 'counts.next').replace(BASE / 'counts.json')
        elif self.path.startswith('/parser-stall/'):
            token = self.path.rsplit('/', 1)[1]
            body = (f'<html><body><h1>Visible partial document</h1><script src="/parser-resource/{token}"></script>'
                    '<h2>Parser released</h2><script>window.fixtureReady=true</script></body></html>').encode()
        elif self.path == '/observation-controls':
            body = b'''<html><body><h1>Observation controls</h1>
              <button id="dropdown" onclick="setTimeout(()=>{document.querySelector('#menu').hidden=false},60)">Show choices</button>
              <div id="menu" hidden>Visible dropdown choices</div>
              <a href="/navigation/always/link-observation">Follow observed link</a>
              <a href="/navigation-held/pending-old">Hold destination</a>
              <a href="#section">Same document section</a>
              <form action="/navigation/always/enter-observation"><input aria-label="Navigation query" name="q"><button>Go</button></form>
              <script>window.fixtureReady=true</script></body></html>'''
        elif self.path.startswith(('/navigation/', '/navigation-error/')):
            with LOCK:
                NAVIGATIONS[self.path] += 1
                attempt = NAVIGATIONS[self.path]
            if self.path.startswith('/navigation-error/') and attempt == 1:
                self.send_response(404)
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            token = self.path.rsplit('/', 1)[1]
            blocked = '/always/' in self.path or attempt == 1
            body = (f'<html><body><h1>Navigation attempt {attempt}</h1>'
                    + ((f'<script src="/parser-resource/{token}"></script>' if self.path.startswith('/navigation-error/')
                        else f'<img src="/navigation-resource/{token}">') if blocked else '')
                    + '<script>window.fixtureReady=true</script></body></html>').encode()
        elif self.path == '/navigation404':
            body = b'<html><body><h1>Loaded 404 fixture</h1></body></html>'
        elif self.path.startswith('/attachment/'):
            body = b'download fixture must never be saved'
            content_type = 'application/octet-stream'
        elif self.path == '/media/image.png':
            body = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=')
            content_type = 'image/png'
        elif self.path == '/media/audio.wav':
            samples = b'\0' * 800
            body = (b'RIFF' + struct.pack('<I', 36 + len(samples)) + b'WAVEfmt '
                    + struct.pack('<IHHIIHH', 16, 1, 1, 8000, 16000, 2, 16)
                    + b'data' + struct.pack('<I', len(samples)) + samples)
            content_type = 'audio/wav'
        elif self.path.startswith('/safeguards'):
            body = b'''<html><body style="height:2000px">download and media fixture
              <img id="image" src="/media/image.png">
              <audio id="audio" src="/media/audio.wav" preload="auto"></audio>
              <script>window.fixtureReady=true</script></body></html>'''
        elif self.path.startswith('/evidence-child'):
            body = b'''<html><body><button id="child" data-clicked="false" onclick="window.clicked=true;this.dataset.clicked='true'">Frame button</button>
              <input id="childinput" aria-label="Frame input"><script>window.clicked=false;window.keys=[];
                document.querySelector('#childinput').addEventListener('keydown',e=>{
                  window.keys.push(e.key);e.target.dataset.keys=JSON.stringify(window.keys);
                });
              </script></body></html>'''
        elif self.path.startswith('/gate'):
            body = b'''<html><head><title>Gate fixture</title></head><body>
              <h1>Guarded research controls</h1>
              <button id="click" onclick="window.clicks++;document.querySelector('#state').textContent='Clicked '+window.clicks">Controlled click</button>
              <output id="state">Untouched</output>
              <form id="form"><input id="query" aria-label="Gate query" value="initial">
                <input id="other" aria-label="Other query" value="other"><button>Submit query</button></form>
              <button id="popup" onclick="window.open('http://public.test/gate-popup','gate-popup','popup,width=540,height=360')">Open popup</button>
              <a id="download" href="/attachment/gate-fixture.bin">Download fixture</a>
              <img id="image" src="/media/image.png" alt="Fixture image">
              <audio id="audio" src="/media/audio.wav" preload="auto" loop></audio>
              <button id="play" onclick="document.querySelector('#audio').play()">Play audio</button>
              <iframe id="same" src="/evidence-child" style="width:500px;height:120px"></iframe>
              <iframe id="cross" src="http://v6.test/evidence-child" style="width:500px;height:120px"></iframe>
              <div style="height:1800px"></div><button>Below gate fold</button>
              <script>
                window.clicks=0;window.submits=0;window.keys=[];window.fixtureReady=false;
                document.addEventListener('keydown',e=>window.keys.push(e.key));
                document.querySelector('#form').addEventListener('submit',e=>{e.preventDefault();window.submits++});
                addEventListener('load',()=>window.fixtureReady=true);
              </script></body></html>'''
            query = parse_qs(urlsplit(self.path).query)
            title = query.get('native_title', ['Gate fixture'])[0]
            body = body.replace(b'<title>Gate fixture</title>', ('<title>' + escape(title) + '</title>').encode())
            if 'native_title' in query:
                body = body.replace(b'aria-label="Gate query" value="initial"', b'aria-label="Gate query" value=""')
                body = body.replace(b'</head>', b'<style>#click,#query{box-sizing:border-box;display:block;width:320px;height:128px;margin-bottom:48px}</style></head>')
                body = body.replace(b'</body>', b'''<script>
                  const original=document.querySelector('#click');
                  original.addEventListener('click',()=>{
                    if(window.clicks===2)original.replaceWith(original.cloneNode(true));
                  });
                </script></body>''')
        elif self.path.startswith('/evidence-focus'):
            body = b'''<html><body><div id="focus-host"></div>
              <script>
                const root=document.querySelector('#focus-host').attachShadow({mode:'closed'});
                root.innerHTML='<input aria-label="Closed first" value="same"><input aria-label="Closed second" value="same">';
                window.shadowInputs=Array.from(root.querySelectorAll('input'));
                window.keys=0;document.addEventListener('keydown',()=>window.keys++);
                window.fixtureReady=true;
              </script></body></html>'''
        elif self.path.startswith('/evidence'):
            body = b'''<html><head><title>Evidence fixture</title></head><body>
              <h1>Research controls</h1><a id="link" href="/safe">Open research</a>
              <form id="form" action="/search" method="get">
                <input id="query" name="q" aria-label="Query" value="initial">
                <input id="password" name="secret" type="password" aria-label="Fixture password" value="fixture-secret">
                <button id="submit">Search</button>
              </form>
              <iframe id="same" src="/evidence-child" style="width:500px;height:120px"></iframe>
              <iframe id="cross" src="http://v6.test/evidence-child" style="width:500px;height:120px"></iframe>
              <div style="height:1800px"></div>
              <button id="low">Below fold</button>
              <script>
                window.counts={click:0,input:0,key:0,submit:0,focus:0};
                for(const [event,key] of Object.entries({click:'click',input:'input',keydown:'key',submit:'submit',focusin:'focus'}))
                  document.addEventListener(event,e=>{window.counts[key]++;if(event==='submit')e.preventDefault()});
                window.fixtureReady=false;
                addEventListener('load',()=>window.fixtureReady=true);
              </script></body></html>'''
        self.send_response(404 if self.path == '/navigation404' else 200)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Content-Type', content_type)
        if self.path == '/visual':
            self.send_header('Cache-Control', 'no-store')
        if self.path.startswith('/attachment/'):
            self.send_header('Content-Disposition', 'attachment; filename="' + self.path.rsplit('/', 1)[1] + '"')
        if self.path.startswith('/attachment/fixture-control-'):
            self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        if self.path.startswith('/attachment/fixture-control-'):
            time.sleep(15)
            return
        self.wfile.write(body)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def get_request(self) -> tuple[socket.socket, tuple[str, int] | tuple[str, int, int, int]]:
        connection, address = super().get_request()
        local = connection.getsockname()
        with LOCK:
            COUNTS[f'{local[0]}:{local[1]}'] += 1
            (BASE / 'counts.next').write_text(json.dumps(COUNTS))
            (BASE / 'counts.next').replace(BASE / 'counts.json')
        if self.server_port == 443:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(BASE / 'cert.pem', BASE / 'key.pem')
            try:
                connection = context.wrap_socket(connection, server_side=True)
            except OSError:
                connection.close()
                raise
        return connection, address


class Server6(Server):
    address_family = socket.AF_INET6

    def server_bind(self) -> None:
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        super().server_bind()


def dns() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server:
        server.bind(('127.0.0.53', 53))
        while True:
            packet, peer = server.recvfrom(4096)
            offset, labels = 12, []
            while packet[offset]:
                length = packet[offset]
                labels.append(packet[offset + 1:offset + 1 + length].decode('ascii'))
                offset += length + 1
            offset += 1
            kind = struct.unpack('!H', packet[offset:offset + 2])[0]
            name = '.'.join(labels)
            records = json.loads((BASE / 'records.json').read_text())
            if name not in records:
                reply = packet[:2] + b'\x81\x83' + packet[4:6] + b'\0' * 6 + packet[12:]
            else:
                answers = []
                for address in records[name]:
                    family = socket.AF_INET6 if ':' in address else socket.AF_INET
                    if kind == (28 if family == socket.AF_INET6 else 1):
                        packed = socket.inet_pton(family, address)
                        answers.append(b'\xc0\x0c' + struct.pack('!HHIH', kind, 1, 0, len(packed)) + packed)
                flags = 0x8180 if records[name] else 0x8183
                reply = (packet[:2] + struct.pack('!HHHHH', flags, 1, len(answers), 0, 0)
                         + packet[12:offset + 4] + b''.join(answers))
            server.sendto(reply, peer)


if __name__ == '__main__':
    if (BASE / 'counts.json').exists():
        COUNTS.update(json.loads((BASE / 'counts.json').read_text()))
    else:
        (BASE / 'counts.json').write_text('{}')
    for cls, address in ((Server, '0.0.0.0'), (Server6, '::')):
        for port in (80, 443, 8080):
            instance = cls((address, port), Handler)
            threading.Thread(target=instance.serve_forever, daemon=True).start()
    threading.Thread(target=dns, daemon=True).start()
    (BASE / 'ready').touch()
    while True:
        time.sleep(30)
