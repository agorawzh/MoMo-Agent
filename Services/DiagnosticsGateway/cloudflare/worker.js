/**
 * Zero-cost Cloudflare Workers Diagnostics Gateway for MoMo Agent.
 *
 * Security & privacy invariants:
 * - Anonymous clients have WRITE-ONLY access (`POST /v1/bundles`), strictly size-capped,
 *   ZIP-validated, IP-rate-limited, and auto-expiring (default 14 days).
 * - Downloading, listing, and deleting bundles strictly require `Authorization: Bearer <ADMIN_SECRET>`
 *   verified in constant time. There is NO public download route.
 * - Never logs Authorization headers or uploaded archive contents.
 * - Stores archives chunked into 256 KiB BLOBs inside a SQLite-backed Durable Object
 *   (supported on Cloudflare Workers Free plan, zero VPS required).
 */

const CROCKFORD_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ";
const BUNDLE_ID_RE = /^MOMO-[23456789ABCDEFGHJKMNPQRSTVWXYZ]{4}-[23456789ABCDEFGHJKMNPQRSTVWXYZ]{4}$/;

const DEFAULT_MAX_BUNDLE_BYTES = 4 * 1024 * 1024; // 4 MiB
const DEFAULT_RETENTION_DAYS = 14;
const CHUNK_SIZE_BYTES = 256 * 1024; // 256 KiB per SQLite BLOB row
const MAX_TOTAL_STORED_BYTES = 256 * 1024 * 1024; // 256 MiB rolling storage budget
const MAX_UPLOADS_PER_IP_WINDOW = 10;
const IP_WINDOW_MS = 60 * 60 * 1000; // 1 hour
const MAX_GLOBAL_UPLOADS_PER_HOUR = 300;

const uploadIpBuckets = new Map(); // isolate-local IP -> { windowStart, count }

function jsonResponse(body, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "content-type": "application/json; charset=utf-8",
      "cache-control": "no-store",
      ...extraHeaders,
    },
  });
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

