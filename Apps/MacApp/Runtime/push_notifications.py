"""Device-scoped notification outbox. No Agent work or network runs in its transactions."""
import asyncio
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid
from urllib.parse import urlsplit

from aiohttp import ClientSession, ClientTimeout, web

TOPIC = 'com.momoagent.ios.beta'
PUBLIC_TOPIC = 'com.xiyee.momoagent.ios'
TOPICS = frozenset((TOPIC, 'com.momoagent.ios', PUBLIC_TOPIC))
DEFAULT_GATEWAY_URL = 'https://push.momoagent.im'
KINDS = {'final', 'failed', 'needs_input'}
MAX_PREVIEW_CHARS = 140


def build_push_preview(text, limit=MAX_PREVIEW_CHARS):
    if not isinstance(text, str):
        return None
    cleaned = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', ' ', text)
    cleaned = re.sub(r'```[\s\S]*?```', ' ', cleaned)
    cleaned = re.sub(r'!\[([^\]]*)\]\([^)]+\)', r'\1', cleaned)
    cleaned = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', cleaned)
    cleaned = re.sub(r'(?m)^\s{0,3}(?:#{1,6}\s+|>\s+|[-*+]\s+)', '', cleaned)
    cleaned = re.sub(r'[*_`~]+', '', cleaned)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    if not cleaned:
        return None
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + '…'


def _validate_gateway_url(raw_url):
    cleaned = raw_url.rstrip('/')
    url = urlsplit(cleaned)
    if (url.scheme != 'https' and not (url.scheme == 'http' and url.hostname in ('127.0.0.1', 'localhost'))) or url.username or url.password or url.path not in ('', '/') or url.query or url.fragment:
        raise ValueError('Invalid notification gateway endpoint')
    return cleaned


def _write_private_json(path, value):
    path = Path(path)
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(value, handle, sort_keys=True)
            handle.write('\n')
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


