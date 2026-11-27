"""MajiLinda configuration. Everything can be overridden with environment variables."""
import os
import secrets

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DB_PATH = os.environ.get("MAJILINDA_DB", os.path.join(BASE_DIR, "majilinda.db"))
HOST = os.environ.get("MAJILINDA_HOST", "0.0.0.0")
# Cloud Run tells the container which port to listen on via $PORT.
PORT = int(os.environ.get("MAJILINDA_PORT") or os.environ.get("PORT") or "8080")

# Storage backend: "sqlite" (default) or "firestore" (Firebase / Cloud Run).
STORE = os.environ.get("MAJILINDA_STORE", "sqlite").lower()
GCP_PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT", "")
FIRESTORE_DATABASE = os.environ.get("MAJILINDA_FIRESTORE_DATABASE", "")   # empty = "(default)"
FIRESTORE_PREFIX = os.environ.get("MAJILINDA_FIRESTORE_PREFIX", "")

# How outgoing SMS are sent after a request:
#   "thread" - background sender thread (local server, always-on machines)
#   "inline" - sent before the HTTP response returns (Cloud Run: CPU is only
#              available while a request is being handled)
SMS_SEND_MODE = os.environ.get("MAJILINDA_SMS_SEND_MODE", "thread")

# Token for POST /api/tasks/run (Cloud Scheduler). Falls back to the admin token.
TASK_TOKEN = os.environ.get("MAJILINDA_TASK_TOKEN", "")
# Allow POST /api/admin/seed-demo (loads the Changamwe demo data). Off by default.
ALLOW_DEMO_SEED = os.environ.get("MAJILINDA_ALLOW_DEMO_SEED", "0") == "1"

# Pressure baselines and night-flow results are recomputed at most this often
# (keeps Firestore reads low: ~5k reads/day instead of ~800k).
BASELINE_TTL_S = int(os.environ.get("MAJILINDA_BASELINE_TTL", "86400"))
NIGHTFLOW_TTL_S = int(os.environ.get("MAJILINDA_NIGHTFLOW_TTL", "21600"))

# Token for operator (MOWASCO staff) actions. If unset, a random one is generated
# at start-up and printed to the console.
ADMIN_TOKEN = os.environ.get("MAJILINDA_ADMIN_TOKEN") or secrets.token_urlsafe(12)
ADMIN_TOKEN_GENERATED = "MAJILINDA_ADMIN_TOKEN" not in os.environ

# Optional shared secret appended to SMS/USSD callback URLs (?secret=...),
# because Africa's Talking callbacks are not signed.
CALLBACK_SECRET = os.environ.get("MAJILINDA_CALLBACK_SECRET", "")

# Africa's Talking credentials. If not set, outgoing SMS stay in the outbox table
# and are printed to the console (useful for pilots / demos).
AT_USERNAME = os.environ.get("AT_USERNAME", "")
AT_API_KEY = os.environ.get("AT_API_KEY", "")
AT_SENDER_ID = os.environ.get("AT_SENDER_ID", "")
AT_SANDBOX = os.environ.get("AT_SANDBOX", "1") == "1"
# Override the API host, e.g. http://localhost:8090 to use the MajiLinda simulator.
AT_API_BASE = os.environ.get("AT_API_BASE", "")
# Shortcode / USSD code shown in help texts.
AT_SHORTCODE = os.environ.get("AT_SHORTCODE", "22384")
AT_USSD_CODE = os.environ.get("AT_USSD_CODE", "*384*4242#")
# Messages that fail this many times are marked failed.
SMS_MAX_ATTEMPTS = int(os.environ.get("MAJILINDA_SMS_MAX_ATTEMPTS", "5"))

# Salt for hashing reporter phone numbers (privacy).
PHONE_SALT = os.environ.get("MAJILINDA_PHONE_SALT", "majilinda-msa")

# How often the background leak analysis runs (seconds). 0 disables it.
ANALYSIS_INTERVAL = int(os.environ.get("MAJILINDA_ANALYSIS_INTERVAL", "600"))

# East Africa Time offset, used for night-flow windows and SMS timestamps.
TZ_OFFSET_HOURS = 3

# --- Leak detection tuning -------------------------------------------------
PRESSURE_DROP_ALERT_BAR = 0.25   # a sensor must drop at least this much
UNIFORM_DROP_RATIO = 0.7         # min/max drop above this => supply cut, not leak
NIGHT_WINDOW_LOCAL = (2, 4)      # 02:00-04:00 EAT minimum night flow window
NIGHT_USE_L_PER_CONN_H = 2.0     # legitimate night use per connection (L/h)
NIGHT_FLOW_RISE_FACTOR = 1.3     # latest leakage > 1.3x median => new leak

# Pressure-wave speeds (m/s) for transient time-of-arrival localisation.
WAVE_SPEED = {
    "upvc": 450, "pvc": 450, "hdpe": 300, "pe": 300,
    "steel": 1200, "gi": 1200, "di": 1150, "ductile_iron": 1150,
    "ac": 1050, "asbestos_cement": 1050, "ci": 1100,
}

# --- Wards served (Changamwe & Jomvu sub-counties) -------------------------
# id, display name, approx lat, lon, extra aliases people may type in SMS
AREAS = [
    ("port_reitz", "Port Reitz", -4.0270, 39.6050, ["portreitz", "port-reitz", "reitz"]),
    ("kipevu", "Kipevu", -4.0420, 39.6380, ["kipevu"]),
    ("airport", "Airport", -4.0350, 39.6000, ["airport", "uwanja", "moi airport"]),
    ("changamwe", "Changamwe", -4.0230, 39.6310, ["changamwe", "chamgamwe", "changamue"]),
    ("chaani", "Chaani", -4.0410, 39.6180, ["chaani", "chani"]),
    ("jomvu_kuu", "Jomvu Kuu", -4.0030, 39.6080, ["jomvu", "jomvu kuu", "jomvukuu"]),
    ("miritini", "Miritini", -3.9930, 39.5930, ["miritini", "miritni"]),
    ("mikindani", "Mikindani", -4.0130, 39.6430, ["mikindani", "mkindani"]),
]
