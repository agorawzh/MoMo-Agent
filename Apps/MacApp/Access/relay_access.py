"""Outbound E2E connector. The relay never receives a device grant or plaintext API frame."""
import asyncio
import base64
import hashlib
import io
import json
import os
import random
import re
import secrets
import tempfile
import time

from aiohttp import ClientError, ClientSession, ClientTimeout, WSMsgType
from cryptography.exceptions import InvalidTag
from pairing_store import endpoint
from relay_crypto import RelayCipher, routing_token
from rtc_transport import permitted_route


class RelayTunnel:
    STABILITY_RESET_SECONDS = 30.0
    INITIAL_RETRY_DELAY = 1.0
    MAX_RETRY_DELAY = 60.0
    IDLE_ROOM_SECONDS = 180.0
    HANDSHAKE_TIMEOUT_SECONDS = 15.0
    CONTROL_SEND_TIMEOUT_SECONDS = 10.0
    PRUNE_INTERVAL_SECONDS = 5.0
    MAX_REQUEST_BODY_BYTES = 8 * 1024 * 1024
    MAX_ATTACHMENT_REQUEST_BODY_BYTES = 50 * 1024 * 1024
    MAX_REQUEST_CHUNK_BYTES = 64 * 1024
    MAX_PENDING_UPLOADS_PER_ROOM = 8

    def _max_request_body_bytes(self, method, path):
        if method == 'POST' and path == '/momo/v1/conversation/attachments':
            return self.MAX_ATTACHMENT_REQUEST_BODY_BYTES
        return self.MAX_REQUEST_BODY_BYTES

    def __init__(self, directory, port, url, registration_key='', *, _allow_loopback=False, native_managed=False):
        if not isinstance(url, str) or not (url.startswith('https://') or _allow_loopback and url.startswith('http://127.0.0.1:')):
            raise ValueError('Relay requires HTTPS')
        self.url = endpoint(url)
        if not isinstance(registration_key, str) or len(registration_key) > 4096 or any(ord(c) < 32 for c in registration_key):
            raise ValueError('Invalid registration key')
        self.registration_key = registration_key
        self.native_managed = bool(native_managed)
        # Keep the room stable through restarts and switching back to this relay.
        file = directory / ('relay-' + hashlib.sha256(self.url.encode()).hexdigest()[:24] + '.json')
        if file.exists():
            self.code = json.loads(file.read_text())['code']
            if not re.fullmatch(r'[A-Za-z0-9_-]{43}', self.code):
                raise ValueError('Invalid relay identity')
        else:
            self.code = secrets.token_urlsafe(32)
            with open(file, 'x', opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
                json.dump({'code': self.code}, output)
        self.port = port
        self.state = dict(
            state='stopped', endpoint=None, mode='relay', provider='alma-relay',
            error=None, configured_endpoint=self.url,
            reconnect_count=0, connected_since=None, active_rooms=0,
        )
        self.worker = None
        self._active_socket = None
        self._wake_event = None

    async def wake(self):
        """Force immediate reconnect after host sleep/wake or network path change."""
        if self._wake_event is not None:
            self._wake_event.set()
        sock = self._active_socket
        if sock is not None and not getattr(sock, 'closed', True):
            try:
                await asyncio.wait_for(sock.close(), 2.0)
            except Exception:
                pass

    def _next_retry_delay(self, current_delay: float, connected_duration: float) -> tuple[float, float]:
        """Orca/T3 stability-window backoff: reset delay only after sustained uptime, with jitter."""
        base = self.INITIAL_RETRY_DELAY if connected_duration >= self.STABILITY_RESET_SECONDS else current_delay
        sleep_seconds = base * random.uniform(0.75, 1.25)
        next_delay = min(base * 2.0, self.MAX_RETRY_DELAY)
        return sleep_seconds, next_delay

    async def start(self):
        if self.native_managed:
            if self.state.get('state') in ('stopped', 'needs_setup'):
                self.state.update(state='starting', endpoint=None, error=None, connected_since=None, active_rooms=0)
            return
        if self.worker and not self.worker.done():
            return
        self.state.update(state='starting', endpoint=None, error=None, connected_since=None, active_rooms=0)
        self.worker = asyncio.create_task(self.run())

    async def stop(self):
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
            self.worker = None
        self._active_socket = None
        self._wake_event = None
        self.state.update(state='stopped', endpoint=None, error=None, connected_since=None, active_rooms=0)

    def report(self, body):
        """Accept live connection status reported by the native macOS Swift URLSessionWebSocketTask host."""
        state = body.get('state')
        if state not in ('stopped', 'starting', 'connected', 'reconnecting', 'needs_setup'):
            raise ValueError('Invalid relay state')
        ep = self.url if state in ('connected', 'reconnecting') else None
        raw_error = body.get('error')
        error = str(raw_error)[:500] if raw_error else None
        reconnect_count = body.get('reconnect_count')
        if not isinstance(reconnect_count, int) or reconnect_count < 0:
            reconnect_count = self.state.get('reconnect_count', 0)
        active_rooms = body.get('active_rooms')
        if not isinstance(active_rooms, int) or active_rooms < 0:
            active_rooms = 0
        connected_since = body.get('connected_since') if state == 'connected' else None
        if connected_since is not None and not isinstance(connected_since, (int, float)):
            connected_since = None
        self.state.update(
            state=state,
            endpoint=ep,
            error=error,
            reconnect_count=reconnect_count,
            connected_since=connected_since,
            active_rooms=active_rooms,
        )

    async def run(self):
        token_hash = hashlib.sha256(routing_token(self.code).encode()).hexdigest()
        delay = self.INITIAL_RETRY_DELAY
        self._wake_event = asyncio.Event()
        async with ClientSession(timeout=ClientTimeout(total=None, sock_connect=10), trust_env=False) as session:
            while True:
                self._wake_event.clear()
                connected_mono = None
                try:
                    async with session.ws_connect(self.url.replace('https://', 'wss://', 1).replace('http://', 'ws://', 1) + '/agent?th=' + token_hash,
                                                  heartbeat=15, max_msg_size=1024 * 1024) as socket:
                        self._active_socket = socket
                        try:
                            await asyncio.wait_for(
                                socket.send_json(dict(t='register', tokenHash=token_hash, name='MoMo Agent', key=self.registration_key)),
                                self.CONTROL_SEND_TIMEOUT_SECONDS,
                            )
                            message = await asyncio.wait_for(socket.receive(), 15)
                            if message.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                                if socket.close_code in (4000, 4002, 4003, 4401):
                                    self.state.update(state='needs_setup', endpoint=None, error='中继拒绝连接，请检查地址与注册密钥。', connected_since=None, active_rooms=0)
                                    return
                                raise ClientError(f'Transient relay close during registration ({socket.close_code})')
                            registration = message.json() if message.type == WSMsgType.TEXT else None
                            if not isinstance(registration, dict) or registration.get('t') != 'registered':
                                self.state.update(state='needs_setup', endpoint=None, error='中继拒绝连接，请检查地址与注册密钥。', connected_since=None, active_rooms=0)
                                return
                            connected_mono = time.monotonic()
                            self.state.update(state='connected', endpoint=self.url, error=None, connected_since=time.time(), active_rooms=0)
                            await self.serve(socket, session)
                            if socket.close_code in (4000, 4002, 4003, 4401):
                                self.state.update(state='needs_setup', endpoint=None, error='中继身份被替换或拒绝，请检查配置后重新连接。', connected_since=None, active_rooms=0)
                                return
                        finally:
                            if self._active_socket is socket:
                                self._active_socket = None
                except (OSError, ClientError, asyncio.TimeoutError, ValueError):
                    pass
                connected_duration = (time.monotonic() - connected_mono) if connected_mono is not None else 0.0
                if self._wake_event.is_set():
                    delay = self.INITIAL_RETRY_DELAY
                    sleep_seconds = 0.05
                else:
                    sleep_seconds, delay = self._next_retry_delay(delay, connected_duration)
                self.state.update(
                    state='reconnecting',
                    error='中继连接中断，正在重试。',
                    connected_since=None,
                    active_rooms=0,
                    reconnect_count=self.state.get('reconnect_count', 0) + 1,
                )
                if not self._wake_event.is_set():
                    try:
                        await asyncio.wait_for(self._wake_event.wait(), timeout=sleep_seconds)
                        delay = self.INITIAL_RETRY_DELAY
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(sleep_seconds)

    async def serve(self, socket, session):
        rooms = {}
        socket_lock = asyncio.Lock()

        async def send_control(frame):
            async with socket_lock:
                await asyncio.wait_for(socket.send_json(frame), self.CONTROL_SEND_TIMEOUT_SECONDS)

        def close_upload(upload):
            if upload and upload.get('spool') is not None:
                try:
                    upload['spool'].close()
                except Exception:
                    pass

        async def close_room(room_id):
            room = rooms.pop(room_id, None)
            self.state['active_rooms'] = len(rooms)
            if room:
                for upload in room['uploads'].values():
                    close_upload(upload)
                room['uploads'].clear()
                for task in room['tasks'].values(): task.cancel()
                await asyncio.gather(*room['tasks'].values(), return_exceptions=True)

        async def abort_wedged_socket():
            try:
                await asyncio.wait_for(socket.close(), 2)
            except Exception:
                pass

        async def prune():
            while True:
                await asyncio.sleep(self.PRUNE_INTERVAL_SECONDS)
                now = time.monotonic()
                for room_id, room in list(rooms.items()):
                    unready_expired = (not room['cipher'].ready) and (now - room['created'] > self.HANDSHAKE_TIMEOUT_SECONDS)
                    idle_expired = (
                        room['cipher'].ready
                        and not room['tasks']
                        and not room['uploads']
                        and (now - room['last_active'] > self.IDLE_ROOM_SECONDS)
                    )
                    if unready_expired or idle_expired:
                        await close_room(room_id)
                        try:
                            await send_control(dict(t='wclose', id=room_id, code=1008 if unready_expired else 1000))
                        except (OSError, ClientError, asyncio.TimeoutError):
                            await abort_wedged_socket()
                            return

        watchdog = asyncio.create_task(prune())
        try:
            async for message in socket:
                if message.type != WSMsgType.TEXT:
                    continue
                frame = message.json()
                if not isinstance(frame, dict): raise ValueError('Invalid relay frame')
                kind, room_id = frame.get('t'), frame.get('id')
                if not isinstance(room_id, str) or len(room_id) > 128:
                    continue
                if kind == 'wopen':
                    if frame.get('path') != '/__alma_e2e__' or room_id in rooms or len(rooms) >= 64:
                        await send_control(dict(t='werr', id=room_id, message='E2E required'))
                        continue
                    now = time.monotonic()
                    rooms[room_id] = dict(cipher=RelayCipher(self.code), tasks={}, uploads={}, created=now, last_active=now, lock=asyncio.Lock(), socket_lock=socket_lock)
                    self.state['active_rooms'] = len(rooms)
                    await send_control(dict(t='wopened', id=room_id))
                elif kind == 'wclose':
                    await close_room(room_id)
                elif kind == 'hreq':
                    # Never let a relay bypass encryption and impersonate a paired phone.
                    await send_control(dict(t='hres', id=room_id, status=403, headers={}))
                    await send_control(dict(t='hend', id=room_id))
                elif kind == 'wmsg' and room_id in rooms:
                    room = rooms[room_id]
                    room['last_active'] = time.monotonic()
                    try:
                        if 's' in frame:
                            if len(frame['s']) > 2048: raise ValueError('Handshake too large')
                            reply = room['cipher'].handshake(json.loads(frame['s']))
                            if reply: await send_control(dict(t='wmsg', id=room_id, s=json.dumps(reply)))
                        else:
                            inner = room['cipher'].open(base64.b64decode(frame['b'], validate=True))
                            request_id = inner.get('id')
                            if not isinstance(request_id, str) or len(request_id) > 128: raise ValueError('Invalid request ID')
                            frame_type = inner.get('t')
                            if frame_type == 'hcancel':
                                close_upload(room['uploads'].pop(request_id, None))
                                task = room['tasks'].get(request_id)
                                if task: task.cancel()
                            elif frame_type == 'hreq':
                                if request_id in room['tasks'] or request_id in room['uploads'] or len(room['tasks']) >= 32:
                                    raise ValueError('Request limit')
                                task = asyncio.create_task(self.forward(socket, session, room_id, room, inner))
                                room['tasks'][request_id] = task
                                def _on_done(_, target_room=room, key=request_id):
                                    target_room['tasks'].pop(key, None)
                                    target_room['last_active'] = time.monotonic()
                                task.add_done_callback(_on_done)
                            elif frame_type == 'hreq_start':
                                if (request_id in room['tasks'] or request_id in room['uploads']
                                        or len(room['uploads']) >= self.MAX_PENDING_UPLOADS_PER_ROOM
                                        or len(room['tasks']) >= 32):
                                    raise ValueError('Upload limit')
                                up_method = inner.get('method')
                                up_path = inner.get('path')
                                up_limit = self._max_request_body_bytes(up_method, up_path)
                                use_spool = up_limit > self.MAX_REQUEST_BODY_BYTES
                                room['uploads'][request_id] = dict(
                                    id=request_id,
                                    method=up_method,
                                    path=up_path,
                                    headers=inner.get('headers', {}),
                                    limit=up_limit,
                                    size=0,
                                    spool=tempfile.SpooledTemporaryFile(max_size=2 * 1024 * 1024) if use_spool else None,
                                    buf=None if use_spool else bytearray(),
                                )
                            elif frame_type == 'hreq_chunk':
                                upload = room['uploads'].get(request_id)
                                if upload is None: raise ValueError('Unknown upload chunk')
                                raw_chunk = base64.b64decode(inner.get('b', ''), validate=True)
                                if len(raw_chunk) > self.MAX_REQUEST_CHUNK_BYTES:
                                    raise ValueError('Request chunk too large')
                                if upload['size'] + len(raw_chunk) > upload['limit']:
                                    raise ValueError('Request body exceeds relay limit')
                                upload['size'] += len(raw_chunk)
                                if upload['spool'] is not None:
                                    upload['spool'].write(raw_chunk)
                                else:
                                    upload['buf'].extend(raw_chunk)
                            elif frame_type == 'hreq_end':
                                upload = room['uploads'].pop(request_id, None)
                                if upload is None or request_id in room['tasks'] or len(room['tasks']) >= 32:
                                    close_upload(upload)
                                    raise ValueError('Invalid upload completion')
                                assembled = dict(
                                    id=request_id,
                                    method=upload['method'],
                                    path=upload['path'],
                                    headers=upload['headers'],
                                )
                                if upload['spool'] is not None:
                                    upload['spool'].seek(0)
                                    assembled['body_spool'] = upload['spool']
                                    assembled['body_size'] = upload['size']
                                else:
                                    assembled['raw_body'] = bytes(upload['buf'])
                                task = asyncio.create_task(self.forward(socket, session, room_id, room, assembled))
                                room['tasks'][request_id] = task
                                def _on_done(_, target_room=room, key=request_id):
                                    target_room['tasks'].pop(key, None)
                                    target_room['last_active'] = time.monotonic()
                                task.add_done_callback(_on_done)
                            else: raise ValueError('Unsupported application frame')
                    except (ValueError, KeyError, TypeError, InvalidTag):
                        await close_room(room_id)
                        await send_control(dict(t='wclose', id=room_id, code=1008))
        finally:
            watchdog.cancel()
            await asyncio.gather(watchdog, return_exceptions=True)
            for room_id in list(rooms): await close_room(room_id)
            self.state['active_rooms'] = 0

    async def forward(self, socket, session, room_id, room, request):
        socket_lock = room.get('socket_lock')
        async def send(frame):
            # Keep the directional counter and socket write ordered: room['lock'] -> socket_lock.
            async with room['lock']:
                wire = room['cipher'].seal(dict(frame, id=request['id']))
                payload = dict(t='wmsg', id=room_id, b=base64.b64encode(wire).decode())
                try:
                    if socket_lock is not None:
                        async with socket_lock:
                            await asyncio.wait_for(socket.send_json(payload), self.CONTROL_SEND_TIMEOUT_SECONDS)
                    else:
                        await asyncio.wait_for(socket.send_json(payload), self.CONTROL_SEND_TIMEOUT_SECONDS)
                except (OSError, ClientError, asyncio.TimeoutError):
                    try:
                        await asyncio.wait_for(socket.close(), 2)
                    except Exception:
                        pass
                    raise
                room['last_active'] = time.monotonic()

        body_spool = request.get('body_spool')
        try:
            method, path = request.get('method'), request.get('path')
            pair = isinstance(path, str) and ((method == 'POST' and path == '/pair/requests') or
                   (method == 'GET' and (path == '/pair/identity' or re.fullmatch(r'/pair/requests/[a-f0-9-]{36}', path))))
            if not isinstance(path, str) or not path.startswith('/') or path.startswith('//') or '#' in path or '\\' in path:
                raise ValueError('Invalid path')
            if not pair and permitted_route(method, path) is None:
                raise ValueError('Route not permitted')
            body_limit = self._max_request_body_bytes(method, path)
            source = request.get('headers', {})
            if not isinstance(source, dict): raise ValueError('Invalid headers')
            allowed = {
                'authorization', 'content-type', 'accept', 'last-event-id', 'idempotency-key',
                'range', 'x-momo-chunk-meta', 'x-momo-filename', 'x-momo-device-kind',
            }
            headers = {k: v for k, v in source.items() if k.lower() in allowed}
            headers['Accept-Encoding'] = 'identity'
            if body_spool is not None:
                body_size = int(request.get('body_size', 0))
                if body_size > body_limit:
                    raise ValueError('Request body exceeds relay limit')
                headers['Content-Length'] = str(body_size)
                async def _spool_reader():
                    while True:
                        chunk = body_spool.read(64 * 1024)
                        if not chunk:
                            break
                        yield chunk
                payload_data = _spool_reader() if body_size > 0 else None
            elif 'raw_body' in request:
                body = request['raw_body']
                if len(body) > body_limit:
                    raise ValueError('Request body exceeds relay limit')
                payload_data = io.BytesIO(body) if body else None
            else:
                body = base64.b64decode(request.get('b', ''), validate=True)
                if len(body) > 512 * 1024:
                    raise ValueError('Request body exceeds relay limit')
                payload_data = io.BytesIO(body) if body else None
            is_attachment_route = path == '/momo/v1/conversation/attachments' or path.startswith('/momo/v1/conversation/attachments/')
            sock_read = 300 if is_attachment_route else 125
            async with session.request(method, f'http://127.0.0.1:{self.port}' + path, data=payload_data,
                                       headers=headers, allow_redirects=False,
                                       timeout=ClientTimeout(total=None, sock_connect=5, sock_read=sock_read)) as response:
                outgoing = {
                    k.lower(): v for k, v in response.headers.items()
                    if k.lower() in (
                        'content-type', 'retry-after', 'cache-control',
                        'accept-ranges', 'content-range', 'x-momo-chunk-recorded-at',
                    )
                }
                await send(dict(t='hres', status=response.status, headers=outgoing))
                async for chunk in response.content.iter_chunked(32768):
                    await send(dict(t='hchunk', b=base64.b64encode(chunk).decode()))
                await send(dict(t='hend'))
        except asyncio.CancelledError:
            raise
        except (OSError, ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError):
            # Do not echo URLs, credentials, headers or internal connection errors.
            try: await send(dict(t='herr', message='Request failed'))
            except (OSError, ClientError, asyncio.TimeoutError): pass
        finally:
            if body_spool is not None:
                try:
                    body_spool.close()
                except Exception:
                    pass