class GatewayProvider:
    def __init__(self, configuration, instance_id, *, config_path=None):
        self.url = _validate_gateway_url(configuration['url'])
        self.credential = configuration['credential']
        if not isinstance(self.credential, str) or not re.fullmatch(r'[A-Za-z0-9_-]{40,160}', self.credential):
            raise ValueError('Invalid notification instance credential')
        self.environment = configuration['environment']
        self.topic = configuration.get('topic', TOPIC)
        if self.topic not in TOPICS: raise ValueError('Invalid push topic')
        if self.environment not in ('development', 'production'): raise ValueError('Invalid push environment')
        self.instance_id = instance_id
        self.ready = False
        self._config_path = Path(config_path) if config_path else None
        self._enroll_backoff_until = 0.0

    @classmethod
    def auto_enroll(cls, url, instance_id, config_path):
        provider = cls.__new__(cls)
        provider.url = _validate_gateway_url(url)
        provider.credential = None
        provider.environment = 'production'
        provider.topic = PUBLIC_TOPIC
        provider.instance_id = instance_id
        provider.ready = False
        provider._config_path = Path(config_path)
        provider._enroll_backoff_until = 0.0
        return provider

    def _apply_configuration(self, value):
        if not {'url','credential','environment'} <= set(value) or set(value)-{'url','credential','environment','topic'}:
            raise ValueError('Invalid notification gateway configuration')
        url = _validate_gateway_url(value['url'])
        credential = value['credential']
        if not isinstance(credential, str) or not re.fullmatch(r'[A-Za-z0-9_-]{40,160}', credential):
            raise ValueError('Invalid notification instance credential')
        environment = value['environment']
        topic = value.get('topic', TOPIC)
        if topic not in TOPICS: raise ValueError('Invalid push topic')
        if environment not in ('development', 'production'): raise ValueError('Invalid push environment')
        self.url = url
        self.credential = credential
        self.environment = environment
        self.topic = topic

    async def _enroll(self):
        if self._config_path and self._config_path.exists():
            if self._config_path.is_symlink() or self._config_path.stat().st_mode & 0o077:
                raise ValueError('push-gateway.json must be private (0600)')
            self._apply_configuration(json.loads(self._config_path.read_text()))
            return True
        if time.time() < self._enroll_backoff_until:
            return False
        async with ClientSession(timeout=ClientTimeout(total=12), trust_env=True,
                headers={'User-Agent': 'MoMoAgent-Mac/1.0'}) as session:
            async with session.post(self.url + '/v1/enroll', json={'instance_id': self.instance_id},
                    allow_redirects=False) as response:
                if response.status in (403, 409):
                    self._enroll_backoff_until = time.time() + 3600
                    return False
                if response.status not in (200, 201):
                    return False
                enrolled = await response.json()
        config = {
            'url': self.url,
            'credential': enrolled['credential'],
            'environment': enrolled['environment'],
            'topic': enrolled['topic'],
        }
        self._apply_configuration(config)
        if self._config_path:
            _write_private_json(self._config_path, config)
        return True

    async def request(self, method, path, body=None):
        if not self.credential:
            return {'state': 'disabled'}
        async with ClientSession(timeout=ClientTimeout(total=12), trust_env=True,
                headers={'User-Agent': 'MoMoAgent-Mac/1.0'}) as session:
            async with session.request(method, self.url + path, json=body,
                    headers={'Authorization': 'Bearer ' + self.credential}, allow_redirects=False) as response:
                if response.status == 429 or response.status >= 500:
                    return {'state': 'retry', 'retry_after': min(3600, max(1, int(response.headers.get('Retry-After', '30'))))}
                if response.status in (401,403): self.ready = False; return {'state':'disabled'}
                if response.status not in (200,201): return {'state':'disabled'}
                return await response.json()

    async def check(self):
        if self.credential is None:
            if not await self._enroll():
                self.ready = False
                return False
        value = await self.request('GET', '/v1/status')
        self.ready = (value.get('configured') is True and value.get('instance_id') == self.instance_id and
            value.get('topic') == self.topic and value.get('environment') == self.environment)
        return self.ready

    async def register(self, device):
        return await self.request('PUT', '/v1/devices/' + device['device_id'],
            {k: device[k] for k in ('token','revision','topic','environment','registered_at')})

    async def revoke(self, device):
        return await self.request('DELETE', '/v1/devices/' + device['device_id'], {'revision': device['revision']})

    async def send(self, delivery):
        return await self.request('POST', '/v1/notifications', delivery)


def load_provider(data, connection, *, default_url=None):
    path = Path(data) / 'push-gateway.json'
    if not path.exists():
        if default_url:
            return GatewayProvider.auto_enroll(default_url, connection['instance_id'], path)
        return None
    if path.is_symlink() or path.stat().st_mode & 0o077: raise ValueError('push-gateway.json must be private (0600)')
    value = json.loads(path.read_text())
    if not {'url','credential','environment'} <= set(value) or set(value)-{'url','credential','environment','topic'}: raise ValueError('Invalid notification gateway configuration')
    return GatewayProvider(value, connection['instance_id'], config_path=path)


