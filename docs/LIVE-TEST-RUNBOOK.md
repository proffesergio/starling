# Live-infrastructure test runbook

End-to-end shakedown on real infrastructure: the server on a reachable host,
2–5 emulators enrolled and monitored in the console, real Meta credentials, and
every feature exercised with full admin control. Follow it top to bottom once;
after that you will know which parts your environment already satisfies.

Time budget: ~90 minutes the first time, most of it Meta app setup and waiting
on emulator boots.

---

## 0. What you are proving

By the end you will have watched, on real infrastructure:

- 2–5 emulators enrol, hold seats, heartbeat, and go green in the console
- the seat limit refuse a device when the fleet is full
- a platform admin adjust a tenant and suspend it, with an audit trail
- a real Meta page connect over OAuth and its token health show in the console
- a real comment arrive via webhook into the inbox
- a reply post back to Facebook
- a scheduled post with media publish at its slot

If any step's stated expectation does not match what you see, stop there — the
gap is the finding.

---

## 1. Preconditions

| Need | Check |
|---|---|
| Server host reachable over HTTPS | a domain or an `ngrok`/`cloudflared` tunnel |
| PostgreSQL (Neon is fine) | `psql "$DATABASE_URL" -c 'select 1'` |
| Python 3.13, Node 20, JDK 17, Android SDK platform-tools | `adb version` |
| Emulator system image | `sdkmanager --list | grep system-images` |

The public host matters only for the Meta half (Parts F–H). The fleet half
(Parts A–E) works entirely on localhost.

---

## 2. Environment

Fill `server/.env`:

```bash
cd server
python -c "import secrets;print('JWT_SECRET='+secrets.token_urlsafe(48))"
python -c "import secrets;print('FINGERPRINT_SALT='+secrets.token_urlsafe(24))"
python -c "from app.crypto import TokenCipher;print('TOKEN_KEK=v1:'+TokenCipher.generate_kek())"
```

```
ENVIRONMENT=staging
DATABASE_URL=<your postgres url>
TOKEN_KEK=v1:<generated>
TOKEN_KEK_ID=v1
STORAGE_BACKEND=local
LOCAL_STORAGE_DIR=./var/media
PUBLIC_BASE_URL=https://<your public host>
CONSOLE_URL=http://localhost:5173
CORS_ALLOW_ORIGINS=["http://localhost:5173"]
# Meta values come in Part F; leave SOCIAL_GATEWAY_MOCK=true until then.
SOCIAL_GATEWAY_MOCK=true
PUBLISHER_ENABLED=true
```

Apply migrations and start the server:

```bash
python -m venv .venv && ./.venv/Scripts/python -m pip install -r requirements.txt
for f in migrations/*.sql; do psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f "$f"; done
./.venv/Scripts/python -m uvicorn app.main:app --host 0.0.0.0 --port 8080
curl -s localhost:8080/readyz    # {"status":"ready"}
```

Start the console in a second terminal:

```bash
cd console && npm ci && npm run dev    # http://localhost:5173
```

---

## 3. Bootstrap a tenant, operator, and platform admin

```bash
cd server
./.venv/Scripts/python - <<'PY'
import asyncio, os, asyncpg
from app.security import hash_password
async def main():
    c = await asyncpg.connect(os.environ["DATABASE_URL"])
    t = await c.fetchval("INSERT INTO tenants (slug,display_name,seat_limit,status) "
                         "VALUES ('acme','Acme QA',3,'active') "
                         "ON CONFLICT (slug) DO UPDATE SET seat_limit=3 RETURNING id")
    await c.execute("INSERT INTO users (tenant_id,email,password_hash,role) "
                    "VALUES ($1,'ops@acme.example',$2,'owner') "
                    "ON CONFLICT (tenant_id,email) DO NOTHING", t, hash_password("Passw0rd!ops"))
    await c.execute("INSERT INTO platform_admins (email,password_hash,display_name) "
                    "VALUES ('root@starling.ops',$1,'Root') "
                    "ON CONFLICT (email) DO NOTHING", hash_password("Passw0rd!root"))
    # Enrollment code: store only the hash, keep the plaintext.
    import hashlib
    code = "fleet-bringup-001"
    await c.execute("INSERT INTO enrollment_tokens (tenant_id,code_hash,max_uses,expires_at,created_by) "
                    "VALUES ($1,$2,10,now()+interval '24 hours',NULL)",
                    t, hashlib.sha256(code.encode()).digest())
    print("tenant", t, "| enrollment code:", code)
    await c.close()
asyncio.run(main())
PY
```

