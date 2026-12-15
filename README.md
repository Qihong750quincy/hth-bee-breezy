# BeeBreezy — Pi backend

Backend for **BeeBreezy**, a small air-purifier robot demo. One Python service
runs on the robot's Raspberry Pi, talks to the embedded serial module (owned by
another team), and connects the robot to the phone app through **Firestore** and
**Cloud Storage**. No Pub/Sub, no Cloud Run, no other server.

The service does five things:

1. Writes the robot's live state and history to Firestore.
2. Carries out the app's buttons — START, STOP, MANUAL_PURIFY — and four
   direction keys for manual driving.
3. Runs scheduled patrols in Toronto time.
4. When the robot enters PURIFY *on its own*, takes a photo, uploads it, and asks
   the AI for the cause — automatically.
5. Keeps working through network drops and reports when the robot or Pi goes
   offline.

Not in this repo: Arduino code and the serial link (embedded team), the AI model
itself (AI teammate), the app screens (app team). Each gets a fixed interface,
documented below.

---

## 1. What it does

```
 ┌──────────┐  serial   ┌───────────────────┐
 │ Arduino  │◀────────▶│ embedded serial    │   (owned by embedded team)
 │ + sensors│  $STAT    │ module (on the Pi) │
 └──────────┘  $CMD     └─────────┬─────────┘
                                   │ on_reading() / send_command()
                                   ▼
                        ┌──────────────────────┐
                        │   BeeBreezy service   │
                        │   (this repo, on Pi)  │
                        │  telemetry · commands  │
                        │  scheduler · heartbeat │
                        │  PURIFY → camera → AI  │
                        │  offline SQLite queue  │
                        └───────┬───────┬───────┘
                 Firestore write │       │ Storage upload
                                 ▼       ▼
                      ┌────────────┐  ┌───────────────┐
                      │ Firestore  │  │ Cloud Storage │
                      │ (Native)   │  │   (photos)    │
                      └─────┬──────┘  └───────┬───────┘
                            │ read / write    │ read (download URL)
                            ▼                 ▼
                        ┌────────────────────────┐
                        │   Phone app (Firebase)  │  (owned by app team)
                        └────────────────────────┘

        On PURIFY the Pi calls the AI hook itself:
          photo + reading → explain() → AI document (api, or fallback on failure)
```

### File tree

```
hth-bee-breezy/
├── backend/
│   ├── main.py            # entrypoint: wiring, logging, state restore, shutdown
│   ├── config.py          # env-var configuration + constants
│   ├── serial_iface.py    # wraps the real/fake serial module
│   ├── fake_serial.py     # hardware-free simulator (same interface)
│   ├── store.py           # Firestore writes + SQLite offline buffer (LocalQueue)
│   ├── telemetry.py       # readings → Firestore; events; PURIFY edge detector
│   ├── commands.py        # validate/order/expire/exactly-once + resume + drive
│   ├── scheduler.py       # DST-correct scheduled patrols
│   ├── camera.py          # OpenCV capture + sharpest-frame selection
│   ├── uploader.py        # Cloud Storage photo upload
│   ├── ai_hook.py         # explain() + fallback + AiRunner (PURIFY pipeline)
│   ├── heartbeat.py       # heartbeat + online/offline watchdog
│   ├── events.py          # validated event schema (events.log)
│   └── state.py           # thread-safe cross-thread shared state
├── tests/                 # pytest; Firestore mocked, clock injectable
├── scripts/acceptance.py  # black-box check against a running service + real Firestore
├── deploy/beebreezy.service
├── firestore.rules
├── storage.rules
├── requirements.txt
├── .env.example
├── .gitignore
└── README.md
```

---

## 2. GCP setup

A Google Cloud project with **Firestore (Native mode)** and **Cloud Storage**.

