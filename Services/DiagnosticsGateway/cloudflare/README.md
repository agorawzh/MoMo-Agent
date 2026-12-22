# MoMo Agent Diagnostics Gateway (Cloudflare Workers Free Plan)

Zero-cost, zero-VPS receiver for redacted MoMo Agent diagnostic `.zip` bundles running on Cloudflare Workers + SQLite-backed Durable Objects (100k requests/day free tier).

## Privacy & Security

- Clients have **write-only** access (`POST /v1/bundles`): anonymous uploads are strictly ZIP-validated, size-capped (4 MiB), IP-rate-limited (10/hour/IP), and auto-deleted after 14 days.
- There is **no public download route**. Listing, downloading, and deleting bundles strictly require `Authorization: Bearer <ADMIN_SECRET>`.
- No secrets are bundled into MoMo Agent's open-source Mac or iOS clients; all logs are redacted on the user's Mac before upload.

## Deploy

```bash
cd Services/DiagnosticsGateway/cloudflare

# 1. Authenticate with Cloudflare once
npx wrangler login

# 2. Deploy Worker + custom domain (diag.momoagent.im)
npx wrangler deploy

# 3. Generate and store ADMIN_SECRET (save a copy in ~/.config/momo-diag-admin-secret with chmod 600)
SECRET="$(openssl rand -hex 24)"
printf '%s' "$SECRET" | npx wrangler secret put ADMIN_SECRET
mkdir -p ~/.config && umask 077 && printf '%s\n' "$SECRET" > ~/.config/momo-diag-admin-secret

# 4. Verify health (should show "configured": true)
curl -s https://diag.momoagent.im/healthz
```

## Fetch User Bundles (Maintainer)

```bash
# List recent uploaded bundles
python3 Scripts/fetch-diagnostics.py list

# Download, verify SHA-256, unpack, and print summary
python3 Scripts/fetch-diagnostics.py MOMO-XXXX-XXXX

# Delete a bundle after resolving the issue
python3 Scripts/fetch-diagnostics.py delete MOMO-XXXX-XXXX
```

## Run Unit Tests

```bash
node --test Services/DiagnosticsGateway/cloudflare/worker.test.mjs
```