Note the seat limit is **3** on purpose — with 4–5 emulators you will watch the
4th be refused, then raise the limit as the admin.

Sign in to the console at http://localhost:5173 as `ops@acme.example` /
`Passw0rd!ops`, tenant `acme`. The fleet grid is empty for now.

---

## Part A — Boot the emulators

Create and launch 3 (adjust to taste, 2–5):

```bash
sdkmanager "system-images;android-34;google_apis;x86_64"
for i in 1 2 3; do
  echo no | avdmanager create avd -n "starling-$i" \
    -k "system-images;android-34;google_apis;x86_64" --force
  emulator -avd "starling-$i" -no-window -no-audio -read-only \
    -port $((5554 + (i-1)*2)) &
done
```

Wait until all report `device`:

```bash
adb wait-for-device
adb devices        # three lines in state 'device'
```

**Expect:** three serials, each `device` (not `offline`/`unauthorized`).

---

## Part B — Enrol the fleet with the runner

The runner discovers every attached emulator, enrols each, then polls per
device. Point it at the server and the enrollment code:

```bash
cd ..    # repo root
./server/.venv/Scripts/python runner/adb_runner.py \
  --server http://localhost:8080 \
  --enrollment-code fleet-bringup-001 \
  --bundle-dir ./bundles \
  --poll-seconds 10
```

**Expect in the runner log:** `discovered 3 device(s)`, then `enrolled … as …`
for the first three.

**Expect in the console fleet grid:** three device tiles turning green within
~15 s, each showing model, an `active` seat, and a fresh heartbeat.

---

## Part C — Watch the seat limit hold

Boot a 4th emulator (`starling-4`, port 5560) and re-run the runner. The tenant
limit is 3.

**Expect:** the runner logs an enrollment failure for the 4th device, and the
console still shows only three green tiles. The database refused the 4th seat —
this is the `enforce_seat_limit` trigger, not application code.

Confirm the reason:

```bash
psql "$DATABASE_URL" -c "SELECT count(*) FROM licensing_seats
  WHERE tenant_id=(SELECT id FROM tenants WHERE slug='acme')
  AND state IN ('reserved','active');"
# 3
```

---

## Part D — Full admin control

Log in as the platform admin and drive the tenant:

```bash
AT=$(curl -s -X POST localhost:8080/api/v1/admin/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"root@starling.ops","password":"Passw0rd!root"}' \
  | python -c "import sys,json;print(json.load(sys.stdin)['access_token'])")

# See every tenant with rollups
curl -s localhost:8080/api/v1/admin/tenants -H "Authorization: Bearer $AT" | python -m json.tool

TID=$(curl -s localhost:8080/api/v1/admin/tenants -H "Authorization: Bearer $AT" \
  | python -c "import sys,json;print([t['tenant_id'] for t in json.load(sys.stdin) if t['slug']=='acme'][0])")

# Raise the seat limit to 5, then re-run the runner from Part C to admit the 4th
curl -s -X PATCH "localhost:8080/api/v1/admin/tenants/$TID/seat-limit" \
  -H "Authorization: Bearer $AT" -H 'Content-Type: application/json' \
  -d '{"seat_limit":5}'
```

**Expect:** the 4th (and a 5th) device now enrol and appear in the console.

Try to drop the limit below live usage — it must refuse:

```bash
curl -s -o /dev/null -w "%{http_code}\n" \
  -X PATCH "localhost:8080/api/v1/admin/tenants/$TID/seat-limit" \
  -H "Authorization: Bearer $AT" -H 'Content-Type: application/json' \
  -d '{"seat_limit":1}'
# 409
```

Suspend and reactivate:

```bash
curl -s -X PATCH "localhost:8080/api/v1/admin/tenants/$TID/status" \
  -H "Authorization: Bearer $AT" -d '{"status":"suspended"}' -H 'Content-Type: application/json'
```

**Expect:** within one heartbeat the runner logs a `drain` directive and the
tenant's operator token stops working (suspend bumps `token_epoch`). Reactivate
with `{"status":"active"}` to restore.

Every one of these actions is in the audit log:

```bash
psql "$DATABASE_URL" -c "SELECT action, occurred_at FROM platform_audit_log
  ORDER BY id DESC LIMIT 10;"
```

**Expect:** `admin.login`, `tenant.seat_limit`, `tenant.suspended`,
`tenant.active`.

---

## Part E — Monitor the fleet

In the console, confirm the live signals: heartbeat freshness (a tile greys out
~45 s after you kill its emulator with `adb -s <serial> emu kill`), battery, and
seat state. The stat bar totals should match `adm/tenants` rollups.

