"""Replaceable reachability. Never owns pairing, session identity, or Agent tasks."""
import asyncio
import json
import time
from pathlib import Path
from pairing_store import endpoint, is_tailnet_endpoint
from tailscale_access import TailscaleTunnel
from relay_access import RelayTunnel


class EmbeddedTailscale:
    """The native app owns this node; local authenticated reports have a short lease."""
    def __init__(self):
        self.state = dict(state='stopped', endpoint=None, mode='embedded', provider='tailscale', error=None)
        self.reported_at = 0
    async def start(self): self.state.update(state='needs_setup', endpoint=None, error='请在 App 中连接 Tailscale。')
    async def stop(self): self.state.update(state='stopped', endpoint=None, error=None)

    def report(self, body, now):
        state = body.get('state')
        if state not in ('connected', 'starting', 'needs_setup', 'reconnecting'): raise ValueError('Invalid node state')
        url = body.get('endpoint')
        if state == 'connected':
            if not is_tailnet_endpoint(url):
                raise ValueError('Invalid embedded endpoint')
        elif state == 'reconnecting':
            if url is not None and not is_tailnet_endpoint(url):
                raise ValueError('Invalid embedded endpoint')
            url = url or self.state.get('endpoint')
        else: url = None
        self.state.update(state=state, endpoint=url, error=str(body.get('error') or '')[:500] or None)
        self.reported_at = now


class ExistingHTTPSTunnel:
    """Use a stable HTTPS ingress managed by the user, outside the Agent runtime."""
    def __init__(self, url):
        if not isinstance(url, str) or not url.startswith('https://'): raise ValueError('HTTPS required')
        self.url = endpoint(url)
        self.state = {'state': 'stopped', 'endpoint': None, 'mode': 'external', 'provider': 'external', 'error': None}
    async def start(self): self.state.update(state='starting', endpoint=self.url, error=None)
    async def stop(self): self.state.update(state='stopped', endpoint=None, error=None)


