"""Build a realistic demo: a Changamwe pipe network with 8 low-cost sensors,
7 days of history, a burst on the Chaani line with sewage intrusion, and
community SMS reports from Changamwe & Jomvu.

    python -m majilinda.demo --reset
"""
import argparse
import math
import os
import random

from . import config, db, service
from .leaks import Network

# id, name, area, lat, lon
NODES = [
    ("N0", "Changamwe Reservoir", "changamwe", -4.0200, 39.6280),
    ("N1", "Changamwe Market", "changamwe", -4.0240, 39.6330),
    ("N2", "Kipevu Rd Junction", "kipevu", -4.0310, 39.6370),
    ("N3", "Kipevu Estate", "kipevu", -4.0400, 39.6390),
    ("N4", "Chaani Junction", "chaani", -4.0350, 39.6250),
    ("N5", "Chaani Primary School", "chaani", -4.0420, 39.6180),
    ("N6", "Port Reitz Rd", "port_reitz", -4.0270, 39.6150),
    ("N7", "Port Reitz Hospital", "port_reitz", -4.0300, 39.6060),
    ("N8", "Airport Rd Kiosk", "airport", -4.0360, 39.6030),
    ("N9", "Bangladesh Kiosk", "chaani", -4.0450, 39.6300),
]
PIPES = [("P01", "N0", "N1", "di"), ("P12", "N1", "N2", "upvc"), ("P23", "N2", "N3", "upvc"),
         ("P14", "N1", "N4", "ac"), ("P24", "N2", "N4", "upvc"), ("P45", "N4", "N5", "upvc"),
         ("P46", "N4", "N6", "upvc"), ("P06", "N0", "N6", "di"), ("P67", "N6", "N7", "hdpe"),
         ("P78", "N7", "N8", "hdpe"), ("P58", "N5", "N8", "upvc"), ("P39", "N3", "N9", "hdpe"),
         ("P59", "N5", "N9", "hdpe")]
PRESSURE_SENSORS = ["N0", "N1", "N3", "N4", "N5", "N6", "N8", "N9"]
LEAK_PIPE, LEAK_FRACTION = "P45", 0.6   # true burst position (hidden from the algorithm)


