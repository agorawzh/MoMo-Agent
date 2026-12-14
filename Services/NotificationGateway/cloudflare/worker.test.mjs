import test from "node:test";
import assert from "node:assert/strict";
import { DatabaseSync } from "node:sqlite";
import worker, {
  ApnsTokenCache,
  InstanceGateway,
  base64UrlEncode,
  importApnsPrivateKey,
  issueCredential,
  parseCredentialInstanceId,
  signApnsJwt,
} from "./worker.js";

function makeSqlStorage() {
  const db = new DatabaseSync(":memory:");
  return {
    sql: {
      exec(query, ...params) {
        const trimmed = query.trim();
        if (trimmed.includes(";") && params.length === 0 && /^(CREATE|PRAGMA)/i.test(trimmed)) {
          db.exec(query);
          return { toArray: () => [] };
        }
        const stmt = db.prepare(query);
        if (/^\s*SELECT\b/i.test(query)) {
          const rows = stmt.all(...params);
          return { toArray: () => rows };
        }
        stmt.run(...params);
        return { toArray: () => [] };
      },
    },
  };
}

function makeNamespace(DOClass, envRef) {
  const map = new Map();
  return {
    idFromName(name) {
      return name;
    },
    get(id) {
      if (!map.has(id)) {
        map.set(id, new DOClass({ storage: makeSqlStorage() }, envRef));
      }
      const instance = map.get(id);
      return {
        fetch(input, init) {
          const req = input instanceof Request ? input : new Request(input, init);
          return instance.fetch(req);
        },
      };
    },
  };
}

async function generateTestApnsKeyPair() {
  const keyPair = await crypto.subtle.generateKey(
    { name: "ECDSA", namedCurve: "P-256" },
    true,
    ["sign", "verify"]
  );
  const pkcs8 = new Uint8Array(await crypto.subtle.exportKey("pkcs8", keyPair.privateKey));
  let b64 = "";
  for (let i = 0; i < pkcs8.length; i++) b64 += String.fromCharCode(pkcs8[i]);
  const pem = `-----BEGIN PRIVATE KEY-----\n${btoa(b64).match(/.{1,64}/g).join("\n")}\n-----END PRIVATE KEY-----\n`;
  return { pem, publicKey: keyPair.publicKey };
}

