# MajiLinda 💧

**MajiLinda** (Kiswahili: *maji* = water, *linda* = protect, roughly "guard the water")
is a low-cost water-quality and leak-watch system for MOWASCO and the communities of
**Changamwe and Jomvu, Mombasa**. It targets Challenge 2 (Urban Water Resilience and
Sewage Pollution Control).

## What problem it addresses

In Changamwe and Jomvu, piped supply is intermittent. When pipes go empty, the pressure
drops and they can draw in sewage and groundwater through leaks. Residents then
receive dirty water or no water at all, and buy from vendors at high prices.
MajiLinda connects the three signals that are usually kept apart:

| Signal | Source | Cost |
|---|---|---|
| **Pipe pressure and DMA inflow** | ESP32 + 2G sensor nodes (about US$60–90 each) | low |
| **Water quality** (turbidity, TDS/salinity, pH; chlorine and E. coli via field kits) | Sensor nodes, plus kiosk operators sending `PIMA …` SMS from DPD/H₂S test kits | very low |
| **Community reports** (no water, dirty water, leaks, vendor prices) | SMS and USSD in Kiswahili or English, usable on any feature phone | free to the user* |

\*If the SMS shortcode or USSD code is zero-rated through Africa's Talking.

## What it does

- **Leak localization from a handful of sensors.** A burst causes the largest pressure
  drop near the leak. MajiLinda searches every pipe in 10 m steps and fits a decay model
  to the drops seen at the sensors. In the demo, with 8 sensors on a network of about
  12 km, it picks the correct pipe and places the burst within about 60 m.
- **Telling rationing from bursts.** If pressure falls everywhere at once, MajiLinda
  treats it as a supply interruption, not a leak. Subscribers get an SMS when water
  stops and when it returns ("Yakirudi, yaache yatiririke kidogo na chemsha…": when it
  returns, let it run a little and boil it).
- **Minimum night flow (2–4 am) per DMA.** This estimates how many m³ per day are lost
  and raises an alert when leakage rises against the previous nights.
- **Water-quality rules** based on KS EAS 12 and WHO limits. If the water is cloudy
  *and* has no chlorine, MajiLinda flags likely sewage intrusion. High TDS flags
  seawater intrusion into boreholes, which happens in Jomvu and Miritini.
- **Community alerts.** People subscribe with `JIUNGE <eneo>` ("join <area>"). When
  water becomes unsafe, everyone subscribed in that ward gets an SMS telling them to
  boil it. When 3 or more different people report dirty water in 24 hours, an alert
  goes out even before a lab confirms it.
- **Vendor price tracking.** `BEI 50 Jomvu` records that a 20 L jerrycan costs KES 50.
  This turns the hidden cost of outages into evidence for advocacy.
- **Bilingual dashboard** (Kiswahili/English) that loads in under 20 KB with no
  external libraries. It works on a slow connection and offers a table view.
- **Privacy:** reporters' phone numbers are stored only as salted hashes and masked
  strings. Full numbers are kept only for people who chose to subscribe.

## Why Python (and C++ on the sensor)

- **Server: Python 3 standard library only.** There is nothing to install, so it runs
  on a Raspberry Pi, an old office PC, or a cheap VPS. It is easy for local developers
  and university partners to maintain, and Python is strong for later analytics work.
  Storage is SQLite, a single file that can be backed up with a copy.
- **Sensor node: Arduino C++ on ESP32.** Microcontrollers need C++. The node uses deep
  sleep, a 24-hour offline buffer, and a compact text upload of about 25 bytes per
  reading over 2G.

## Quick start

```bash
python -m majilinda.demo --reset     # builds a demo network, 7 days of data, a burst near Chaani school
python -m majilinda                  # http://localhost:8080  (prints an operator token)
python -m majilinda.simulator --admin-token demo   # phones + mock Africa's Talking: http://localhost:8090
python -m unittest discover -s tests # 34 tests (+8 Firestore tests with the emulator)
```

Environment variables: `MAJILINDA_DB`, `MAJILINDA_PORT`, `MAJILINDA_ADMIN_TOKEN`,
`MAJILINDA_CALLBACK_SECRET`, `AT_USERNAME`, `AT_API_KEY`, `AT_SENDER_ID`, `AT_SANDBOX`,
`AT_API_BASE`, `MAJILINDA_SMS_MAX_ATTEMPTS`.
Without Africa's Talking keys, outgoing SMS are printed to the console and saved in the
`outbox` table.

