/**
 * Zero-cost Cloudflare Workers APNs push gateway for MoMo Agent.
 *
 * Implements the same privacy-preserving /v1 contract as Services/NotificationGateway/gateway.py
 * plus first-write-wins self-enrollment (POST /v1/enroll) so public TestFlight users get
 * out-of-the-box notifications without ever receiving the Apple APNs .p8 private key.
 *
 * Security & privacy invariants:
 * - Never accepts arbitrary notification text, URLs, or commands; only fixed alert copy and
 *   opaque locators cross this service.
 * - Never logs Authorization headers, credentials, device tokens, or private keys.
 * - Uses self-routing per-instance credentials (m1_<instanceHex32>_<secret>) so each Mac maps
 *   in O(1) to its own SQLite-backed Durable Object without any global credential lookup table.
 * - Caches the Apple ES256 provider JWT globally in a singleton Durable Object for 45 minutes
 *   so edge isolate cold starts never trip APNs TooManyProviderTokenUpdates.
 */

const TOPICS = new Set([
  "com.xiyee.momoagent.ios",
  "com.momoagent.ios",
  "com.momoagent.ios.beta",
]);
const ENVIRONMENTS = new Set(["development", "production"]);
const COPY = Object.freeze({
  final: "MoMo 有新回复",
  failed: "有一件事未完成",
  needs_input: "MoMo 需要你的确认",
});

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const OPAQUE_RE = /^[A-Za-z0-9_-]{1,200}$/;
const TOKEN_HEX_RE = /^[0-9a-f]{32,512}$/;
const APPLE_ID_RE = /^[A-Z0-9]{10}$/;
const CREDENTIAL_ROUTE_RE = /^m1_([0-9a-f]{32})_[A-Za-z0-9_-]{32,120}$/;

const MAX_BODY_BYTES = 4096;
const JWT_TTL_SECONDS = 2700; // 45 minutes (< Apple's 60 min max, > 20 min min refresh interval)
const JWT_REFRESH_COOLDOWN_SECONDS = 60;
const DELIVERIES_RETENTION_SECONDS = 7 * 86400;
const MAX_NOTIFICATIONS_PER_MINUTE = 60;
const MAX_ENROLL_PER_IP_WINDOW = 20;
const ENROLL_WINDOW_MS = 10 * 60 * 1000;

const REQUIRED_PAYLOAD_KEYS = new Set([
  "v",
  "kind",
  "instance_id",
  "assistant_id",
  "conversation_id",
  "run_id",
  "delivery_id",
]);
const ALLOWED_PAYLOAD_KEYS = new Set([
  ...REQUIRED_PAYLOAD_KEYS,
  "message_id",
  "control_id",
  "execution_generation",
]);

const enrollRateBuckets = new Map(); // isolate-local IP -> { windowStart, count }

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "content-type": "application/json; charset=utf-8",
      "cache-control": "no-store",
    },
  });
}

export function normalizeUuid(value) {
  if (typeof value !== "string" || !UUID_RE.test(value)) return null;
  return value.toLowerCase();
}

export function base64UrlEncode(bytes) {
  let binary = "";
  const view = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  for (let i = 0; i < view.length; i += 0x8000) {
    binary += String.fromCharCode(...view.subarray(i, i + 0x8000));
  }
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function base64Decode(b64) {
  const binary = atob(b64);
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) out[i] = binary.charCodeAt(i);
  return out;
}

export function canonicalJson(value) {
  if (value === null || typeof value !== "object") {
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) {
    return "[" + value.map(canonicalJson).join(",") + "]";
  }
  const keys = Object.keys(value).sort();
  return (
    "{" +
    keys.map((k) => JSON.stringify(k) + ":" + canonicalJson(value[k])).join(",") +
    "}"
  );
}

export async function sha256Hex(text) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return [...new Uint8Array(digest)]
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

export function constantTimeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string") return false;
  const enc = new TextEncoder();
  const ab = enc.encode(a);
  const bb = enc.encode(b);
  if (ab.length !== bb.length) return false;
  let diff = 0;
  for (let i = 0; i < ab.length; i++) diff |= ab[i] ^ bb[i];
  return diff === 0;
}

