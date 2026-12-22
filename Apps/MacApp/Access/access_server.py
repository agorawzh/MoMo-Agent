"""Owned remote boundary: local control, explicit device grants, SSE passthrough."""
import argparse
import base64
import asyncio
import hmac
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import secrets
import sys
import time

from aiohttp import ClientConnectorError, ClientError, ClientSession, ClientTimeout, web
# Isolated Python omits the script directory; import siblings from this signed bundle.
if sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from pairing_store import PairingStore, is_tailnet_endpoint
from tunnel import TunnelLifecycle, EmbeddedTailscale
from relay_access import RelayTunnel
from rtc_transport import RTCTransport, permitted_route
from desktop_control import DesktopBridge, DesktopFrameFeed


AUDIO_UPLOAD_PATHS = {'/context/v1/audio/chunks', '/context/v1/audio/chunks/batch'}
ATTACHMENT_UPLOAD_PATH = '/momo/v1/conversation/attachments'
MAX_ATTACHMENT_UPLOAD_BYTES = 50 * 1024 * 1024
UPLOAD_STAGE = web.RequestKey('audio-upload-stage', str)
UPLOAD_ERROR = web.RequestKey('audio-upload-error', str)


class AccessService:
    def __init__(self, data, *, native_relay=False):
        self.data = Path(data)
        self.connection = json.loads((self.data / 'connection.json').read_text())
        self.key = (self.data / 'api-key').read_text().strip()
        self.port = self.connection['port'] + 2
        if self.port + 1 > 65535: raise ValueError('Runtime port must leave three additional local ports')
        self.store = PairingStore(self.data / 'access')
        self.tunnel = TunnelLifecycle(self.data / 'access', self.port, native_relay=native_relay)
        self.store.invalidate_invitations()
        self.invitation = None
        self.paired_device_id = None
        self.session = None
        self.rtc = RTCTransport(self)
        self.desktop = DesktopBridge(self)
        self.last_stall = None
        # Per-process epoch token (Orca stale-handle guard): clients detect daemon restarts and resync state.
        self.runtime_epoch = secrets.token_hex(8)

    async def monitor_event_loop_stall(self):
        """Record severe Mac event-loop/CPU stalls so mobile clients distinguish host freeze from network drops."""
        interval = 1.0
        while True:
            t0 = time.monotonic()
            await asyncio.sleep(interval)
            drift = time.monotonic() - t0 - interval
            if drift >= 2.0:
                try:
                    load_avg = round(os.getloadavg()[0], 2)
                except OSError:
                    load_avg = None
                self.last_stall = {
                    'duration_ms': int(round(drift * 1000)),
                    'load_average': load_avg,
                    'cpu_count': os.cpu_count() or 1,
                    'recorded_at': time.time(),
                }

    def connection_metadata(self):
        endpoints = []
        ep = self.provider.state.get('endpoint') or self.provider.state.get('configured_endpoint')
        if self.provider.state.get('state') != 'stopped' and ep:
            if isinstance(self.provider, EmbeddedTailscale) and is_tailnet_endpoint(ep):
                endpoints.append({'base_url': ep, 'data_url': ep + '/context', 'network': 'tailscale'})
            elif isinstance(self.provider, RelayTunnel) and self.provider.url and self.provider.code:
                endpoints.append({
                    'base_url': self.provider.url,
                    'data_url': self.provider.url + '/context',
                    'network': 'relay',
                    'relay_code': self.provider.code,
                })
            elif self.provider.state.get('state') in ('connected', 'reconnecting') and ep.startswith('https://'):
                endpoints.append({'base_url': ep, 'data_url': ep + '/context'})
        backup = self.tunnel.backup_relay
        backup_enabled = bool(backup and self.tunnel.backup_relay_enabled)
        if (backup_enabled
                and backup.url
                and backup.code
                and backup.url != ep):
            endpoints.append({
                'base_url': backup.url,
                'data_url': backup.url + '/context',
                'network': 'relay',
                'relay_code': backup.code,
            })
        stall = self.last_stall
        if stall and time.time() - stall.get('recorded_at', 0) > 300:
            stall = None
            self.last_stall = None
        meta = {'runtime_epoch': self.runtime_epoch, 'backup_relay_enabled': backup_enabled}
        if endpoints:
            meta['direct_endpoints'] = endpoints
        if stall:
            meta['last_stall'] = stall
        return meta

    @property
    def provider(self): return self.tunnel.provider

    async def probe(self, url):
        try:
            async with self.session.get(url + '/pair/identity', allow_redirects=False, timeout=ClientTimeout(total=3)) as r:
                identity = await r.json()
                return r.status == 200 and identity.get('instance_id') == self.connection['instance_id']
        except (OSError, ClientError, ValueError, asyncio.TimeoutError): return False

    async def maintain_tunnel(self):
        while True:
            await self.tunnel.tick(self.probe)
            await self.rtc.prune()
            await asyncio.sleep(5)

    def public_connection(self, url):
        return {**{k: self.connection[k] for k in ('workspace_id', 'assistant_id', 'instance_id')},
                'base_url': url, 'data_url': url + '/context', 'event_transport': 'sse',
                **({'network': 'tailscale'} if isinstance(self.provider, EmbeddedTailscale) and is_tailnet_endpoint(url) else
                   {'network': 'relay', 'relay_code': self.provider.code} if isinstance(self.provider, RelayTunnel) and url == self.provider.url else {})}

    async def upstream(self, method, path, body=None, context=False, headers=None, streaming=False):
        url = self.connection['data_url' if context else 'base_url'] + path
        h = {'Authorization': 'Bearer ' + self.key,
             'X-MoMo-Session-Key': 'momo:' + self.connection['assistant_id']}
        if headers:
            h.update(headers)
        if not any(k.lower() == 'content-type' for k in h):
            h['Content-Type'] = 'application/json'
        stream_read = 300 if method == 'POST' else 45
        long_speech_op = context and path.startswith(('/v1/audio/', '/v1/speech/', '/v1/voiceprints/', '/v1/transcription/'))
        long_connector_op = context and path.startswith('/v1/connectors')
        long_diagnostics_op = (not context) and path.startswith('/momo/v1/diagnostics/')
        long_attachment_op = (not context) and (
            path == ATTACHMENT_UPLOAD_PATH or path.startswith('/momo/v1/conversation/attachments/')
        )
        total_timeout = (
            300 if ((context and path == '/v1/connectors/sync') or long_attachment_op)
            else (120 if (long_speech_op or long_connector_op or long_diagnostics_op) else 60)
        )
        timeout = ClientTimeout(total=None, sock_connect=10, sock_read=stream_read) if streaming else ClientTimeout(total=total_timeout, sock_connect=10)
        return await self.session.request(method, url, data=body, headers=h, allow_redirects=False, timeout=timeout)

    async def status(self):
        online = False
        try:
            async with await self.upstream('GET', '/v1/capabilities') as r: online = r.status == 200
        except (OSError, ClientError, asyncio.TimeoutError): pass
        url = self.provider.state['endpoint']
        if self.invitation and (self.invitation['expires'] <= time.time() or
                self.invitation['endpoint'] != url and not self.invitation['endpoint'].startswith('http://127.0.0.1:')):
            self.store.invalidate_invitations(); self.invitation = None
        return {'agent_online': online, 'tunnel': self.provider.state, 'backup_relay': self.tunnel.backup_relay_state(),
                'devices': self.store.devices(),
                'invitation': self.invitation, 'paired_device_id': self.paired_device_id,
                'connection': self.public_connection(f'http://127.0.0.1:{self.port}'), 'webrtc': self.rtc.status()}

    def token(self, request):
        auth = request.headers.get('Authorization', '')
        return auth[7:] if auth.startswith('Bearer ') else ''

    async def public(self, request):
        path = request.path
        if path == '/pair/identity' and request.method == 'GET':
            return web.json_response({'application': 'MoMoAgent', 'instance_id': self.connection['instance_id']})
        if not self.tunnel.enabled: raise web.HTTPServiceUnavailable(reason='Remote access is disabled')
        if path == '/pair/requests' and request.method == 'POST':
            if request.content_length is None or request.content_length > 16384: raise web.HTTPRequestEntityTooLarge(max_size=16384, actual_size=request.content_length or 0)
            body = await request.json()
            return web.json_response(self.store.request(body['invitation_id'], body['name'], self.token(request)))
        if re.fullmatch(r'/pair/requests/[a-f0-9-]{36}', path) and request.method == 'GET':
            result = self.store.claim(path.rsplit('/', 1)[1], self.token(request))
            if result['state'] == 'approved':
                # Public endpoint comes from the local invitation, never an untrusted Host header.
                row = self.store.db.execute('SELECT endpoint FROM devices WHERE id=?', (result['id'],)).fetchone()
                result['connection'] = self.public_connection(row['endpoint'])
            return web.json_response(result)
        if not self.store.authorized(self.token(request)): raise web.HTTPUnauthorized()
        if path == '/transport/v1/config' and request.method == 'GET':
            return web.json_response(self.rtc.configuration())
        if path == '/transport/v1/offer' and request.method == 'POST':
            if request.content_length is None or request.content_length > 147456:
                raise web.HTTPRequestEntityTooLarge(max_size=147456, actual_size=request.content_length or 0)
            return web.json_response(await self.rtc.offer(self.token(request), await request.json()))
        if path == '/desktop/v2/offer' and request.method == 'POST' and not request.query_string:
            if request.content_length is None or request.content_length > 147456:
                raise web.HTTPRequestEntityTooLarge(max_size=147456, actual_size=request.content_length or 0)
            code, result = await self.desktop.handle('POST', path, await request.read(), self.token(request))
            return web.json_response(result, status=code)
        if path.startswith('/desktop/v1/'):
            if permitted_route(request.method, path) is None or request.query_string: raise web.HTTPNotFound()
            if path == '/desktop/v1/frames': return await self.desktop_frames(request)
            if request.method == 'POST' and (request.content_length is None or request.content_length > 16_384):
                raise web.HTTPRequestEntityTooLarge(max_size=16_384, actual_size=request.content_length)
            code, result = await self.desktop.handle(request.method, path, await request.read(), self.token(request))
            return web.json_response(result, status=code, headers={'Cache-Control': 'no-store'})
        route = permitted_route(request.method, path + ('?' + request.query_string if request.query_string else ''))
        if route is None: raise web.HTTPNotFound()
        target, context, streaming = route
        if streaming or (request.method == 'POST' and target == '/momo/v1/conversation/messages'
                         and request.headers.get('Accept') == 'text/event-stream'):
            return await self.stream(request, target)
        headers = {'X-MoMo-Device': self.store.device_id(self.token(request)) or 'revoked'}
        for passthrough in ('Idempotency-Key', 'Content-Type', 'Range', 'X-MoMo-Chunk-Meta', 'X-MoMo-Filename', 'X-MoMo-Device-Kind'):
            if passthrough in request.headers:
                headers[passthrough] = request.headers[passthrough]
        if request.method == 'POST' and target == ATTACHMENT_UPLOAD_PATH:
            return await self._proxy_attachment_upload(request, target, headers)
        if request.method == 'GET' and target.startswith('/momo/v1/conversation/attachments/'):
            return await self._proxy_attachment_download(request, target, headers)
        has_body = request.method in ('POST', 'PATCH', 'PUT', 'DELETE')
        if has_body:
            request[UPLOAD_STAGE] = 'receive-body'
        body = await request.read() if has_body else None
        if has_body:
            request[UPLOAD_STAGE] = 'await-mac-headers'
        async with await self.upstream(request.method, target, body, context, headers) as response:
            if has_body:
                request[UPLOAD_STAGE] = 'read-mac-response'
            data = await response.read()
            if path == '/v1/capabilities' and response.status == 200:
                meta = self.connection_metadata()
                if meta:
                    try:
                        parsed = json.loads(data)
                        if isinstance(parsed, dict):
                            parsed['momo_connection'] = meta
                            data = json.dumps(parsed, separators=(',', ':')).encode('utf-8')
                    except (ValueError, TypeError):
                        pass
            if has_body:
                request[UPLOAD_STAGE] = 'mac-response'
            resp_headers = {'Cache-Control': response.headers.get('Cache-Control', 'no-store')}
            for fwd in ('Retry-After', 'Accept-Ranges', 'Content-Range', 'X-MoMo-Chunk-Recorded-At', 'X-Content-Type-Options'):
                if fwd in response.headers:
                    resp_headers[fwd] = response.headers[fwd]
            outgoing = web.Response(status=response.status, body=data, content_type=response.content_type,
                zlib_executor_size=64 * 1024, headers=resp_headers)
            if (
                path in {
                    '/momo/v1/conversation/snapshot',
                    '/momo/v1/conversation/works',
                    '/momo/v1/scheduled-tasks',
                    '/momo/v1/conversation/messages',
                    '/momo/v1/conversation/feedback',
                    '/momo/v1/memories/learned-preferences',
                    '/momo/v1/briefing/reading',
                    '/momo/v1/briefing/editions',
                    '/momo/v1/briefing/edition',
                    '/context/v1/sources',
                    '/context/v1/source',
                    '/context/v1/memories',
                    '/context/v1/summaries', '/context/v1/summaries/lookup',
                    '/context/v1/life-illustrations/manifest',
                    '/context/v1/audio/chunks/batch-status',
                }
                or (path == '/context/v1/audio/chunks' and request.method == 'GET')
            ) and response.status == 200:
                outgoing.headers['Vary'] = 'Accept-Encoding'
                accept_enc = request.headers.get('Accept-Encoding', '').lower()
                if 'gzip' in accept_enc and 'gzip;q=0' not in accept_enc.replace(' ', ''):
                    outgoing.enable_compression(web.ContentCoding.gzip)
                else:
                    outgoing.enable_compression()
            return outgoing

    async def _proxy_attachment_upload(self, request, target, headers):
        if request.content_length is not None and request.content_length > MAX_ATTACHMENT_UPLOAD_BYTES:
            raise web.HTTPRequestEntityTooLarge(
                max_size=MAX_ATTACHMENT_UPLOAD_BYTES,
                actual_size=request.content_length,
            )
        request[UPLOAD_STAGE] = 'await-mac-headers'
        overflow = False
        body_read_error = False

        async def _bounded_chunks():
            nonlocal overflow, body_read_error
            total = 0
            request[UPLOAD_STAGE] = 'receive-body'
            try:
                async for chunk in request.content.iter_chunked(64 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_ATTACHMENT_UPLOAD_BYTES:
                        overflow = True
                        raise web.HTTPRequestEntityTooLarge(
                            max_size=MAX_ATTACHMENT_UPLOAD_BYTES,
                            actual_size=total,
                        )
                    yield chunk
            except web.HTTPRequestEntityTooLarge:
                raise
            except (OSError, ClientError, asyncio.TimeoutError):
                body_read_error = True
                raise
            request[UPLOAD_STAGE] = 'await-mac-headers'

        try:
            async with await self.upstream('POST', target, _bounded_chunks(), False, headers, streaming=True) as response:
                request[UPLOAD_STAGE] = 'read-mac-response'
                data = await response.read()
                request[UPLOAD_STAGE] = 'mac-response'
                resp_headers = {'Cache-Control': response.headers.get('Cache-Control', 'no-store')}
                for fwd in ('Retry-After', 'X-Content-Type-Options'):
                    if fwd in response.headers:
                        resp_headers[fwd] = response.headers[fwd]
                return web.Response(
                    status=response.status,
                    body=data,
                    content_type=response.content_type,
                    headers=resp_headers,
                )
        except web.HTTPRequestEntityTooLarge:
            raise
        except ClientConnectorError:
            request[UPLOAD_STAGE] = 'await-mac-headers'
            raise
        except (OSError, ClientError, asyncio.TimeoutError):
            if overflow:
                raise web.HTTPRequestEntityTooLarge(
                    max_size=MAX_ATTACHMENT_UPLOAD_BYTES,
                    actual_size=MAX_ATTACHMENT_UPLOAD_BYTES + 1,
                )
            if not body_read_error:
                request[UPLOAD_STAGE] = 'await-mac-headers'
            raise

    async def _proxy_attachment_download(self, request, target, headers):
        async with await self.upstream('GET', target, None, False, headers, streaming=True) as upstream:
            if upstream.status != 200:
                err_body = await upstream.read()
                return web.Response(
                    status=upstream.status,
                    body=err_body,
                    content_type=upstream.content_type,
                    headers={'Cache-Control': 'no-store'},
                )
            resp_headers = {
                'Content-Type': upstream.headers.get('Content-Type', 'application/octet-stream'),
                'Cache-Control': upstream.headers.get('Cache-Control', 'no-store'),
            }
            for fwd in ('Content-Length', 'X-Content-Type-Options'):
                if fwd in upstream.headers:
                    resp_headers[fwd] = upstream.headers[fwd]
            response = web.StreamResponse(status=upstream.status, headers=resp_headers)
            await response.prepare(request)
            async for chunk in upstream.content.iter_chunked(64 * 1024):
                if chunk:
                    await response.write(chunk)
            await response.write_eof()
            return response

    async def desktop_frames(self, request):
        feed = DesktopFrameFeed(self.desktop, self.token(request))
        code, packet = await feed.next()
        if code != 200: return web.json_response(packet, status=code)
        response = web.StreamResponse(headers={'Content-Type': feed.content_type, 'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})
        await response.prepare(request)
        for previous in list(self.desktop.feeds.values()):
            if hmac.compare_digest(previous.token, feed.token):
                previous.closed = True; previous.available.set()
        self.desktop.feeds[feed.id] = feed
        # Keep the socket backlog small; never let video occupy the control pool.
        if request.transport: request.transport.set_write_buffer_limits(high=16 * 1024, low=4 * 1024)
        try:
            while self.tunnel.enabled and not feed.closed and self.store.authorized(self.token(request)):
                start = asyncio.get_running_loop().time()
                await asyncio.wait_for(response.write(packet), 3)
                await asyncio.sleep(max(0, 0.1 - (asyncio.get_running_loop().time() - start)))
                code, packet = await feed.next()
                if code != 200: break
        except (OSError, ClientError, asyncio.TimeoutError): pass
        finally: self.desktop.feeds.pop(feed.id, None)
        return response

    async def stream(self, request, path):
        headers = {'Accept': 'text/event-stream', 'X-MoMo-Device': self.store.device_id(self.token(request)) or 'revoked'}
        if 'Last-Event-ID' in request.headers: headers['Last-Event-ID'] = request.headers['Last-Event-ID']
        has_body = request.method == 'POST'
        if has_body:
            request[UPLOAD_STAGE] = 'receive-body'
        body = await request.read() if has_body else None
        if has_body:
            request[UPLOAD_STAGE] = 'await-mac-headers'
        async with await self.upstream(request.method, path, body=body, headers=headers, streaming=True) as upstream:
            if upstream.status != 200:
                if has_body:
                    request[UPLOAD_STAGE] = 'read-mac-response'
                err_body = await upstream.read()
                if has_body:
                    request[UPLOAD_STAGE] = 'mac-response'
                return web.Response(status=upstream.status, body=err_body, content_type='application/json',
                    headers={'Retry-After':upstream.headers['Retry-After']} if 'Retry-After' in upstream.headers else None)
            if has_body:
                request[UPLOAD_STAGE] = 'mac-response'
            response = web.StreamResponse(headers={'Content-Type':'text/event-stream', 'Cache-Control':'no-store', 'X-Accel-Buffering':'no'})
            await response.prepare(request)
            iterator = upstream.content.iter_any().__aiter__()
            pending_chunk = None
            try:
                while self.tunnel.enabled and self.store.authorized(self.token(request)):
                    if pending_chunk is None:
                        pending_chunk = asyncio.create_task(iterator.__anext__())
                    done, _ = await asyncio.wait({pending_chunk}, timeout=10.0)
                    if not (self.tunnel.enabled and self.store.authorized(self.token(request))):
                        break
                    if done:
                        try:
                            chunk = pending_chunk.result()
                        except StopAsyncIteration:
                            pending_chunk = None
                            break
                        pending_chunk = None
                        if chunk:
                            await response.write(chunk)
                    else:
                        # Emit SSE comment heartbeats every 10s during silent upstream turns so neither
                        # Tailscale's reverse-proxy IdleTimeout nor mobile NAT ever drops the stream.
                        await response.write(b': keepalive\n\n')
            except (OSError, ClientError, asyncio.TimeoutError): pass
            finally:
                if pending_chunk is not None and not pending_chunk.done():
                    pending_chunk.cancel()
                    await asyncio.gather(pending_chunk, return_exceptions=True)
            return response

    async def control(self, request):
        if not hmac.compare_digest(self.token(request).encode(), self.key.encode()): raise web.HTTPUnauthorized()
        path = request.path
        if request.method == 'GET' and path == '/status': return web.json_response(await self.status())
        if request.method == 'GET' and path == '/tunnel/relay-config':
            return web.json_response(self.tunnel.relay_config())
        raw = await request.read() if request.can_read_body else b''
        limit = 49152 if path == '/desktop/rtc' else 16384
        if len(raw) > limit: raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=len(raw))
        body = json.loads(raw) if raw else {}
        if path == '/desktop/rtc' and request.method == 'POST':
            if len(json.dumps(body).encode()) > 49152: raise ValueError('Desktop command too large')
            payload = base64.b64decode(body['body'], validate=True)
            if len(payload) > 16384: raise ValueError('Desktop command too large')
            code, result = await self.desktop.control_device(body['viewer'], body['operation'], payload)
            return web.json_response(result, status=code)
        if path == '/tunnel/start':
            await self.tunnel.start()
        elif path == '/tunnel/configure':
            await self.tunnel.configure(body.get('provider', 'embedded'), body.get('endpoint'), body.get('registration_key', ''))
            self.store.invalidate_invitations()
            self.invitation = None; self.paired_device_id = None
        elif path == '/tunnel/stop':
            await self.tunnel.stop()
            await self.rtc.close()
            self.invitation = None
            self.store.invalidate_invitations()
        elif path == '/tunnel/embedded':
            if not isinstance(self.provider, EmbeddedTailscale) or not self.tunnel.enabled: raise ValueError('Embedded access is not enabled')
            self.provider.report(body, self.tunnel.now())
        elif path == '/tunnel/relay-state':
            self.tunnel.report_relay(body)
        elif path == '/tunnel/backup-relay':
            if body.get('enabled') is False or not body.get('endpoint'):
                await self.tunnel.configure_backup_relay(None)
            else:
                await self.tunnel.configure_backup_relay(body.get('endpoint'), body.get('registration_key', ''))
        elif path == '/tunnel/wake':
            if self.tunnel.enabled:
                if isinstance(self.provider, RelayTunnel):
                    await self.provider.wake()
                if self.tunnel.backup_relay and self.tunnel.backup_relay_enabled:
                    await self.tunnel.backup_relay.wake()
        elif path == '/pair/invite':
            url = self.provider.state['endpoint'] if self.provider.state['state'] == 'connected' else None
            if body.get('loopback') is True:
                url = f'http://127.0.0.1:{self.port}'
                self.tunnel.enabled = True  # Explicit local POC; never persists a public connector choice.
            if not url: raise ValueError('异地入口尚未连通，请稍后再试')
            self.invitation = self.store.invite(url, network=self.public_connection(url).get('network'))
            self.paired_device_id = None
            self.invitation['payload'] = json.dumps({'version': 1, 'application': 'MoMoAgent', 'invitation_id': self.invitation['id'], 'endpoint': url, 'instance_id': self.connection['instance_id'], 'expires': self.invitation['expires']}, separators=(',', ':'))
            if 'network' in self.public_connection(url):
                payload = json.loads(self.invitation['payload']); payload.update({key: value for key, value in self.public_connection(url).items() if key in ('network', 'relay_code')})
                self.invitation['payload'] = json.dumps(payload, separators=(',', ':'))
        elif path == '/pair/decide':
            self.store.decide(body['id'], body['allow'] is True)
            if body['allow'] is True:
                self.invitation = None; self.paired_device_id = body['id']
        elif path == '/devices/revoke':
            self.store.revoke(body['id']); await self.rtc.prune()
        elif path == '/webrtc/configure': await self.rtc.configure(body)
        else: raise web.HTTPNotFound()
        return web.json_response(await self.status())


@web.middleware
async def errors(request, handler):
    try:
        response = await handler(request)
    except web.HTTPException as e:
        response = web.json_response({'error': {'code': 'access_denied', 'message': e.reason}}, status=e.status)
    except (ValueError, KeyError, TypeError):
        response = web.json_response({'error': {'code': 'invalid_request', 'message': '请求无效或配对已过期，请刷新后重试。'}}, status=400)
    except PermissionError:
        response = web.json_response({'error': {'code': 'unauthorized', 'message': '配对凭据不匹配'}}, status=401)
    except (OSError, ClientError, asyncio.TimeoutError) as exc:
        stage = request.get(UPLOAD_STAGE)
        if stage is not None:
            request[UPLOAD_ERROR] = type(exc).__name__
        if stage == 'receive-body':
            response = web.json_response(
                {'error': {'code': 'request_timeout', 'message': '请求体传输中断，请重试。'}},
                status=408,
            )
        else:
            response = web.json_response(
                {'error': {'code': 'unavailable', 'message': 'Mac Agent 暂时不可用，请检查运行状态。'}},
                status=503,
            )
    response.headers.setdefault('Cache-Control', 'no-store')
    return response


def control_application(service):
    local = web.Application(middlewares=[errors], client_max_size=49152)
    local.router.add_get('/status', service.control)
    local.router.add_get('/tunnel/relay-config', service.control)
    for path in ['/tunnel/start', '/tunnel/stop', '/tunnel/configure', '/tunnel/embedded', '/tunnel/relay-state', '/tunnel/backup-relay', '/tunnel/wake', '/pair/invite', '/pair/decide', '/devices/revoke', '/webrtc/configure', '/desktop/rtc']:
        local.router.add_post(path, service.control)
    return local


def public_application(service):
    # Both endpoints log the same random attempt ID, even for a rejected request
    # or a subscription whose response stays open until the phone disconnects.
    routes = {'/v1/capabilities', '/pair/identity', '/momo/v1/conversation',
              '/momo/v1/conversation/snapshot', '/momo/v1/conversation/subscribe',
              '/momo/v1/conversation/messages', '/momo/v1/conversation/attachments',
              '/momo/v1/conversation/runs', '/momo/v1/conversation/read',
              '/momo/v1/conversation/works',
              '/momo/v1/conversation/feedback', '/momo/v1/conversation/choices/respond',
              '/momo/v1/memories/learned-preferences',
              '/momo/v1/memories/learned-preferences/decide',
              '/momo/v1/memories/learned-preferences/edit',
              '/momo/v1/memories/learned-preferences/revoke',
              '/momo/v1/scheduled-tasks',
              '/momo/v1/briefing/reading',
              '/momo/v1/briefing/editions',
              '/momo/v1/briefing/edition',
              '/momo/v1/model/quota',
              '/momo/v1/diagnostics/upload',
              '/context/v1/sources', '/context/v1/source', '/context/v1/memories',
              '/context/v1/summaries', '/context/v1/summaries/lookup',
              '/context/v1/health', '/context/v1/phone-sources', '/context/v1/device-telemetry', '/context/v1/keyboard-diag',
              '/context/v1/audio/chunks', '/context/v1/audio/chunks/batch',
              '/context/v1/audio/chunks/batch-status', '/context/v1/audio/stream', '/context/v1/audio/clip',
              '/context/v1/life-illustrations/manifest',
              '/context/v1/transcription/status',
              '/context/v1/voiceprints/profiles',
              '/context/v1/voiceprints/guests',
              '/context/v1/voiceprints/guests/claim',
              '/context/v1/voiceprints/guests/dismiss'}
    sink = RotatingFileHandler(service.data / 'access/phone-link.log', maxBytes=256 * 1024,
                               backupCount=2, delay=True, encoding='utf-8')
    log = logging.Logger('phone-link')
    log.addHandler(sink)

    attempt_key = web.RequestKey('phone-link-attempt', str)

    @web.middleware
    async def record_arrival(request, handler):
        attempt = request.headers.get('X-MoMo-Connection-Attempt', '')
        logged_route = (
            request.path in routes
            or request.path.startswith('/momo/v1/briefing/reading/image/')
            or request.path.startswith('/momo/v1/scheduled-tasks/')
            or request.path.startswith('/momo/v1/conversation/attachments/')
        )
        if logged_route and re.fullmatch(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', attempt):
            request[attempt_key] = attempt
            log.info('%.3f %s received %s', time.time(), attempt, request.path)
        response = await handler(request)
        stage = request.get(UPLOAD_STAGE)
        if request.get(attempt_key) and stage and (
            response.status >= 500 or (stage == 'receive-body' and response.status == 408)
        ):
            log.info('%.3f %s upload-failure %s %s', time.time(), attempt, stage,
                     request.get(UPLOAD_ERROR, 'HTTP' + str(response.status)))
        return response

    async def record_headers(request, response):
        if attempt := request.get(attempt_key):
            log.info('%.3f %s response %d', time.time(), attempt, response.status)

    async def close_log(app):
        sink.close()

    public = web.Application(middlewares=[record_arrival, errors], client_max_size=8 * 1024 * 1024 + 65536)
    public.router.add_route('*', '/{tail:.*}', service.public)
    public.on_response_prepare.append(record_headers)
    public.on_cleanup.append(close_log)
    return public


async def serve(data, *, native_relay=False):
    runtime_dir = Path(__file__).resolve().parent.parent / 'Runtime'
    if str(runtime_dir) not in sys.path:
        sys.path.insert(0, str(runtime_dir))
    try:
        from runtime_logging import configure_runtime_logging
        access_log = configure_runtime_logging(
            'momo.access_server',
            log_path=Path(data) / 'runtime/desktop-access_server.log',
        )
    except Exception:
        access_log = logging.getLogger('momo.access_server')
    service = AccessService(data, native_relay=native_relay)
    access_log.info('access_server starting port=%d native_relay=%s', service.port, native_relay)
    # A lock prevents a second desktop window/process from taking over the same runtime.
    import fcntl
    lock = open(service.data / 'access/service.lock', 'w')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    async with ClientSession(timeout=ClientTimeout(total=120, sock_connect=10), trust_env=False) as session:
        service.session = session
        public = public_application(service)
        local = control_application(service)
        runners = []; maintenance = None; stall_monitor = None
        try:
            for app, port in [(public, service.port), (local, service.port + 1)]:
                runner = web.AppRunner(app, access_log=None); await runner.setup(); runners.append(runner)
                await web.TCPSite(runner, '127.0.0.1', port).start()
            maintenance = asyncio.create_task(service.maintain_tunnel())
            stall_monitor = asyncio.create_task(service.monitor_event_loop_stall())
            stop = asyncio.Event()
            import signal
            for sig in (signal.SIGTERM, signal.SIGINT): asyncio.get_running_loop().add_signal_handler(sig, stop.set)
            await stop.wait()
        finally:
            for bg in (maintenance, stall_monitor):
                if bg:
                    bg.cancel()
                    await asyncio.gather(bg, return_exceptions=True)
            await service.tunnel.shutdown()
            await service.rtc.close()
            for runner in runners: await runner.cleanup()
            service.store.db.close(); lock.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--data-dir', type=Path, required=True)
    parser.add_argument('--native-relay', action='store_true')
    parsed = parser.parse_args()
    asyncio.run(serve(parsed.data_dir.resolve(), native_relay=parsed.native_relay))
