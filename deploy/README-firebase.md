# Deploying MajiLinda to Firebase

```
Residents' phones ──(Africa's Talking)──┐
                                         ▼
Browser ──▶ Firebase Hosting  https://<project>.web.app
              ├─ /              dashboard            (static, CDN)
              ├─ /simulator     phone simulator page (static, demo mode only)
              ├─ /api/**   ──▶ Cloud Run "majilinda-api" ──▶ Cloud Firestore
              └─ /sim/**   ──▶ Cloud Run "majilinda-sim" (demo mode only)
Cloud Scheduler ──every 5 min──▶ /api/tasks/run   (leak analysis + SMS retries)
Secret Manager  ──▶ operator token, task token, callback secret, AT API key
```

## What changes in the cloud

| Locally | On Firebase |
|---|---|
| SQLite file `majilinda.db` | Cloud Firestore (`MAJILINDA_STORE=firestore`) |
| Background thread analyses leaks every 10 min | Cloud Scheduler calls `POST /api/tasks/run` every 5 min |
| SMS sender thread | SMS are sent *before* each response returns (`MAJILINDA_SMS_SEND_MODE=inline`), because Cloud Run gives a container CPU only while it is handling a request |
| Tokens printed at start-up | Tokens stored in Secret Manager |

The code is the same in both places: `db.connect()` chooses the backend. The Firestore
backend needs **no composite indexes**, because every query filters on a single field.
Outgoing SMS are *claimed* inside a Firestore transaction, so several Cloud Run instances
never send the same SMS twice.

## One-time setup

1. **Firebase project.** At https://console.firebase.google.com, create a project
   (for example `majilinda-demo`) and upgrade it to the **Blaze** plan. Cloud Run,
   Cloud Scheduler, and calls out to Africa's Talking all require Blaze.
   *Set a budget alert* under Google Cloud console → Billing → Budgets.
2. **Install the Google Cloud CLI** from https://cloud.google.com/sdk/docs/install,
   then run:
   ```powershell
   gcloud auth login
   gcloud config set project majilinda-demo
   ```
3. **Firebase CLI** (already installed on this machine):
   ```powershell
   firebase login
   ```

## Deploy

From the project folder:

```powershell
# Demo / pitch: virtual phones, no real SMS, demo data loaded
powershell -ExecutionPolicy Bypass -File deploy\deploy.ps1 -ProjectId majilinda-demo -SeedDemo
```

The first run takes about 5–10 minutes (enabling APIs and building the container). The
script prints the dashboard URL, the simulator URL, the operator token, and the three
Africa's Talking callback URLs. Re-running it is safe: secrets and resources are reused,
and only the code is rebuilt.

Options:

| Parameter | Default | Meaning |
|---|---|---|
| `-ProjectId` | (required) | Firebase / Google Cloud project id |
| `-Region` | `europe-west1` | Cloud Run, Firestore, and Scheduler region. `africa-south1` (Johannesburg) is closer to Mombasa. Check that it is offered for Firestore and Hosting→Cloud Run rewrites in your console before switching, and choose it on the **first** deploy, because a Firestore location cannot be changed later. |
| `-Mode` | `simulator` | `simulator` = mock Africa's Talking (safe for demos). `live` = real Africa's Talking API. |
| `-AtUsername`, `-AtApiKey` | | Africa's Talking credentials (live mode). The key is stored in Secret Manager. |
| `-AtSandbox` | off | Use the AT sandbox API (`username sandbox`) |
| `-AtSenderId` | | Your shortcode or alphanumeric sender ID |
| `-SeedDemo` | off | Load the Changamwe demo network and data (simulator mode only) |
| `-Schedule` | `*/5 * * * *` | How often leak analysis and SMS retries run (Nairobi time) |

### Going live with Africa's Talking

```powershell
# 1. Sandbox first: test with AT's own simulator at simulator.africastalking.com
powershell -ExecutionPolicy Bypass -File deploy\deploy.ps1 -ProjectId majilinda-prod -Mode live `
    -AtUsername sandbox -AtApiKey "atsk_..." -AtSandbox

# 2. Production (live username, purchased shortcode / USSD code)
powershell -ExecutionPolicy Bypass -File deploy\deploy.ps1 -ProjectId majilinda-prod -Mode live `
    -AtUsername mowasco -AtApiKey "atsk_..." -AtSenderId 22384 -Shortcode 22384 -UssdCode "*384*4242#"
```

Then paste the three callback URLs printed by the script into the Africa's Talking
dashboard: SMS shortcode callback, SMS delivery reports, and USSD service code.

Live mode **deletes the simulator service** and disables demo seeding. Otherwise, the
simulator's operator buttons could trigger real alert SMS to real subscribers.
Use a separate Firebase project for demos.

## Local testing against Firestore (no cloud account needed)

```powershell
python -m venv .venv; .venv\Scripts\pip install -r requirements.txt
firebase emulators:start --only firestore --project demo-majilinda     # terminal 1

# terminal 2
$env:FIRESTORE_EMULATOR_HOST="127.0.0.1:8085"; $env:GOOGLE_CLOUD_PROJECT="demo-majilinda"
.venv\Scripts\python -m unittest tests.test_firestore                  # 8 Firestore tests
$env:MAJILINDA_STORE="firestore"; $env:MAJILINDA_ALLOW_DEMO_SEED="1"
.venv\Scripts\python -m majilinda.demo --reset
.venv\Scripts\python -m majilinda
```

## Operating it

- **Logs:** Google Cloud console → Cloud Run → majilinda-api → Logs.
- **Data:** Firebase console → Firestore. Subscriber phone numbers are stored there;
  the security rules deny all browser access, and only the Cloud Run service account
  can read them.
- **SMS delivery:** `GET /api/outbox` with the `X-Admin-Token` header.
- **Rotate a secret:** `gcloud secrets versions add majilinda-admin-token --data-file=-`,
  then redeploy (or run `gcloud run services update majilinda-api --region <region>`).
- **Cost:** at pilot scale (a few sensors, hundreds of subscribers) Cloud Run, Firestore
  and Scheduler usage is small and mostly within Google's free quotas. Check current
  pricing and keep the budget alert. To keep Firestore reads low, pressure baselines are
  cached for 24 h and night-flow results for 6 h. SMS are billed by Africa's Talking.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `gcloud builds submit` fails with a permission error | In new projects Cloud Build runs as the Compute Engine default service account. Grant it *Cloud Build Service Account* and *Artifact Registry Writer* in IAM, then re-run. |
| `Assertion failed: resolving hosting target of a site with no site name`, or a 401 from firebasehosting.googleapis.com | The Firebase CLI login expired: run `firebase login --reauth`, then re-run the script with `-SkipBuild`. If it persists, open the Firebase console → Hosting → *Get started* once. |
| Hosting site name already taken | Site names are global. Re-run with `-SiteId <another-name>`. |
| `firebase deploy` says the Cloud Run service was not found | Check that `-Region` matches the region in `firebase.json` (the script rewrites it), and that the API deploy step succeeded. |
| Dashboard loads but shows no data | Run with `-SeedDemo`, or connect sensors. Check that `/api/health` returns `"store": "firestore"`. |
| AT callbacks return 403 | The `?secret=` in the callback URL must match the `majilinda-callback-secret` secret. |
| Scheduler job shows 401 | The task token secret changed. Re-run the deploy script so the job headers are updated. |