```bash
PROJECT_ID=your-gcp-project-id
BUCKET=${PROJECT_ID}-beebreezy
REGION=northamerica-northeast2     # Toronto

gcloud config set project "$PROJECT_ID"

# 1. Firestore in Native mode.
gcloud firestore databases create --location="$REGION" --type=firestore-native

# 2. Storage bucket for photos.
gcloud storage buckets create "gs://$BUCKET" --location="$REGION" \
  --uniform-bucket-level-access

# 3. Least-privilege service account for the Pi.
gcloud iam service-accounts create beebreezy-pi --display-name="BeeBreezy Pi"
SA="beebreezy-pi@${PROJECT_ID}.iam.gserviceaccount.com"

# Firestore read/write.
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:$SA" --role="roles/datastore.user"

# Create photos (write-only), scoped to the one bucket.
gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" \
  --member="serviceAccount:$SA" --role="roles/storage.objectCreator"

# 4. Key for the Pi (store it only on the Pi; never commit it).
gcloud iam service-accounts keys create service-account.json \
  --iam-account="$SA"
```

### Automatic cleanup (TTL + lifecycle)

`telemetry` docs carry `expire_at` 24 h ahead; `ai` docs carry `expire_at`
`PHOTO_RETENTION_DAYS` (default 7) ahead. Enable a Firestore TTL policy on each:

```bash
gcloud firestore fields ttls update expire_at --collection-group=telemetry --enable-ttl
gcloud firestore fields ttls update expire_at --collection-group=ai --enable-ttl
```

Delete the photos themselves with a Cloud Storage **lifecycle rule** (the Pi
never deletes from Storage in code):

```bash
cat > /tmp/lifecycle.json <<'JSON'
{ "rule": [
  { "action": { "type": "Delete" },
    "condition": { "age": 7, "matchesPrefix": ["robots/"] } }
] }
JSON
gcloud storage buckets update "gs://$BUCKET" --lifecycle-file=/tmp/lifecycle.json
```

(Photos live under `robots/*/photos/`; the `robots/` prefix matches them. Set
`age` to the same number as `PHOTO_RETENTION_DAYS`.)

Both deletions are **approximate**: Storage lifecycle runs once per day, and
Firestore TTL usually deletes within 24 h after `expire_at`. `events` and the
robot doc persist. Only `telemetry` and `ai` expire.

### Deploy the rules

```bash
firebase use "$PROJECT_ID"
firebase deploy --only firestore:rules,storage:rules
```

The Pi's **service account bypasses security rules** (server SDK), so it writes
freely; the rules only constrain the app: read `robots/**`; create `commands`
with an allowed `type`, `status: "pending"` and `created_at == request.time`;
create/update/delete valid `schedules`; read photos. Nothing else.

---

## 3. Run locally with the fake serial

No hardware required. The fake replaces only the serial link, so running the
full service still needs GCP credentials; the tests need neither.

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Edit .env: SERIAL_MODE=fake, your GCP_PROJECT_ID / STORAGE_BUCKET, and
# GOOGLE_APPLICATION_CREDENTIALS pointing at your downloaded key.

python -m backend.main
```

You'll see structured JSON logs; readings flow once per second, PURIFY episodes
happen occasionally, and documents appear in Firestore.

### Running the tests

```bash
pip install pytest        # or: pip install -r requirements.txt
python -m pytest -q
```

They cover: command validation/ordering/expiry/exactly-once and resume_state;
schedule firing (DST, no double-run, overlap, cancelled auto-stop, invalid docs);
PURIFY edge detection + 30 s debounce; AI timeout and each fallback rule; offline
queue flush ordering; robot online/offline detection.

### Optional: Firestore emulator

```bash
gcloud emulators firestore start --host-port=localhost:8080
export FIRESTORE_EMULATOR_HOST=localhost:8080
python -m backend.main
```

---

## 4. Raspberry Pi setup

Target: **Raspberry Pi OS 64-bit** on a Pi 4B (2 GB). `opencv-python-headless`
has prebuilt aarch64 wheels, so nothing compiles.

```bash
sudo apt update && sudo apt install -y python3-venv python3-pip libatlas-base-dev