## Deploying to Firebase

MajiLinda runs on Firebase as **Hosting (dashboard) + Cloud Run (Python API) + Cloud
Firestore + Cloud Scheduler**. A single PowerShell script deploys everything:

```powershell
powershell -ExecutionPolicy Bypass -File deploy\deploy.ps1 -ProjectId <your-project> -SeedDemo
```

See [deploy/README-firebase.md](deploy/README-firebase.md) for prerequisites (Blaze
plan, gcloud CLI), going live with Africa's Talking, costs and troubleshooting. Storage
is selected with `MAJILINDA_STORE`: `sqlite` (the default; no dependencies) or
`firestore` (`pip install -r requirements.txt`).

## SMS commands (send to the shortcode)

| Kiswahili | English | Meaning |
|---|---|---|
| `HAKUNA MAJI Chaani` | `NO WATER Chaani` | report no supply |
| `MAJI MACHAFU Kipevu` | `DIRTY Kipevu` | report dirty water |
| `BOMBA LINAVUJA Jomvu karibu na shule` | `LEAK Jomvu near school` | report a leak |
| `MAJI YAMERUDI Chaani` | `WATER BACK Chaani` | supply restored |
| `BEI 50 Jomvu` | `PRICE 50 Jomvu` | vendor price per 20 L |
| `HALI Miritini` | `STATUS Miritini` | get the area status |
| `JIUNGE Chaani` / `ACHA Chaani` | `JOIN` / `STOP` | subscribe to or leave alerts |
| `PIMA Chaani CL 0.1 TURB 8 PH 7` | `TEST …` | field test (registered testers only) |

USSD (`/api/ussd`) gives the same options as a menu: choose language → report or check
status → choose ward. Reply `0` to go back. Every screen stays within 182 characters.

## Africa's Talking integration

