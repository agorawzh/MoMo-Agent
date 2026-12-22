import asyncio
import base64
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock
from aiohttp import ClientSession

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'Apps/MacApp/Access'))
from relay_access import RelayTunnel
from relay_crypto import RelayCipher, routing_token
from tunnel import TunnelLifecycle


class RelayTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_switch_restart_and_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = TunnelLifecycle(directory, 8767)
            self.assertEqual('embedded', manager.provider.state['mode'])
            await manager.configure('relay', 'https://relay.example', 'registration-secret')
            code = manager.provider.code
            manager.enabled = True; manager.persist()
            restored = TunnelLifecycle(directory, 8767)
            self.assertEqual(code, restored.provider.code)
            self.assertEqual('registration-secret', restored.provider.registration_key)
            self.assertNotIn('registration-secret', json.dumps(restored.provider.state))
            self.assertNotIn(code, json.dumps(restored.provider.state))
            self.assertEqual(0o600, manager.file.stat().st_mode & 0o777)
            await restored.configure('embedded')
            await restored.configure('relay', 'https://relay.example')
            self.assertEqual(code, restored.provider.code)
            restored.provider.state['state'] = 'needs_setup'
            restored.provider.start = AsyncMock()
            restored.enabled = True
            await restored.tick(AsyncMock())
            restored.provider.start.assert_not_awaited()  # Never fight a replacement agent.

    async def test_invalid_configuration_preserves_previous_route(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = TunnelLifecycle(directory, 8767)
            previous = manager.provider
            for address in ['http://relay.example', 'http://127.0.0.1:8787', 'https://relay.example/path', 'https://u:p@relay.example']:
                with self.assertRaises(ValueError): await manager.configure('relay', address)
                self.assertIs(previous, manager.provider)

    async def test_webcrypto_interop_replay_and_authentication(self):
        reference = os.environ.get('MOMO_RELAY_KIT_REFERENCE')
        if not reference: self.skipTest('Set MOMO_RELAY_KIT_REFERENCE to upstream checkout')
        code = 'BwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwc'
        process = await asyncio.create_subprocess_exec('node', str(Path(__file__).with_name('relay_reference_crypto.mjs')),
            reference, code, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        async def read(): return json.loads(await asyncio.wait_for(process.stdout.readline(), 10))
        async def send(frame):
            process.stdin.write((json.dumps(frame) + '\n').encode()); await process.stdin.drain()
        try:
            self.assertEqual(routing_token(code), (await read())['routing'])
            cipher = RelayCipher(code)
            hello = json.loads((await read())['s'])
            reply = cipher.handshake(hello)
            await send({'s': json.dumps(reply)})
            confirmation = json.loads((await read())['s'])
            with self.assertRaises(ValueError): cipher.open(bytes(40))
            cipher.handshake(confirmation)
            wire = base64.b64decode((await read())['b'])
            self.assertEqual('/pair/identity', cipher.open(wire)['path'])
            with self.assertRaisesRegex(ValueError, 'Replayed'): cipher.open(wire)
            await send({'b': base64.b64encode(cipher.seal({'t': 'hres', 'id': 'fixture', 'status': 200})).decode()})
            self.assertEqual(200, (await read())['result']['status'])
            await process.wait()
            self.assertEqual(0, process.returncode)
            forged = RelayCipher(code)
            forged.handshake(hello)
            with self.assertRaises(ValueError): forged.handshake({'t': 'ok', 'ci': 'A' * 43})
        finally:
            if process.returncode is None: process.terminate(); await process.wait()

    async def test_real_alma_relay_cannot_send_plaintext_to_mac(self):
        fixture_path = os.environ.get('MOMO_ALMA_RELAY_FIXTURE')
        if not fixture_path: self.skipTest('Run the Alma interop fixture')
        fixture = json.loads(Path(fixture_path).read_text())
        url = fixture['endpoint'] + '/c/' + routing_token(fixture['code']) + '/v1/capabilities'
        async with ClientSession() as session:
            async with session.get(url, headers={'Authorization': 'Bearer fixture-phone'}) as response:
                self.assertEqual(403, response.status, 'Even a valid device grant cannot bypass E2E')

    async def test_real_relay_preemption_stops_redial_and_explicit_restart_keeps_identity(self):
        fixture_path = os.environ.get('MOMO_ALMA_RELAY_FIXTURE')
        if not fixture_path: self.skipTest('Run the Alma interop fixture')
        url = json.loads(Path(fixture_path).read_text())['endpoint']
        async def state(provider, wanted):
            async with asyncio.timeout(5):
                while provider.state['state'] != wanted: await asyncio.sleep(.02)
        with tempfile.TemporaryDirectory() as directory:
            first = RelayTunnel(Path(directory), 1, url, 'fixture-key', _allow_loopback=True)
            second = RelayTunnel(Path(directory), 1, url, 'fixture-key', _allow_loopback=True)
            self.assertEqual(first.code, second.code)
            try:
                await first.start(); await state(first, 'connected')
                await second.start(); await state(second, 'connected'); await state(first, 'needs_setup')
                await asyncio.sleep(1.1)
                self.assertEqual('needs_setup', first.state['state'])
                await first.start(); await state(first, 'connected'); await state(second, 'needs_setup')
                await first.stop(); await first.start(); await state(first, 'connected')
                self.assertEqual(first.code, second.code)
            finally:
                await first.stop(); await second.stop()

    async def test_stability_window_backoff_and_jitter(self):
        with tempfile.TemporaryDirectory() as directory:
            tunnel = RelayTunnel(Path(directory), 8767, 'https://relay.example')
            # Fast disconnect (< STABILITY_RESET_SECONDS) grows backoff exponentially with bounded jitter.
            delay = tunnel.INITIAL_RETRY_DELAY
            expected_bases = [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0]
            for expected in expected_bases:
                sleep_s, next_delay = tunnel._next_retry_delay(delay, connected_duration=2.0)
                self.assertGreaterEqual(sleep_s, expected * 0.75)
                self.assertLessEqual(sleep_s, expected * 1.25)
                delay = next_delay
            self.assertEqual(delay, tunnel.MAX_RETRY_DELAY)
            # Sustained connection (>= STABILITY_RESET_SECONDS) resets backoff to INITIAL_RETRY_DELAY.
            sleep_s, next_delay = tunnel._next_retry_delay(delay, connected_duration=tunnel.STABILITY_RESET_SECONDS)
            self.assertGreaterEqual(sleep_s, tunnel.INITIAL_RETRY_DELAY * 0.75)
            self.assertLessEqual(sleep_s, tunnel.INITIAL_RETRY_DELAY * 1.25)
            self.assertEqual(next_delay, tunnel.INITIAL_RETRY_DELAY * 2.0)

    async def test_idle_completed_room_reaped_and_control_send_timeout_unblocks(self):
        from aiohttp import WSMsgType
        import base64

        class FakeMsg:
            def __init__(self, payload):
                self.type = WSMsgType.TEXT
                self._payload = payload
            def json(self):
                return self._payload

        class FakeSocket:
            def __init__(self, *, hang_send=False):
                self.incoming = asyncio.Queue()
                self.sent = []
                self.closed = False
                self.hang_send = hang_send
            async def send_json(self, frame):
                if self.hang_send:
                    await asyncio.sleep(5)
                self.sent.append(frame)
            async def close(self):
                self.closed = True
                await self.incoming.put(None)
            def __aiter__(self):
                return self
            async def __anext__(self):
                item = await self.incoming.get()
                if item is None:
                    raise StopAsyncIteration
                return item

        with tempfile.TemporaryDirectory() as directory:
            tunnel = RelayTunnel(Path(directory), 8767, 'https://relay.example')
            tunnel.IDLE_ROOM_SECONDS = 0.08
            tunnel.PRUNE_INTERVAL_SECONDS = 0.02
            tunnel.CONTROL_SEND_TIMEOUT_SECONDS = 0.05

            # 1) Verify completed idle room is reaped with code 1000 while a room with an active task survives.
            sock = FakeSocket()
            serve_task = asyncio.create_task(tunnel.serve(sock, session=None))

            # Helper to complete real E2E handshake on a room using client-side RelayCipher math.
            from cryptography.hazmat.primitives.asymmetric import ec
            from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
            from cryptography.hazmat.primitives.kdf.hkdf import HKDF
            from cryptography.hazmat.primitives import hashes
            import hashlib as _hl

            def b64u(raw: bytes) -> str:
                return base64.urlsafe_b64encode(raw).decode().rstrip('=')

            async def open_and_handshake(room_id: str):
                priv = ec.generate_private_key(ec.SECP256R1())
                pub = priv.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
                nonce = b'\x11' * 16
                await sock.incoming.put(FakeMsg(dict(t='wopen', id=room_id, path='/__alma_e2e__')))
                await sock.incoming.put(FakeMsg(dict(t='wmsg', id=room_id, s=json.dumps(dict(t='hi', epk=b64u(pub), n=b64u(nonce))))))
                # Wait for server 'hi' reply
                for _ in range(100):
                    replies = [f for f in sock.sent if f.get('t') == 'wmsg' and f.get('id') == room_id and 's' in f]
                    if replies:
                        srv = json.loads(replies[-1]['s'])
                        srv_pub = base64.urlsafe_b64decode(srv['epk'] + '===')
                        srv_n = base64.urlsafe_b64decode(srv['n'] + '===')
                        shared = priv.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), srv_pub))
                        transcript = _hl.sha256(b'relay-e2e/v1' + pub + srv_pub + nonce + srv_n).digest()
                        ci = HKDF(algorithm=hashes.SHA256(), length=32, salt=tunnel.code.encode(), info=b'confirm-i|' + transcript).derive(shared)
                        await sock.incoming.put(FakeMsg(dict(t='wmsg', id=room_id, s=json.dumps(dict(t='ok', ci=b64u(ci))))))
                        c2s = HKDF(algorithm=hashes.SHA256(), length=32, salt=tunnel.code.encode(), info=b'c2s|' + transcript).derive(shared)
                        return c2s
                    await asyncio.sleep(0.005)
                self.fail('Timed out waiting for server handshake reply')

            # Patch forward on this tunnel to hold an active streaming task for room-busy.
            busy_started = asyncio.Event()
            busy_release = asyncio.Event()
            async def slow_forward(socket, session, room_id, room, request):
                busy_started.set()
                await busy_release.wait()
            tunnel.forward = slow_forward

            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            await open_and_handshake('room-idle')
            c2s_busy = await open_and_handshake('room-busy')
            # Send an encrypted hreq on room-busy so it holds an active task.
            iv = bytes(12)
            wire = iv + AESGCM(c2s_busy).encrypt(iv, json.dumps(dict(t='hreq', id='req-1', method='GET', path='/v1/capabilities')).encode(), None)
            await sock.incoming.put(FakeMsg(dict(t='wmsg', id='room-busy', b=base64.b64encode(wire).decode())))
            await asyncio.wait_for(busy_started.wait(), 1.0)

            await asyncio.sleep(0.18)
            idle_wcloses = [f for f in sock.sent if f.get('t') == 'wclose' and f.get('id') == 'room-idle']
            busy_wcloses = [f for f in sock.sent if f.get('t') == 'wclose' and f.get('id') == 'room-busy']
            self.assertEqual(len(idle_wcloses), 1)
            self.assertEqual(idle_wcloses[0].get('code'), 1000)
            self.assertEqual(len(busy_wcloses), 0, 'Room with active streaming task must never be idle-reaped')
            self.assertEqual(tunnel.state['active_rooms'], 1)
            busy_release.set()
            await sock.close()
            await serve_task

            # 2) Verify wedged control socket send raises TimeoutError promptly instead of hanging serve().
            wedged = FakeSocket(hang_send=True)
            await wedged.incoming.put(FakeMsg(dict(t='wopen', id='room-hang', path='/__alma_e2e__')))
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(tunnel.serve(wedged, session=None), timeout=1.0)

    async def test_access_service_emits_distinct_runtime_epoch(self):
        from access_server import AccessService
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            (data / 'connection.json').write_text(json.dumps({
                'workspace_id': '00000000-0000-0000-0000-000000000001',
                'assistant_id': '00000000-0000-0000-0000-000000000002',
                'instance_id': '00000000-0000-0000-0000-000000000003',
                'port': 8765,
                'base_url': 'http://127.0.0.1:8765',
                'data_url': 'http://127.0.0.1:8766',
            }))
            (data / 'api-key').write_text('secret-api-key')
            svc1 = AccessService(data)
            svc2 = AccessService(data)
            try:
                meta1 = svc1.connection_metadata()
                meta2 = svc2.connection_metadata()
                self.assertIsNotNone(meta1)
                self.assertIsNotNone(meta2)
                self.assertRegex(meta1['runtime_epoch'], r'^[0-9a-f]{16}$')
                self.assertRegex(meta2['runtime_epoch'], r'^[0-9a-f]{16}$')
                self.assertNotEqual(meta1['runtime_epoch'], meta2['runtime_epoch'])
            finally:
                svc1.store.db.close()
                svc2.store.db.close()

    async def test_chunked_request_reassembly_cancel_and_limit(self):
        from aiohttp import WSMsgType
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        from cryptography.hazmat.primitives import hashes
        import hashlib as _hl

        class FakeMsg:
            def __init__(self, payload):
                self.type = WSMsgType.TEXT
                self._payload = payload
            def json(self):
                return self._payload

        class FakeSocket:
            def __init__(self):
                self.incoming = asyncio.Queue()
                self.sent = []
                self.closed = False
            async def send_json(self, frame):
                self.sent.append(frame)
            async def close(self):
                self.closed = True
                await self.incoming.put(None)
            def __aiter__(self):
                return self
            async def __anext__(self):
                item = await self.incoming.get()
                if item is None:
                    raise StopAsyncIteration
                return item

        def b64u(raw: bytes) -> str:
            return base64.urlsafe_b64encode(raw).decode().rstrip('=')

        with tempfile.TemporaryDirectory() as directory:
            tunnel = RelayTunnel(Path(directory), 8767, 'https://relay.example')
            sock = FakeSocket()
            received = []
            received_event = asyncio.Event()

            async def capture_forward(socket, session, room_id, room, request):
                received.append(request)
                received_event.set()

            tunnel.forward = capture_forward
            serve_task = asyncio.create_task(tunnel.serve(sock, session=None))

            async def open_and_handshake(room_id: str):
                priv = ec.generate_private_key(ec.SECP256R1())
                pub = priv.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
                nonce = b'\x22' * 16
                await sock.incoming.put(FakeMsg(dict(t='wopen', id=room_id, path='/__alma_e2e__')))
                await sock.incoming.put(FakeMsg(dict(t='wmsg', id=room_id, s=json.dumps(dict(t='hi', epk=b64u(pub), n=b64u(nonce))))))
                for _ in range(100):
                    replies = [f for f in sock.sent if f.get('t') == 'wmsg' and f.get('id') == room_id and 's' in f]
                    if replies:
                        srv = json.loads(replies[-1]['s'])
                        srv_pub = base64.urlsafe_b64decode(srv['epk'] + '===')
                        srv_n = base64.urlsafe_b64decode(srv['n'] + '===')
                        shared = priv.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), srv_pub))
                        transcript = _hl.sha256(b'relay-e2e/v1' + pub + srv_pub + nonce + srv_n).digest()
                        ci = HKDF(algorithm=hashes.SHA256(), length=32, salt=tunnel.code.encode(), info=b'confirm-i|' + transcript).derive(shared)
                        await sock.incoming.put(FakeMsg(dict(t='wmsg', id=room_id, s=json.dumps(dict(t='ok', ci=b64u(ci))))))
                        c2s = HKDF(algorithm=hashes.SHA256(), length=32, salt=tunnel.code.encode(), info=b'c2s|' + transcript).derive(shared)
                        return c2s, [0]
                    await asyncio.sleep(0.005)
                self.fail('Timed out waiting for handshake reply')

            async def send_sealed(room_id: str, c2s: bytes, counter: list[int], obj: dict):
                seq = counter[0]
                counter[0] += 1
                iv = bytes(4) + seq.to_bytes(8, 'big')
                wire = iv + AESGCM(c2s).encrypt(iv, json.dumps(obj).encode(), None)
                await sock.incoming.put(FakeMsg(dict(t='wmsg', id=room_id, b=base64.b64encode(wire).decode())))

            # 1) 1.2 MiB chunked upload reassembles byte-for-byte.
            c2s, seq = await open_and_handshake('room-chunk')
            payload = bytes((i * 31) & 0xFF for i in range(1_250_000))
            await send_sealed('room-chunk', c2s, seq, dict(
                t='hreq_start', id='up-1', method='POST', path='/context/v1/audio/chunks',
                headers={'Content-Type': 'application/octet-stream'},
            ))
            chunk_size = 48 * 1024
            for offset in range(0, len(payload), chunk_size):
                await send_sealed('room-chunk', c2s, seq, dict(
                    t='hreq_chunk', id='up-1', b=base64.b64encode(payload[offset:offset + chunk_size]).decode(),
                ))
            await send_sealed('room-chunk', c2s, seq, dict(t='hreq_end', id='up-1'))
            await asyncio.wait_for(received_event.wait(), 3.0)
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0]['raw_body'], payload)
            self.assertEqual(received[0]['path'], '/context/v1/audio/chunks')

            # 2) Mid-upload hcancel cleans up pending upload without killing room.
            await send_sealed('room-chunk', c2s, seq, dict(
                t='hreq_start', id='up-cancel', method='POST', path='/context/v1/audio/chunks', headers={},
            ))
            await send_sealed('room-chunk', c2s, seq, dict(
                t='hreq_chunk', id='up-cancel', b=base64.b64encode(b'partial-data').decode(),
            ))
            await send_sealed('room-chunk', c2s, seq, dict(t='hcancel', id='up-cancel'))
            # Follow-up normal request on same room still succeeds.
            received_event.clear()
            await send_sealed('room-chunk', c2s, seq, dict(t='hreq', id='req-after-cancel', method='GET', path='/v1/capabilities'))
            await asyncio.wait_for(received_event.wait(), 2.0)
            self.assertEqual(received[-1]['id'], 'req-after-cancel')

            # 3) Upload exceeding MAX_REQUEST_BODY_BYTES closes room with 1008.
            tunnel.MAX_REQUEST_BODY_BYTES = 100 * 1024
            c2s_over, seq_over = await open_and_handshake('room-over')
            await send_sealed('room-over', c2s_over, seq_over, dict(
                t='hreq_start', id='up-over', method='POST', path='/context/v1/audio/chunks', headers={},
            ))
            for _ in range(3):
                await send_sealed('room-over', c2s_over, seq_over, dict(
                    t='hreq_chunk', id='up-over', b=base64.b64encode(b'x' * (48 * 1024)).decode(),
                ))
            for _ in range(100):
                closes = [f for f in sock.sent if f.get('t') == 'wclose' and f.get('id') == 'room-over']
                if closes:
                    self.assertEqual(closes[-1]['code'], 1008)
                    break
                await asyncio.sleep(0.01)
            else:
                self.fail('Expected room-over to be closed with 1008 on limit overflow')

            # 4) Attachment upload route uses MAX_ATTACHMENT_REQUEST_BODY_BYTES (spooled) even when > MAX_REQUEST_BODY_BYTES.
            tunnel.MAX_REQUEST_BODY_BYTES = 100 * 1024
            tunnel.MAX_ATTACHMENT_REQUEST_BODY_BYTES = 250 * 1024
            received_event.clear()
            c2s_att, seq_att = await open_and_handshake('room-att')
            att_payload = bytes(range(256)) * 600  # 153,600 bytes (> 100 KiB general limit, <= 250 KiB attachment limit)
            await send_sealed('room-att', c2s_att, seq_att, dict(
                t='hreq_start', id='up-att', method='POST', path='/momo/v1/conversation/attachments',
                headers={'Content-Type': 'image/png', 'Idempotency-Key': 'att-op-1'},
            ))
            for offset in range(0, len(att_payload), chunk_size):
                await send_sealed('room-att', c2s_att, seq_att, dict(
                    t='hreq_chunk', id='up-att', b=base64.b64encode(att_payload[offset:offset + chunk_size]).decode(),
                ))
            await send_sealed('room-att', c2s_att, seq_att, dict(t='hreq_end', id='up-att'))
            await asyncio.wait_for(received_event.wait(), 3.0)
            att_req = received[-1]
            self.assertEqual(att_req['path'], '/momo/v1/conversation/attachments')
            self.assertEqual(att_req['body_size'], len(att_payload))
            self.assertEqual(att_req['body_spool'].read(), att_payload)
            att_req['body_spool'].close()

            await sock.close()
            await serve_task

    async def test_wake_breaks_backoff_sleep_immediately(self):
        with tempfile.TemporaryDirectory() as directory:
            tunnel = RelayTunnel(Path(directory), 8767, 'http://127.0.0.1:1', _allow_loopback=True)
            tunnel.INITIAL_RETRY_DELAY = 30.0
            await tunnel.start()
            try:
                # Wait until the first failed connect enters reconnecting backoff sleep.
                async with asyncio.timeout(5):
                    while tunnel.state['reconnect_count'] < 1:
                        await asyncio.sleep(0.02)
                before = tunnel.state['reconnect_count']
                t0 = asyncio.get_running_loop().time()
                await tunnel.wake()
                async with asyncio.timeout(3):
                    while tunnel.state['reconnect_count'] <= before:
                        await asyncio.sleep(0.02)
                elapsed = asyncio.get_running_loop().time() - t0
                self.assertLess(elapsed, 2.5, 'wake() should interrupt long backoff sleep immediately')
            finally:
                await tunnel.stop()

    async def test_concurrent_backup_relay_persists_and_advertises_in_connection_metadata(self):
        from access_server import AccessService
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            (data / 'connection.json').write_text(json.dumps({
                'workspace_id': '00000000-0000-0000-0000-000000000001',
                'assistant_id': '00000000-0000-0000-0000-000000000002',
                'instance_id': '00000000-0000-0000-0000-000000000003',
                'port': 8765,
                'base_url': 'http://127.0.0.1:8765',
                'data_url': 'http://127.0.0.1:8766',
            }))
            (data / 'api-key').write_text('secret-api-key')
            svc = AccessService(data)
            try:
                self.assertEqual(svc.tunnel.provider.state['mode'], 'embedded')
                await svc.tunnel.configure_backup_relay('https://backup-relay.example', 'backup-key')
                self.assertIsNotNone(svc.tunnel.backup_relay)
                self.assertTrue(svc.tunnel.backup_relay_enabled)
                backup_code = svc.tunnel.backup_relay.code

                # Simulate both Embedded Tailscale AND Backup Relay connected concurrently.
                svc.tunnel.provider.state.update(state='connected', endpoint='http://100.64.0.2:8767')
                svc.tunnel.backup_relay.state.update(state='connected', endpoint='https://backup-relay.example')
                meta = svc.connection_metadata()
                eps = meta.get('direct_endpoints', [])
                self.assertEqual(len(eps), 2)
                self.assertEqual(eps[0]['network'], 'tailscale')
                self.assertEqual(eps[1]['network'], 'relay')
                self.assertEqual(eps[1]['base_url'], 'https://backup-relay.example')
                self.assertEqual(eps[1]['relay_code'], backup_code)

                # Restarting AccessService restores backup_relay with identical code & secret.
                svc2 = AccessService(data)
                try:
                    self.assertIsNotNone(svc2.tunnel.backup_relay)
                    self.assertEqual(svc2.tunnel.backup_relay.code, backup_code)
                    self.assertEqual(svc2.tunnel.backup_relay.registration_key, 'backup-key')
                    # P1-9 regression: trailing slash on re-save preserves registration_key.
                    await svc2.tunnel.configure_backup_relay('https://backup-relay.example/', '')
                    self.assertEqual(svc2.tunnel.backup_relay.registration_key, 'backup-key')
                    await svc2.tunnel.shutdown()
                    await svc2.tunnel.configure_backup_relay(None)
                    self.assertIsNone(svc2.tunnel.backup_relay)
                    self.assertIsNone(svc2.tunnel.backup_relay_state())
                finally:
                    svc2.store.db.close()
            finally:
                await svc.tunnel.stop()
                svc.store.db.close()

    async def test_transient_close_during_registration_retries_instead_of_needs_setup(self):
        from aiohttp import web
        attempts = 0

        async def ws_agent(request):
            nonlocal attempts
            attempts += 1
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            _ = await ws.receive_json()
            if attempts == 1:
                await ws.close(code=1001, message=b'edge restart')
                return ws
            await ws.send_json({'t': 'registered'})
            async for _ in ws:
                pass
            return ws

        app = web.Application()
        app.router.add_get('/agent', ws_agent)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        with tempfile.TemporaryDirectory() as directory:
            tunnel = RelayTunnel(Path(directory), 8767, f'http://127.0.0.1:{port}', _allow_loopback=True)
            tunnel.INITIAL_RETRY_DELAY = 0.05
            await tunnel.start()
            try:
                async with asyncio.timeout(5):
                    while tunnel.state['state'] != 'connected':
                        await asyncio.sleep(0.02)
                self.assertGreaterEqual(attempts, 2)
                self.assertEqual(tunnel.state['state'], 'connected')
            finally:
                await tunnel.stop()
                await runner.cleanup()


if __name__ == '__main__': unittest.main()