# Copy this repo to /home/pi/beebreezy, then:
cd /home/pi/beebreezy
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env     # edit for the Pi: SERIAL_MODE, CAMERA_INDEX, paths, key
```

### systemd service

```bash
sudo cp deploy/beebreezy.service /etc/systemd/system/beebreezy.service
sudo systemctl daemon-reload
sudo systemctl enable --now beebreezy
```

### Viewing logs

```bash
journalctl -u beebreezy -f
journalctl -u beebreezy -o cat | jq 'select(.level=="WARNING")'   # JSON per line
```

### Acceptance check

The unit tests prove the logic with mocks; they never touch a real Firestore.
`scripts/acceptance.py` does the opposite: with the service **running**, it reads
the real Firestore the Pi is writing to and asserts the end-to-end result, then
prints `PASS`/`FAIL` and exits 0/1 — so it also works in CI. It needs
`google-cloud-firestore` and `GOOGLE_APPLICATION_CREDENTIALS`, same as the service.

```bash
python scripts/acceptance.py            # read-only: robot doc live + telemetry fresh
python scripts/acceptance.py --command  # also write STOP then START, verify both reach "done"
```

It checks three things: the robot doc was updated in the last few seconds (main
loop alive + Firestore writes), the newest telemetry doc is fresh (sensor →
upload path), and — with `--command` — a command it writes is marked `done`
within the timeout (command listen → execute → write-back). Flags:
`--project`, `--robot-id`, `--freshness`, `--telemetry-freshness`, `--timeout`.

---

## 5. Data contract for the app team

All data lives under `robots/{robot_id}` (demo id: `bee-01`). Pi-written
timestamps are UTC. The app sets `created_at` on commands with
`serverTimestamp()`.

| Path | Holds | Written by |
|------|-------|------------|
| `robots/{id}` | latest reading, state, online flags, resume_state | Pi (every reading; heartbeat every 5 s) |
| `robots/{id}/telemetry/{auto}` | one history point, `expire_at = now+24h` | Pi (every 5 s) |
| `robots/{id}/events/{auto}` | state changes, bumps, gaps, online changes, schedule runs | Pi (on change) |
| `robots/{id}/ai/{event_id}` | AI result for one PURIFY | Pi (once per PURIFY) |
| `robots/{id}/commands/{auto}` | a button press + its outcome | app creates; Pi updates status |
| `robots/{id}/schedules/{auto}` | a scheduled patrol | app; Pi writes `last_run_date` |

### Robot document (flat)

```json
{
  "state": "PATROL", "seq": 1042,
  "aq_in": 212, "aq_out": 180, "temp_c": 22.1, "hum_pct": 45, "bump": false,
  "robot_online": true,
  "pi_online": true, "pi_last_seen": "2026-12-15T16:40:00Z",
  "resume_state": "PATROL", "manual_purify": false,
  "updated_at": "2026-12-15T16:40:02Z"
}
```

Reading fields are written flat (not nested); **extra reading fields pass through
unchanged**. `robot_online` is false when no reading has arrived for ~3 s;
`pi_last_seen`/`pi_online` are the Pi process heartbeat (every 5 s — the app
should treat >15 s without an update as the Pi being offline).

### Telemetry document

```json
{ "seq": 1040, "state": "PATROL", "aq_in": 210, "aq_out": 179,
  "temp_c": 22.1, "hum_pct": 45, "bump": false,
  "created_at": "<ts>", "expire_at": "<ts + 24h>" }
