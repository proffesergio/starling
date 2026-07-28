# Starling — Operator Runbook

Bring-up from an empty machine to a fleet of devices running assigned tests.
Every command here is meant to be run verbatim.

---

## Stage 0 — Prerequisites

| Component | Version | Check |
|---|---|---|
| PostgreSQL | 15+ | `psql --version` |
| Python | 3.13 | `python --version` |
| JDK | 17 | `java -version` |
| Android SDK platform-tools | latest | `adb version` |
| Node | 20+ (console) | `node --version` |

`adb` must be on `PATH`. On Windows the SDK default is
`%LOCALAPPDATA%\Android\Sdk\platform-tools`.

---

## Stage 1 — Database

```bash
createdb starling
psql -d starling -f server/migrations/0001_init.sql
psql -d starling -f server/migrations/0002_authorized_packages.sql
psql -d starling -f server/migrations/0003_scenarios_and_network.sql
```

Confirm the object count before continuing:

```bash
psql -d starling -tAc \
  "SELECT count(*) FROM information_schema.tables WHERE table_schema='public';"
```

Re-running a migration must fail loudly, not silently half-apply — every file
is wrapped in `BEGIN`/`COMMIT`.

---

## Stage 2 — Server

```bash
cd server
python -m venv .venv
./.venv/Scripts/python -m pip install -r requirements.txt
cp .env.example .env
```

Fill the secrets in `.env`:

```bash
python -c "import secrets; print('JWT_SECRET=' + secrets.token_urlsafe(48))"
python -c "import secrets; print('FINGERPRINT_SALT=' + secrets.token_urlsafe(24))"
python -c "from app.crypto import TokenCipher; print('TOKEN_KEK=v1:' + TokenCipher.generate_kek())"
```

Three secrets, three different blast radii — worth understanding before you
lose one:

| Secret | If rotated | If leaked |
|---|---|---|
| `JWT_SECRET` | All sessions and device tokens invalid; devices re-enroll | Anyone can mint tokens for any tenant |
| `FINGERPRINT_SALT` | Every device becomes unrecognisable; fleet-wide re-enrollment | Device identifiers become correlatable |
| `TOKEN_KEK` | **Stored OAuth tokens become undecryptable** unless the old key is retained | Every stored platform token is readable |

`TOKEN_KEK` accepts multiple comma-separated keys so an old one can stay
available for decryption while a new one becomes active:

```bash
TOKEN_KEK=v1:<old-base64>,v2:<new-base64>
TOKEN_KEK_ID=v2
```

Never drop a key id that still appears in `api_credentials.kek_id`. Check
before removing one:

```sql
SELECT kek_id, count(*) FROM api_credentials GROUP BY kek_id;
```

Without `TOKEN_KEK` the server still runs the device fleet; the social
features disable themselves and log a warning rather than failing at runtime.

```bash
./.venv/Scripts/python -m uvicorn app.main:app --port 8080
curl -s localhost:8080/readyz     # expect {"status":"ready"}
```

---

## Stage 3 — Tenant, operator, authorised package

```sql
INSERT INTO tenants (slug, display_name, seat_limit, status)
VALUES ('acme', 'Acme QA', 25, 'active')
RETURNING id;

INSERT INTO users (tenant_id, email, password_hash, role)
VALUES ('<tenant-id>', 'qa-lead@acme.example', '<argon2-hash>', 'owner');
```

**The authorisation gate.** No task can be dispatched against a package that is
not registered here with a real `evidence_ref`:

```sql
INSERT INTO authorized_packages
    (tenant_id, package_name, basis, evidence_ref, approved_by)
VALUES
    ('<tenant-id>', 'com.acme.shopping', 'first_party',
     'Play Console org 4855123, internal ticket QA-2213', '<user-id>');
```

`basis` must be one of `first_party` (you publish it), `contracted` (a signed
agreement with the publisher names you as tester), or `internal_build` (never
shipped). If you cannot name a real artifact in `evidence_ref`, the package
does not belong in this table — inserting it anyway defeats the only control
that distinguishes this platform from a bot farm.

