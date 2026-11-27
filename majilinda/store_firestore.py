"""Cloud Firestore storage backend (used on Firebase / Cloud Run).

Design rules, to keep it cheap and index-free:
  * every query filters on ONE field only (equality or a ts range), so Firestore's
    automatic single-field indexes are enough - no composite indexes to deploy;
  * sensor readings live in per-series sub-collections  series/{node}__{metric}/points
    so a time-range query touches only that sensor's points;
  * the latest water-quality status per area/sensor is kept in quality_latest so the
    dashboard reads a handful of documents, not the full history;
  * outgoing SMS are claimed with a transaction, so several Cloud Run instances can
    run the sender without ever sending the same SMS twice.

Uses the Cloud Run service account (Application Default Credentials). For local
development point it at the emulator:  FIRESTORE_EMULATOR_HOST=localhost:8085
"""
import json
import uuid

from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

OUTBOX_STATUSES = ("queued", "sending", "sent", "delivered", "failed", "logged")
TOP_COLLECTIONS = ("dmas", "nodes", "pipes", "devices", "testers", "subscribers", "series", "quality_samples",
                   "quality_latest", "reports", "alerts", "leak_events", "outbox", "cache")


def _where(field, op, value):
    return FieldFilter(field, op, value)


def _doc(snap):
    d = snap.to_dict() or {}
    d["id"] = snap.id
    return d


