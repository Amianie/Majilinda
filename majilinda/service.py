"""Business logic: ingestion, alerts, SMS/USSD handling, analysis.

Talks to storage only through the store interface (store_sqlite / store_firestore),
so the same code runs on a laptop with SQLite and on Cloud Run with Firestore.
"""
import datetime as dt
import hashlib
import json
import secrets
import statistics
import time

from . import africastalking as at
from . import config, leaks, quality, sms

AREA_NAMES = {a[0]: a[1] for a in config.AREAS}
AREA_IDS = [a[0] for a in config.AREAS]
SEVERITY_ORDER = {"high": 0, "medium": 1}


# ---------------------------------------------------------------- helpers ---
def now():
    return time.time()


def hash_phone(phone):
    return hashlib.sha256((config.PHONE_SALT + str(phone)).encode()).hexdigest()[:16]


def mask_phone(phone):
    p = str(phone)
    return p[:4] + "*" * max(0, len(p) - 7) + p[-3:] if len(p) > 7 else "***"


def _hash_key(key):
    return hashlib.sha256(key.encode()).hexdigest()


def local_hour(ts):
    return (dt.datetime.fromtimestamp(ts, dt.timezone.utc) + dt.timedelta(hours=config.TZ_OFFSET_HOURS)).hour


def _node(st, node_id):
    return next((n for n in st.list_nodes() if n["id"] == node_id), None)


# ----------------------------------------------------------------- setup ----
def add_dma(st, dma_id, name, connections, inlet_node=None):
    st.put_dma({"id": dma_id, "name": name, "connections": connections, "inlet_node": inlet_node})


def add_node(st, node_id, name, area_id, dma_id, lat, lon):
    st.put_node({"id": node_id, "name": name, "area_id": area_id, "dma_id": dma_id, "lat": lat, "lon": lon})


def add_pipe(st, pipe_id, a, b, length_m, diameter_mm=110, material="upvc"):
    st.put_pipe({"id": pipe_id, "node_a": a, "node_b": b, "length_m": length_m,
                 "diameter_mm": diameter_mm, "material": material})


def register_device(st, device_id, node_id, kind="pressure"):
    """Returns the plain device key (shown once; only its hash is stored)."""
    key = secrets.token_urlsafe(16)
    st.put_device({"id": device_id, "key_hash": _hash_key(key), "node_id": node_id, "kind": kind})
    st.commit()
    return key


def auth_device(st, key):
    return st.device_by_key_hash(_hash_key(key)) if key else None


def add_tester(st, phone, name, area_id):
    st.put_tester(at.normalize_phone(phone), name, area_id, now())
    st.commit()


# -------------------------------------------------------------- outbox ------
def queue_sms(st, phone, message):
    st.add_outbox(at.normalize_phone(phone), message, now())


AT_BATCH = 100   # recipients per Africa's Talking request


