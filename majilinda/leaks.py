"""Leak detection and localisation algorithms (pure Python, no database).

Three complementary low-cost techniques:

1. classify_drops()  - tell a leak/burst apart from a planned/unplanned supply
                       cut (in Mombasa's intermittent supply, pressure going to
                       zero everywhere is normal and must not raise leak alarms).
2. localise()        - find the most likely leak position on the pipe network
                       from pressure drops at a handful of cheap sensors.
                       Leaks cause the biggest drop near the leak, decaying
                       with hydraulic distance. We search every pipe in 10 m
                       steps and fit a decay model to the observed drops.
3. toa_locate()      - precise position between two sensors on one pipe from
                       the arrival times of the negative pressure wave a
                       sudden burst creates.
4. night_flow()      - minimum night flow (MNF) analysis per District Metered
                       Area: water flowing at 2-4 am is mostly leakage.
"""
import heapq
import math
import statistics


class Network:
    def __init__(self, nodes, pipes):
        """nodes: {id: {"lat":..,"lon":..}}, pipes: [{"id","node_a","node_b","length_m",...}]"""
        self.nodes = nodes
        self.pipes = pipes
        self.adj = {n: [] for n in nodes}
        for p in pipes:
            self.adj.setdefault(p["node_a"], []).append((p["node_b"], p["length_m"]))
            self.adj.setdefault(p["node_b"], []).append((p["node_a"], p["length_m"]))
        self._dist_cache = {}

    def distances_from(self, src):
        if src in self._dist_cache:
            return self._dist_cache[src]
        dist = {src: 0.0}
        heap = [(0.0, src)]
        while heap:
            d, u = heapq.heappop(heap)
            if d > dist.get(u, math.inf):
                continue
            for v, w in self.adj.get(u, []):
                nd = d + w
                if nd < dist.get(v, math.inf):
                    dist[v] = nd
                    heapq.heappush(heap, (nd, v))
        self._dist_cache[src] = dist
        return dist


def classify_drops(drops, min_drop=0.25, uniform_ratio=0.7, baselines=None):
    """drops: {node_id: baseline - current (bar)}; baselines: optional {node_id: baseline}.

    Returns "normal", "supply_interruption" or "leak".
    """
    if not drops:
        return "normal"
    vals = list(drops.values())
    mx = max(vals)
    if mx < min_drop:
        return "normal"
    # Network (almost) empty everywhere: pumps off / rationing, not a leak.
    if baselines and len(vals) >= 3 and all(
            baselines.get(n, 0) > 0 and d / baselines[n] >= 0.8 for n, d in drops.items()):
        return "supply_interruption"
    mn = min(vals)
    if len(vals) >= 3 and mn > 0 and mn / mx >= uniform_ratio:
        return "supply_interruption"
    # A near-total loss of pressure everywhere is also a supply cut
    if len(vals) >= 3 and all(v >= min_drop for v in vals) and statistics.pstdev(vals) < 0.1 * mx:
        return "supply_interruption"
    return "leak"


def _fit(drops_list, dists, lam):
    """Least-squares fit of drop_i = A * exp(-d_i/lam). Returns (A, sse)."""
    f = [math.exp(-d / lam) for d in dists]
    ff = sum(x * x for x in f)
    if ff == 0:
        return 0.0, math.inf
    a = sum(y * x for y, x in zip(drops_list, f)) / ff
    if a <= 0:
        return 0.0, math.inf
    sse = sum((y - a * x) ** 2 for y, x in zip(drops_list, f))
    return a, sse