---

## Stage 4 — Test bundle and scenarios

Build the instrumentation APK from your app project:

```bash
./gradlew assembleDebug assembleDebugAndroidTest
sha256sum app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk
```

Register it and its scenarios:

```sql
INSERT INTO test_bundles
    (tenant_id, target_package, test_package, version_name,
     artifact_sha256, artifact_uri, uses_uiautomator)
VALUES
    ('<tenant-id>', 'com.acme.shopping', 'com.acme.shopping.test', '1.4.0',
     decode('<sha256-hex>', 'hex'),
     'https://artifacts.acme.example/qa/app-1.4.0-androidTest.apk', false)
RETURNING id;

INSERT INTO scenarios
    (tenant_id, bundle_id, key, display_name, junit_target,
     expected_duration_seconds)
VALUES
    ('<tenant-id>', '<bundle-id>', 'checkout.guest_card_declined',
     'Guest checkout — card declined',
     'com.acme.shopping.test.CheckoutTest#guestCardDeclined', 120);
```

Scenarios are *compiled into the APK*. The server chooses which one runs and
passes parameters; it never sends interaction steps. Adding a new test means
shipping a new bundle version, not editing a database row.

---

## Stage 5 — Network profiles (optional)

Only for verifying geo-routing, CDN behaviour, or proxy compatibility:

```sql
INSERT INTO network_profiles (tenant_id, name, purpose, proxy_host, proxy_port, egress_country)
VALUES ('<tenant-id>', 'eu-west-egress', 'geo_routing_test',
        'proxy-eu.acme.internal', 3128, 'DE');
```

Profiles are static and named. Assigning distinct egress per device to make
fleet members appear unrelated to a third-party service is not a supported
configuration and is not what this table is for.

---

## Stage 6 — Enrollment codes

```sql
-- Store only the hash; hand the plaintext to the technician enrolling devices.
INSERT INTO enrollment_tokens (tenant_id, code_hash, max_uses, expires_at, created_by)
VALUES ('<tenant-id>', digest('<plaintext-code>', 'sha256'),
        10, now() + interval '24 hours', '<user-id>');
```

Codes are single-use by default. `max_uses` above one is for bulk bring-up
sessions and should expire the same day.

---

## Stage 7 — Attach devices

### Physical

Enable Developer Options → USB debugging, then:

```bash
adb devices -l          # each device must read 'device', not 'unauthorized'
```

Accept the RSA prompt on each handset. `unauthorized` means the prompt was
dismissed — revoke via Developer Options → Revoke USB debugging authorisations
and re-plug.

### Emulators

```bash
sdkmanager "system-images;android-34;google_apis;x86_64"
avdmanager create avd -n starling-34-1 -k "system-images;android-34;google_apis;x86_64"
emulator -avd starling-34-1 -no-window -no-audio -read-only &
```

`-read-only` lets several instances share one AVD image. Give each emulator
~2 GB RAM; a 16 GB workstation runs about six comfortably.

### Verify the fleet

```bash
adb devices | tail -n +2 | awk '{print $1}' | while read s; do
  echo "$s $(adb -s "$s" shell getprop ro.product.model | tr -d '\r')"
done
```

---

## Stage 8 — Install and enroll the agent

```bash
for s in $(adb devices | tail -n +2 | awk '{print $1}'); do
  adb -s "$s" install -r client-android/agent/build/outputs/apk/release/agent-release.apk
  adb -s "$s" shell am start -n com.starling.agent/.EnrollActivity \
      --es server_url "https://api.starling.example" \
      --es enrollment_code "<plaintext-code>"
done
```

Confirm each device took a seat:

```sql
SELECT d.label, d.model, d.status, s.state AS seat, d.last_heartbeat_at
  FROM devices d LEFT JOIN licensing_seats s ON s.device_id = d.id
 WHERE d.tenant_id = '<tenant-id>' ORDER BY d.enrolled_at DESC;
```