def flush_outbox(st, client="config", limit=500):
    """Send queued SMS through Africa's Talking.

    Messages are first *claimed* (queued -> sending) atomically, so several senders
    never send the same SMS. Identical messages (one alert to every subscriber in a
    ward) go out as a single API call with comma-separated recipients. Each
    recipient's statusCode is stored; permanent failures (invalid number,
    blacklisted...) are not retried, temporary ones are retried with back-off up to
    SMS_MAX_ATTEMPTS. With no credentials, messages are printed and marked 'logged'.
    Returns the number of messages processed.
    """
    if client == "config":
        client = at.client_from_config(config)
    t = now()
    pending = st.claim_outbox(t, limit)
    st.commit()
    if not pending:
        return 0
    if client is None:
        for m in pending:
            print(f"[SMS -> {mask_phone(m['phone'])}] {m['message']}")
            st.update_outbox(m["id"], status="logged", sent_ts=t)
        st.commit()
        return len(pending)

    def retry_or_fail(attempts):
        return "failed" if attempts >= config.SMS_MAX_ATTEMPTS else "queued"

    groups = {}
    for m in pending:
        groups.setdefault(m["message"], []).append(m)
    for message, msgs in groups.items():
        for i in range(0, len(msgs), AT_BATCH):
            chunk = msgs[i:i + AT_BATCH]
            attempts = {m["id"]: (m.get("attempts") or 0) + 1 for m in chunk}
            try:
                res = client.send_sms([m["phone"] for m in chunk], message, enqueue=len(chunk) > 1)
            except at.ATError as e:
                for m in chunk:
                    st.update_outbox(m["id"], status=retry_or_fail(attempts[m["id"]]), attempts=attempts[m["id"]],
                                     sent_ts=t, error=str(e)[:200])
                continue
            by_number = {}                         # a number can appear twice in a chunk
            for m in chunk:
                by_number.setdefault(m["phone"], []).append(m)
            for r in res["recipients"]:
                lst = by_number.get(at.normalize_phone(r["number"]))
                if not lst:
                    continue
                m = lst.pop(0)
                if r["ok"]:
                    stt, err = "sent", None
                elif r["status_code"] in at.PERMANENT_FAILURES:
                    stt, err = "failed", r["status"]
                else:
                    stt, err = retry_or_fail(attempts[m["id"]]), r["status"]
                st.update_outbox(m["id"], status=stt, attempts=attempts[m["id"]], sent_ts=t,
                                 at_message_id=r["message_id"], status_code=r["status_code"], cost=r["cost"],
                                 error=err)
            for lst in by_number.values():         # AT did not mention these numbers at all
                for m in lst:
                    st.update_outbox(m["id"], status=retry_or_fail(attempts[m["id"]]), attempts=attempts[m["id"]],
                                     sent_ts=t, error="no recipient status returned")
    st.commit()
    return len(pending)


def handle_delivery_report(st, form):
    """Africa's Talking delivery-report callback -> update the outbox message."""
    d = at.parse_delivery_report(form)
    if not d["message_id"]:
        return 0
    final = at.DLR_FINAL.get(d["status"])
    msgs = st.outbox_by_message_id(d["message_id"])
    for m in msgs:
        fields = {"delivery_status": d["status"], "failure_reason": d["failure_reason"] or None}
        if final:
            fields.update(status=final, delivered_ts=now())
        st.update_outbox(m["id"], **fields)
    st.commit()
    return len(msgs)


def sms_stats(st):
    return st.outbox_stats()


def notify_area(st, area_id, msg_sw, msg_en):
    subs = st.subscribers_for_area(area_id)
    for s in subs:
        queue_sms(st, s["phone"], msg_en if s.get("lang") == "en" else msg_sw)
    return len(subs)


# --------------------------------------------------------------- alerts -----
def _same(a, b):
    return (a or "") == (b or "")


def raise_alert(st, kind, severity, title_en, title_sw, area_id=None, node_id=None, dma_id=None,
                detail=None, notify=True):
    """Create an alert or refresh the matching open one. Returns (alert_id, created)."""
    t = now()
    detail_json = json.dumps(detail or {})
    for a in st.open_alerts():
        if a["kind"] == kind and _same(a.get("area_id"), area_id) and _same(a.get("node_id"), node_id) \
                and _same(a.get("dma_id"), dma_id):
            st.update_alert(a["id"], updated=t, severity=severity, title_en=title_en, title_sw=title_sw,
                            detail_json=detail_json)
            if notify and severity == "high" and a.get("severity") != "high" and area_id:
                notify_area(st, area_id, "MajiLinda: " + title_sw, "MajiLinda: " + title_en)  # escalation
            return str(a["id"]), False
    alert_id = st.add_alert({"ts": t, "updated": t, "kind": kind, "severity": severity, "area_id": area_id,
                             "node_id": node_id, "dma_id": dma_id, "title_en": title_en, "title_sw": title_sw,
                             "detail_json": detail_json})
    if notify:
        for a in ([area_id] if area_id else _dma_areas(st, dma_id)):
            notify_area(st, a, "MajiLinda: " + title_sw, "MajiLinda: " + title_en)
    return alert_id, True


def resolve_alerts(st, kind, area_id=None, dma_id=None, node_id=None):
    """Resolve open alerts of a kind; None filters match anything. Returns count."""
    n = 0
    for a in st.open_alerts():
        if a["kind"] != kind:
            continue
        if any(val is not None and a.get(col) != val
               for col, val in (("area_id", area_id), ("dma_id", dma_id), ("node_id", node_id))):
            continue
        st.update_alert(a["id"], resolved_ts=now())
        n += 1
    return n


