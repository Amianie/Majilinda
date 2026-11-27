"""SQLite storage backend - one file, no server. Default for local use, pilots and tests."""
import json
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS areas (id TEXT PRIMARY KEY, name TEXT, lat REAL, lon REAL);
CREATE TABLE IF NOT EXISTS dmas (id TEXT PRIMARY KEY, name TEXT, connections INTEGER DEFAULT 0,
    inlet_node TEXT);
CREATE TABLE IF NOT EXISTS nodes (id TEXT PRIMARY KEY, name TEXT, area_id TEXT, dma_id TEXT,
    lat REAL, lon REAL);
CREATE TABLE IF NOT EXISTS pipes (id TEXT PRIMARY KEY, node_a TEXT, node_b TEXT, length_m REAL,
    diameter_mm REAL, material TEXT);
CREATE TABLE IF NOT EXISTS devices (id TEXT PRIMARY KEY, key_hash TEXT, node_id TEXT, kind TEXT,
    last_seen REAL, battery_v REAL);
CREATE TABLE IF NOT EXISTS readings (id INTEGER PRIMARY KEY, device_id TEXT, node_id TEXT,
    ts REAL, metric TEXT, value REAL);
CREATE INDEX IF NOT EXISTS ix_readings ON readings(node_id, metric, ts);
CREATE TABLE IF NOT EXISTS quality_samples (id INTEGER PRIMARY KEY, ts REAL, node_id TEXT,
    area_id TEXT, source TEXT, data_json TEXT, status TEXT, issues_json TEXT);
CREATE INDEX IF NOT EXISTS ix_qs ON quality_samples(area_id, ts);
CREATE TABLE IF NOT EXISTS quality_latest (area_id TEXT, key TEXT, ts REAL, status TEXT,
    source TEXT, node_id TEXT, PRIMARY KEY (area_id, key));
CREATE TABLE IF NOT EXISTS reports (id INTEGER PRIMARY KEY, ts REAL, phone_hash TEXT,
    phone_masked TEXT, channel TEXT, kind TEXT, area_id TEXT, value REAL, text TEXT, lang TEXT);
CREATE INDEX IF NOT EXISTS ix_reports ON reports(area_id, kind, ts);
CREATE INDEX IF NOT EXISTS ix_reports_ts ON reports(ts);
CREATE TABLE IF NOT EXISTS subscribers (phone TEXT, area_id TEXT, lang TEXT, created REAL,
    PRIMARY KEY (phone, area_id));
CREATE TABLE IF NOT EXISTS testers (phone TEXT PRIMARY KEY, name TEXT, area_id TEXT, created REAL);
CREATE TABLE IF NOT EXISTS alerts (id INTEGER PRIMARY KEY, ts REAL, updated REAL, kind TEXT,
    severity TEXT, area_id TEXT, node_id TEXT, dma_id TEXT, title_en TEXT, title_sw TEXT,
    detail_json TEXT, resolved_ts REAL);
CREATE TABLE IF NOT EXISTS leak_events (id INTEGER PRIMARY KEY, ts REAL, dma_id TEXT,
    classification TEXT, drops_json TEXT, candidates_json TEXT, alert_id TEXT);
CREATE TABLE IF NOT EXISTS outbox (id INTEGER PRIMARY KEY, ts REAL, phone TEXT, message TEXT,
    status TEXT, sent_ts REAL, error TEXT);
CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, ts REAL, value_json TEXT);
"""

# Columns added after the first release; added to existing databases on start-up.
MIGRATIONS = {
    "outbox": [("attempts", "INTEGER DEFAULT 0"), ("at_message_id", "TEXT"), ("status_code", "INTEGER"),
               ("cost", "TEXT"), ("delivery_status", "TEXT"), ("delivered_ts", "REAL"),
               ("failure_reason", "TEXT"), ("claimed_ts", "REAL")],
}

OUTBOX_FIELDS = {"status", "attempts", "sent_ts", "error", "at_message_id", "status_code", "cost",
                 "delivery_status", "delivered_ts", "failure_reason", "claimed_ts"}
ALERT_FIELDS = {"updated", "severity", "title_en", "title_sw", "detail_json", "resolved_ts"}
DEVICE_FIELDS = {"last_seen", "battery_v"}


def _rows(cur):
    return [dict(r) for r in cur.fetchall()]


def _set(fields, allowed):
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"unknown fields {bad}")
    keys = list(fields)
    return ", ".join(f"{k}=?" for k in keys), [fields[k] for k in keys]


class SqliteStore:
    kind = "sqlite"

    def __init__(self, path):
        self.path = path
        self.conn = sqlite3.connect(path, timeout=15)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")

    # ---- raw access (tests / migrations only) ----------------------------
    def execute(self, sql, args=()):
        return self.conn.execute(sql, args)

    def commit(self):
        self.conn.commit()

    def close(self):
        self.conn.close()

    def init(self, areas):
        self.conn.executescript(SCHEMA)
        for table, cols in MIGRATIONS.items():
            have = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for name, decl in cols:
                if name not in have:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
        self.conn.execute("CREATE INDEX IF NOT EXISTS ix_outbox_msgid ON outbox(at_message_id)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS ix_outbox_status ON outbox(status)")
        for aid, name, lat, lon, _aliases in areas:
            self.conn.execute("INSERT OR IGNORE INTO areas(id,name,lat,lon) VALUES (?,?,?,?)", (aid, name, lat, lon))
        self.conn.commit()

    def wipe(self):
        for (t,) in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            if t != "areas":
                self.conn.execute(f"DELETE FROM {t}")
        self.conn.commit()

    # ---- network topology -------------------------------------------------
    def put_dma(self, d):
        self.conn.execute("INSERT OR REPLACE INTO dmas(id,name,connections,inlet_node) VALUES (?,?,?,?)",
                          (d["id"], d["name"], d.get("connections", 0), d.get("inlet_node")))

    def put_node(self, n):
        self.conn.execute("INSERT OR REPLACE INTO nodes(id,name,area_id,dma_id,lat,lon) VALUES (?,?,?,?,?,?)",
                          (n["id"], n["name"], n.get("area_id"), n.get("dma_id"), n["lat"], n["lon"]))

    def put_pipe(self, p):
        self.conn.execute("INSERT OR REPLACE INTO pipes(id,node_a,node_b,length_m,diameter_mm,material) "
                          "VALUES (?,?,?,?,?,?)", (p["id"], p["node_a"], p["node_b"], p["length_m"],
                                                   p.get("diameter_mm"), p.get("material")))

    def get_dma(self, dma_id):
        r = self.conn.execute("SELECT * FROM dmas WHERE id=?", (dma_id,)).fetchone()
        return dict(r) if r else None

    def list_dmas(self):
        return _rows(self.conn.execute("SELECT * FROM dmas ORDER BY id"))

    def list_nodes(self):
        return _rows(self.conn.execute("SELECT * FROM nodes"))

    def list_pipes(self):
        return _rows(self.conn.execute("SELECT * FROM pipes"))

    # ---- devices / people -------------------------------------------------
    def put_device(self, d):
        self.conn.execute("INSERT OR REPLACE INTO devices(id,key_hash,node_id,kind) VALUES (?,?,?,?)",
                          (d["id"], d["key_hash"], d.get("node_id"), d.get("kind")))

    def device_by_key_hash(self, h):
        r = self.conn.execute("SELECT * FROM devices WHERE key_hash=?", (h,)).fetchone()
        return dict(r) if r else None

    def update_device(self, device_id, **fields):
        sql, args = _set(fields, DEVICE_FIELDS)
        self.conn.execute(f"UPDATE devices SET {sql} WHERE id=?", args + [device_id])

    def list_devices(self):
        return _rows(self.conn.execute("SELECT id,node_id,kind,last_seen,battery_v FROM devices"))

    def put_tester(self, phone, name, area_id, ts):
        self.conn.execute("INSERT OR REPLACE INTO testers(phone,name,area_id,created) VALUES (?,?,?,?)",
                          (phone, name, area_id, ts))

    def is_tester(self, phone):
        return self.conn.execute("SELECT 1 FROM testers WHERE phone=?", (phone,)).fetchone() is not None

    def put_subscriber(self, phone, area_id, lang, ts):
        self.conn.execute("INSERT OR REPLACE INTO subscribers(phone,area_id,lang,created) VALUES (?,?,?,?)",
                          (phone, area_id, lang, ts))

    def delete_subscriber(self, phone, area_id):
        self.conn.execute("DELETE FROM subscribers WHERE phone=? AND area_id=?", (phone, area_id))

    def subscribers_for_area(self, area_id):
        return _rows(self.conn.execute("SELECT phone, lang FROM subscribers WHERE area_id=?", (area_id,)))

    # ---- readings -----------------------------------------------------------
    def add_readings(self, rows):
        """rows: iterable of (device_id, node_id, ts, metric, value)"""
        self.conn.executemany("INSERT INTO readings(device_id,node_id,ts,metric,value) VALUES (?,?,?,?,?)", rows)

    def series(self, node_id, metric, since, until):
        return [(r[0], r[1]) for r in self.conn.execute(
            "SELECT ts, value FROM readings WHERE node_id=? AND metric=? AND ts>? AND ts<=? ORDER BY ts",
            (node_id, metric, since, until))]

    # ---- water quality -------------------------------------------------------
    def add_quality_sample(self, s):
        self.conn.execute("INSERT INTO quality_samples(ts,node_id,area_id,source,data_json,status,issues_json) "
                          "VALUES (?,?,?,?,?,?,?)", (s["ts"], s.get("node_id"), s.get("area_id"), s["source"],
                                                     s["data_json"], s["status"], s["issues_json"]))
        key = s.get("node_id") or s["source"]
        cur = self.conn.execute("SELECT ts FROM quality_latest WHERE area_id=? AND key=?",
                                (s.get("area_id") or "", key)).fetchone()
        if cur is None or cur[0] <= s["ts"]:
            self.conn.execute("INSERT OR REPLACE INTO quality_latest(area_id,key,ts,status,source,node_id) "
                              "VALUES (?,?,?,?,?,?)", (s.get("area_id") or "", key, s["ts"], s["status"],
                                                       s["source"], s.get("node_id")))

    def quality_latest(self, area_id):
        return _rows(self.conn.execute("SELECT * FROM quality_latest WHERE area_id=?", (area_id or "",)))

    # ---- community reports -------------------------------------------------
    def add_report(self, r):
        self.conn.execute("INSERT INTO reports(ts,phone_hash,phone_masked,channel,kind,area_id,value,text,lang) "
                          "VALUES (?,?,?,?,?,?,?,?,?)", (r["ts"], r["phone_hash"], r["phone_masked"], r["channel"],
                                                         r["kind"], r["area_id"], r.get("value"), r["text"], r["lang"]))

    def reports_since(self, ts):
        return _rows(self.conn.execute("SELECT * FROM reports WHERE ts>?", (ts,)))

    def recent_reports(self, limit):
        return _rows(self.conn.execute(
            "SELECT id,ts,phone_masked,channel,kind,area_id,value,text,lang FROM reports ORDER BY ts DESC LIMIT ?",
            (limit,)))

    # ---- alerts ----------------------------------------------------------------
    def open_alerts(self):
        return _rows(self.conn.execute("SELECT * FROM alerts WHERE resolved_ts IS NULL"))

    def add_alert(self, a):
        cur = self.conn.execute(
            "INSERT INTO alerts(ts,updated,kind,severity,area_id,node_id,dma_id,title_en,title_sw,detail_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)", (a["ts"], a["updated"], a["kind"], a["severity"], a.get("area_id"),
                                             a.get("node_id"), a.get("dma_id"), a["title_en"], a["title_sw"],
                                             a["detail_json"]))
        return str(cur.lastrowid)

    def update_alert(self, alert_id, **fields):
        sql, args = _set(fields, ALERT_FIELDS)
        self.conn.execute(f"UPDATE alerts SET {sql} WHERE id=?", args + [int(alert_id)])

    def add_leak_event(self, e):
        self.conn.execute("INSERT INTO leak_events(ts,dma_id,classification,drops_json,candidates_json,alert_id) "
                          "VALUES (?,?,?,?,?,?)", (e["ts"], e["dma_id"], e["classification"], e["drops_json"],
                                                   e["candidates_json"], e.get("alert_id")))

    # ---- outbox ---------------------------------------------------------------
    def add_outbox(self, phone, message, ts):
        self.conn.execute("INSERT INTO outbox(ts,phone,message,status,attempts) VALUES (?,?,?,'queued',0)",
                          (ts, phone, message))

    def claim_outbox(self, now, limit, stale_after=300):
        """Atomically move due 'queued' messages to 'sending' and return them, so two
        senders (threads, processes or Cloud Run instances) never send the same SMS."""
        self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute("UPDATE outbox SET status='queued' WHERE status='sending' AND claimed_ts<?",
                              (now - stale_after,))
            due = _rows(self.conn.execute(
                "SELECT * FROM outbox WHERE status='queued' AND (attempts=0 OR sent_ts IS NULL OR sent_ts < ? - 30 * attempts) "
                "ORDER BY id LIMIT ?", (now, limit)))
            for m in due:
                self.conn.execute("UPDATE outbox SET status='sending', claimed_ts=? WHERE id=?", (now, m["id"]))
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        for m in due:
            m["id"] = str(m["id"])
        return due

    def update_outbox(self, msg_id, **fields):
        sql, args = _set(fields, OUTBOX_FIELDS)
        self.conn.execute(f"UPDATE outbox SET {sql} WHERE id=?", args + [int(msg_id)])

    def outbox_by_message_id(self, message_id):
        out = _rows(self.conn.execute("SELECT * FROM outbox WHERE at_message_id=?", (message_id,)))
        for m in out:
            m["id"] = str(m["id"])
        return out

    def outbox_stats(self):
        return {r[0]: r[1] for r in self.conn.execute("SELECT status, COUNT(*) FROM outbox GROUP BY status")}

    def recent_outbox(self, limit):
        return _rows(self.conn.execute("SELECT * FROM outbox ORDER BY id DESC LIMIT ?", (limit,)))

    # ---- small key/value cache (baselines, night-flow results) ---------------
    def get_cache(self, key):
        r = self.conn.execute("SELECT ts, value_json FROM cache WHERE key=?", (key,)).fetchone()
        return (r[0], json.loads(r[1])) if r else (None, None)

    def set_cache(self, key, ts, value):
        self.conn.execute("INSERT OR REPLACE INTO cache(key,ts,value_json) VALUES (?,?,?)",
                          (key, ts, json.dumps(value)))

    def delete_cache(self, prefix):
        self.conn.execute("DELETE FROM cache WHERE key LIKE ?", (prefix + "%",))