A device stuck without a seat means `seat_limit` is exhausted — the
`enforce_seat_limit` trigger refuses to oversubscribe, by design.

---

## Stage 9 — Dispatch

From the console, or directly:

```sql
INSERT INTO automation_tasks
    (tenant_id, scenario_id, target_package, name, spec, state, priority, timeout_seconds)
VALUES
    ('<tenant-id>', '<scenario-id>', 'com.acme.shopping',
     'Nightly checkout regression',
     '{"parameters":{"locale":"en_GB"}}'::jsonb,
     'queued', 200, 900);
```

To pin a task to one device add `target_device_id`. Leaving it null lets any
device in the tenant lease it — that is how a suite spreads across the fleet.

Watch it run:

```sql
SELECT t.name, t.state, t.attempt_count, d.label, r.outcome, r.finished_at
  FROM automation_tasks t
  LEFT JOIN task_runs r ON r.task_id = t.id
  LEFT JOIN devices d   ON d.id = r.device_id
 WHERE t.tenant_id = '<tenant-id>'
 ORDER BY t.created_at DESC LIMIT 20;
```

---

## Stage 10 — Monitoring

Stale devices (heartbeat older than three intervals):

```sql
SELECT label, model, last_heartbeat_at
  FROM devices
 WHERE status = 'active'
   AND (last_heartbeat_at IS NULL OR last_heartbeat_at < now() - interval '45 seconds');
```

Recent failures:

```sql
SELECT observed_at, level, message
  FROM execution_logs
 WHERE tenant_id = '<tenant-id>' AND level IN ('error','fatal')
   AND observed_at > now() - interval '1 hour'
 ORDER BY observed_at DESC LIMIT 50;
```

Log partitions are monthly. Create next month's ahead of the rollover:

```sql
SELECT ensure_log_partition(date_trunc('month', now() + interval '1 month')::date);
```

Without it, writes land in `execution_logs_default`, which grows unbounded and
degrades every query.

---

## Common failures

| Symptom | Cause | Fix |
|---|---|---|
| `409 Seat limit reached` | Tenant at `seat_limit` | Raise limit, or release seats from retired devices |
| `402 No active seat` | Seat revoked or released | Re-check `licensing_seats.state` |
| `409 Lease not held` | Reaper requeued the task mid-run | Expected on a slow device; raise `timeout_seconds` |
| Task stuck `leased` | Reaper not running | Check server logs for `lease reaper iteration failed` |
| `package ... is not authorised` | Missing `authorized_packages` row | Register the package with real evidence |
| `scenario targets X but task targets Y` | Task/bundle mismatch | Correct `target_package` on the task |
| `adb: device unauthorized` | RSA prompt dismissed | Revoke authorisations, re-plug, accept |

---
---

# Part B — Community module (social profiles, scheduling, inbox)

Independent of Part A. You can run either half alone.

## Stage B1 — Create the Meta app

At <https://developers.facebook.com/apps> create an app of type **Business**,
then add the **Facebook Login** and **Webhooks** products.

From *App settings → Basic* collect:

| Value | Goes to |
|---|---|
| App ID | `META_APP_ID` |
| App Secret | `META_APP_SECRET` |

Invent a verify token yourself — it is a shared string you choose, not
something Meta issues:

```bash
python -c "import secrets; print('META_VERIFY_TOKEN=' + secrets.token_urlsafe(24))"
```

Add to `.env`:

```
META_APP_ID=1234567890
META_APP_SECRET=<app secret>
META_VERIFY_TOKEN=<the token you just generated>
META_GRAPH_VERSION=v21.0
OAUTH_REDIRECT_URI=https://api.yourdomain.com/api/v1/oauth/meta/callback
CONSOLE_URL=https://console.yourdomain.com
SOCIAL_GATEWAY_MOCK=false
PUBLISHER_ENABLED=true
```

`META_APP_SECRET` signs every inbound webhook and authorises every token
exchange. Treat it as equal in value to `TOKEN_KEK`.

## Stage B2 — Register the redirect URI