def resolve_alert(st, alert_id):
    for a in st.open_alerts():
        if str(a["id"]) == str(alert_id):
            st.update_alert(a["id"], resolved_ts=now())
            st.commit()
            return 1
    return 0


def _dma_areas(st, dma_id):
    if not dma_id:
        return []
    return sorted({n["area_id"] for n in st.list_nodes() if n.get("dma_id") == dma_id and n.get("area_id")})


# --------------------------------------------------------- water quality ----
def add_quality_sample(st, values, area_id=None, node_id=None, source="sensor", ts=None):
    ts = ts or now()
    if node_id and not area_id:
        n = _node(st, node_id)
        area_id = n["area_id"] if n else None
    res = quality.assess(values)
    st.add_quality_sample({"ts": ts, "node_id": node_id, "area_id": area_id, "source": source,
                           "data_json": json.dumps(res["values"]), "status": res["status"],
                           "issues_json": json.dumps(res["issues"])})
    name = AREA_NAMES.get(area_id, area_id or "?")
    if res["status"] == quality.UNSAFE:
        raise_alert(st, "water_quality", "high",
                    f"Unsafe water in {name}. {res['advice_en']}",
                    f"Maji si salama {name}. {res['advice_sw']}",
                    area_id=area_id, node_id=node_id, detail={"issues": res["issues"], "source": source})
    elif res["status"] == quality.CAUTION:
        raise_alert(st, "water_quality", "medium",
                    f"Water quality warning in {name}. {res['advice_en']}",
                    f"Tahadhari ya ubora wa maji {name}. {res['advice_sw']}",
                    area_id=area_id, node_id=node_id, detail={"issues": res["issues"], "source": source},
                    notify=False)
    else:
        resolved = resolve_alerts(st, "water_quality", area_id=area_id, node_id=node_id)
        if resolved and source != "sensor":
            notify_area(st, area_id, f"MajiLinda: Maji {name} sasa ni salama kwa matumizi.",
                        f"MajiLinda: Water in {name} is safe again.")
    return res


def ingest(st, device, entries):
    """entries: list of (ts, {metric: value}). Returns number of values stored."""
    rows, quality_batches = [], []
    battery = None
    for ts, values in entries:
        ts = float(ts) if ts else now()
        if ts > now() + 300:   # device clock wrong - don't accept the future
            ts = now()
        qvals = {}
        for k, v in values.items():
            m = quality.normalise_metric(k) or ("battery_v" if k == "battery_v" else None)
            if m is None:
                continue
            try:
                v = float(v)
            except (TypeError, ValueError):
                continue
            if m == "battery_v":
                battery = v
                continue
            rows.append((device["id"], device["node_id"], ts, m, v))
            if m in quality.QUALITY_METRICS:
                qvals[m] = v
        if qvals:
            quality_batches.append((ts, qvals))
    if rows:
        st.add_readings(rows)
    for ts, qvals in quality_batches:
        add_quality_sample(st, qvals, node_id=device["node_id"], source="sensor", ts=ts)
    upd = {"last_seen": now()}
    if battery is not None:
        upd["battery_v"] = battery
    st.update_device(device["id"], **upd)
    st.commit()
    return len(rows)


def parse_compact(body):
    """Compact 2G-friendly format, one line per reading time:
       '1732700000 p=2.31 ph=7.1 turb=0.8 bat=3.9'  (ts 0 or missing = now)"""
    entries = []
    for line in body.strip().splitlines():
        parts = line.split()
        if not parts:
            continue
        ts = None
        if "=" not in parts[0]:
            ts = float(parts.pop(0)) or None
        vals = {}
        for p in parts:
            if "=" in p:
                k, v = p.split("=", 1)
                vals["battery_v" if k in ("bat", "battery_v") else k] = v
        entries.append((ts, vals))
    return entries