export async function sha256Hex(bytes) {
  const view = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  const digest = await crypto.subtle.digest("SHA-256", view);
  return [...new Uint8Array(digest)]
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

export function generateBundleId() {
  const rand = new Uint8Array(8);
  crypto.getRandomValues(rand);
  let chars = "";
  for (let i = 0; i < 8; i++) {
    chars += CROCKFORD_ALPHABET[rand[i] % CROCKFORD_ALPHABET.length];
  }
  return `MOMO-${chars.slice(0, 4)}-${chars.slice(4, 8)}`;
}

export function normalizeBundleId(raw) {
  if (typeof raw !== "string") return null;
  const upper = raw.trim().toUpperCase();
  return BUNDLE_ID_RE.test(upper) ? upper : null;
}

export function isValidZipArchive(bytes) {
  if (!(bytes instanceof Uint8Array) || bytes.byteLength < 22) return false;
  // ZIP local file header (PK\x03\x04) or empty archive EOCD (PK\x05\x06)
  const startsLocal =
    bytes[0] === 0x50 && bytes[1] === 0x4b && bytes[2] === 0x03 && bytes[3] === 0x04;
  const startsEmpty =
    bytes[0] === 0x50 && bytes[1] === 0x4b && bytes[2] === 0x05 && bytes[3] === 0x06;
  if (!startsLocal && !startsEmpty) return false;

  // Locate EOCD signature (PK\x05\x06) within the trailing 65,557 bytes.
  const minOffset = Math.max(0, bytes.byteLength - 65557);
  for (let i = bytes.byteLength - 22; i >= minOffset; i--) {
    if (
      bytes[i] === 0x50 &&
      bytes[i + 1] === 0x4b &&
      bytes[i + 2] === 0x05 &&
      bytes[i + 3] === 0x06
    ) {
      return true;
    }
  }
  return false;
}

export function sanitizeHeaderText(raw, maxLen = 120, { decodeUri = false } = {}) {
  if (typeof raw !== "string" || !raw.trim()) return "";
  let text = raw.trim();
  if (decodeUri) {
    try {
      text = decodeURIComponent(text);
    } catch {
      // Keep raw ASCII string if malformed percent-encoding.
    }
  }
  return text.replace(/[\x00-\x1f\x7f]/g, " ").trim().slice(0, maxLen);
}

export function readServiceSettings(env) {
  const rawMax = Number(env?.MAX_BUNDLE_BYTES || DEFAULT_MAX_BUNDLE_BYTES);
  const maxBytes =
    Number.isFinite(rawMax) && rawMax >= 65536 && rawMax <= 10 * 1024 * 1024
      ? Math.floor(rawMax)
      : DEFAULT_MAX_BUNDLE_BYTES;
  const rawDays = Number(env?.RETENTION_DAYS || DEFAULT_RETENTION_DAYS);
  const retentionDays =
    Number.isFinite(rawDays) && rawDays >= 1 && rawDays <= 90
      ? Math.floor(rawDays)
      : DEFAULT_RETENTION_DAYS;
  const adminSecret = typeof env?.ADMIN_SECRET === "string" ? env.ADMIN_SECRET : "";
  return {
    maxBytes,
    retentionDays,
    adminSecret,
    configured: adminSecret.length >= 16,
  };
}

function extractBearer(request) {
  const header = request.headers.get("authorization") || "";
  if (!header.startsWith("Bearer ")) return null;
  return header.slice(7);
}

export function allowUploadIp(ip, nowMs = Date.now(), maxPerWindow = MAX_UPLOADS_PER_IP_WINDOW) {
  const key = ip || "unknown";
  if (uploadIpBuckets.size > 4096) {
    for (const [k, bucket] of uploadIpBuckets) {
      if (nowMs - bucket.windowStart >= IP_WINDOW_MS) uploadIpBuckets.delete(k);
    }
  }
  const current = uploadIpBuckets.get(key);
  if (!current || nowMs - current.windowStart >= IP_WINDOW_MS) {
    uploadIpBuckets.set(key, { windowStart: nowMs, count: 1 });
    return true;
  }
  if (current.count >= maxPerWindow) return false;
  current.count += 1;
  return true;
}

export function resetUploadRateBucketsForTests() {
  uploadIpBuckets.clear();
}

function toUint8Array(value) {
  if (value instanceof Uint8Array) return value;
  if (value instanceof ArrayBuffer) return new Uint8Array(value);
  if (ArrayBuffer.isView(value)) {
    return new Uint8Array(value.buffer, value.byteOffset, value.byteLength);
  }
  return new Uint8Array(value);
}

export class DiagnosticsStore {
  constructor(state, env) {
    this.state = state;
    this.env = env;
    this.sql = state.storage.sql;
    this.sql.exec(`
      CREATE TABLE IF NOT EXISTS bundles (
        id TEXT PRIMARY KEY,
        created_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL,
        size_bytes INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        app_version TEXT NOT NULL,
        platform TEXT NOT NULL,
        note TEXT NOT NULL,
        chunk_count INTEGER NOT NULL
      );
      CREATE TABLE IF NOT EXISTS bundle_chunks (
        bundle_id TEXT NOT NULL,
        chunk_index INTEGER NOT NULL,
        data BLOB NOT NULL,
        PRIMARY KEY (bundle_id, chunk_index)
      );
      CREATE INDEX IF NOT EXISTS idx_bundles_created_at ON bundles(created_at DESC);
      CREATE INDEX IF NOT EXISTS idx_bundles_expires_at ON bundles(expires_at ASC);
    `);
  }

  nowSec() {
    if (typeof this.env?.__NOW_SEC === "function") {
      return Math.floor(this.env.__NOW_SEC());
    }
    return Math.floor(Date.now() / 1000);
  }

  pruneExpired(now) {
    const expired = this.sql
      .exec("SELECT id FROM bundles WHERE expires_at <= ?", now)
      .toArray();
    for (const row of expired) {
      this.deleteBundleRow(row.id);
    }
  }

  deleteBundleRow(id) {
    this.sql.exec("DELETE FROM bundle_chunks WHERE bundle_id = ?", id);
    this.sql.exec("DELETE FROM bundles WHERE id = ?", id);
  }

  enforceStorageBudget(incomingBytes) {
    const budget = Number(this.env?.__MAX_TOTAL_BYTES || MAX_TOTAL_STORED_BYTES);
    const totalRows = this.sql
      .exec("SELECT COALESCE(SUM(size_bytes), 0) AS total FROM bundles")
      .toArray();
    let total = Number(totalRows[0]?.total || 0);
    if (total + incomingBytes <= budget) return;

    const oldest = this.sql
      .exec("SELECT id, size_bytes FROM bundles ORDER BY created_at ASC")
      .toArray();
    for (const row of oldest) {
      if (total + incomingBytes <= budget) break;
      this.deleteBundleRow(row.id);
      total -= Number(row.size_bytes || 0);
    }
  }

  async handleUpload(request) {
    const cfg = readServiceSettings(this.env);
    const now = this.nowSec();
    this.pruneExpired(now);

    const recentRows = this.sql
      .exec("SELECT COUNT(*) AS cnt FROM bundles WHERE created_at >= ?", now - 3600)
      .toArray();
    const recentCount = Number(recentRows[0]?.cnt || 0);
    const globalLimit = Number(this.env?.__MAX_GLOBAL_PER_HOUR || MAX_GLOBAL_UPLOADS_PER_HOUR);
    if (recentCount >= globalLimit) {
      return jsonResponse({ error: "rate_limited" }, 429, { "retry-after": "300" });
    }

    const contentLength = request.headers.get("content-length");
    if (contentLength && Number(contentLength) > cfg.maxBytes) {
      return jsonResponse({ error: "payload_too_large", max_bytes: cfg.maxBytes }, 413);
    }

    const buf = await request.arrayBuffer();
    const bytes = new Uint8Array(buf);
    if (bytes.byteLength === 0) {
      return jsonResponse({ error: "empty_payload" }, 400);
    }
    if (bytes.byteLength > cfg.maxBytes) {
      return jsonResponse({ error: "payload_too_large", max_bytes: cfg.maxBytes }, 413);
    }
    if (!isValidZipArchive(bytes)) {
      return jsonResponse({ error: "invalid_zip" }, 400);
    }

    this.enforceStorageBudget(bytes.byteLength);

    let bundleId = null;
    for (let attempt = 0; attempt < 8; attempt++) {
      const candidate = generateBundleId();
      const exists = this.sql
        .exec("SELECT 1 FROM bundles WHERE id = ?", candidate)
        .toArray();
      if (exists.length === 0) {
        bundleId = candidate;
        break;
      }
    }
    if (!bundleId) {
      return jsonResponse({ error: "id_allocation_failed" }, 503);
    }

    const digest = await sha256Hex(bytes);
    const expiresAt = now + cfg.retentionDays * 86400;
    const appVersion = sanitizeHeaderText(request.headers.get("x-momo-app-version") || "", 64);
    const platform = sanitizeHeaderText(request.headers.get("x-momo-platform") || "", 32) || "unknown";
    const note = sanitizeHeaderText(request.headers.get("x-momo-note") || "", 280, { decodeUri: true });

    const chunkCount = Math.ceil(bytes.byteLength / CHUNK_SIZE_BYTES);
    this.sql.exec(
      `INSERT INTO bundles
         (id, created_at, expires_at, size_bytes, sha256, app_version, platform, note, chunk_count)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)`,
      bundleId,
      now,
      expiresAt,
      bytes.byteLength,
      digest,
      appVersion,
      platform,
      note,
      chunkCount
    );
    for (let idx = 0; idx < chunkCount; idx++) {
      const start = idx * CHUNK_SIZE_BYTES;
      const end = Math.min(bytes.byteLength, start + CHUNK_SIZE_BYTES);
      const slice = bytes.slice(start, end);
      this.sql.exec(
        "INSERT INTO bundle_chunks (bundle_id, chunk_index, data) VALUES (?, ?, ?)",
        bundleId,
        idx,
        slice
      );
    }

    return jsonResponse(
      {
        ok: true,
        id: bundleId,
        created_at: new Date(now * 1000).toISOString(),
        expires_at: new Date(expiresAt * 1000).toISOString(),
        size_bytes: bytes.byteLength,
        sha256: digest,
        retention_days: cfg.retentionDays,
      },
      201
    );
  }

  handleList(url) {
    const now = this.nowSec();
    this.pruneExpired(now);
    const rawLimit = Number(url.searchParams.get("limit") || 50);
    const limit = Number.isFinite(rawLimit) ? Math.max(1, Math.min(100, Math.floor(rawLimit))) : 50;
    const rows = this.sql
      .exec(
        `SELECT id, created_at, expires_at, size_bytes, sha256, app_version, platform, note
         FROM bundles
         ORDER BY created_at DESC
         LIMIT ?`,
        limit
      )
      .toArray();
    return jsonResponse({
      ok: true,
      bundles: rows.map((r) => ({
        id: r.id,
        created_at: new Date(Number(r.created_at) * 1000).toISOString(),
        expires_at: new Date(Number(r.expires_at) * 1000).toISOString(),
        size_bytes: Number(r.size_bytes),
        sha256: r.sha256,
        app_version: r.app_version,
        platform: r.platform,
        note: r.note,
      })),
    });
  }

  handleDownload(bundleId) {
    const now = this.nowSec();
    this.pruneExpired(now);
    const metaRows = this.sql
      .exec(
        "SELECT id, size_bytes, sha256, chunk_count FROM bundles WHERE id = ?",
        bundleId
      )
      .toArray();
    if (metaRows.length !== 1) {
      return jsonResponse({ error: "not_found" }, 404);
    }
    const meta = metaRows[0];
    const chunks = this.sql
      .exec(
        "SELECT chunk_index, data FROM bundle_chunks WHERE bundle_id = ? ORDER BY chunk_index ASC",
        bundleId
      )
      .toArray();
    if (chunks.length !== Number(meta.chunk_count)) {
      return jsonResponse({ error: "corrupted_bundle" }, 500);
    }
    const out = new Uint8Array(Number(meta.size_bytes));
    let offset = 0;
    for (const row of chunks) {
      const part = toUint8Array(row.data);
      out.set(part, offset);
      offset += part.byteLength;
    }
    return new Response(out, {
      status: 200,
      headers: {
        "content-type": "application/zip",
        "content-disposition": `attachment; filename="momo-diag-${bundleId}.zip"`,
        "content-length": String(out.byteLength),
        "cache-control": "no-store",
        "x-momo-bundle-id": bundleId,
        "x-momo-bundle-sha256": String(meta.sha256),
      },
    });
  }

  handleDelete(bundleId) {
    const existing = this.sql
      .exec("SELECT 1 FROM bundles WHERE id = ?", bundleId)
      .toArray();
    if (existing.length === 0) {
      return jsonResponse({ ok: true, id: bundleId, deleted: false }, 200);
    }
    this.deleteBundleRow(bundleId);
    return jsonResponse({ ok: true, id: bundleId, deleted: true }, 200);
  }

  async fetch(request) {
    const url = new URL(request.url);
    if (url.pathname === "/internal/upload" && request.method === "POST") {
      return this.handleUpload(request);
    }
    if (url.pathname === "/internal/admin/bundles" && request.method === "GET") {
      return this.handleList(url);
    }
    if (url.pathname.startsWith("/internal/admin/bundles/")) {
      const bundleId = normalizeBundleId(url.pathname.slice("/internal/admin/bundles/".length));
      if (!bundleId) return jsonResponse({ error: "invalid_bundle_id" }, 400);
      if (request.method === "GET") return this.handleDownload(bundleId);
      if (request.method === "DELETE") return this.handleDelete(bundleId);
    }
    return jsonResponse({ error: "not_found" }, 404);
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const cfg = readServiceSettings(env);

    if (url.pathname === "/healthz" && request.method === "GET") {
      return jsonResponse({
        ok: true,
        configured: cfg.configured,
        max_bytes: cfg.maxBytes,
        retention_days: cfg.retentionDays,
        runtime: "cloudflare-workers",
      });
    }

    if (url.pathname === "/v1/bundles" && request.method === "POST") {
      const ip = request.headers.get("cf-connecting-ip") || "unknown";
      const ipLimit = Number(env?.__MAX_IP_UPLOADS || MAX_UPLOADS_PER_IP_WINDOW);
      if (!allowUploadIp(ip, Date.now(), ipLimit)) {
        return jsonResponse({ error: "rate_limited" }, 429, { "retry-after": "300" });
      }
      const ctype = (request.headers.get("content-type") || "").toLowerCase().split(";")[0].trim();
      if (ctype && ctype !== "application/zip" && ctype !== "application/octet-stream") {
        return jsonResponse({ error: "unsupported_media_type" }, 415);
      }
      const contentLength = request.headers.get("content-length");
      if (contentLength && Number(contentLength) > cfg.maxBytes) {
        return jsonResponse({ error: "payload_too_large", max_bytes: cfg.maxBytes }, 413);
      }
      const bodyBytes = await request.arrayBuffer();
      if (bodyBytes.byteLength === 0) {
        return jsonResponse({ error: "empty_payload" }, 400);
      }
      if (bodyBytes.byteLength > cfg.maxBytes) {
        return jsonResponse({ error: "payload_too_large", max_bytes: cfg.maxBytes }, 413);
      }
      const stub = env.DIAGNOSTICS_STORE.get(env.DIAGNOSTICS_STORE.idFromName("global"));
      const forwardHeaders = new Headers();
      for (const h of ["content-type", "x-momo-app-version", "x-momo-platform", "x-momo-note"]) {
        const v = request.headers.get(h);
        if (v !== null) forwardHeaders.set(h, v);
      }
      forwardHeaders.set("content-length", String(bodyBytes.byteLength));
      return stub.fetch(
        new Request("https://diagnostics-store.internal/internal/upload", {
          method: "POST",
          headers: forwardHeaders,
          body: bodyBytes,
        })
      );
    }

    if (url.pathname === "/admin/bundles" || url.pathname.startsWith("/admin/bundles/")) {
      if (!cfg.configured) {
        return jsonResponse({ error: "not_found" }, 404);
      }
      const bearer = extractBearer(request);
      if (!bearer || !constantTimeEqual(bearer, cfg.adminSecret)) {
        return jsonResponse({ error: "unauthorized" }, 401);
      }
      const stub = env.DIAGNOSTICS_STORE.get(env.DIAGNOSTICS_STORE.idFromName("global"));
      const internalPath = "/internal" + url.pathname + url.search;
      return stub.fetch(`https://diagnostics-store.internal${internalPath}`, {
        method: request.method,
      });
    }

    return jsonResponse({ error: "not_found" }, 404);
  },
};