That completes the device-fleet half on real infrastructure. Parts F–H add the
social features and need real Meta credentials.

---

## Part F — Connect a real Meta page

Follow `docs/OPERATIONS.md` Part B (stages B1–B4) to create the Meta app,
register `OAUTH_REDIRECT_URI`, subscribe the webhook to the `feed` field, and
pass App Review for your own page. Then set in `.env` and restart the server:

```
SOCIAL_GATEWAY_MOCK=false
META_APP_ID=<id>
META_APP_SECRET=<secret>
META_VERIFY_TOKEN=<the token you chose>
OAUTH_REDIRECT_URI=https://<public host>/api/v1/oauth/meta/callback
```

Start the connect flow as the operator:

```bash
TOK=$(curl -s -X POST localhost:8080/api/v1/console/login \
  -H 'Content-Type: application/json' \
  -d '{"tenant_slug":"acme","email":"ops@acme.example","password":"Passw0rd!ops"}' \
  | python -c "import sys,json;print(json.load(sys.stdin)['access_token'])")

curl -s -X POST localhost:8080/api/v1/oauth/meta/start -H "Authorization: Bearer $TOK"
```

Open the returned `authorize_url`, approve, and let it redirect back.

**Expect:** the console **Community** tab shows your page with a green token dot
and a days-until-expiry count. Verify the stored credential:

```bash
psql "$DATABASE_URL" -c "SELECT p.profile_name,p.status,c.token_expires_at
  FROM social_profiles p JOIN api_credentials c ON c.profile_id=p.id;"
```

The token column is bytea ciphertext — you should not be able to read the token
itself, which is the point.

---

## Part G — Inbox and reply on real data

Comment on your Facebook page from a second account.

**Expect:** within seconds the comment appears in the console **Community**
inbox, left pane. Check the delivery ledger:

```bash
psql "$DATABASE_URL" -c "SELECT outcome,external_page_id,entries_stored,received_at
  FROM webhook_deliveries ORDER BY id DESC LIMIT 5;"
# accepted, your page id, 1
```

Select the comment, type a reply, Send.

**Expect:** the reply posts publicly on Facebook under that comment, and the
item leaves the unreplied list. A second attempt on the same comment would 409
— the reply is single-writer.

To exercise the phone path instead of the console, build and install the
Android client (`client-android/README.md`), sign in as the operator, and reply
from there. It is the same server call.

---

## Part H — Schedule a post with media

From the console **Compose** tab: pick the page, write text, attach an image,
set publish time ~2 minutes out, Schedule.

**Expect:** the post appears under "Scheduled & sent" as `pending`. Media
uploaded straight to storage — confirm the API never saw the bytes:

```bash
ls server/var/media/t/*/          # your uploaded object
psql "$DATABASE_URL" -c "SELECT state,actual_bytes FROM media_assets
  ORDER BY created_at DESC LIMIT 1;"     # uploaded, real byte count
```

Wait for the slot. The publisher polls every 30 s.

**Expect:** the queue row flips to `success` with an `external_post_id`, and the
post (with image) is live on your Facebook page. Confirm:

```bash
psql "$DATABASE_URL" -c "SELECT delivery_status,external_post_id,published_at
  FROM content_queue ORDER BY scheduled_publish_time DESC LIMIT 1;"
```

Cancel a still-pending post from the UI to confirm that path too.

---

## Teardown

```bash
# stop emulators
adb devices | tail -n +2 | awk '{print $1}' | xargs -I{} adb -s {} emu kill
# stop server + console + runner: Ctrl-C each

# optional: wipe the test tenant and admin
psql "$DATABASE_URL" -c "DELETE FROM tenants WHERE slug='acme';
  DELETE FROM platform_admins WHERE email='root@starling.ops';
  DELETE FROM execution_logs el
    WHERE NOT EXISTS (SELECT 1 FROM tenants t WHERE t.id=el.tenant_id);"
```

Media files under `LOCAL_STORAGE_DIR` for a deleted tenant are orphaned by the
cascade (object storage has no FK). The janitor only sweeps `pending` uploads,
so remove a test tenant's directory by hand:

```bash
rm -rf server/var/media/t/<tenant-id>/
```

---

## If something does not match

The runbook states an expectation at each step precisely so a mismatch is a
finding rather than a mystery. Cross-reference the failure table in
`docs/OPERATIONS.md` Part B, and check the server log — every rejection
(seat limit, bad signature, expired lease, unauthorised package) logs a
specific reason.