# ------------------------------------------------------- community input ----
def add_report(st, phone, kind, area_id, text, lang, channel="sms", value=None):
    t = now()
    st.add_report({"ts": t, "phone_hash": hash_phone(phone), "phone_masked": mask_phone(phone),
                   "channel": channel, "kind": kind, "area_id": area_id, "value": value,
                   "text": (text or "")[:300], "lang": lang})
    st.commit()
    name = AREA_NAMES.get(area_id, area_id)
    recent = [r for r in st.reports_since(t - 86400) if r.get("area_id") == area_id]

    def distinct(k):
        return len({r["phone_hash"] for r in recent if r["kind"] == k})

    if kind == "leak":
        n = distinct("leak")
        raise_alert(st, "community_leak", "medium",
                    f"{n} resident report(s) of a leaking/burst pipe in {name}",
                    f"Ripoti {n} za bomba linalovuja {name}",
                    area_id=area_id, detail={"reports_24h": n}, notify=False)
    elif kind == "dirty":
        n = distinct("dirty")
        if n >= 3:
            raise_alert(st, "community_dirty", "high",
                        f"{n} residents report dirty water in {name}. Boil drinking water.",
                        f"Wakazi {n} wameripoti maji machafu {name}. Chemsha maji ya kunywa.",
                        area_id=area_id, detail={"reports_24h": n})
    elif kind == "restored":
        resolve_alerts(st, "community_outage", area_id=area_id)
    elif kind == "no_water":
        n = distinct("no_water")
        if n >= 2:
            raise_alert(st, "community_outage", "medium",
                        f"{n} residents report no water in {name}",
                        f"Wakazi {n} wameripoti kukosa maji {name}",
                        area_id=area_id, detail={"reports_24h": n}, notify=False)


def handle_sms(st, phone, text, channel="sms"):
    """Process an incoming SMS. Queues and returns the reply text."""
    phone = at.normalize_phone(phone)
    p = sms.parse(text)
    kind, area, lang = p["kind"], p["area"], p["lang"]

    if kind in ("unknown", "help"):
        msg = sms.reply("help", lang)
    elif area is None:
        msg = sms.reply("need_area", lang)
    elif kind == "status":
        msg = status_text(st, area, lang)
    elif kind == "subscribe":
        st.put_subscriber(phone, area, lang, now())
        msg = sms.reply(kind, lang, area)
    elif kind == "unsubscribe":
        st.delete_subscriber(phone, area)
        msg = sms.reply(kind, lang, area)
    elif kind == "test":
        if not st.is_tester(phone):
            msg = sms.reply("not_tester", lang)
        else:
            res = add_quality_sample(st, p["metrics"], area_id=area, source=f"field:{mask_phone(phone)}")
            extra = res["advice_en"] if lang == "en" else res["advice_sw"]
            msg = sms.reply(kind, lang, area, extra)
    else:
        add_report(st, phone, kind, area, text, lang, channel=channel, value=p["value"])
        msg = sms.reply(kind, lang, area)

    queue_sms(st, phone, msg)
    st.commit()
    return msg


USSD_MENU = {
    "sw": "\n".join(["MajiLinda", "1. Hakuna maji", "2. Maji machafu", "3. Bomba linavuja",
                     "4. Hali ya maji", "5. Pata arifa za SMS"]),
    "en": "\n".join(["MajiLinda", "1. No water", "2. Dirty water", "3. Leaking pipe",
                     "4. Water status", "5. Get SMS alerts"]),
}
USSD_ACTIONS = {"1": "no_water", "2": "dirty", "3": "leak", "4": "status", "5": "subscribe"}
USSD_BACK = {"sw": "0. Rudi", "en": "0. Back"}


def _ussd_path(text):
    """AT sends every input of the session joined by '*'. '0' means go back one step."""
    out = []
    for p in (text or "").split("*"):
        p = p.strip()
        if p == "":
            continue
        if p == "0":
            if out:
                out.pop()
            continue
        out.append(p)
    return out


def _ussd(kind, body):
    page = f"{kind} {body}"
    return page if len(page) <= at.USSD_MAX_CHARS else page[:at.USSD_MAX_CHARS - 3] + "..."