export function issueCredential(instanceId) {
  const normalized = normalizeUuid(instanceId);
  if (!normalized) throw new Error("Invalid instance ID");
  const hex32 = normalized.replace(/-/g, "");
  const randomBytes = new Uint8Array(32);
  crypto.getRandomValues(randomBytes);
  return `m1_${hex32}_${base64UrlEncode(randomBytes)}`;
}

export function parseCredentialInstanceId(bearer) {
  if (typeof bearer !== "string") return null;
  const match = CREDENTIAL_ROUTE_RE.exec(bearer);
  if (!match) return null;
  const h = match[1];
  return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
}

function extractBearer(request) {
  const header = request.headers.get("authorization") || "";
  if (!header.startsWith("Bearer ")) return null;
  return header.slice(7);
}

async function readJsonBody(request, maxBytes = MAX_BODY_BYTES) {
  const contentLength = request.headers.get("content-length");
  if (contentLength && Number(contentLength) > maxBytes) {
    throw Object.assign(new Error("Payload too large"), { status: 413 });
  }
  const text = await request.text();
  if (new TextEncoder().encode(text).byteLength > maxBytes) {
    throw Object.assign(new Error("Payload too large"), { status: 413 });
  }
  const parsed = JSON.parse(text);
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error("Expected JSON object");
  }
  return parsed;
}

export function parsePkcs8Pem(pemText) {
  if (typeof pemText !== "string" || !pemText.trim()) {
    throw new Error("Missing APNs PEM key");
  }
  const normalized = pemText
    .replace(/\\n/g, "\n")
    .replace(/-----BEGIN [A-Z0-9 ]+-----/g, "")
    .replace(/-----END [A-Z0-9 ]+-----/g, "")
    .replace(/\s+/g, "");
  if (!normalized) throw new Error("Empty APNs PEM key");
  return base64Decode(normalized);
}

export async function importApnsPrivateKey(pemText) {
  const der = parsePkcs8Pem(pemText);
  return crypto.subtle.importKey(
    "pkcs8",
    der,
    { name: "ECDSA", namedCurve: "P-256" },
    false,
    ["sign"]
  );
}

export async function signApnsJwt({ teamId, keyId, privateKey, nowSec = Math.floor(Date.now() / 1000) }) {
  const enc = new TextEncoder();
  const header = base64UrlEncode(enc.encode(JSON.stringify({ alg: "ES256", kid: keyId })));
  const claims = base64UrlEncode(enc.encode(JSON.stringify({ iss: teamId, iat: nowSec })));
  const signingInput = `${header}.${claims}`;
  const sigBuffer = await crypto.subtle.sign(
    { name: "ECDSA", hash: "SHA-256" },
    privateKey,
    enc.encode(signingInput)
  );
  return `${signingInput}.${base64UrlEncode(new Uint8Array(sigBuffer))}`;
}

export function readServiceSettings(env) {
  const topic = env?.APNS_TOPIC || "com.xiyee.momoagent.ios";
  const environment = env?.APNS_ENVIRONMENT || "production";
  const allowSelfEnroll = String(env?.ALLOW_SELF_ENROLL ?? "true").toLowerCase() === "true";
  const teamId = env?.APNS_TEAM_ID || "";
  const keyId = env?.APNS_KEY_ID || "";
  const keyPem = env?.APNS_KEY_PEM || "";
  const validConfig =
    TOPICS.has(topic) &&
    ENVIRONMENTS.has(environment) &&
    APPLE_ID_RE.test(teamId) &&
    APPLE_ID_RE.test(keyId) &&
    Boolean(keyPem.trim());
  return { topic, environment, allowSelfEnroll, teamId, keyId, keyPem, validConfig };
}

async function isApnsConfigured(env) {
  const cfg = readServiceSettings(env);
  if (!cfg.validConfig) return false;
  try {
    await importApnsPrivateKey(cfg.keyPem);
    return true;
  } catch {
    return false;
  }
}

function allowEnrollIp(ip, nowMs = Date.now()) {
  const key = ip || "unknown";
  if (enrollRateBuckets.size > 4096) {
    for (const [k, bucket] of enrollRateBuckets) {
      if (nowMs - bucket.windowStart >= ENROLL_WINDOW_MS) enrollRateBuckets.delete(k);
    }
  }
  const current = enrollRateBuckets.get(key);
  if (!current || nowMs - current.windowStart >= ENROLL_WINDOW_MS) {
    enrollRateBuckets.set(key, { windowStart: nowMs, count: 1 });
    return true;
  }
  if (current.count >= MAX_ENROLL_PER_IP_WINDOW) return false;
  current.count += 1;
  return true;
}