function createHarness(overrides = {}) {
  const apnsCalls = [];
  const responses = [];
  const env = {
    APNS_TOPIC: "com.xiyee.momoagent.ios",
    APNS_ENVIRONMENT: "production",
    ALLOW_SELF_ENROLL: "true",
    APNS_TEAM_ID: "KHGQ8M69XJ",
    APNS_KEY_ID: "ABC123DEFG",
    APNS_KEY_PEM: "",
    ADMIN_SECRET: "admin-secret-for-tests",
    __FETCH_IMPL: async (url, init) => {
      apnsCalls.push({ url, init });
      const next = responses.shift() || { status: 200, body: {} };
      return new Response(JSON.stringify(next.body || {}), {
        status: next.status,
        headers: next.headers || {},
      });
    },
    ...overrides,
  };
  env.APNS_TOKEN_CACHE = makeNamespace(ApnsTokenCache, env);
  env.INSTANCE_GATEWAY = makeNamespace(InstanceGateway, env);
  const call = (path, { method = "GET", headers = {}, body } = {}) => {
    const req = new Request(`https://push.momoagent.im${path}`, {
      method,
      headers: body !== undefined ? { "content-type": "application/json", ...headers } : headers,
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
    return worker.fetch(req, env);
  };
  return { env, call, apnsCalls, responses };
}

test("ES256 JWT signing verifies cleanly against the P-256 public key", async () => {
  const { pem, publicKey } = await generateTestApnsKeyPair();
  const privateKey = await importApnsPrivateKey(pem.replace(/\n/g, "\\n"));
  const jwt = await signApnsJwt({
    teamId: "KHGQ8M69XJ",
    keyId: "ABC123DEFG",
    privateKey,
    nowSec: 1700000000,
  });
  const [h, p, s] = jwt.split(".");
  assert.deepEqual(JSON.parse(atob(h.replace(/-/g, "+").replace(/_/g, "/"))), {
    alg: "ES256",
    kid: "ABC123DEFG",
  });
  assert.deepEqual(JSON.parse(atob(p.replace(/-/g, "+").replace(/_/g, "/"))), {
    iss: "KHGQ8M69XJ",
    iat: 1700000000,
  });
  const sigB64 = s.replace(/-/g, "+").replace(/_/g, "/");
  const padded = sigB64 + "=".repeat((4 - (sigB64.length % 4)) % 4);
  const sigBytes = Uint8Array.from(atob(padded), (c) => c.charCodeAt(0));
  const ok = await crypto.subtle.verify(
    { name: "ECDSA", hash: "SHA-256" },
    publicKey,
    sigBytes,
    new TextEncoder().encode(`${h}.${p}`)
  );
  assert.equal(ok, true);
});

test("self-routing credentials match Mac GatewayProvider regex and round-trip UUID", () => {
  const id = crypto.randomUUID();
  const cred = issueCredential(id);
  assert.match(cred, /^[A-Za-z0-9_-]{40,160}$/);
  assert.equal(parseCredentialInstanceId(cred), id);
});

test("healthz reports configured=false until valid APNs PEM is provided", async () => {
  const h1 = createHarness();
  const r1 = await (await h1.call("/healthz")).json();
  assert.equal(r1.ok, true);
  assert.equal(r1.configured, false);
  assert.equal(r1.topic, "com.xiyee.momoagent.ios");

  const { pem } = await generateTestApnsKeyPair();
  const h2 = createHarness({ APNS_KEY_PEM: pem });
  const r2 = await (await h2.call("/healthz")).json();
  assert.equal(r2.configured, true);
});

test("enroll is first-write-wins, isolates instances, and delivers verified APNs alert", async () => {
  const { pem } = await generateTestApnsKeyPair();
  const { call, apnsCalls, responses } = createHarness({ APNS_KEY_PEM: pem });

  const instanceA = crypto.randomUUID();
  const instanceB = crypto.randomUUID();
  const enrollA = await call("/v1/enroll", { method: "POST", body: { instance_id: instanceA } });
  assert.equal(enrollA.status, 201);
  const credA = (await enrollA.json()).credential;

  // Duplicate enroll cannot hijack instanceA.
  const dup = await call("/v1/enroll", { method: "POST", body: { instance_id: instanceA } });
  assert.equal(dup.status, 409);

  const enrollB = await call("/v1/enroll", { method: "POST", body: { instance_id: instanceB } });
  const credB = (await enrollB.json()).credential;

  const statusResp = await call("/v1/status", { headers: { Authorization: `Bearer ${credA}` } });
  assert.equal(statusResp.status, 200);
  assert.deepEqual(await statusResp.json(), {
    configured: true,
    instance_id: instanceA,
    topic: "com.xiyee.momoagent.ios",
    environment: "production",
  });

  const deviceId = crypto.randomUUID();
  const regResp = await call(`/v1/devices/${deviceId}`, {
    method: "PUT",
    headers: { Authorization: `Bearer ${credA}` },
    body: {
      token: "a".repeat(64),
      revision: 1,
      topic: "com.xiyee.momoagent.ios",
      environment: "production",
      registered_at: Date.now() / 1000,
    },
  });
  assert.equal(regResp.status, 200);
  assert.deepEqual(await regResp.json(), { state: "accepted" });

  const deliveryId = crypto.randomUUID();
  const notifyBody = {
    device_id: deviceId,
    revision: 1,
    payload: {
      v: 1,
      kind: "final",
      instance_id: instanceA,
      assistant_id: crypto.randomUUID(),
      conversation_id: "conversation-1",
      run_id: "run-1",
      message_id: "msg-1",
      delivery_id: deliveryId,
    },
  };

  // Cross-instance attempt rejected.
  const cross = await call("/v1/notifications", {
    method: "POST",
    headers: { Authorization: `Bearer ${credB}` },
    body: notifyBody,
  });
  assert.equal(cross.status, 400);

  // Arbitrary copy rejected.
  const badCopy = structuredClone(notifyBody);
  badCopy.payload.body = "phishing";
  assert.equal(
    (
      await call("/v1/notifications", {
        method: "POST",
        headers: { Authorization: `Bearer ${credA}` },
        body: badCopy,
      })
    ).status,
    400
  );

  // First send succeeds and hits Apple production APNs; duplicate delivery_id is idempotent.
  responses.push({ status: 200 });
  const sent1 = await call("/v1/notifications", {
    method: "POST",
    headers: { Authorization: `Bearer ${credA}` },
    body: notifyBody,
  });
  assert.deepEqual(await sent1.json(), { state: "accepted" });

  const sent2 = await call("/v1/notifications", {
    method: "POST",
    headers: { Authorization: `Bearer ${credA}` },
    body: notifyBody,
  });
  assert.deepEqual(await sent2.json(), { state: "accepted" });
  assert.equal(apnsCalls.length, 1);
  assert.equal(apnsCalls[0].url, `https://api.push.apple.com/3/device/${"a".repeat(64)}`);
  assert.equal(apnsCalls[0].init.headers["apns-topic"], "com.xiyee.momoagent.ios");
  assert.equal(apnsCalls[0].init.headers["apns-id"], deliveryId);
  const apnsJson = JSON.parse(apnsCalls[0].init.body);
  assert.deepEqual(apnsJson.aps.alert, { title: "MoMo", body: "MoMo 有新回复" });

  // Admin revoke blocks further calls immediately.
  const rev = await call(`/admin/instances/${instanceA}/revoke`, {
    method: "POST",
    headers: { Authorization: "Bearer admin-secret-for-tests" },
  });
  assert.equal(rev.status, 200);
  const afterRevoke = await call("/v1/status", { headers: { Authorization: `Bearer ${credA}` } });
  assert.equal(afterRevoke.status, 401);
});

test("stale 410 does not disable newer registration and 403 ExpiredProviderToken refreshes once", async () => {
  const { pem } = await generateTestApnsKeyPair();
  const { call, apnsCalls, responses } = createHarness({ APNS_KEY_PEM: pem });
  const instanceId = crypto.randomUUID();
  const cred = (await (await call("/v1/enroll", { method: "POST", body: { instance_id: instanceId } })).json()).credential;
  const deviceId = crypto.randomUUID();
  const headers = { Authorization: `Bearer ${cred}` };

  await call(`/v1/devices/${deviceId}`, {
    method: "PUT",
    headers,
    body: {
      token: "b".repeat(64),
      revision: 1,
      topic: "com.xiyee.momoagent.ios",
      environment: "production",
      registered_at: Date.now() / 1000,
    },
  });

  // Stale 410 timestamp (1ms epoch) -> retry, device stays enabled.
  responses.push({ status: 410, body: { reason: "Unregistered", timestamp: 1 } });
  const staleResp = await call("/v1/notifications", {
    method: "POST",
    headers,
    body: {
      device_id: deviceId,
      revision: 1,
      payload: {
        v: 1,
        kind: "failed",
        instance_id: instanceId,
        assistant_id: crypto.randomUUID(),
        conversation_id: "conversation-1",
        run_id: "run-1",
        delivery_id: crypto.randomUUID(),
      },
    },
  });
  assert.equal((await staleResp.json()).state, "retry");

  // 403 ExpiredProviderToken retries once and succeeds.
  responses.push({ status: 403, body: { reason: "ExpiredProviderToken" } });
  responses.push({ status: 200 });
  const refreshResp = await call("/v1/notifications", {
    method: "POST",
    headers,
    body: {
      device_id: deviceId,
      revision: 1,
      payload: {
        v: 1,
        kind: "needs_input",
        instance_id: instanceId,
        assistant_id: crypto.randomUUID(),
        conversation_id: "conversation-1",
        run_id: "run-2",
        control_id: "prompt-1",
        execution_generation: 1,
        delivery_id: crypto.randomUUID(),
      },
    },
  });
  assert.deepEqual(await refreshResp.json(), { state: "accepted" });
  assert.equal(apnsCalls.length, 3);
});

test("optional top-level preview populates aps.alert.body while keeping momo payload strictly opaque", async () => {
  const { pem } = await generateTestApnsKeyPair();
  const { call, apnsCalls, responses } = createHarness({ APNS_KEY_PEM: pem });
  const instanceId = crypto.randomUUID();
  const cred = (await (await call("/v1/enroll", { method: "POST", body: { instance_id: instanceId } })).json()).credential;
  const deviceId = crypto.randomUUID();
  const headers = { Authorization: `Bearer ${cred}` };

  await call(`/v1/devices/${deviceId}`, {
    method: "PUT",
    headers,
    body: {
      token: "c".repeat(64),
      revision: 1,
      topic: "com.xiyee.momoagent.ios",
      environment: "production",
      registered_at: Date.now() / 1000,
    },
  });

  // Oversized preview is rejected with 400.
  const tooLong = await call("/v1/notifications", {
    method: "POST",
    headers,
    body: {
      device_id: deviceId,
      revision: 1,
      preview: "x".repeat(201),
      payload: {
        v: 1,
        kind: "final",
        instance_id: instanceId,
        assistant_id: crypto.randomUUID(),
        conversation_id: "conversation-1",
        run_id: "run-1",
        message_id: "msg-long",
        delivery_id: crypto.randomUUID(),
      },
    },
  });
  assert.equal(tooLong.status, 400);

  // Valid preview populates aps.alert.body without leaking into aps.momo.
  responses.push({ status: 200 });
  const ok = await call("/v1/notifications", {
    method: "POST",
    headers,
    body: {
      device_id: deviceId,
      revision: 1,
      preview: "已帮你把明早 9:00 会议记进日历啦！",
      payload: {
        v: 1,
        kind: "final",
        instance_id: instanceId,
        assistant_id: crypto.randomUUID(),
        conversation_id: "conversation-1",
        run_id: "run-1",
        message_id: "msg-ok",
        delivery_id: crypto.randomUUID(),
      },
    },
  });
  assert.deepEqual(await ok.json(), { state: "accepted" });
  const apnsBody = JSON.parse(apnsCalls[0].init.body);
  assert.deepEqual(apnsBody.aps.alert, { title: "MoMo", body: "已帮你把明早 9:00 会议记进日历啦！" });
  assert.equal("preview" in apnsBody.momo, false);
});
