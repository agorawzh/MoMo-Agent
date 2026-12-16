import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'Apps/MacApp/Access'))
from tunnel import TunnelLifecycle, EmbeddedTailscale
from access_server import AccessService, errors, public_application
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer


class EmbeddedTests(unittest.IsolatedAsyncioTestCase):
    async def test_phone_attempt_is_recorded_on_arrival_and_at_headers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'access').mkdir()
            async def unauthorized(request):
                raise web.HTTPUnauthorized()
            service = type('Service', (), {'data': root, 'public': staticmethod(unauthorized)})()
            trace = '72273700-f778-4ab7-b309-05b42fe1417e'
            headers = {'X-MoMo-Connection-Attempt': trace, 'Authorization': 'Bearer private-token'}
            async with TestClient(TestServer(public_application(service))) as client:
                response = await client.get('/v1/capabilities?private-query', headers=headers)
                self.assertEqual(401, response.status)
                await client.get('/momo/v1/conversation/works?limit=15', headers=headers)
                await client.get('/private-path', headers=headers)
                await client.get('/v1/capabilities', headers={'X-MoMo-Connection-Attempt': 'private-id'})
            lines = (root / 'access/phone-link.log').read_text().splitlines()
            self.assertEqual([line.split(' ', 1)[1] for line in lines],
                             [f'{trace} received /v1/capabilities', f'{trace} response 401',
                              f'{trace} received /momo/v1/conversation/works', f'{trace} response 401'])

    async def test_audio_failure_log_identifies_the_stage_without_request_data(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'access').mkdir()
            service = object.__new__(AccessService)
            service.data = root
            service.tunnel = Mock(enabled=True)
            service.store = Mock()
            service.store.authorized.return_value = True
            service.store.device_id.return_value = 'fixture-device'
            service.upstream = AsyncMock(side_effect=asyncio.TimeoutError('private detail'))
            trace = '72273700-f778-4ab7-b309-05b42fe1417e'
            headers = {'X-MoMo-Connection-Attempt': trace, 'Authorization': 'Bearer private-token'}
            path = '/context/v1/audio/chunks/batch'
            async with TestClient(TestServer(public_application(service))) as client:
                with patch.object(web.Request, 'read', side_effect=ConnectionResetError('private detail')):
                    response = await client.post(path, data=b'private audio', headers=headers)
                    self.assertEqual(408, response.status)
                response = await client.post(path, data=b'private audio', headers=headers)
                self.assertEqual(503, response.status)
                upstream = MagicMock()
                upstream.__aenter__.return_value = upstream
                upstream.status, upstream.headers, upstream.content_type = 503, {}, 'application/json'
                upstream.read = AsyncMock(side_effect=[ConnectionResetError('private detail'), b'{}'])
                service.upstream = AsyncMock(return_value=upstream)
                for _ in range(2):
                    response = await client.post(path, data=b'private audio', headers=headers)
                    self.assertEqual(503, response.status)
            lines = (root / 'access/phone-link.log').read_text().splitlines()
            self.assertEqual([line.split(' ', 2)[2] for line in lines], [
                'received ' + path, 'upload-failure receive-body ConnectionResetError', 'response 408',
                'received ' + path, 'upload-failure await-mac-headers TimeoutError', 'response 503',
                'received ' + path, 'upload-failure read-mac-response ConnectionResetError', 'response 503',
                'received ' + path, 'upload-failure mac-response HTTP503', 'response 503',
            ])

    async def test_chat_message_body_disconnect_logs_receive_body_stage_and_returns_408(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'access').mkdir()
            service = object.__new__(AccessService)
            service.data = root
            service.tunnel = Mock(enabled=True)
            service.store = Mock()
            service.store.authorized.return_value = True
            service.store.device_id.return_value = 'fixture-device'
            service.upstream = AsyncMock(side_effect=AssertionError('upstream must not be called when receive-body fails'))
            trace = '81173700-f778-4ab7-b309-05b42fe1417e'
            base_headers = {'X-MoMo-Connection-Attempt': trace, 'Authorization': 'Bearer private-token'}
            path = '/momo/v1/conversation/messages'
            async with TestClient(TestServer(public_application(service))) as client:
                with patch.object(web.Request, 'read', side_effect=ConnectionResetError('derp reset')):
                    r_json = await client.post(path, data=b'{"content":"photo"}', headers=base_headers)
                    self.assertEqual(408, r_json.status)
                    r_sse = await client.post(
                        path,
                        data=b'{"content":"photo"}',
                        headers={**base_headers, 'Accept': 'text/event-stream'},
                    )
                    self.assertEqual(408, r_sse.status)
            lines = (root / 'access/phone-link.log').read_text().splitlines()
            self.assertEqual([line.split(' ', 2)[2] for line in lines], [
                'received ' + path, 'upload-failure receive-body ConnectionResetError', 'response 408',
                'received ' + path, 'upload-failure receive-body ConnectionResetError', 'response 408',
            ])

    async def test_private_invitation_approval_and_receipt_keep_network_and_identity(self):
        await self.approval('tailscale')

    async def test_relay_invitation_approval_binds_encryption_code_and_identity(self):
        await self.approval('relay')

    async def approval(self, network):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            identity = dict(workspace_id='workspace', assistant_id='assistant', instance_id='instance')
            (data / 'connection.json').write_text(json.dumps(dict(identity, port=18885, base_url='http://127.0.0.1:18885')))
            (data / 'api-key').write_text('fixture-admin')
            service = AccessService(data)
            self.addCleanup(service.store.db.close)
            service.status = AsyncMock(return_value={})
            if network == 'relay':
                await service.tunnel.configure('relay', 'https://relay.example')
                service.tunnel.enabled = True
                service.provider.state.update(state='connected', endpoint='https://relay.example')
            else:
                await service.tunnel.start()
                service.provider.report({'state': 'connected', 'endpoint': 'http://100.64.0.1:8767'}, 1)
            control = web.Application(middlewares=[errors]); control.router.add_route('*', '/{tail:.*}', service.control)
            public = web.Application(middlewares=[errors]); public.router.add_route('*', '/{tail:.*}', service.public)
            admin = {'Authorization': 'Bearer fixture-admin'}
            phone = {'Authorization': 'Bearer ' + 'a' * 64, 'Host': 'untrusted.example'}
            async with TestClient(TestServer(control)) as local, TestClient(TestServer(public)) as remote:
                response = await local.post('/pair/invite', json={}, headers=admin)
                self.assertEqual(200, response.status)
                qr = json.loads(service.invitation['payload'])
                self.assertEqual(network, qr['network'])
                self.assertEqual(service.provider.state['endpoint'], qr['endpoint'])
                response = await remote.get('/v1/capabilities', headers=phone)
                self.assertEqual(401, response.status)
                response = await remote.post('/pair/requests', json={'invitation_id': qr['invitation_id'], 'name': 'Fixture'}, headers=phone)
                request = await response.json()
                self.assertEqual('pending', request['state'])
                response = await local.post('/pair/decide', json={'id': request['id'], 'allow': True}, headers=admin)
                self.assertEqual(200, response.status)
                response = await remote.get('/pair/requests/' + request['id'], headers=phone)
                receipt = await response.json()
                self.assertEqual('approved', receipt['state'])
                self.assertEqual(network, receipt['connection']['network'])
                if network == 'relay': self.assertEqual(qr['relay_code'], receipt['connection']['relay_code'])
                self.assertEqual(qr['endpoint'], receipt['connection']['base_url'])
                self.assertEqual(qr['endpoint'] + '/context', receipt['connection']['data_url'])
                self.assertEqual(identity, {key: receipt['connection'][key] for key in identity})
                self.assertNotIn('network', service.public_connection('http://127.0.0.1:18887'))
                self.assertNotIn('relay_code', service.public_connection('http://127.0.0.1:18887'))

    async def test_default_does_not_connect_or_probe_and_report_lease_expires(self):
        with tempfile.TemporaryDirectory() as directory:
            now = 100
            manager = TunnelLifecycle(directory, 8767, now=lambda: now)
            probe = AsyncMock(return_value=True)
            await manager.tick(probe)
            self.assertFalse(manager.enabled)
            self.assertIsInstance(manager.provider, EmbeddedTailscale)
            await manager.start()
            manager.provider.report({'state': 'connected', 'endpoint': 'http://100.64.0.1:8767'}, now)
            await manager.tick(probe)
            self.assertEqual('connected', manager.provider.state['state'])
            now += 30
            await manager.tick(probe)
            self.assertEqual('connected', manager.provider.state['state'])
            now += 16
            await manager.tick(probe)
            self.assertEqual('needs_setup', manager.provider.state['state'])
            self.assertIsNone(manager.provider.state['endpoint'])
            probe.assert_not_awaited()
            restored = TunnelLifecycle(directory, 8767)
            self.assertTrue(restored.enabled)
            self.assertEqual('needs_setup', restored.provider.state['state'])
            self.assertIsNone(restored.provider.state['endpoint'])

    def test_reports_only_accept_fixed_port_tailnet_ip_roots(self):
        provider = EmbeddedTailscale()
        for url in ['http://mac.tail123.ts.net', 'http://100.64.0.1:8767.evil.example',
                    'http://100.64.0.1:8767/path', 'https://user@mac.tail123.ts.net', 'https://example.com', 'http://100.128.0.1:8767', 'http://100.63.255.255:8767',
                    'http://127.0.0.1:8767', 'http://100.64.0.1:80', 'http://100.64.0.1:8767?key=secret', None]:
            with self.assertRaises(ValueError): provider.report({'state': 'connected', 'endpoint': url}, 1)
        self.assertIsNone(provider.state['endpoint'])
        provider.report({'state': 'connected', 'endpoint': 'http://100.64.0.1:8767'}, 1)
        provider.report({'state': 'needs_setup', 'error': '登录已过期'}, 2)
        self.assertIsNone(provider.state['endpoint'])
        self.assertEqual('登录已过期', provider.state['error'])

if __name__ == '__main__': unittest.main()