export function validateNotificationRequest(instanceId, value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new Error("Invalid notification");
  }
  const topKeys = Object.keys(value);
  if (
    !("device_id" in value) ||
    !("revision" in value) ||
    !("payload" in value) ||
    topKeys.some((k) => k !== "device_id" && k !== "revision" && k !== "payload" && k !== "preview")
  ) {
    throw new Error("Invalid notification");
  }
  const deviceId = normalizeUuid(value.device_id);
  if (!deviceId) throw new Error("Invalid device_id");
  if (!Number.isInteger(value.revision) || value.revision < 1) {
    throw new Error("Invalid revision");
  }
  let preview = null;
  if ("preview" in value && value.preview !== null && value.preview !== undefined) {
    if (typeof value.preview !== "string" || value.preview.length > 200) {
      throw new Error("Invalid preview");
    }
    const cleaned = value.preview.replace(/[\x00-\x1f\x7f]/g, " ").trim();
    preview = cleaned || null;
  }
  const payload = value.payload;
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    throw new Error("Invalid payload");
  }
  const payloadKeys = Object.keys(payload);
  for (const k of REQUIRED_PAYLOAD_KEYS) {
    if (!(k in payload)) throw new Error("Missing required payload key");
  }
  for (const k of payloadKeys) {
    if (!ALLOWED_PAYLOAD_KEYS.has(k)) throw new Error("Disallowed payload key");
  }
  if (payload.v !== 1) throw new Error("Unsupported payload version");
  if (normalizeUuid(payload.instance_id) !== instanceId) {
    throw new Error("Instance mismatch");
  }
  if (!Object.prototype.hasOwnProperty.call(COPY, payload.kind)) {
    throw new Error("Invalid kind");
  }
  for (const k of payloadKeys) {
    if (k === "v" || k === "execution_generation") continue;
    if (typeof payload[k] !== "string" || !OPAQUE_RE.test(payload[k])) {
      throw new Error("Invalid locator");
    }
  }
  if ("execution_generation" in payload) {
    if (!Number.isInteger(payload.execution_generation) || payload.execution_generation < 1) {
      throw new Error("Invalid generation");
    }
  }
  if (payload.kind === "final" && !payload.message_id) {
    throw new Error("Missing message locator");
  }
  if (
    payload.kind === "needs_input" &&
    !(payload.control_id && payload.execution_generation)
  ) {
    throw new Error("Missing control locator");
  }
  if (!normalizeUuid(payload.delivery_id) || !normalizeUuid(payload.assistant_id)) {
    throw new Error("Invalid UUID locator");
  }
  return { deviceId, revision: value.revision, payload, preview };
}

export async function sendApnsAlert({
  deviceToken,
  payload,
  preview = null,
  topic,
  environment,
  getBearer,
  fetchImpl = fetch,
  nowSec = () => Math.floor(Date.now() / 1000),
}) {
  const base =
    environment === "development"
      ? "https://api.sandbox.push.apple.com"
      : "https://api.push.apple.com";
  const alertBody = typeof preview === "string" && preview ? preview : COPY[payload.kind];
  const body = {
    aps: {
      "content-available": 1,
      alert: { title: "MoMo", body: alertBody },
      sound: "default",
      "thread-id": payload.conversation_id,
    },
    momo: payload,
  };
  const collapse = await sha256Hex(payload.conversation_id + payload.kind);
  const bodyJson = JSON.stringify(body);

  for (let attempt = 0; attempt < 2; attempt++) {
    const jwt = await getBearer(attempt > 0);
    const response = await fetchImpl(`${base}/3/device/${deviceToken}`, {
      method: "POST",
      headers: {
        authorization: `bearer ${jwt}`,
        "content-type": "application/json",
        "apns-topic": topic,
        "apns-push-type": "alert",
        "apns-priority": "10",
        "apns-id": payload.delivery_id,
        "apns-collapse-id": collapse,
        "apns-expiration": String(nowSec() + 86400),
      },
      body: bodyJson,
      redirect: "manual",
    });

    if (response.status === 200) {
      return { state: "accepted" };
    }
    let result = {};
    try {
      result = await response.json();
    } catch {
      result = {};
    }
    const reason = typeof result?.reason === "string" ? result.reason : "APNsError";
    if (response.status === 403 && reason === "ExpiredProviderToken" && attempt === 0) {
      continue;
    }
    if (
      response.status === 410 ||
      reason === "BadDeviceToken" ||
      reason === "DeviceTokenNotForTopic"
    ) {
      const out = { state: "invalid_device", reason };
      if (typeof result?.timestamp === "number") {
        out.invalid_at = result.timestamp;
      }
      return out;
    }
    if (response.status === 429 || response.status >= 500) {
      const rawDelay = Number(response.headers?.get("retry-after") || 0);
      const delay = Number.isFinite(rawDelay) && rawDelay > 0 ? rawDelay : 0;
      return {
        state: "retry",
        reason,
        retry_after: Math.max(response.status >= 500 ? 900 : 60, delay),
      };
    }
    return { state: "disabled", reason };
  }
  return { state: "disabled", reason: "ProviderAuthenticationFailed" };
}