```

### Event document

Every event is `{ "type": str, "detail": {...}, "created_at": <ts> }`. The
`detail` keys are fixed per type and all required (`error` is a short one-line
message, no stack trace):

| type | detail |
|------|--------|
| `state_change` | `{ from, to, seq }` |
| `bump` | `{ state, seq }` |
| `reading_gap` | `{ expected_seq, got_seq, missing }` |
| `robot_offline` | `{ last_seq }` (`last_seq` may be `null`) |
| `robot_online` | `{ offline_seconds }` |
| `manual_drive_timeout` | `{ last_direction }` |
| `schedule_started` | `{ schedule_id, planned_time, duration_min }` |
| `schedule_finished` | `{ schedule_id, ran_min }` |
| `schedule_invalid` | `{ schedule_id, error }` |
| `camera_error` | `{ event_id, error }` |
| `upload_error` | `{ event_id, error }` |

`state_change`/`bump` state values are `PATROL`, `SEEK`, `PURIFY`, `STOP`,
`MANUAL`. `reading_gap` fires only when `got_seq > expected_seq`; a lower seq
(embedded restarted) is not a gap. Examples:

```json
{ "type": "state_change", "detail": { "from": "PATROL", "to": "SEEK", "seq": 1042 } }
{ "type": "reading_gap",  "detail": { "expected_seq": 1042, "got_seq": 1044, "missing": 2 } }
```

### Commands — written by the app

Create with `{ "type": "STOP", "status": "pending", "created_at": <serverTimestamp> }`.

| type | params | what the robot does | call to embedded |
|------|--------|---------------------|------------------|
| `START` | — | resumes what it was doing before the last STOP / MANUAL_PURIFY / manual drive | `send_command(resume_state)` (fan=100 if PURIFY) |
| `STOP` | — | stops moving, fan off | `send_command("STOP")` |
| `MANUAL_PURIFY` | — | stops moving, runs the fan at 100% | `send_command("PURIFY", fan=100)` |
| `MANUAL_DRIVE` | `direction` | drives in one direction at a fixed speed while held | `send_command("MANUAL", left=…, right=…)` |

Direction keys carry `params.direction`, mapped to fixed wheel speeds from
`MANUAL_SPEED` (50) and `MANUAL_TURN_SPEED` (40); the fan is off while driving:

| direction | left | right |
|-----------|------|-------|
| `FORWARD` | 50 | 50 |
| `BACKWARD` | -50 | -50 |
| `LEFT` | -40 | 40 |
| `RIGHT` | 40 | -40 |

The Pi writes back in place: `{ "status": "done", "message": "...", "processed_at": "<ts>" }`.

- `status` ∈ `done` | `rejected` | `expired` | `failed`.
- Applied in `created_at` order. Older than the last applied one → `expired`; so
  is one older than **10 s**, or older than **1 s for MANUAL_DRIVE**. Unknown
  type, bad params, or an unknown `direction` → `rejected`. Device didn't confirm
  after one retry → `failed`.
- **STOP is a safety command**: it never expires by age (a late STOP still
  stops the robot), though a strictly newer command still supersedes it — so a
  fresh START is not undone by a stale STOP. Hardware braking stays on the
  Arduino regardless.
- Exactly-once: each doc is claimed (`pending`→`processing`) in a transaction
  before it runs, so it's never applied twice — even across a Pi restart.

**Hold to drive.** While a direction key is held, the app should write a new
`MANUAL_DRIVE` every 500 ms. If the Pi sees no new `MANUAL_DRIVE` for **1 s**, it
sends STOP and logs `manual_drive_timeout` — so releasing the key stops the
robot. A `MANUAL_DRIVE` older than 1 s is `expired`, so a delayed tap never
moves the robot. Commands travel through Firestore, so expect 0.2–1 s of delay;
the Arduino's own obstacle braking stays active throughout.

**resume_state** (how START works): just before a STOP, MANUAL_PURIFY, or the
*first* MANUAL_DRIVE, the Pi saves the current state as `resume_state` — but only
if it's the robot's own behaviour (`PATROL`/`SEEK`, or `PURIFY` *not* started
manually). If the robot is already stopped, in manual purify, or being driven,
`resume_state` keeps its earlier value. Stored on the robot doc, it survives a
restart; first boot defaults to `PATROL`.

### Schedules — written by the app

```json
{ "enabled": true, "days": ["MON","WED","FRI"], "time": "10:00",
  "duration_min": 20, "last_run_date": "2026-12-14" }
```

- `days` ∈ `MON..SUN`; `time` 24 h `"HH:MM"` **America/Toronto**; `duration_min`
  1–240. The Pi maintains `last_run_date` — don't overwrite it from the app.
- At `time` the Pi issues START; after `duration_min`, STOP (skipped if a person
  sent a command in between). Fires at most once per local day; a run missed
  because the Pi was off is skipped, not made up. If two overlap, the later start
  wins and the earlier one's STOP is cancelled. Invalid docs are ignored and
  logged as `schedule_invalid`.

### AI document (`event_id = purify-<unix_ts>`)

**AI docs and photos exist only for *autonomous* PURIFY.** A PURIFY started by
MANUAL_PURIFY produces no photo, no AI doc. They also **disappear after
`PHOTO_RETENTION_DAYS` days** (default 7) via the Storage lifecycle rule and the
`ai.expire_at` TTL.

```json
{ "cause": "Possible mist or steam, such as a humidifier or kettle",
  "label": "steam", "confidence": 0.3, "source": "fallback",
  "sharpness": 184.2, "blurry": false,
  "storage_path": "robots/bee-01/photos/1734273072.jpg",
  "reading": { "...": "readings at the moment of PURIFY" },
  "created_at": "<ts>", "expire_at": "<ts + PHOTO_RETENTION_DAYS>" }