class PushOutbox:
    def __init__(self, store, connection, pairing_path, provider=None, now=time.time):
        self.store = store; self.db = store.db; self.connection = connection
        self.pairing_path = Path(pairing_path); self.provider = provider; self.now = now
        self.next_check = 0
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS push_seen(device TEXT NOT NULL,event_key TEXT NOT NULL,PRIMARY KEY(device,event_key));
        CREATE TABLE IF NOT EXISTS push_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS push_devices(device_id TEXT PRIMARY KEY, token TEXT NOT NULL,
          topic TEXT NOT NULL, environment TEXT NOT NULL, revision INTEGER NOT NULL, registered_at REAL NOT NULL,
          registration_id TEXT NOT NULL, enabled INTEGER NOT NULL, gateway_state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS push_events(event_key TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
          message_seq INTEGER, created_at REAL NOT NULL, expires REAL NOT NULL, active INTEGER NOT NULL DEFAULT 1,
          preview TEXT);
        CREATE TABLE IF NOT EXISTS notification_deliveries(delivery_id TEXT PRIMARY KEY, event_key TEXT NOT NULL,
          device_id TEXT NOT NULL, token_revision INTEGER NOT NULL, state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
          next_attempt REAL NOT NULL DEFAULT 0, last_reason TEXT, UNIQUE(event_key,device_id));
        ''')
        cols = {row[1] for row in self.db.execute('PRAGMA table_info(push_events)').fetchall()}
        if 'preview' not in cols:
            self.db.execute('ALTER TABLE push_events ADD COLUMN preview TEXT')

    def paired(self, ident):
        if not self.pairing_path.exists(): return False
        try:
            with closing(sqlite3.connect(self.pairing_path.as_uri() + '?mode=ro', uri=True)) as db:
                return db.execute("SELECT 1 FROM devices WHERE id=? AND state='approved'", (ident,)).fetchone() is not None
        except sqlite3.Error: return False

    def status(self, device):
        row = self.db.execute('SELECT * FROM push_devices WHERE device_id=?', (device,)).fetchone()
        return dict(configured=bool(self.provider and self.provider.ready),
            registered=bool(row and row['enabled'] and row['gateway_state']=='registered'),
            enabled=bool(row and row['enabled']), topic=self.provider.topic if self.provider else (row['topic'] if row else TOPIC),
            environment=self.provider.environment if self.provider else None)

    def register(self, device, value):
        if not self.paired(device): raise web.HTTPForbidden()
        if set(value) != {'token','topic','environment','registration_id'} or value['topic'] not in TOPICS or value['environment'] not in ('development','production'):
            raise ValueError('Invalid push registration')
        if self.provider and value['environment'] != self.provider.environment: raise ValueError('Push signing environment mismatch')
        if self.provider and value['topic'] != self.provider.topic: raise ValueError('Push topic mismatch')
        uuid.UUID(value['registration_id'])
        token = value['token']
        if not isinstance(token,str) or not re.fullmatch(r'[0-9a-f]{32,512}', token): raise ValueError('Invalid device token')
        old = self.db.execute('SELECT * FROM push_devices WHERE device_id=?',(device,)).fetchone()
        # Re-uploading the current APNs token is idempotent; rotation never inherits a stale 410.
        if old and old['enabled'] and all(old[k] == value[k] for k in ('token','topic','environment','registration_id')): return self.status(device)
        revision = (old['revision'] + 1) if old else 1
        with self.db:
            self.db.execute('''INSERT INTO push_devices(device_id,token,topic,environment,revision,registered_at,registration_id,enabled,gateway_state)
              VALUES(?,?,?,?,?,?,?,1,'pending') ON CONFLICT(device_id) DO UPDATE SET token=excluded.token,
              topic=excluded.topic,environment=excluded.environment,revision=excluded.revision,
              registered_at=excluded.registered_at,registration_id=excluded.registration_id,enabled=1,gateway_state='pending',attempts=0,next_attempt=0''',
              (device,token,value['topic'],value['environment'],revision,self.now(),value['registration_id']))
            self.db.execute("UPDATE notification_deliveries SET token_revision=? WHERE device_id=? AND state IN ('pending','retry')",(revision,device))
        return self.status(device)

    def revoke(self, device):
        with self.db:
            self.db.execute("UPDATE push_devices SET enabled=0,revision=revision+1,gateway_state='revoke_pending',next_attempt=0,attempts=0 WHERE device_id=? AND enabled=1",(device,))
            self.db.execute("UPDATE notification_deliveries SET state='disabled' WHERE device_id=? AND state IN ('pending','retry')",(device,))

    def briefing_alerts_enabled(self):
        preference = self.db.execute("SELECT value FROM push_meta WHERE key='briefing_alerts'").fetchone()
        return self.provider is not None and (preference is None or preference[0] != 'off')

    def emit(self, key, kind, *, run_id, message=None, control_id=None, generation=None, historical=False, preview=None):
        if kind not in KINDS: raise ValueError('Invalid event kind')
        payload = dict(v=1,kind=kind,instance_id=self.connection['instance_id'],assistant_id=self.connection['assistant_id'],
            conversation_id=self.store.identity['id'],run_id=run_id)
        if message: payload['message_id'] = message['id']
        if control_id: payload.update(control_id=control_id,execution_generation=generation)
        raw_preview = preview if preview is not None else (
            (message.get('content') or message.get('text')) if isinstance(message, dict) else None
        )
        clean_preview = build_push_preview(raw_preview)
        now = self.now()
        with self.db:
            created = self.db.execute(
                'INSERT OR IGNORE INTO push_events(event_key,kind,payload,message_seq,created_at,expires,active,preview) VALUES(?,?,?,?,?,?,?,?)',
                (key,kind,json.dumps(payload,sort_keys=True),message['seq'] if message else None,now,now+86400,0 if historical else 1,clean_preview),
            ).rowcount
            if not created or historical: return
            for device in self.db.execute('SELECT * FROM push_devices WHERE enabled=1').fetchall():
                if not self.paired(device['device_id']): continue
                delivery = str(uuid.uuid5(uuid.NAMESPACE_URL, self.connection['instance_id'] + ':' + key + ':' + device['device_id']))
                state = 'pending' if self.provider else 'disabled'
                self.db.execute('INSERT OR IGNORE INTO notification_deliveries(delivery_id,event_key,device_id,token_revision,state) VALUES(?,?,?,?,?)',
                    (delivery,key,device['device_id'],device['revision'],state))

    def read(self, device, seq):
        with self.db:
            self.db.execute('INSERT INTO reads VALUES(?,?) ON CONFLICT(device) DO UPDATE SET through_seq=max(through_seq,excluded.through_seq)',(device,seq))

    def visible_controls(self, device, controls):
        # Visibility is a read receipt, never an approval or an execution input.
        if not isinstance(controls,list) or len(controls)>100: raise ValueError('Invalid controls')
        keys=[]
        for control in controls:
            if not isinstance(control,dict): raise ValueError('Invalid visible control')
            if set(control)=={'kind','run_id'} and control['kind']=='failed' and isinstance(control['run_id'],str):
                keys.append('failed:'+control['run_id'])
            elif set(control)=={'run_id','control_id','execution_generation'} and type(control['execution_generation']) is int:
                keys.append(f"control:{control['run_id']}:{control['execution_generation']}:{control['control_id']}")
            else: raise ValueError('Invalid visible control')
        if any(len(key)>600 for key in keys): raise ValueError('Invalid locator')
        with self.db:
            for key in keys:
                self.db.execute('INSERT OR IGNORE INTO push_seen VALUES(?,?)',(device,key))


    def suppress(self, delivery):
        event = self.db.execute('SELECT * FROM push_events WHERE event_key=?',(delivery['event_key'],)).fetchone()
        payload=json.loads(event['payload'])
        seen_key='failed:'+payload['run_id'] if event['kind']=='failed' else event['event_key']
        if self.db.execute('SELECT 1 FROM push_seen WHERE device=? AND event_key=?',(delivery['device_id'],seen_key)).fetchone(): return 'suppressed'
        if not event['active']: return 'suppressed'
        if event['expires'] <= self.now(): return 'expired'
        seen = self.db.execute('SELECT through_seq FROM reads WHERE device=?',(delivery['device_id'],)).fetchone()
        if event['message_seq'] is not None and seen and seen[0]>=event['message_seq']: return 'suppressed'
        return None

    async def tick(self):
        # Revocation is checked even when the gateway is unconfigured/offline.
        for device in self.db.execute('SELECT device_id FROM push_devices WHERE enabled=1').fetchall():
            if not self.paired(device[0]): self.revoke(device[0])
        if self.provider is None: return
        if self.now() >= self.next_check:
            self.next_check = self.now()+60
            try: await self.provider.check()
            except Exception: self.provider.ready = False
        if not self.provider.ready: return
        devices = self.db.execute("SELECT * FROM push_devices WHERE gateway_state IN ('pending','revoke_pending') AND next_attempt<=? LIMIT 8",(self.now(),)).fetchall()
        for saved in devices:
            device = dict(saved)
            try: result = await asyncio.wait_for(self.provider.register(device) if device['enabled'] else self.provider.revoke(device), 15)
            except Exception: result = {'state':'retry'}
            state = result.get('state')
            state = ('registered' if device['enabled'] else 'revoked') if state == 'accepted' else 'disabled' if state in ('disabled','invalid_device') else device['gateway_state']
            with self.db:
                self.db.execute('UPDATE push_devices SET gateway_state=?,attempts=attempts+1,next_attempt=? WHERE device_id=? AND revision=?',
                    (state,self.now()+max(min(3600,float(result.get('retry_after',0))),min(3600,2**min(10,device['attempts']+1))),device['device_id'],device['revision']))
        rows = self.db.execute("SELECT * FROM notification_deliveries WHERE state IN ('pending','retry') AND next_attempt<=? LIMIT 8",(self.now(),)).fetchall()
        for saved in rows:
            delivery = dict(saved); device = self.db.execute('SELECT * FROM push_devices WHERE device_id=?',(delivery['device_id'],)).fetchone()
            reason = self.suppress(delivery)
            if not device or not device['enabled'] or not self.paired(delivery['device_id']): reason = 'disabled'
            if reason:
                with self.db: self.db.execute('UPDATE notification_deliveries SET state=? WHERE delivery_id=?',(reason,delivery['delivery_id']))
                continue
            if device['gateway_state'] != 'registered': continue
            if device['revision'] != delivery['token_revision']:
                with self.db: self.db.execute('UPDATE notification_deliveries SET token_revision=? WHERE delivery_id=?',(device['revision'],delivery['delivery_id']))
                delivery['token_revision'] = device['revision']
            event = self.db.execute('SELECT payload, preview FROM push_events WHERE event_key=?',(delivery['event_key'],)).fetchone()
            payload = json.loads(event[0]); payload['delivery_id'] = delivery['delivery_id']
            request = dict(device_id=delivery['device_id'],revision=delivery['token_revision'],payload=payload)
            if event[1]:
                request['preview'] = event[1]
            try: result = await asyncio.wait_for(self.provider.send(request),15)
            except Exception: result = {'state':'retry'}
            state = result.get('state')
            if state not in ('accepted','invalid_device','disabled','retry'): state='retry'
            with self.db:
                # Local revoke/read/rotation during I/O wins over an old network response.
                current = self.db.execute('SELECT * FROM push_devices WHERE device_id=?',(delivery['device_id'],)).fetchone()
                if not current or current['revision'] != delivery['token_revision']: continue
                if not self.paired(delivery['device_id']): self.revoke(delivery['device_id']); continue
                self.db.execute("UPDATE notification_deliveries SET state=?,attempts=attempts+1,next_attempt=? WHERE delivery_id=? AND state IN ('pending','retry')",
                    ('invalid_token' if state=='invalid_device' else state,self.now()+max(min(3600,float(result.get('retry_after',0))),min(300,2**min(8,delivery['attempts']+1))),delivery['delivery_id']))
                if state == 'invalid_device':
                    self.db.execute("UPDATE push_devices SET enabled=0,gateway_state='invalid_token' WHERE device_id=? AND revision=?",(delivery['device_id'],delivery['token_revision']))

    async def run(self):
        while True:
            try: await self.tick()
            except asyncio.CancelledError: raise
            except Exception: pass  # Bounded retry; tokens/credentials are never logged.
            await asyncio.sleep(2)