export class ApnsTokenCache {
  constructor(state, env) {
    this.state = state;
    this.env = env;
    this.sql = state.storage.sql;
    this.sql.exec(`
      CREATE TABLE IF NOT EXISTS jwt_cache (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        key_fingerprint TEXT NOT NULL,
        token TEXT NOT NULL,
        issued_at INTEGER NOT NULL
      );
    `);
    this.memory = null;
    this.cryptoKey = null;
    this.cryptoKeyFingerprint = null;
  }

  async getSignedToken(forceRefresh = false, nowSec = Math.floor(Date.now() / 1000)) {
    const cfg = readServiceSettings(this.env);
    if (!cfg.validConfig) {
      throw new Error("APNs provider is not configured");
    }
    const fingerprint = await sha256Hex(`${cfg.teamId}:${cfg.keyId}:${cfg.keyPem}`);

    if (!this.memory || this.memory.key_fingerprint !== fingerprint) {
      const rows = this.sql
        .exec("SELECT key_fingerprint, token, issued_at FROM jwt_cache WHERE id = 1")
        .toArray();
      if (rows.length === 1 && rows[0].key_fingerprint === fingerprint) {
        this.memory = {
          key_fingerprint: rows[0].key_fingerprint,
          token: rows[0].token,
          issued_at: Number(rows[0].issued_at),
        };
      }
    }

    if (this.memory && this.memory.key_fingerprint === fingerprint) {
      const age = nowSec - this.memory.issued_at;
      if (!forceRefresh && age >= 0 && age < JWT_TTL_SECONDS) {
        return { token: this.memory.token, issued_at: this.memory.issued_at };
      }
      if (forceRefresh && age >= 0 && age < JWT_REFRESH_COOLDOWN_SECONDS) {
        return { token: this.memory.token, issued_at: this.memory.issued_at };
      }
    }

    if (!this.cryptoKey || this.cryptoKeyFingerprint !== fingerprint) {
      this.cryptoKey = await importApnsPrivateKey(cfg.keyPem);
      this.cryptoKeyFingerprint = fingerprint;
    }

    const token = await signApnsJwt({
      teamId: cfg.teamId,
      keyId: cfg.keyId,
      privateKey: this.cryptoKey,
      nowSec,
    });
    this.sql.exec(
      `INSERT INTO jwt_cache (id, key_fingerprint, token, issued_at)
       VALUES (1, ?, ?, ?)
       ON CONFLICT(id) DO UPDATE SET
         key_fingerprint = excluded.key_fingerprint,
         token = excluded.token,
         issued_at = excluded.issued_at`,
      fingerprint,
      token,
      nowSec
    );
    this.memory = { key_fingerprint: fingerprint, token, issued_at: nowSec };
    return { token, issued_at: nowSec };
  }

  async fetch(request) {
    const url = new URL(request.url);
    if (url.pathname === "/token" && request.method === "POST") {
      try {
        const body = await request.json().catch(() => ({}));
        const res = await this.getSignedToken(Boolean(body?.forceRefresh));
        return jsonResponse(res, 200);
      } catch {
        return jsonResponse({ error: "apns_not_configured" }, 503);
      }
    }
    return jsonResponse({ error: "not_found" }, 404);
  }
}