```

- `source` is `"api"` (model answered) or `"fallback"` (rule-based).
- `sharpness` is the chosen frame's variance-of-Laplacian; `blurry` is true when
  it's below `MIN_SHARPNESS` (default 100). A blurry photo still gets an
  explanation, but `confidence` is capped at 0.5 so the app can show a warning.
- `storage_path` is a **Storage path, not a URL** (null if the photo failed).
  Load it with the Firebase Storage SDK:

  ```js
  import { getStorage, ref, getDownloadURL } from "firebase/storage";
  const url = await getDownloadURL(ref(getStorage(), ai.storage_path));
  ```

Photos live at `robots/{id}/photos/{unix_ts}.jpg`.

---

## 6. Contract for the embedded team

This service depends only on a Python module on the Pi exposing:

```python
on_reading(callback)                                   # callback(reading: dict), >= 1/s
send_command(mode, fan=0, left=0, right=0) -> bool     # True once the Arduino confirms
```

- `mode` ∈ `PATROL`, `SEEK`, `PURIFY`, `STOP`, `MANUAL`. `fan` 0–100, used only
  with `PURIFY`. `left`/`right` are wheel speeds −100..100 (negative = reverse),
  used only with `MANUAL`; the Arduino holds them until the next command and
  still brakes on its own for obstacles.
- A `reading` has at least: `seq` (int), `state`
  (`PATROL`/`SEEK`/`PURIFY`/`STOP`/`MANUAL`), `aq_in`, `aq_out` (raw, no unit),
  `temp_c` (°C), `hum_pct` (%), `bump` (bool). Extra fields pass through to
  Firestore unchanged.

Select the real module with `SERIAL_MODE=real` and `REAL_SERIAL_MODULE=<import
path>`; `fake_serial.py` is a drop-in reference. Braking and safety stay on the
Arduino.

---

## 7. Contract for the AI teammate

Implement one function (`ai_hook.py`):

```python
def explain(image_path: str | None, reading: dict) -> dict:
    """Return {"cause": str, "label": str, "confidence": float}. May raise."""