class TunnelLifecycle:
    """Remember user intent; recover transport without changing device or run identity."""
    def __init__(self, directory, port, now=time.monotonic, native_relay=False):
        self.directory = Path(directory); self.port = port; self.now = now
        self.native_relay = bool(native_relay)
        self.file = self.directory / 'provider.json'
        saved = json.loads(self.file.read_text()) if self.file.exists() else {}
        mode = saved.get('provider', 'embedded')
        self.provider = self.make_provider(mode, saved.get('endpoint'), saved.get('registration_key', ''))
        self.enabled = saved.get('enabled') is True and mode in ('tailscale', 'external', 'embedded', 'relay')
        self.backup_relay = None
        self.backup_relay_enabled = False
        backup = saved.get('backup_relay')
        if isinstance(backup, dict) and backup.get('endpoint'):
            try:
                self.backup_relay = RelayTunnel(
                    self.directory, self.port, backup['endpoint'], backup.get('registration_key', ''),
                    native_managed=self.native_relay,
                )
                self.backup_relay_enabled = backup.get('enabled', True) is True
            except ValueError:
                self.backup_relay = None
                self.backup_relay_enabled = False
        if self.enabled and isinstance(self.provider, EmbeddedTailscale): self.provider.state['state'] = 'needs_setup'
        if mode not in ('tailscale', 'external', 'embedded', 'relay'):
            # Keep the notice across restarts until the user explicitly selects or starts a supported provider.
            self.provider.state['error'] = '原连接方式已停用。请选择 Tailscale 或自建服务器并重新扫码；已有任务和资料保留。'
        self.lock = asyncio.Lock(); self.unhealthy_since = None; self.retry_at = 0

    def _backup_relay_active_allowed(self):
        if not (self.backup_relay and self.backup_relay_enabled):
            return False
        if isinstance(self.provider, RelayTunnel) and self.provider.url == self.backup_relay.url:
            return False
        return True

    def backup_relay_state(self):
        if not (self.backup_relay and self.backup_relay_enabled):
            return None
        return dict(self.backup_relay.state)

    def make_provider(self, mode, url=None, registration_key=''):
        if mode == 'relay':
            return RelayTunnel(self.directory, self.port, url, registration_key, native_managed=self.native_relay)
        if mode == 'external': return ExistingHTTPSTunnel(url)
        if mode == 'tailscale': return TailscaleTunnel(self.port)
        return EmbeddedTailscale()

    def relay_config(self):
        """Return desired native relay targets for the authenticated local macOS host."""
        primary = None
        if self.enabled and isinstance(self.provider, RelayTunnel):
            primary = {
                'endpoint': self.provider.url,
                'code': self.provider.code,
                'registration_key': self.provider.registration_key,
            }
        backup = None
        if self.enabled and self._backup_relay_active_allowed():
            backup = {
                'endpoint': self.backup_relay.url,
                'code': self.backup_relay.code,
                'registration_key': self.backup_relay.registration_key,
            }
        return {
            'enabled': bool(self.enabled),
            'native_relay': self.native_relay,
            'access_port': self.port,
            'primary': primary,
            'backup': backup,
        }

    def report_relay(self, body):
        role = body.get('role')
        reported_ep = body.get('endpoint')
        if role == 'primary':
            target = self.provider if isinstance(self.provider, RelayTunnel) else None
        elif role == 'backup':
            target = self.backup_relay if self._backup_relay_active_allowed() else None
        else:
            raise ValueError('Invalid relay role')
        if target is None or not self.enabled:
            return
        if reported_ep and reported_ep != target.url:
            # Ignore stale asynchronous reports from a superseded relay configuration.
            return
        target.report(body)

    def persist(self):
        value = {'provider': self.provider.state['mode'], 'endpoint': getattr(self.provider, 'url', None), 'enabled': self.enabled}
        if isinstance(self.provider, RelayTunnel): value['registration_key'] = self.provider.registration_key
        if self.backup_relay and self.backup_relay_enabled:
            value['backup_relay'] = {
                'endpoint': self.backup_relay.url,
                'registration_key': self.backup_relay.registration_key,
                'enabled': True,
            }
        temporary = self.file.with_suffix('.tmp')
        temporary.touch(mode=0o600, exist_ok=True); temporary.chmod(0o600)
        temporary.write_text(json.dumps(value)); temporary.replace(self.file)

    async def configure_backup_relay(self, url=None, registration_key=''):
        async with self.lock:
            if not url:
                if self.backup_relay:
                    await self.backup_relay.stop()
                self.backup_relay = None
                self.backup_relay_enabled = False
                self.persist()
                return
            normalized = endpoint(url)
            if self.backup_relay and self.backup_relay.url == normalized and not registration_key:
                registration_key = self.backup_relay.registration_key
            relay = RelayTunnel(
                self.directory, self.port, normalized, registration_key,
                native_managed=self.native_relay,
            )
            if self.backup_relay:
                await self.backup_relay.stop()
            self.backup_relay = relay
            self.backup_relay_enabled = True
            self.persist()
            if self.enabled and self._backup_relay_active_allowed():
                await self.backup_relay.start()

    async def configure(self, mode, url=None, registration_key=''):
        if mode not in ('external', 'tailscale', 'embedded', 'relay'): raise ValueError('Unsupported connection provider')
        async with self.lock:
            normalized = endpoint(url) if (mode == 'relay' and isinstance(url, str) and url) else url
            if mode == 'relay' and isinstance(self.provider, RelayTunnel) and self.provider.url == normalized and not registration_key:
                registration_key = self.provider.registration_key
            provider = self.make_provider(mode, normalized, registration_key)
            await self.provider.stop(); self.provider = provider
            if self.backup_relay:
                await self.backup_relay.stop()
            self.enabled = False; self.persist(); self.reset_retry()

    async def shutdown(self):
        """Stop active primary and backup tunnels on process exit without altering persisted user intent."""
        async with self.lock:
            await self.provider.stop()
            if self.backup_relay:
                await self.backup_relay.stop()

    def reset_retry(self):
        self.unhealthy_since = None; self.retry_at = 0

    async def start(self):
        async with self.lock:
            self.enabled = True; self.persist(); self.reset_retry()
            await self.provider.start()
            if self._backup_relay_active_allowed():
                await self.backup_relay.start()

    async def stop(self):
        async with self.lock:
            self.enabled = False; self.persist(); self.reset_retry()
            await self.provider.stop()
            if self.backup_relay:
                await self.backup_relay.stop()

    async def tick(self, probe):
        async with self.lock:
            if not self.enabled or self.now() < self.retry_at: return
            if self._backup_relay_active_allowed() and self.backup_relay.state['state'] == 'stopped':
                await self.backup_relay.start()
            if isinstance(self.provider, RelayTunnel):
                if self.provider.state['state'] == 'stopped': await self.provider.start()
                return
            if isinstance(self.provider, EmbeddedTailscale):
                if self.now() - self.provider.reported_at > 45:
                    self.provider.state.update(state='needs_setup', endpoint=None, error='请在 App 中连接 Tailscale。')
                return
            try:
                if self.provider.state['state'] in ('stopped', 'failed', 'needs_setup'):
                    await self.provider.start()
                if self.provider.state['state'] == 'needs_setup':
                    self.retry_at = self.now() + 30; return
                url = self.provider.state['endpoint']
                if url and await probe(url):
                    self.provider.state.update(state='connected', error=None); self.reset_retry(); return
            except OSError:
                pass
            now = self.now()
            if self.provider.state['state'] == 'connected': self.provider.state['state'] = 'reconnecting'
            if self.unhealthy_since is None: self.unhealthy_since = now
            elapsed = now - self.unhealthy_since
            if elapsed < 30: return
            if self.provider.state['mode'] == 'tailscale':
                # Refresh DNS/login/Serve after a disconnect without ever falling back to a public tunnel.
                await self.provider.start()
                if self.provider.state['state'] == 'needs_setup':
                    self.retry_at = self.now() + 30; return
                error = 'Tailscale 入口暂不可达。请确认两端已连接同一网络，并检查 Serve 与访问规则。'
                self.unhealthy_since = None
            else:
                error = '固定入口暂不可达。请确认隧道连接器在运行，转发地址正确；App 会继续检查。'
            self.provider.state.update(state='reconnecting', error=error)