export class InstanceGateway {
  constructor(state, env) {
    this.state = state;
    this.env = env;
    this.sql = state.storage.sql;
    this.sql.exec(`
      CREATE TABLE IF NOT EXISTS instance_meta (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        instance_id TEXT NOT NULL,
        credential_hash TEXT NOT NULL,
        enabled INTEGER NOT NULL,
        created_at REAL NOT NULL
      );
      CREATE TABLE IF NOT EXISTS devices (
        id TEXT PRIMARY KEY,
        token TEXT NOT NULL,
        revision INTEGER NOT NULL,
        registered_at REAL NOT NULL,
        enabled INTEGER NOT NULL
      );
      CREATE TABLE IF NOT EXISTS deliveries (
        id TEXT PRIMARY KEY,
        device TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        state TEXT NOT NULL,
        result TEXT NOT NULL,
        created REAL NOT NULL
      );
    `);
    this.rate = { windowStart: 0, count: 0 };
    this.inFlight = new Map();
    this.cachedJwt = null;
    this.lastPruneAt = 0;
  }

  nowSec() {
    return Date.now() / 1000;
  }

  getInstanceRow() {
    const rows = this.sql
      .exec("SELECT instance_id, credential_hash, enabled, created_at FROM instance_meta WHERE id = 1")
      .toArray();
    return rows.length === 1 ? rows[0] : null;
  }

  async authorize(request) {
    const bearer = extractBearer(request);
    if (!bearer) return null;
    const row = this.getInstanceRow();
    if (!row || Number(row.enabled) !== 1) return null;
    const digest = await sha256Hex(bearer);
    if (!constantTimeEqual(digest, row.credential_hash)) return null;
    return row.instance_id;
  }