def haversine_m(a, b):
    r = 6371000
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp, dl = p2 - p1, math.radians(b[1] - a[1])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def build(conn, now=None, seed=7, verbose=True):
    rnd = random.Random(seed)
    now = now or service.now()
    db.init(conn)
    service.add_dma(conn, "changamwe_dma", "Changamwe-Chaani DMA", connections=1400, inlet_node="N0")
    coords = {}
    for nid, name, area, lat, lon in NODES:
        service.add_node(conn, nid, name, area, "changamwe_dma", lat, lon)
        coords[nid] = (lat, lon)
    pipes = []
    for pid, a, b, mat in PIPES:
        length = round(haversine_m(coords[a], coords[b]) * 1.15)   # streets are not straight
        service.add_pipe(conn, pid, a, b, length, 110 if mat != "di" else 200, mat)
        pipes.append({"id": pid, "node_a": a, "node_b": b, "length_m": length})
    conn.commit()

    keys = {n: service.register_device(conn, f"ML-P-{n}", n, "pressure") for n in PRESSURE_SENSORS}
    keys["Q1"] = service.register_device(conn, "ML-Q-N1", "N1", "quality")
    keys["Q5"] = service.register_device(conn, "ML-Q-N5", "N5", "quality")
    devs = {k: service.auth_device(conn, v) for k, v in keys.items()}

    net = Network({n: {"lat": c[0], "lon": c[1]} for n, c in coords.items()}, pipes)
    from_inlet = net.distances_from("N0")
    lp = next(p for p in pipes if p["id"] == LEAK_PIPE)
    off = lp["length_m"] * LEAK_FRACTION

    def dist_to_leak(n):
        return min(net.distances_from(n)[lp["node_a"]] + off,
                   net.distances_from(n)[lp["node_b"]] + lp["length_m"] - off)

    leak_start = now - 26 * 3600
    step = 900
    start = now - 7 * 86400
    t = start - start % step
    history = []      # bulk-loaded (one batch) - service.ingest per reading would be far slower
    while t <= now:
        h = service.local_hour(t)
        diurnal = -0.4 if 6 <= h < 9 else (-0.3 if 18 <= h < 21 else (0.15 if h < 5 else 0.0))
        leaking = t >= leak_start
        for n in PRESSURE_SENSORS:
            p = 3.3 - 0.00025 * from_inlet[n] + diurnal + rnd.gauss(0, 0.03)
            if leaking:
                p -= 0.9 / (1 + dist_to_leak(n) / 350)      # different shape to the fitting model
            history.append((devs[n]["id"], n, t, "pressure_bar", round(p, 3)))
        # DMA inlet flow (m3/h): night ~13, day ~70, +9 m3/h from the burst
        base = 13 if h < 5 else (75 if 6 <= h < 21 else 35)
        history.append((devs["N0"]["id"], "N0", t, "flow_m3h",
                        round(base + rnd.gauss(0, 0.8) + (9 if leaking else 0), 2)))
        t += step
    conn.add_readings(history)
    conn.commit()

    # Water-quality sensors every 2 hours; Chaani school sees intrusion after the burst
    t = now - 3 * 86400
    while t <= now:
        service.ingest(conn, devs["Q1"], [(t, {"ph": 7.3 + rnd.gauss(0, 0.05), "turbidity_ntu": 0.6 + abs(rnd.gauss(0, 0.2)),
                                               "tds_mgl": 420 + rnd.gauss(0, 10)})])
        bad = t >= leak_start + 3 * 3600
        service.ingest(conn, devs["Q5"], [(t, {"ph": 7.1 + rnd.gauss(0, 0.05),
                                               "turbidity_ntu": (7.5 if bad else 0.7) + abs(rnd.gauss(0, 0.3)),
                                               "tds_mgl": 510 + rnd.gauss(0, 10)})])
        t += 7200

    # Field testers (kiosk operators with DPD chlorine kits) and a lab result
    service.add_tester(conn, "+254711000001", "Mama Zawadi (Chaani kiosk)", "chaani")
    service.add_tester(conn, "+254711000002", "Omar (Miritini kiosk)", "miritini")
    service.handle_sms(conn, "+254711000001", "PIMA Chaani CL 0.05 TURB 8")
    service.add_quality_sample(conn, {"tds_mgl": 1720, "ph": 7.6}, area_id="miritini", source="lab:borehole MB-3")
    service.add_quality_sample(conn, {"chlorine_mgl": 0.4, "turbidity_ntu": 0.4, "ph": 7.2}, area_id="mikindani",
                               source="field:kiosk")
    service.add_quality_sample(conn, {"chlorine_mgl": 0.3, "turbidity_ntu": 0.8, "ph": 7.4}, area_id="port_reitz",
                               source="field:hospital")

    # Community SMS (mixed Kiswahili / English)
    sms_in = [
        ("+254722100001", "JIUNGE Chaani"), ("+254722100002", "join chaani"),
        ("+254722100003", "JIUNGE Jomvu"),
        ("+254722100004", "Maji machafu yana harufu Chaani"), ("+254722100005", "maji ni chafu chaani"),
        ("+254722100006", "Dirty brown water at Chaani"),
        ("+254722100007", "Bomba limepasuka Chaani karibu na shule ya msingi"),
        ("+254722100008", "Hakuna maji Jomvu tangu jana"), ("+254722100009", "hakuna maji jomvu kuu"),
        ("+254722100010", "No water in Jomvu since Monday"), ("+254722100011", "BEI 50 Jomvu"),
        ("+254722100012", "bei 40 jomvu"), ("+254722100013", "BEI 60 Jomvu"),
        ("+254722100014", "Hamna maji Miritini"), ("+254722100015", "bei 30 Changamwe"),
    ]
    for phone, text in sms_in:
        reply = service.handle_sms(conn, phone, text)
        if verbose:
            print(f"  SMS  {text!r:55} -> {reply}")

    res = service.analyze_dma(conn, "changamwe_dma", now)
    conn.commit()
    if verbose:
        print("\nLeak analysis:", res["classification"])
        for c in res["candidates"]:
            print(f"  pipe {c['pipe_id']} ({c['node_a']}-{c['node_b']}) {c['offset_m']:.0f} m from {c['node_a']}"
                  f"  fit r2={c['fit_r2']}")
        print(f"  TRUE leak: pipe {LEAK_PIPE} {off:.0f} m from {lp['node_a']}")
        nf = res["night_flow"]
        if nf:
            print(f"  Night flow alert: {nf['alert']}  last night leakage {nf['nights'][-1]['leakage_m3_day']} m3/day")
        print("\nDevice keys (use as X-Device-Key):")
        for k, v in keys.items():
            print(f"  {k}: {v}")
    service.flush_outbox(conn)
    return {"result": res, "true_pipe": LEAK_PIPE, "true_offset": off, "keys": keys}


def reset_and_build(store, verbose=False):
    """Erase all MajiLinda data in the store and load the demo (used by /api/admin/seed-demo)."""
    db.init(store)
    store.wipe()
    out = build(store, verbose=verbose)
    return {"leak_classification": out["result"]["classification"], "device_keys": out["keys"]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reset", action="store_true", help="delete existing data first")
    args = ap.parse_args()
    if config.STORE == "firestore":
        store = db.connect()
        if store.list_dmas() and not args.reset:
            raise SystemExit("Firestore already has MajiLinda data. Re-run with --reset to replace it with demo data.")
        reset_and_build(store, verbose=True)
        print(f"\nDemo data written to Firestore (project {config.GCP_PROJECT or 'default'}).")
        return
    if os.path.exists(config.DB_PATH):
        if not args.reset:
            raise SystemExit(f"{config.DB_PATH} exists. Re-run with --reset to replace it with demo data.")
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(config.DB_PATH + suffix):
                os.remove(config.DB_PATH + suffix)
    conn = db.connect()
    build(conn)
    conn.close()
    print(f"\nDemo database written to {config.DB_PATH}. Start the server with: python -m majilinda")


if __name__ == "__main__":
    main()