def handle_ussd(st, phone, text):
    """Africa's Talking USSD: text is the '*'-joined inputs so far. Returns 'CON ...' or 'END ...'."""
    phone = at.normalize_phone(phone)
    parts = _ussd_path(text)
    if not parts:
        return _ussd("CON", "MajiLinda\n1. Kiswahili\n2. English")
    if parts[0] not in ("1", "2"):
        return _ussd("END", "Chaguo si sahihi / Invalid choice.")
    lang = "en" if parts[0] == "2" else "sw"
    if len(parts) == 1:
        return _ussd("CON", USSD_MENU[lang] + "\n" + USSD_BACK[lang])
    action = USSD_ACTIONS.get(parts[1])
    if not action:
        return _ussd("END", "Chaguo si sahihi." if lang == "sw" else "Invalid choice.")
    if len(parts) == 2:
        head = "Chagua eneo:" if lang == "sw" else "Choose area:"
        lines = [head] + [f"{i + 1}. {AREA_NAMES[a]}" for i, a in enumerate(AREA_IDS)] + [USSD_BACK[lang]]
        return _ussd("CON", "\n".join(lines))
    try:
        area = AREA_IDS[int(parts[2]) - 1]
    except (ValueError, IndexError):
        return _ussd("END", "Eneo si sahihi." if lang == "sw" else "Invalid area.")
    if action == "status":
        return _ussd("END", status_text(st, area, lang))
    if action == "subscribe":
        st.put_subscriber(phone, area, lang, now())
        msg = sms.reply("subscribe", lang, area)
        queue_sms(st, phone, msg)          # SMS confirmation - USSD screens vanish
        st.commit()
        return _ussd("END", msg)
    add_report(st, phone, action, area, f"USSD {action}", lang, channel="ussd")
    st.commit()
    return _ussd("END", sms.reply(action, lang, area))


# ------------------------------------------------------------- status -------
def _status_context(st, t):
    """Data shared by all area statuses - fetched once per dashboard/summary call."""
    return {"reports": st.reports_since(t - 7 * 86400), "alerts": st.open_alerts(), "nodes": st.list_nodes()}


def area_status(st, area_id, t=None, ctx=None):
    t = t or now()
    ctx = ctx or _status_context(st, t)
    day = t - 86400
    latest = [q for q in st.quality_latest(area_id) if q["ts"] > t - 3 * 86400]
    statuses = [q["status"] for q in latest]
    last_ts = max((q["ts"] for q in latest), default=None)
    reps = [r for r in ctx["reports"] if r.get("area_id") == area_id]
    counts = {}
    for k in {r["kind"] for r in reps if r["ts"] > day}:
        counts[k] = len({r["phone_hash"] for r in reps if r["kind"] == k and r["ts"] > day})
    prices = [r["value"] for r in reps if r["kind"] == "price" and r.get("value") is not None]
    alerts = sorted(({k: a.get(k) for k in ("id", "kind", "severity", "title_en", "title_sw", "ts")}
                     for a in ctx["alerts"] if a.get("area_id") == area_id), key=lambda a: -a["ts"])
    q = quality.worst(statuses) if statuses else "unknown"
    if counts.get("dirty", 0) >= 3 and q == quality.SAFE:
        q = quality.CAUTION
    last_no = max((r["ts"] for r in reps if r["kind"] == "no_water"), default=None)
    last_ok = max((r["ts"] for r in reps if r["kind"] == "restored"), default=None)
    supply_out = bool(last_no and last_no > day and (not last_ok or last_ok < last_no))
    area_dmas = {n.get("dma_id") for n in ctx["nodes"] if n.get("area_id") == area_id}
    if any(a["kind"] == "supply_interruption" and a.get("dma_id") in area_dmas for a in ctx["alerts"]):
        supply_out = True
    return {"id": area_id, "name": AREA_NAMES.get(area_id, area_id), "quality": q, "quality_ts": last_ts,
            "supply_out": supply_out, "reports_24h": counts,
            "vendor_price_kes_20l": statistics.median(prices) if prices else None,
            "open_alerts": alerts}