  async getProviderBearer(forceRefresh = false) {
    const now = Math.floor(this.nowSec());
    if (
      !forceRefresh &&
      this.cachedJwt &&
      now - this.cachedJwt.issued_at >= 0 &&
      now - this.cachedJwt.issued_at < JWT_TTL_SECONDS
    ) {
      return this.cachedJwt.token;
    }
    const stub = this.env.APNS_TOKEN_CACHE.get(this.env.APNS_TOKEN_CACHE.idFromName("global"));
    const resp = await stub.fetch("https://apns-token-cache.internal/token", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ forceRefresh }),
    });
    if (!resp.ok) throw new Error("APNs token cache unavailable");
    const data = await resp.json();
    this.cachedJwt = { token: data.token, issued_at: Number(data.issued_at) };
    return this.cachedJwt.token;
  }

  maybePruneDeliveries(now) {
    if (now - this.lastPruneAt < 3600) return;
    this.lastPruneAt = now;
    this.sql.exec("DELETE FROM deliveries WHERE created < ?", now - DELIVERIES_RETENTION_SECONDS);
  }

  async handleEnroll(instanceId) {
    const existing = this.getInstanceRow();
    if (existing) {
      return jsonResponse({ error: "already_enrolled" }, 409);
    }
    const cfg = readServiceSettings(this.env);
    const credential = issueCredential(instanceId);
    const digest = await sha256Hex(credential);
    this.sql.exec(
      `INSERT INTO instance_meta (id, instance_id, credential_hash, enabled, created_at)
       VALUES (1, ?, ?, 1, ?)`,
      instanceId,
      digest,
      this.nowSec()
    );
    return jsonResponse(
      {
        instance_id: instanceId,
        credential,
        topic: cfg.topic,
        environment: cfg.environment,
      },
      201
    );
  }

  async handleAdminIssue(instanceId) {
    const cfg = readServiceSettings(this.env);
    const credential = issueCredential(instanceId);
    const digest = await sha256Hex(credential);
    this.sql.exec(
      `INSERT INTO instance_meta (id, instance_id, credential_hash, enabled, created_at)
       VALUES (1, ?, ?, 1, ?)
       ON CONFLICT(id) DO UPDATE SET
         instance_id = excluded.instance_id,
         credential_hash = excluded.credential_hash,
         enabled = 1`,
      instanceId,
      digest,
      this.nowSec()
    );
    return jsonResponse(
      {
        instance_id: instanceId,
        credential,
        topic: cfg.topic,
        environment: cfg.environment,
      },
      200
    );
  }

  handleAdminRevoke(instanceId) {
    const existing = this.getInstanceRow();
    if (existing) {
      this.sql.exec("UPDATE instance_meta SET enabled = 0 WHERE id = 1");
    }
    return jsonResponse({ instance_id: instanceId, revoked: true }, 200);
  }

  async handleDevice(request, deviceId) {
    let value;
    try {
      value = await readJsonBody(request);
    } catch (err) {
      return jsonResponse({ error: "invalid_request" }, err.status || 400);
    }
    const revision = value.revision;
    if (!Number.isInteger(revision) || revision < 1) {
      return jsonResponse({ error: "invalid_request" }, 400);
    }
    const rows = this.sql
      .exec("SELECT id, token, revision, registered_at, enabled FROM devices WHERE id = ?", deviceId)
      .toArray();
    const old = rows.length === 1 ? rows[0] : null;
    if (old && Number(old.revision) > revision) {
      return jsonResponse({ state: "invalid_device" }, 200);
    }

    if (request.method === "DELETE") {
      if (Object.keys(value).length !== 1 || !("revision" in value)) {
        return jsonResponse({ error: "invalid_request" }, 400);
      }
      this.sql.exec(
        `INSERT INTO devices (id, token, revision, registered_at, enabled)
         VALUES (?, '', ?, 0, 0)
         ON CONFLICT(id) DO UPDATE SET enabled = 0, revision = excluded.revision`,
        deviceId,
        revision
      );
      this.sql.exec(
        "UPDATE deliveries SET state = 'disabled', result = ? WHERE device = ? AND state != 'accepted'",
        JSON.stringify({ state: "disabled" }),
        deviceId
      );
      return jsonResponse({ state: "accepted" }, 200);
    }

    if (request.method !== "PUT") {
      return jsonResponse({ error: "not_found" }, 404);
    }

    const cfg = readServiceSettings(this.env);
    const keys = Object.keys(value);
    const expectedKeys = ["token", "revision", "topic", "environment", "registered_at"];
    if (
      keys.length !== expectedKeys.length ||
      !expectedKeys.every((k) => Object.prototype.hasOwnProperty.call(value, k)) ||
      value.topic !== cfg.topic ||
      value.environment !== cfg.environment
    ) {
      return jsonResponse({ error: "invalid_request" }, 400);
    }
    if (typeof value.token !== "string" || !TOKEN_HEX_RE.test(value.token)) {
      return jsonResponse({ error: "invalid_request" }, 400);
    }
    if (
      typeof value.registered_at !== "number" ||
      !Number.isFinite(value.registered_at) ||
      !(value.registered_at > 0 && value.registered_at <= this.nowSec() + 300)
    ) {
      return jsonResponse({ error: "invalid_request" }, 400);
    }

    if (old && Number(old.revision) === revision) {
      if (Number(old.enabled) !== 1 || old.token !== value.token) {
        return jsonResponse({ state: "invalid_device" }, 200);
      }
      return jsonResponse({ state: "accepted" }, 200);
    }

    this.sql.exec(
      `INSERT INTO devices (id, token, revision, registered_at, enabled)
       VALUES (?, ?, ?, ?, 1)
       ON CONFLICT(id) DO UPDATE SET
         token = excluded.token,
         revision = excluded.revision,
         registered_at = excluded.registered_at,
         enabled = 1`,
      deviceId,
      value.token,
      revision,
      value.registered_at
    );
    return jsonResponse({ state: "accepted" }, 200);
  }

  async handleNotify(instanceId, request) {
    let value;
    try {
      value = await readJsonBody(request);
    } catch (err) {
      return jsonResponse({ error: "invalid_request" }, err.status || 400);
    }
    let validated;
    try {
      validated = validateNotificationRequest(instanceId, value);
    } catch {
      return jsonResponse({ error: "invalid_request" }, 400);
    }

    const { deviceId, revision, payload, preview } = validated;
    const deliveryId = payload.delivery_id;
    const fpInput = preview !== null ? { device_id: deviceId, payload, preview } : { device_id: deviceId, payload };
    const fingerprint = await sha256Hex(canonicalJson(fpInput));

    // Serialize concurrent retries for the same delivery_id.
    const previous = this.inFlight.get(deliveryId);
    const run = (previous ? previous.catch(() => {}) : Promise.resolve()).then(() =>
      this.executeNotify({ deviceId, revision, payload, preview, deliveryId, fingerprint })
    );
    this.inFlight.set(deliveryId, run);
    try {
      return await run;
    } finally {
      if (this.inFlight.get(deliveryId) === run) {
        this.inFlight.delete(deliveryId);
      }
    }
  }

  async executeNotify({ deviceId, revision, payload, preview, deliveryId, fingerprint }) {
    const oldRows = this.sql
      .exec("SELECT payload_hash, state, result FROM deliveries WHERE id = ?", deliveryId)
      .toArray();
    if (oldRows.length === 1) {
      const old = oldRows[0];
      if (old.payload_hash !== fingerprint) {
        return jsonResponse({ error: "conflict" }, 409);
      }
      if (old.state !== "retry") {
        return jsonResponse(JSON.parse(old.result), 200);
      }
    }

    const devRows = this.sql
      .exec("SELECT id, token, revision, registered_at, enabled FROM devices WHERE id = ? AND enabled = 1", deviceId)
      .toArray();
    const device = devRows.length === 1 ? devRows[0] : null;
    if (!device || Number(device.revision) !== revision) {
      return jsonResponse({ state: "invalid_device" }, 200);
    }

    const inst = this.getInstanceRow();
    if (!inst || Number(inst.enabled) !== 1) {
      return jsonResponse({ state: "disabled" }, 200);
    }

    const now = this.nowSec();
    this.maybePruneDeliveries(now);
    if (now - this.rate.windowStart >= 60) {
      this.rate = { windowStart: now, count: 0 };
    }
    if (this.rate.count >= MAX_NOTIFICATIONS_PER_MINUTE) {
      return jsonResponse({ state: "retry", retry_after: 60 }, 200);
    }
    this.rate.count += 1;

    const cfg = readServiceSettings(this.env);
    let result;
    if (!cfg.validConfig) {
      result = { state: "disabled", reason: "NotConfigured" };
    } else {
      try {
        result = await sendApnsAlert({
          deviceToken: device.token,
          payload,
          preview,
          topic: cfg.topic,
          environment: cfg.environment,
          getBearer: (refresh) => this.getProviderBearer(refresh),
          fetchImpl: this.env.__FETCH_IMPL || fetch,
          nowSec: () => Math.floor(this.nowSec()),
        });
      } catch {
        result = { state: "retry", retry_after: 60 };
      }
    }

    let state = result?.state || "retry";
    const curRows = this.sql
      .exec("SELECT revision, enabled FROM devices WHERE id = ?", deviceId)
      .toArray();
    const current = curRows.length === 1 ? curRows[0] : null;
    if (!current || Number(current.enabled) !== 1) {
      result = { state: "disabled" };
      state = "disabled";
    } else if (Number(current.revision) !== Number(device.revision) && state !== "accepted") {
      result = { state: "retry", retry_after: 1 };
      state = "retry";
    }

    if (state === "invalid_device") {
      const timestamp = result.invalid_at;
      // Apple timestamps are milliseconds; a later registration wins over a stale rejection.
      if (timestamp === undefined || timestamp === null || timestamp / 1000 >= Number(device.registered_at)) {
        this.sql.exec(
          "UPDATE devices SET enabled = 0 WHERE id = ? AND revision = ?",
          deviceId,
          Number(device.revision)
        );
      } else {
        result = { state: "retry", retry_after: 60 };
        state = "retry";
      }
    }

    this.sql.exec(
      `INSERT INTO deliveries (id, device, payload_hash, state, result, created)
       VALUES (?, ?, ?, ?, ?, ?)
       ON CONFLICT(id) DO UPDATE SET state = excluded.state, result = excluded.result`,
      deliveryId,
      deviceId,
      fingerprint,
      state,
      JSON.stringify(result),
      now
    );
    return jsonResponse(result, 200);
  }

  async fetch(request) {
    const url = new URL(request.url);
    if (url.pathname === "/internal/enroll" && request.method === "POST") {
      const instanceId = normalizeUuid(url.searchParams.get("instance_id"));
      if (!instanceId) return jsonResponse({ error: "invalid_request" }, 400);
      return this.handleEnroll(instanceId);
    }
    if (url.pathname === "/internal/admin/issue" && request.method === "POST") {
      const instanceId = normalizeUuid(url.searchParams.get("instance_id"));
      if (!instanceId) return jsonResponse({ error: "invalid_request" }, 400);
      return this.handleAdminIssue(instanceId);
    }
    if (url.pathname === "/internal/admin/revoke" && request.method === "POST") {
      const instanceId = normalizeUuid(url.searchParams.get("instance_id"));
      if (!instanceId) return jsonResponse({ error: "invalid_request" }, 400);
      return this.handleAdminRevoke(instanceId);
    }

    const instanceId = await this.authorize(request);
    if (!instanceId) {
      return jsonResponse({ error: "unauthorized" }, 401);
    }

    if (url.pathname === "/v1/status" && request.method === "GET") {
      const cfg = readServiceSettings(this.env);
      const configured = await isApnsConfigured(this.env);
      return jsonResponse({
        configured,
        instance_id: instanceId,
        topic: cfg.topic,
        environment: cfg.environment,
      });
    }

    if (url.pathname.startsWith("/v1/devices/")) {
      const deviceId = normalizeUuid(url.pathname.slice("/v1/devices/".length));
      if (!deviceId) return jsonResponse({ error: "invalid_request" }, 400);
      return this.handleDevice(request, deviceId);
    }

    if (url.pathname === "/v1/notifications" && request.method === "POST") {
      return this.handleNotify(instanceId, request);
    }

    return jsonResponse({ error: "not_found" }, 404);
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const cfg = readServiceSettings(env);

    if (url.pathname === "/healthz" && request.method === "GET") {
      const configured = await isApnsConfigured(env);
      return jsonResponse({
        ok: true,
        configured,
        topic: cfg.topic,
        environment: cfg.environment,
        self_enroll: cfg.allowSelfEnroll,
        runtime: "cloudflare-workers",
      });
    }

    if (url.pathname === "/v1/enroll" && request.method === "POST") {
      if (!cfg.allowSelfEnroll) {
        return jsonResponse({ error: "self_enroll_disabled" }, 403);
      }
      const ip = request.headers.get("cf-connecting-ip") || "unknown";
      if (!allowEnrollIp(ip)) {
        return jsonResponse({ error: "rate_limited" }, 429);
      }
      let body;
      try {
        body = await readJsonBody(request, 256);
      } catch (err) {
        return jsonResponse({ error: "invalid_request" }, err.status || 400);
      }
      if (Object.keys(body).length !== 1 || !("instance_id" in body)) {
        return jsonResponse({ error: "invalid_request" }, 400);
      }
      const instanceId = normalizeUuid(body.instance_id);
      if (!instanceId) {
        return jsonResponse({ error: "invalid_request" }, 400);
      }
      const stub = env.INSTANCE_GATEWAY.get(env.INSTANCE_GATEWAY.idFromName(instanceId));
      return stub.fetch(`https://instance-gateway.internal/internal/enroll?instance_id=${instanceId}`, {
        method: "POST",
      });
    }

    if (url.pathname.startsWith("/admin/instances/") && request.method === "POST") {
      const adminSecret = env?.ADMIN_SECRET || "";
      if (!adminSecret) return jsonResponse({ error: "not_found" }, 404);
      const bearer = extractBearer(request);
      if (!bearer || !constantTimeEqual(bearer, adminSecret)) {
        return jsonResponse({ error: "unauthorized" }, 401);
      }
      const rest = url.pathname.slice("/admin/instances/".length);
      const parts = rest.split("/");
      if (parts.length !== 2 || (parts[1] !== "issue" && parts[1] !== "revoke")) {
        return jsonResponse({ error: "not_found" }, 404);
      }
      const instanceId = normalizeUuid(parts[0]);
      if (!instanceId) return jsonResponse({ error: "invalid_request" }, 400);
      const stub = env.INSTANCE_GATEWAY.get(env.INSTANCE_GATEWAY.idFromName(instanceId));
      return stub.fetch(
        `https://instance-gateway.internal/internal/admin/${parts[1]}?instance_id=${instanceId}`,
        { method: "POST" }
      );
    }

    if (
      url.pathname === "/v1/status" ||
      url.pathname.startsWith("/v1/devices/") ||
      url.pathname === "/v1/notifications"
    ) {
      const bearer = extractBearer(request);
      const instanceId = parseCredentialInstanceId(bearer);
      if (!instanceId) {
        return jsonResponse({ error: "unauthorized" }, 401);
      }
      const stub = env.INSTANCE_GATEWAY.get(env.INSTANCE_GATEWAY.idFromName(instanceId));
      return stub.fetch(request);
    }

    return jsonResponse({ error: "not_found" }, 404);
  },
};