class FirestoreStore:
    kind = "firestore"

    def __init__(self, project=None, database=None, prefix=""):
        kwargs = {}
        if project:
            kwargs["project"] = project
        if database:
            kwargs["database"] = database
        self.db = firestore.Client(**kwargs)
        self.prefix = prefix      # lets tests share one emulator without clashing

    def c(self, name):
        return self.db.collection(self.prefix + name)

    # ---- lifecycle (no-ops: Firestore writes are immediate) -----------------
    def commit(self):
        pass

    def close(self):
        pass

    def init(self, areas):
        pass   # areas come from config; collections are created on first write

    def wipe(self):
        for name in TOP_COLLECTIONS:
            self.db.recursive_delete(self.c(name))

    # ---- network topology -----------------------------------------------------
    def put_dma(self, d):
        self.c("dmas").document(d["id"]).set({k: v for k, v in d.items() if k != "id"})

    def put_node(self, n):
        self.c("nodes").document(n["id"]).set({k: v for k, v in n.items() if k != "id"})

    def put_pipe(self, p):
        self.c("pipes").document(p["id"]).set({k: v for k, v in p.items() if k != "id"})

    def get_dma(self, dma_id):
        s = self.c("dmas").document(dma_id).get()
        return _doc(s) if s.exists else None

    def list_dmas(self):
        return sorted((_doc(s) for s in self.c("dmas").stream()), key=lambda d: d["id"])

    def list_nodes(self):
        return [_doc(s) for s in self.c("nodes").stream()]

    def list_pipes(self):
        return [_doc(s) for s in self.c("pipes").stream()]

    # ---- devices / people --------------------------------------------------------
    def put_device(self, d):
        self.c("devices").document(d["id"]).set({"key_hash": d["key_hash"], "node_id": d.get("node_id"),
                                                 "kind": d.get("kind"), "last_seen": None, "battery_v": None})

    def device_by_key_hash(self, h):
        for s in self.c("devices").where(filter=_where("key_hash", "==", h)).limit(1).stream():
            return _doc(s)
        return None

    def update_device(self, device_id, **fields):
        self.c("devices").document(device_id).update(fields)

    def list_devices(self):
        return [{k: d.get(k) for k in ("id", "node_id", "kind", "last_seen", "battery_v")}
                for d in (_doc(s) for s in self.c("devices").stream())]

    def put_tester(self, phone, name, area_id, ts):
        self.c("testers").document(phone).set({"name": name, "area_id": area_id, "created": ts})

    def is_tester(self, phone):
        return self.c("testers").document(phone).get().exists

    def put_subscriber(self, phone, area_id, lang, ts):
        self.c("subscribers").document(f"{phone}__{area_id}").set(
            {"phone": phone, "area_id": area_id, "lang": lang, "created": ts})

    def delete_subscriber(self, phone, area_id):
        self.c("subscribers").document(f"{phone}__{area_id}").delete()

    def subscribers_for_area(self, area_id):
        return [{"phone": d["phone"], "lang": d.get("lang")} for d in
                (_doc(s) for s in self.c("subscribers").where(filter=_where("area_id", "==", area_id)).stream())]

    # ---- readings ------------------------------------------------------------------
    def _points(self, node_id, metric):
        return self.c("series").document(f"{node_id}__{metric}").collection("points")

    def add_readings(self, rows):
        batch, n, seen = self.db.batch(), 0, set()
        for device_id, node_id, ts, metric, value in rows:
            if (node_id, metric) not in seen:      # parent doc makes series listable in the console
                seen.add((node_id, metric))
                batch.set(self.c("series").document(f"{node_id}__{metric}"),
                          {"node_id": node_id, "metric": metric}, merge=True)
                n += 1
            batch.set(self._points(node_id, metric).document(),
                      {"ts": float(ts), "value": float(value), "device_id": device_id})
            n += 1
            if n >= 450:
                batch.commit()
                batch, n = self.db.batch(), 0
        if n:
            batch.commit()

    def series(self, node_id, metric, since, until):
        q = (self._points(node_id, metric).where(filter=_where("ts", ">", float(since)))
             .where(filter=_where("ts", "<=", float(until))).order_by("ts"))
        return [(d["ts"], d["value"]) for d in (s.to_dict() for s in q.stream())]

    # ---- water quality ------------------------------------------------------------
    def add_quality_sample(self, s):
        self.c("quality_samples").document().set(s)
        area = s.get("area_id") or ""
        key = s.get("node_id") or s["source"]
        ref = self.c("quality_latest").document(f"{area}__{key}".replace("/", "_"))
        latest = {"area_id": area, "key": key, "ts": s["ts"], "status": s["status"],
                  "source": s["source"], "node_id": s.get("node_id")}

        @firestore.transactional
        def upsert(tx):
            cur = ref.get(transaction=tx)
            if not cur.exists or (cur.to_dict() or {}).get("ts", 0) <= s["ts"]:
                tx.set(ref, latest)
        upsert(self.db.transaction())

    def quality_latest(self, area_id):
        return [_doc(s) for s in self.c("quality_latest").where(filter=_where("area_id", "==", area_id or "")).stream()]

    # ---- community reports ------------------------------------------------------------
    def add_report(self, r):
        self.c("reports").document().set(r)

    def reports_since(self, ts):
        return [_doc(s) for s in self.c("reports").where(filter=_where("ts", ">", float(ts))).stream()]

    def recent_reports(self, limit):
        q = self.c("reports").order_by("ts", direction=firestore.Query.DESCENDING).limit(limit)
        keep = ("id", "ts", "phone_masked", "channel", "kind", "area_id", "value", "text", "lang")
        return [{k: d.get(k) for k in keep} for d in (_doc(s) for s in q.stream())]

    # ---- alerts ------------------------------------------------------------------------
    def open_alerts(self):
        return [_doc(s) for s in self.c("alerts").where(filter=_where("open", "==", True)).stream()]

    def add_alert(self, a):
        ref = self.c("alerts").document()
        ref.set({**a, "open": True, "resolved_ts": None})
        return ref.id

    def update_alert(self, alert_id, **fields):
        if "resolved_ts" in fields:
            fields["open"] = fields["resolved_ts"] is None
        self.c("alerts").document(str(alert_id)).update(fields)

    def add_leak_event(self, e):
        self.c("leak_events").document().set(e)

    # ---- outbox ----------------------------------------------------------------------
    def add_outbox(self, phone, message, ts):
        # time-ordered ids keep the console readable and give a stable send order
        self.c("outbox").document(f"{int(ts * 1000):013d}-{uuid.uuid4().hex[:8]}").set(
            {"ts": ts, "phone": phone, "message": message, "status": "queued", "attempts": 0,
             "sent_ts": None, "claimed_ts": None})

    def claim_outbox(self, now, limit, stale_after=300):
        for s in self.c("outbox").where(filter=_where("status", "==", "sending")).stream():
            if (s.to_dict().get("claimed_ts") or 0) < now - stale_after:
                s.reference.update({"status": "queued"})
        candidates = sorted((_doc(s) for s in self.c("outbox").where(filter=_where("status", "==", "queued")).stream()),
                            key=lambda m: m["id"])
        due = [m for m in candidates if not m.get("attempts") or m.get("sent_ts") is None
               or m["sent_ts"] < now - 30 * m["attempts"]][:limit]
        claimed = []

        @firestore.transactional
        def claim(tx, ref):
            snap = ref.get(transaction=tx)
            if snap.exists and snap.to_dict().get("status") == "queued":
                tx.update(ref, {"status": "sending", "claimed_ts": now})
                return True
            return False

        for m in due:
            if claim(self.db.transaction(), self.c("outbox").document(m["id"])):
                claimed.append(m)
        return claimed

    def update_outbox(self, msg_id, **fields):
        self.c("outbox").document(str(msg_id)).update(fields)

    def outbox_by_message_id(self, message_id):
        return [_doc(s) for s in self.c("outbox").where(filter=_where("at_message_id", "==", message_id)).stream()]

    def outbox_stats(self):
        out = {}
        for st in OUTBOX_STATUSES:
            res = self.c("outbox").where(filter=_where("status", "==", st)).count().get()
            n = int(res[0][0].value)
            if n:
                out[st] = n
        return out

    def recent_outbox(self, limit):
        q = self.c("outbox").order_by("ts", direction=firestore.Query.DESCENDING).limit(limit)
        return [_doc(s) for s in q.stream()]

    # ---- cache -------------------------------------------------------------------------
    def get_cache(self, key):
        s = self.c("cache").document(key.replace("/", "_")).get()
        if not s.exists:
            return None, None
        d = s.to_dict()
        return d.get("ts"), json.loads(d.get("value_json") or "null")

    def set_cache(self, key, ts, value):
        self.c("cache").document(key.replace("/", "_")).set({"ts": ts, "value_json": json.dumps(value)})

    def delete_cache(self, prefix):
        for s in self.c("cache").stream():
            if s.id.startswith(prefix.replace("/", "_")):
                s.reference.delete()