def status_text(st, area_id, lang):
    s = area_status(st, area_id)
    name = s["name"]
    if lang == "en":
        ql = {"safe": "SAFE", "caution": "CAUTION - boil drinking water",
              "unsafe": "UNSAFE - do not drink untreated", "unknown": "not tested recently"}[s["quality"]]
        txt = f"{name}: water {ql}."
        if s["supply_out"]:
            txt += " Supply interrupted."
        if s["vendor_price_kes_20l"]:
            txt += f" Vendor price ~KES {s['vendor_price_kes_20l']:.0f}/20L."
    else:
        ql = {"safe": "SALAMA", "caution": "TAHADHARI - chemsha ya kunywa",
              "unsafe": "SI SALAMA - usinywe bila kutibu", "unknown": "hayajapimwa karibuni"}[s["quality"]]
        txt = f"{name}: maji {ql}."
        if s["supply_out"]:
            txt += " Maji yamekatika."
        if s["vendor_price_kes_20l"]:
            txt += f" Bei ya mchuuzi ~KES {s['vendor_price_kes_20l']:.0f}/mtungi."
    return txt


# ------------------------------------------------------------ leaks ---------
def load_network(st, dma_id):
    nodes = {n["id"]: n for n in st.list_nodes() if n.get("dma_id") == dma_id}
    pipes = [p for p in st.list_pipes() if p["node_a"] in nodes or p["node_b"] in nodes]
    return leaks.Network(nodes, pipes)


def baseline_for(st, node_id, t, metric="pressure_bar", history_days=7):
    """Typical value for this sensor at this hour of day (EAT), from the last 7 days.

    Cached per sensor and recomputed at most every BASELINE_TTL_S, so the leak check
    every few minutes reads only the latest 20 minutes of data.
    """
    key = f"baseline:{node_id}:{metric}"
    ts_c, val = st.get_cache(key)
    if ts_c is None or ts_c > t or t - ts_c > config.BASELINE_TTL_S:
        hist = st.series(node_id, metric, t - history_days * 86400, t - 3600)
        by_hour = {h: [] for h in range(24)}
        for ts, v in hist:
            by_hour[local_hour(ts)].append(v)
        val = {"all": statistics.median([v for _, v in hist]) if len(hist) >= 3 else None, "by_hour": {}}
        for h in range(24):
            vals = by_hour[h] + by_hour[(h - 1) % 24] + by_hour[(h + 1) % 24]
            if len(vals) >= 3:
                val["by_hour"][str(h)] = statistics.median(vals)
        st.set_cache(key, t, val)
    return val["by_hour"].get(str(local_hour(t)), val["all"])


def pressure_drops(st, dma_id, t=None, current_window_s=1200):
    """{node_id: {"baseline","current","drop"}} for every pressure sensor in the DMA."""
    t = t or now()
    out = {}
    for node in load_network(st, dma_id).nodes:
        cur = [v for _, v in st.series(node, "pressure_bar", t - current_window_s, t)]
        if not cur:
            continue
        b = baseline_for(st, node, t)
        if b is None:
            continue
        c = statistics.median(cur)
        out[node] = {"baseline": round(b, 3), "current": round(c, 3), "drop": round(b - c, 3)}
    st.commit()
    return out


