import test from "node:test";
import assert from "node:assert/strict";
import { DatabaseSync } from "node:sqlite";
import worker, {
  DiagnosticsStore,
  isValidZipArchive,
  normalizeBundleId,
  resetUploadRateBucketsForTests,
  sha256Hex,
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

/** Build a valid minimal ZIP archive containing `payloadBytes` (stored uncompressed). */
function makeFakeZip(payloadBytes) {
  const name = new TextEncoder().encode("summary.json");
  const data = payloadBytes instanceof Uint8Array ? payloadBytes : new TextEncoder().encode(payloadBytes);
  const localLen = 30 + name.length + data.length;
  const centralLen = 46 + name.length;
  const eocdLen = 22;
  const out = new Uint8Array(localLen + centralLen + eocdLen);
  const view = new DataView(out.buffer);

  // Local file header
  view.setUint32(0, 0x04034b50, true);
  view.setUint16(4, 20, true);
  view.setUint32(18, data.length, true);
  view.setUint32(22, data.length, true);
  view.setUint16(26, name.length, true);
  out.set(name, 30);
  out.set(data, 30 + name.length);

  // Central directory header
  const cdOff = localLen;
  view.setUint32(cdOff, 0x02014b50, true);
  view.setUint16(cdOff + 4, 20, true);
  view.setUint16(cdOff + 6, 20, true);
  view.setUint32(cdOff + 20, data.length, true);
  view.setUint32(cdOff + 24, data.length, true);
  view.setUint16(cdOff + 28, name.length, true);
  out.set(name, cdOff + 46);

  // EOCD
  const eocdOff = cdOff + centralLen;
  view.setUint32(eocdOff, 0x06054b50, true);
  view.setUint16(eocdOff + 8, 1, true);
  view.setUint16(eocdOff + 10, 1, true);
  view.setUint32(eocdOff + 12, centralLen, true);
  view.setUint32(eocdOff + 16, cdOff, true);
  return out;
}

function createHarness(overrides = {}) {
  resetUploadRateBucketsForTests();
  let currentSec = 1_760_000_000;
  const env = {
    MAX_BUNDLE_BYTES: "4194304",
    RETENTION_DAYS: "14",
    ADMIN_SECRET: "admin-secret-token-for-unit-tests",
    __NOW_SEC: () => currentSec,
    ...overrides,
  };
  env.DIAGNOSTICS_STORE = makeNamespace(DiagnosticsStore, env);

  async function req(method, path, { body, headers = {} } = {}) {
    const request = new Request(`https://diag.momoagent.im${path}`, {
      method,
      headers,
      body,
    });
    return worker.fetch(request, env);
  }

  return {
    env,
    req,
    advanceSec(delta) {
      currentSec += delta;
    },
  };
}

test("healthz reports configuration status", async () => {
  const h = createHarness();
  const res = await h.req("GET", "/healthz");
  assert.equal(res.status, 200);
  const data = await res.json();
  assert.equal(data.ok, true);
  assert.equal(data.configured, true);
  assert.equal(data.retention_days, 14);

  const unconfigured = createHarness({ ADMIN_SECRET: "" });
  const res2 = await unconfigured.req("GET", "/healthz");
  const data2 = await res2.json();
  assert.equal(data2.configured, false);
});

test("upload, list, multi-chunk download, and delete lifecycle", async () => {
  const h = createHarness();
  // Create > 600 KiB payload so it exercises multi-chunk BLOB splitting & reassembly.
  const large = new Uint8Array(600 * 1024);
  for (let i = 0; i < large.length; i++) large[i] = (i * 31) & 0xff;
  const zipBytes = makeFakeZip(large);
  const expectedSha = await sha256Hex(zipBytes);

  const note = "发消息一直显示未能确认受理";
  const uploadRes = await h.req("POST", "/v1/bundles", {
    body: zipBytes,
    headers: {
      "content-type": "application/zip",
      "cf-connecting-ip": "203.0.113.10",
      "x-momo-app-version": "0.8.48 (174)",
      "x-momo-platform": "iOS",
      "x-momo-note": encodeURIComponent(note),
    },
  });
  assert.equal(uploadRes.status, 201);
  const uploaded = await uploadRes.json();
  assert.equal(uploaded.ok, true);
  assert.ok(normalizeBundleId(uploaded.id));
  assert.equal(uploaded.size_bytes, zipBytes.byteLength);
  assert.equal(uploaded.sha256, expectedSha);

  // Unauthenticated admin routes are rejected.
  const noAuth = await h.req("GET", `/admin/bundles/${uploaded.id}`);
  assert.equal(noAuth.status, 401);

  const wrongAuth = await h.req("GET", `/admin/bundles/${uploaded.id}`, {
    headers: { authorization: "Bearer wrong-secret-token" },
  });
  assert.equal(wrongAuth.status, 401);

  const adminHeaders = { authorization: `Bearer ${h.env.ADMIN_SECRET}` };

  // List returns sanitized metadata including decoded Chinese note.
  const listRes = await h.req("GET", "/admin/bundles", { headers: adminHeaders });
  assert.equal(listRes.status, 200);
  const listData = await listRes.json();
  assert.equal(listData.bundles.length, 1);
  assert.equal(listData.bundles[0].id, uploaded.id);
  assert.equal(listData.bundles[0].platform, "iOS");
  assert.equal(listData.bundles[0].note, note);

  // Download returns exact original bytes across all chunks.
  const dlRes = await h.req("GET", `/admin/bundles/${uploaded.id}`, { headers: adminHeaders });
  assert.equal(dlRes.status, 200);
  assert.equal(dlRes.headers.get("content-type"), "application/zip");
  assert.equal(dlRes.headers.get("x-momo-bundle-sha256"), expectedSha);
  const dlBytes = new Uint8Array(await dlRes.arrayBuffer());
  assert.deepEqual(dlBytes, zipBytes);

  // Delete removes bundle cleanly.
  const delRes = await h.req("DELETE", `/admin/bundles/${uploaded.id}`, { headers: adminHeaders });
  assert.equal(delRes.status, 200);
  const delData = await delRes.json();
  assert.equal(delData.deleted, true);

  const afterDel = await h.req("GET", `/admin/bundles/${uploaded.id}`, { headers: adminHeaders });
  assert.equal(afterDel.status, 404);
});

test("rejects invalid non-zip payloads and oversized archives", async () => {
  const h = createHarness({ MAX_BUNDLE_BYTES: "65536" });
  const badZip = await h.req("POST", "/v1/bundles", {
    body: new TextEncoder().encode("not a zip archive at all"),
    headers: { "content-type": "application/zip", "cf-connecting-ip": "203.0.113.11" },
  });
  assert.equal(badZip.status, 400);
  assert.equal(isValidZipArchive(new TextEncoder().encode("hello")), false);

  const big = makeFakeZip(new Uint8Array(70 * 1024));
  const tooLarge = await h.req("POST", "/v1/bundles", {
    body: big,
    headers: { "content-type": "application/zip", "cf-connecting-ip": "203.0.113.12" },
  });
  assert.equal(tooLarge.status, 413);
});

test("enforces per-IP rate limiting and expires stale bundles", async () => {
  const h = createHarness({ __MAX_IP_UPLOADS: 2, RETENTION_DAYS: "1" });
  const zip = makeFakeZip('{"ok":true}');
  const r1 = await h.req("POST", "/v1/bundles", {
    body: zip,
    headers: { "content-type": "application/zip", "cf-connecting-ip": "198.51.100.5" },
  });
  assert.equal(r1.status, 201);
  const b1 = await r1.json();

  const r2 = await h.req("POST", "/v1/bundles", {
    body: zip,
    headers: { "content-type": "application/zip", "cf-connecting-ip": "198.51.100.5" },
  });
  assert.equal(r2.status, 201);

  const r3 = await h.req("POST", "/v1/bundles", {
    body: zip,
    headers: { "content-type": "application/zip", "cf-connecting-ip": "198.51.100.5" },
  });
  assert.equal(r3.status, 429);

  // Advance beyond 1-day retention and verify automatic pruning.
  h.advanceSec(86401);
  const adminHeaders = { authorization: `Bearer ${h.env.ADMIN_SECRET}` };
  const afterExpiry = await h.req("GET", `/admin/bundles/${b1.id}`, { headers: adminHeaders });
  assert.equal(afterExpiry.status, 404);
});

test("admin endpoints return 404 when ADMIN_SECRET is not configured", async () => {
  const h = createHarness({ ADMIN_SECRET: "" });
  const res = await h.req("GET", "/admin/bundles", {
    headers: { authorization: "Bearer anything" },
  });
  assert.equal(res.status, 404);
});