In *Facebook Login → Settings*, add your `OAUTH_REDIRECT_URI` to **Valid OAuth
Redirect URIs**. It must match byte-for-byte, including scheme and trailing
path — Meta rejects near-misses with an unhelpful error.

## Stage B3 — Subscribe the webhook

Your callback must be publicly reachable over HTTPS. For local development:

```bash
ngrok http 8080
# then set OAUTH_REDIRECT_URI and the callback below to the ngrok host
```

In *Webhooks → Page*, subscribe with:

- **Callback URL**: `https://<host>/api/v1/webhooks/meta`
- **Verify token**: your `META_VERIFY_TOKEN`
- **Fields**: `feed`

Meta immediately issues a `GET` with `hub.challenge`. The server echoes it only
when the verify token matches; a mismatch returns 403 and the subscription
fails. Confirm the handshake yourself first:

```bash
curl "http://localhost:8080/api/v1/webhooks/meta?hub.mode=subscribe\
&hub.verify_token=$META_VERIFY_TOKEN&hub.challenge=PING"
# expect: PING
```

## Stage B4 — App Review

`pages_manage_posts`, `pages_manage_engagement`, and `pages_read_engagement`
work only on pages where the logged-in user holds a role until the app passes
App Review. Test with your own page first; submit for review before onboarding
anyone else's. Business verification is also required.

## Stage B5 — Connect a page

From the console, or by hand:

```bash
TOKEN=$(curl -s -X POST localhost:8080/api/v1/console/login \
  -H 'Content-Type: application/json' \
  -d '{"tenant_slug":"acme","email":"you@acme.com","password":"..."}' \
  | python -c "import sys,json;print(json.load(sys.stdin)['access_token'])")

curl -s -X POST localhost:8080/api/v1/oauth/meta/start \
  -H "Authorization: Bearer $TOKEN"
# open the returned authorize_url in a browser
```

After consent the callback attaches every page the account administers,
stores each page token encrypted, and redirects to
`CONSOLE_URL/?connect=ok&detail=N%20page(s)%20connected`.

Verify:

```sql
SELECT p.profile_name, p.status, c.token_expires_at, c.granted_scopes
  FROM social_profiles p LEFT JOIN api_credentials c ON c.profile_id = p.id;
```

`granted_scopes` is narrowed by the page `tasks` Meta reports: an account
without `CREATE_CONTENT` on a page will not receive `pages_manage_posts`, so
publishing fails fast at the gateway instead of at the platform.

## Stage B6 — Verify ingestion

Comment on your page from another account, then:

```sql
SELECT outcome, external_page_id, entries_seen, entries_stored, received_at
  FROM webhook_deliveries ORDER BY id DESC LIMIT 10;
```

| Outcome | Meaning |
|---|---|
| `accepted` | Stored, now visible in the console inbox |
| `duplicate` | Meta redelivered; ingestion is idempotent, nothing to do |
| `bad_signature` | `META_APP_SECRET` is wrong, or something is forging requests |
| `unknown_profile` | Webhook for a page not connected to any tenant |
| `ignored` | Not a comment-add event (edits and deletions are skipped) |

## Stage B7 — Schedule a post

```sql
INSERT INTO content_queue
    (tenant_id, profile_id, post_body_text, scheduled_publish_time)
VALUES ('<tenant-id>', '<profile-id>', 'Launch day is here.',
        now() + interval '20 minutes');
```

The publisher polls every 30 seconds, leases due rows, and publishes. Watch:

```sql
SELECT delivery_status, attempt_count, external_post_id, last_error
  FROM content_queue ORDER BY scheduled_publish_time DESC LIMIT 10;
```

A post more than six hours past its slot is failed with `missed scheduled
window` rather than published stale.

## Stage B8 — Media storage

Development needs no cloud account:

```
STORAGE_BACKEND=local
LOCAL_STORAGE_DIR=./var/media
PUBLIC_BASE_URL=http://localhost:8080
```

Production, S3 or Cloudflare R2:

```
STORAGE_BACKEND=s3
S3_BUCKET=starling-media
S3_ENDPOINT_URL=https://<account>.r2.cloudflarestorage.com   # omit for AWS
S3_REGION=auto
S3_ACCESS_KEY=...
S3_SECRET_KEY=...
```

S3 mode needs boto3: `pip install boto3`.

Upload is three calls. The console asks for a presigned URL, PUTs the bytes
straight to storage, then confirms:

```bash
# 1. mint a presigned PUT
curl -s -X POST localhost:8080/api/v1/social/media/upload-url \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"mime_type":"image/png","declared_bytes":95,"original_name":"launch.png"}'

# 2. upload directly (no bearer token — the URL signature is the authorisation)
curl -X PUT "<upload_url>" --data-binary @launch.png

# 3. confirm; the server reads the real size back from storage
curl -s -X POST localhost:8080/api/v1/social/media/<asset_id>/complete \
  -H "Authorization: Bearer $TOKEN"
```

Bytes never pass through the API process, so a large video does not tie up a
worker for the length of the upload.

Attach media to a scheduled post by `media_asset_id`, not by key:

```sql
INSERT INTO content_queue
    (tenant_id, profile_id, post_body_text, scheduled_publish_time, media_asset_id)
VALUES ('<tenant-id>', '<profile-id>', 'Launch day.',
        now() + interval '20 minutes', '<asset-id>');
```

The trigger refuses assets that are not `uploaded` or belong to another
tenant, and fills in `media_object_key` itself. At publish time the worker
presigns a one-hour GET so the platform can fetch it — the bucket stays
private.

Assets left `pending` past `upload_expires_at` are abandoned uploads:

```sql
SELECT count(*) FROM media_assets
 WHERE state = 'pending' AND upload_expires_at < now();
```

## Stage B9 — Android native SSO

Once the mobile client exists, it does not use the browser redirect. The
Facebook SDK returns an auth code directly and the app forwards it:

```
POST /api/v1/oauth/meta/exchange
Authorization: Bearer <operator token>
{ "code": "<code from LoginManager>", "redirect_uri": "<the SDK's redirect>" }
```

There is no `state` leg — the operator's own token provides that binding.
Ship the Facebook **client token** in the APK, never `META_APP_SECRET`; the
server holds the secret and performs the exchange. See `docs/ANDROID-PLAN.md`.

## Stage B10 — Token refresh

The refresher runs hourly and renews any credential inside 14 days of expiry.
It only starts when `META_APP_SECRET` is set and `SOCIAL_GATEWAY_MOCK=false` —
in mock mode there is no real token to exchange.

```sql
SELECT p.profile_name, p.status, c.token_expires_at,
       c.last_refreshed_at, c.refresh_failure_count
  FROM api_credentials c JOIN social_profiles p ON p.id = c.profile_id
 ORDER BY c.token_expires_at;
```

Three consecutive failures set `refresh_failure_count = 3`, which drives the
profile to `needs_reauth`. The worker then stops retrying — re-consent is a
human action, so re-run Stage B5. Reset by reconnecting; the OAuth flow zeroes
the counter.

## Part B failures

| Symptom | Cause | Fix |
|---|---|---|
| Subscription handshake fails | Verify token mismatch | Compare `META_VERIFY_TOKEN` to the value typed into the Meta dashboard |
| All deliveries `bad_signature` | Wrong app secret, or a proxy rewriting the body | Signature covers raw bytes — ensure nothing re-serialises JSON upstream |
| Callback returns `invalid or expired state` | State older than `OAUTH_STATE_TTL_SECONDS`, or reused | Restart the connect flow; states are single-use |
| Callback returns `redirect_uri` error | Mismatch with the dashboard entry | Must match byte-for-byte |
| Profile stuck `needs_reauth` | 3+ refresh failures | Re-run Stage B5 |
| Posts stay `pending` | `PUBLISHER_ENABLED=false` or no `TOKEN_KEK` | Check startup logs for the disable warning |
| `503 Social gateway unavailable` | `TOKEN_KEK` unset | Set it and restart |