def analyze_dma(st, dma_id, t=None):
    t = t or now()
    pd = pressure_drops(st, dma_id, t)
    drops = {n: v["drop"] for n, v in pd.items()}
    cls = leaks.classify_drops(drops, config.PRESSURE_DROP_ALERT_BAR, config.UNIFORM_DROP_RATIO,
                               baselines={n: v["baseline"] for n, v in pd.items()})
    dma = st.get_dma(dma_id)
    dname = dma["name"] if dma else dma_id
    candidates, alert_id = [], None

    if cls == "leak":
        net = load_network(st, dma_id)
        candidates = leaks.localise(net, drops)
        if candidates:
            best = candidates[0]
            na = net.nodes[best["node_a"]]["name"]
            nb = net.nodes[best["node_b"]]["name"]
            alert_id, _ = raise_alert(
                st, "leak", "high",
                f"Probable leak/burst in {dname}: pipe {na} - {nb}, about {best['offset_m']:.0f} m from {na}",
                f"Huenda bomba linavuja {dname}: kati ya {na} na {nb}, karibu mita {best['offset_m']:.0f} kutoka {na}",
                dma_id=dma_id, detail={"candidates": candidates, "drops": pd}, notify=False)
    elif cls == "supply_interruption":
        alert_id, _ = raise_alert(
            st, "supply_interruption", "info",
            f"Water supply interrupted in {dname}. When it returns, let it run briefly and boil drinking water.",
            f"Maji yamekatika {dname}. Yakirudi, yaache yatiririke kidogo na chemsha maji ya kunywa.",
            dma_id=dma_id, detail={"drops": pd})
    else:
        if resolve_alerts(st, "supply_interruption", dma_id=dma_id):
            for a in _dma_areas(st, dma_id):
                notify_area(st, a, f"MajiLinda: Maji yamerudi {AREA_NAMES.get(a, a)}.",
                            f"MajiLinda: Water supply restored in {AREA_NAMES.get(a, a)}.")

    nf = night_flow_for_dma(st, dma_id, t)
    if nf and nf["alert"]:
        last = nf["nights"][-1]
        raise_alert(st, "night_flow", "medium",
                    f"Night flow in {dname} rose {nf['rise_ratio']}x: ~{last['leakage_m3_day']} m3/day lost",
                    f"Mtiririko wa usiku {dname} umeongezeka mara {nf['rise_ratio']}: ~m3 {last['leakage_m3_day']} kwa siku zinapotea",
                    dma_id=dma_id, detail=nf, notify=False)

    if cls != "normal":
        st.add_leak_event({"ts": t, "dma_id": dma_id, "classification": cls, "drops_json": json.dumps(pd),
                           "candidates_json": json.dumps(candidates), "alert_id": alert_id})
    st.commit()
    return {"dma_id": dma_id, "classification": cls, "drops": pd, "candidates": candidates,
            "night_flow": nf, "alert_id": alert_id}


def night_flow_for_dma(st, dma_id, t=None, days=14, use_cache=True):
    """Minimum-night-flow analysis; cached for NIGHTFLOW_TTL_S (it changes once a night)."""
    t = t or now()
    key = f"nightflow:{dma_id}"
    if use_cache:
        ts_c, val = st.get_cache(key)
        if ts_c is not None and ts_c <= t and t - ts_c < config.NIGHTFLOW_TTL_S:
            return val
    dma = st.get_dma(dma_id)
    if not dma or not dma.get("inlet_node"):
        return None
    samples = st.series(dma["inlet_node"], "flow_m3h", t - days * 86400, t)
    res = None
    if samples:
        res = leaks.night_flow(samples, dma.get("connections") or 0, config.TZ_OFFSET_HOURS,
                               config.NIGHT_WINDOW_LOCAL, config.NIGHT_USE_L_PER_CONN_H,
                               config.NIGHT_FLOW_RISE_FACTOR)
    st.set_cache(key, t, res)
    st.commit()
    return res


def analyze_all(st, t=None):
    return [analyze_dma(st, d["id"], t) for d in st.list_dmas()]


def run_tasks(st):
    """Periodic work (Cloud Scheduler on Firebase, a thread locally): leak analysis + SMS."""
    res = analyze_all(st)
    sent = flush_outbox(st)
    return {"dmas": [{"dma_id": r["dma_id"], "classification": r["classification"]} for r in res],
            "sms_processed": sent}


# ------------------------------------------------------------- summary ------
def summary(st):
    t = now()
    ctx = _status_context(st, t)
    areas = [area_status(st, a, t, ctx) for a in AREA_IDS]
    alerts = sorted(ctx["alerts"], key=lambda a: (SEVERITY_ORDER.get(a.get("severity"), 2), -a["ts"]))
    out = []
    for a in alerts:
        a = dict(a)
        a["detail"] = json.loads(a.pop("detail_json", None) or "{}")
        a.pop("open", None)
        out.append(a)
    return {"generated": t, "areas": areas, "alerts": out, "devices": st.list_devices(), "dmas": st.list_dmas()}


def network_json(st, dma_id):
    net = load_network(st, dma_id)
    pd = pressure_drops(st, dma_id)
    return {"nodes": [{**n, "pressure": pd.get(n["id"])} for n in net.nodes.values()],
            "pipes": net.pipes}
