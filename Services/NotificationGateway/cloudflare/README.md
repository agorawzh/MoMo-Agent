# MoMo Agent Push Gateway (Cloudflare Workers Free Plan)

Zero-cost, zero-VPS APNs relay running on Cloudflare Workers + SQLite-backed Durable Objects (100k requests/day free tier).

## Privacy & Security

- Only fixed alert strings (`MoMo 有新回复`, `有一件事未完成`, `MoMo 需要你的确认`) and opaque locators cross the Worker. Chat text, recordings, and health data never leave the user's Mac.
- The Apple APNs `.p8` key lives strictly in Cloudflare Worker Secrets and is never bundled into the Mac or iOS apps.
- Each Mac self-enrolls once (`POST /v1/enroll`) on first-write-wins for its random UUIDv4 `instance_id` and receives a revocable self-routing Bearer credential (`m1_<instanceHex>_<secret>`).

## Deploy

```bash
cd Services/NotificationGateway/cloudflare

# 1. Authenticate with Cloudflare once
npx wrangler login

# 2. Deploy Worker + custom domain (push.momoagent.im)
npx wrangler deploy

# 3. Upload APNs secrets (never commit or paste into logs)
npx wrangler secret put APNS_TEAM_ID      # e.g. KHGQ8M69XJ
npx wrangler secret put APNS_KEY_ID       # 10-character Apple APNs Key ID
npx wrangler secret put APNS_KEY_PEM < /path/to/AuthKey_XXXXXXXXXX.p8
openssl rand -hex 24 | npx wrangler secret put ADMIN_SECRET

# 4. Verify health (should show "configured": true)
curl -s https://push.momoagent.im/healthz
```

## Run Unit Tests

```bash
node --test Services/NotificationGateway/cloudflare/worker.test.mjs
```
