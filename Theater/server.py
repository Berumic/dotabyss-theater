"""Loopback-only HTTP/1.1 server for UI, decoded audio streams, and 60fps Live2D frames."""
import json, logging, secrets, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote


def start_server(theater, html_loader):
    token = secrets.token_urlsafe(18)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, fmt, *args):
            pass

        def handle_one_request(self):
            try:
                super().handle_one_request()
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                # WebView may discard an idle keep-alive connection when the window closes.
                self.close_connection = True

        def _authorized(self, qs):
            vals = qs.get('t')
            if vals and secrets.compare_digest(vals[0], token):
                return True
            hdr = self.headers.get('X-Token', '')
            return bool(hdr) and secrets.compare_digest(hdr, token)

        def _send(self, code, body, ctype, extra=None):
            if isinstance(body, str):
                body = body.encode('utf8')
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Connection', 'keep-alive')
            if extra:
                for k, v in extra.items():
                    self.send_header(k, v)
            self.end_headers()
            if body:
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                    pass

        def _send_bytes_range(self, data, ctype, cache_sec=300):
            total = len(data)
            rng = self.headers.get('Range')
            headers = {'Accept-Ranges': 'bytes', 'Cache-Control': f'private, max-age={cache_sec}'}
            if rng and rng.startswith('bytes='):
                part = rng[6:].split(',')[0].strip()
                lo_s, _, hi_s = part.partition('-')
                lo = int(lo_s) if lo_s else 0
                hi = int(hi_s) if hi_s else total - 1
                lo = max(0, min(lo, total - 1))
                hi = max(lo, min(hi, total - 1))
                chunk = data[lo:hi + 1]
                headers['Content-Range'] = f'bytes {lo}-{hi}/{total}'
                self._send(206, chunk, ctype, headers)
                return
            self._send(200, data, ctype, headers)

        def do_GET(self):
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if not self._authorized(qs):
                self._send(403, b'forbidden', 'text/plain')
                return
            path = parsed.path
            try:
                if path == '/' or path == '/index.html':
                    html = html_loader(token)
                    self._send(200, html, 'text/html; charset=utf-8', {'Cache-Control': 'no-store'})
                    return
                parts = [unquote(p) for p in path.strip('/').split('/')]
                if len(parts) == 3 and parts[0] == 'audio':
                    kind, cue = parts[1], parts[2]
                    if kind not in ('voice', 'bgv', 'bgm', 'se'):
                        self._send(404, b'', 'text/plain')
                        return
                    data = theater.audio_wav(kind, cue)
                    if not data:
                        self._send(404, b'', 'text/plain')
                        return
                    self._send_bytes_range(data, 'audio/wav', cache_sec=600)
                    return
                if len(parts) == 3 and parts[0] == 'l2d' and parts[1] == 'open':
                    sess = theater.l2d_session(parts[2])
                    if not sess:
                        self._send(404, b'{}', 'application/json')
                        return
                    self._send(200, json.dumps(sess.layout(), separators=(',', ':')), 'application/json')
                    return
                if len(parts) == 4 and parts[0] == 'l2d' and parts[1] == 'tex':
                    sess = theater.l2d_session(parts[2])
                    if not sess:
                        self._send(404, b'', 'text/plain')
                        return
                    png = sess.texture_png(int(parts[3]))
                    if not png:
                        self._send(404, b'', 'text/plain')
                        return
                    self._send(200, png, 'image/png', {'Cache-Control': 'private, max-age=600'})
                    return
                if len(parts) == 2 and parts[0] == 'stand':
                    face = (qs.get('face') or ['normal'])[0]
                    data, stand = theater._image_data('art', parts[1], face)
                    if not data:
                        self._send(404, b'', 'text/plain')
                        return
                    self._send(200, data, 'image/webp', {
                        'Cache-Control': 'no-store',
                        'X-Stand-Layout': json.dumps(stand, separators=(',', ':')),
                    })
                    return
                if len(parts) == 4 and parts[0] == 'preview' and parts[1] == 'sprite':
                    kind, art_id = parts[2], parts[3]
                    face = (qs.get('face') or ['default'])[0]
                    pose = (qs.get('pose') or ['0'])[0]
                    parts_state = None
                    parts_raw = (qs.get('parts') or [''])[0].strip()
                    if parts_raw:
                        try:
                            parsed = json.loads(parts_raw)
                            if isinstance(parsed, dict):
                                parts_state = parsed
                        except ValueError:
                            parts_state = {}
                            for tok in parts_raw.split(','):
                                if '=' in tok:
                                    pk, _, pv = tok.partition('=')
                                    pk = pk.strip()
                                    if pk:
                                        parts_state[pk] = pv.strip().lower() not in ('0', 'false', 'off', 'no')
                    data = theater.preview_sprite_webp(kind, art_id, face=face, pose=pose, parts_state=parts_state)
                    if not data:
                        self._send(404, b'', 'text/plain')
                        return
                    self._send(200, data, 'image/webp', {'Cache-Control': 'private, max-age=300'})
                    return
                if len(parts) == 3 and parts[0] == 'preview' and parts[1] == 'bg_thumb':
                    data = theater.preview_bg_thumb_webp(parts[2])
                    if not data:
                        self._send(404, b'', 'text/plain')
                        return
                    self._send(200, data, 'image/webp', {'Cache-Control': 'private, max-age=600'})
                    return
                if len(parts) == 3 and parts[0] == 'preview' and parts[1] == 'bg':
                    data = theater.preview_bg_webp(parts[2])
                    if not data:
                        self._send(404, b'', 'text/plain')
                        return
                    self._send(200, data, 'image/webp', {'Cache-Control': 'private, max-age=600'})
                    return
                self._send(404, b'', 'text/plain')
            except Exception:
                logging.exception('HTTP GET error %s', path)
                self._send(500, b'', 'text/plain')

        def do_POST(self):
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if not self._authorized(qs):
                self._send(403, b'forbidden', 'text/plain')
                return
            length = int(self.headers.get('Content-Length') or 0)
            raw = self.rfile.read(min(length, 65536)) if length > 0 else b'{}'
            try:
                body = json.loads(raw.decode('utf8')) if raw else {}
            except ValueError:
                body = {}
            parts = [unquote(p) for p in parsed.path.strip('/').split('/')]
            try:
                if len(parts) == 3 and parts[0] == 'l2d' and parts[1] == 'reset':
                    sess = theater.l2d_session(parts[2])
                    if not sess:
                        self._send(404, b'', 'application/octet-stream')
                        return
                    sess.reset_to(
                        scene=body.get('scene'),
                        motions=body.get('motions'),
                        prefer_loop=bool(body.get('preferLoop')),
                    )
                    frame, _ = sess.step(0.0)
                    self._send(200, frame, 'application/octet-stream')
                    return
                if len(parts) == 3 and parts[0] == 'l2d' and parts[1] == 'step':
                    sess = theater.l2d_session(parts[2])
                    if not sess:
                        self._send(404, b'', 'application/octet-stream')
                        return
                    frame, fired = sess.step(
                        dt=body.get('dt', 0.016),
                        mouth=body.get('mouth', 0.0),
                        triggers=body.get('triggers'),
                    )
                    extra = {'X-SE': json.dumps(fired, separators=(',', ':'))} if fired else None
                    self._send(200, frame, 'application/octet-stream', extra)
                    return
                self._send(404, b'', 'text/plain')
            except Exception:
                logging.exception('HTTP POST error %s', parsed.path)
                self._send(500, b'', 'text/plain')

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    port = server.server_address[1]
    base_url = f'http://127.0.0.1:{port}'
    theater.set_media(base_url, token)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, base_url, token