MajiLinda uses [Africa's Talking](https://africastalking.com) (AT) for SMS and USSD on
Safaricom, Airtel and Telkom. The code is in `majilinda/africastalking.py`, using the
standard library only.

| Direction | Endpoint | What happens |
|---|---|---|
| AT → MajiLinda | `POST /api/sms` | Incoming SMS (`from, to, text, date, id, linkId, networkCode`). The reply is queued and sent through the AT API, not in the HTTP response. |
| AT → MajiLinda | `POST /api/ussd` | USSD step (`sessionId, serviceCode, phoneNumber, text`). Responds `CON …` or `END …` as `text/plain`. |
| AT → MajiLinda | `POST /api/sms/delivery` | Delivery report (`id, status, failureReason…`). Updates the outbox row. |
| MajiLinda → AT | `POST /version1/messaging` | Outgoing SMS, run by a background sender thread so callbacks return immediately. |

Sending behavior:
- **Batching:** an alert to a whole ward goes out as one API call per language, up to
  100 recipients per call.
- **Per-recipient status:** each recipient's `statusCode`, `messageId` and cost is stored.
- **Retries:** invalid numbers, blacklisted numbers and DND rejections (402/403/404/406/409)
  are failed immediately. Temporary errors (network, 405 insufficient balance, 5xx) are
  retried with back-off, up to `MAJILINDA_SMS_MAX_ATTEMPTS`.
- **Phone formats:** `07…`, `2547…` and `+2547…` are all normalized to E.164 (`+2547…`).
- **USSD subscriptions:** subscribing over USSD also sends an SMS confirmation, because
  USSD screens disappear when the session ends.
- **Monitoring:** operators can see delivery status at `GET /api/outbox`.

### Simulator (no account, airtime or public URL needed)

```bash
python -m majilinda.simulator --admin-token demo
```

This starts MajiLinda on :8080 with fresh demo data (`majilinda_sim.db`) and opens the
simulator at **http://localhost:8090**:
- **Three virtual phones** (Safaricom, Airtel, Telkom) send SMS to shortcode `22384` and
  dial `*384*4242#`. The simulator posts to MajiLinda's callbacks with exactly the fields
  AT uses.
- **A mock AT API** (`/version1/messaging`) checks `apiKey` and `username`, returns AT's
  JSON format, puts the SMS on the phone, then posts a delivery report back. If a phone is
  switched off (⏻), the report says `Failed / AbsentSubscriber`.
- **Operator buttons** (contamination, salty borehole, all-clear, leak analysis) trigger
  real alerts so you can watch them reach subscribers.
- **A traffic log** shows every raw request and response.

To point the simulator at a MajiLinda server you start yourself:
`AT_API_BASE=http://localhost:8090 AT_USERNAME=sandbox AT_API_KEY=atsk_simulator python -m majilinda`
then `python -m majilinda.simulator --majilinda-url http://localhost:8080 --admin-token <token>`.

### Going live with Africa's Talking

1. Create an AT account. In the **sandbox** app (username `sandbox`), generate an API key.
2. Expose MajiLinda over HTTPS, for example `ngrok http 8080` during development, and set
   `MAJILINDA_CALLBACK_SECRET` to a random string.
3. In the AT dashboard, set these callback URLs:
   - SMS → Shortcode callback: `https://<host>/api/sms?secret=<secret>`
   - SMS → Delivery reports: `https://<host>/api/sms/delivery?secret=<secret>`
   - USSD → service code callback: `https://<host>/api/ussd?secret=<secret>`
4. Run with `AT_USERNAME=sandbox AT_API_KEY=… AT_SANDBOX=1 AT_SENDER_ID=<shortcode>`, then
   test with AT's own simulator at simulator.africastalking.com.
5. For production, set `AT_SANDBOX=0` and use your live username and key. You will also
   need a dedicated or shared shortcode and USSD code from AT, and ideally zero-rating so
   residents pay nothing.

## API

| Method | Path | Who |
|---|---|---|
| GET | `/`, `/api/summary`, `/api/network?dma=`, `/api/nightflow?dma=` | public (transparency) |
| POST | `/api/readings` (JSON, batch, or compact text) | device, `X-Device-Key` |
| POST | `/api/sms`, `/api/sms/delivery`, `/api/ussd` | Africa's Talking callbacks (`?secret=`) |
| POST | `/api/analyze`, `/api/samples`, `/api/testers`, `/api/alerts/<id>/resolve`; GET `/api/reports`, `/api/outbox` | operator, `X-Admin-Token` |

Compact device upload, one line per reading time (`0` = now):

```
1764240000 p=2.31 turb=0.8 tds=410 ph=7.12
0 bat=3.95
```

## Project layout

```
majilinda/
  config.py    wards, thresholds, tuning
  quality.py   water-quality assessment (pure)
  leaks.py     leak classification, localisation, burst time-of-arrival, night flow (pure)
  sms.py       Kiswahili/English SMS parser and replies (pure)
  africastalking.py  AT client, callback parsing, status codes, phone normalisation
  db.py        storage factory (MAJILINDA_STORE=sqlite|firestore)
  store_sqlite.py / store_firestore.py   the two storage backends (same interface)
  service.py   ingestion, alerts, SMS/USSD flows, outbox sending, analysis
  server.py    HTTP server + SMS sender + background analysis threads
  simulator.py phone simulator + mock Africa's Talking API
  demo.py      realistic Changamwe-Chaani demo network
  static/index.html      dashboard
  static/simulator.html  phone simulator UI
firmware/majilinda_node/majilinda_node.ino   ESP32 + SIM800L node
tests/test_majilinda.py, tests/test_africastalking.py, tests/test_firestore.py
deploy/deploy.ps1, deploy/README-firebase.md   Firebase deployment
Dockerfile, firebase.json, firestore.rules, requirements.txt
```

## Sensor node bill of materials (approximate, check local prices)

ESP32 dev board (~$5), SIM800L 2G module (~$4), 0–10 bar pressure transducer (~$10),
solar panel, 18650 battery and charger (~$15), IP65 enclosure and fittings (~$10–15).
A quality node adds a turbidity sensor (~$9), a TDS sensor (~$10), and optionally pH
(~$30). Free chlorine is measured by kiosk operators with DPD kits, because reliable
chlorine sensors cost hundreds of dollars.

## Known limitations and next steps

- **Untested on hardware:** the firmware has not been compiled
  or flashed on an ESP32. Sensor calibration constants must be set on site.
- **Pressure model:** the localization uses a simple decay model, not a full hydraulic
  model. Once MOWASCO pipe data is available, it can be replaced with an EPANET
  sensitivity matrix. Accuracy depends on sensor density and on how accurate the pipe
  lengths are.
- **Burst timing:** `leaks.toa_locate` (metre-level burst location) needs time-synced
  high-rate sampling, for example GPS PPS. The library function exists, but the
  firmware does not do this yet.
- **Not built yet:** follow-on modules for fecal sludge and sanitation-facility
  maintenance could reuse the same SMS, alert, and ward infrastructure.