```

- `label` ∈ `smoke`, `steam`, `cooking`, `unknown`; `confidence` 0–1; `cause` is
  one short plain-English sentence.
- Wire it in via `AiRunner(..., explain_fn=your_explain)` or by replacing
  `ai_hook.explain`. The shipped stub raises `NotImplementedError`, so the
  fallback is used until the real model lands.
- **Timeout: 4 s.** On timeout, exception, or a malformed result, the service
  uses the fallback and tags the AI doc `source="fallback"` (else `"api"`).
- Fallback rules (reading vs the previous-60 s average; first match wins;
  `confidence = 0.3`): humidity up ≥ 10 points → *steam*; temperature up ≥ 2 °C →
  *smoke*; else *unknown*.
- Called only for **autonomous** PURIFY, at most once per episode and no more
  often than every 30 s, so `explain` can be moderately expensive. `image_path`
  is `None` if the photo failed. The `reading` dict also carries
  `image_sharpness` (the chosen frame's sharpness, or `None`).

---

## 8. Troubleshooting

**No internet / Firestore writes failing.** Expected and handled: writes buffer
to the SQLite queue (`QUEUE_DB`, ~10 min cap) and replay in order when the link
returns (`Firestore connectivity lost/restored` in the logs). Readings and
commands keep working. Past ~10 min the oldest buffered writes are dropped.

**Camera not found.** `CameraError: Camera index N could not be opened`. Check
`CAMERA_INDEX` (`ls /dev/video*`), and that the user is in the `video` group
(`sudo usermod -aG video pi`, then re-login). A camera failure only skips the
photo (`camera_error` event); the AI doc is still written with a fallback.

**Serial / embedded module not found.** `ModuleNotFoundError` for the real module
means `REAL_SERIAL_MODULE` isn't importable from the service venv. Install the
embedded package into `.venv`, or set `SERIAL_MODE=fake`.

**Permission errors (GCP).** `403 PERMISSION_DENIED` → the service account is
missing a role (see §2) or `GOOGLE_APPLICATION_CREDENTIALS` is wrong/absent. For
Storage `403` on upload, confirm the bucket name and the `objectCreator` binding.

**Serial device permissions.** `/dev/ttyUSB0` permission denied → add the user to
`dialout` (`sudo usermod -aG dialout pi`).

**Schedules fire at the wrong time.** Ensure the Pi's clock/NTP is correct;
scheduling uses `TIMEZONE` (default `America/Toronto`) via `zoneinfo`, but a wrong
UTC clock still skews firing.

**Robot keeps stopping during manual drive.** The app must keep writing a
`MANUAL_DRIVE` every ~500 ms while a key is held; after 1 s of silence the Pi
auto-stops (`manual_drive_timeout`). Check the app's write cadence and the
Firestore round-trip latency.

---

## Assumptions

- Code lives in a `backend/` **package** (the design doc's flat module list) so
  `python -m backend.main` and test imports work cleanly.
- The Pi uses the server SDK via a service account, which bypasses security
  rules — so the rules only constrain the app, and the Pi writing command status
  / schedule `last_run_date` / `resume_state` is allowed despite `allow write:
  if false` for clients.
- Pi-written timestamps are **client-side UTC**, not `SERVER_TIMESTAMP`, so
  offline-buffered writes replay with their original time.
- "At most one AI run per PURIFY episode" = edge-detection into PURIFY plus a
  30 s debounce; a *manual* PURIFY is skipped without consuming the debounce.
- `MANUAL_PURIFY` always runs the fan at 100% (per the design doc); any
  `params.fan` is ignored.
- `MANUAL_DRIVE` resolves `direction` to fixed wheel speeds from `MANUAL_SPEED` /
  `MANUAL_TURN_SPEED`; the auto-stop watchdog runs in `CommandProcessor` and is
  unit-tested through an injectable clock.
- Blurry handling: the sharpest of 5 frames is kept; below `MIN_SHARPNESS` the
  photo is flagged `blurry` and confidence capped at 0.5 (the fallback's 0.3 is
  already below the cap).
- Photo/AI retention is enforced outside Python (Storage lifecycle + Firestore
  TTL on `ai.expire_at`); both are approximate.
- Offline cap "~10 min" is enforced by age (600 s) and a row cap (disk safety
  net); on overflow the newest writes are kept.
- Telemetry/event ids are generated on the Pi (timestamp + random suffix) so
  replaying a buffered write is idempotent; the AI `event_id` is
  `purify-{unix_ts}`, sharing the photo's timestamp.

## Open questions

**Embedded team**
- Is `send_command` blocking until confirmed, and its typical latency/timeout?
  (Manual drive relies on a quick confirm every ~500 ms.)
- Guaranteed monotonic `seq`, and does it reset on Arduino reboot? (A lower seq
  is treated as a restart, not a gap.)
- `MANUAL` holds `left`/`right` until the next command — confirmed? Any max safe
  continuous drive time before the Arduino should time out on its own?

**AI teammate**
- Expected p95 latency of `explain`? Are the 4 s timeout and 30 s/episode cap
  workable?
- Is `MIN_SHARPNESS = 100` a sensible blur threshold for this camera, or should
  the model judge blur itself from `image_sharpness`?
- Should `cooking` have its own fallback heuristic, or stay model-only?

**App team**
- Confirm the app sets `created_at` with `serverTimestamp()` (ordering, staleness
  and the `created_at == request.time` rule depend on it).
- Confirm the hold-to-drive cadence (new `MANUAL_DRIVE` every ~500 ms); the 1 s
  auto-stop assumes it.
- One `robot_id` for the demo, or should config support multiple robots?