def localise(network, drops, step_m=10.0, decay_lengths=(150, 250, 400, 650, 1000, 1600), top=3):
    """Rank candidate leak positions.

    network: Network; drops: {sensor_node_id: drop_bar}. Needs >= 3 sensors.
    Returns list of {"pipe_id","node_a","node_b","offset_m","lat","lon","fit_r2","decay_m","est_drop_at_leak_bar"}
    best first, at most one entry per pipe.
    """
    sensors = [n for n in drops if n in network.nodes]
    if len(sensors) < 3:
        return []
    y = [max(0.0, drops[n]) for n in sensors]
    mean_y = sum(y) / len(y)
    sst = sum((v - mean_y) ** 2 for v in y) or 1e-9
    dist = {n: network.distances_from(n) for n in sensors}

    best_per_pipe = {}
    for p in network.pipes:
        a, b, length = p["node_a"], p["node_b"], float(p["length_m"])
        steps = max(1, int(length // step_m))
        for k in range(steps + 1):
            s = min(length, k * step_m)
            ds = []
            for n in sensors:
                da = dist[n].get(a, math.inf) + s
                db = dist[n].get(b, math.inf) + (length - s)
                ds.append(min(da, db))
            if any(math.isinf(d) for d in ds):
                continue
            for lam in decay_lengths:
                amp, sse = _fit(y, ds, lam)
                if math.isinf(sse):
                    continue
                cur = best_per_pipe.get(p["id"])
                if cur is None or sse < cur["_sse"]:
                    na, nb = network.nodes[a], network.nodes[b]
                    t = s / length if length else 0
                    best_per_pipe[p["id"]] = {
                        "pipe_id": p["id"], "node_a": a, "node_b": b,
                        "offset_m": round(s, 1), "length_m": length,
                        "lat": na["lat"] + (nb["lat"] - na["lat"]) * t,
                        "lon": na["lon"] + (nb["lon"] - na["lon"]) * t,
                        "decay_m": lam, "est_drop_at_leak_bar": round(amp, 3),
                        "_sse": sse,
                    }
    ranked = sorted(best_per_pipe.values(), key=lambda c: c["_sse"])[:top]
    for c in ranked:
        c["fit_r2"] = round(max(0.0, 1 - c.pop("_sse") / sst), 3)
    return ranked


def wave_speed(material, default=450):
    from .config import WAVE_SPEED
    return WAVE_SPEED.get((material or "").lower(), default)


def toa_locate(length_m, speed_ms, t_a, t_b):
    """Burst position (metres from sensor A) from negative-pressure-wave arrival
    times t_a, t_b (seconds) at sensors at each end of a pipe of length_m."""
    x = (length_m + speed_ms * (t_a - t_b)) / 2.0
    return max(0.0, min(float(length_m), x))


def night_flow(samples, connections, tz_offset_h=3, window=(2, 4), allowance_l_h=2.0,
               rise_factor=1.3):
    """Minimum night flow analysis.

    samples: iterable of (epoch_ts, flow_m3h) at the DMA inlet.
    Returns {"nights": [{"date","mnf_m3h","leakage_m3h","leakage_m3_day"}], "alert": bool, ...}
    """
    import datetime as dt
    by_night = {}
    for ts, q in samples:
        local = dt.datetime.fromtimestamp(ts, dt.timezone.utc) + dt.timedelta(hours=tz_offset_h)
        if window[0] <= local.hour < window[1]:
            by_night.setdefault(local.date().isoformat(), []).append(float(q))
    legit = connections * allowance_l_h / 1000.0
    nights = []
    for d in sorted(by_night):
        mnf = statistics.mean(by_night[d])
        leak = max(0.0, mnf - legit)
        nights.append({"date": d, "mnf_m3h": round(mnf, 2), "legit_night_use_m3h": round(legit, 2),
                       "leakage_m3h": round(leak, 2), "leakage_m3_day": round(leak * 24, 1)})
    alert = False
    ratio = None
    if len(nights) >= 3:
        prev = statistics.median(n["leakage_m3h"] for n in nights[:-1])
        last = nights[-1]["leakage_m3h"]
        if prev > 0:
            ratio = round(last / prev, 2)
            alert = last > rise_factor * prev
        else:
            alert = last > 0.5
    return {"nights": nights, "alert": alert, "rise_ratio": ratio}
