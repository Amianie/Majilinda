"""HTTP server (standard library only).

Public:   GET  /                      dashboard
          GET  /api/summary           area status, open alerts, devices
          GET  /api/network?dma=ID    pipes, nodes, live pressure drops
          GET  /api/nightflow?dma=ID  minimum night flow analysis
Devices:  POST /api/readings          header X-Device-Key; JSON or compact text
Telco:    POST /api/sms               Africa's Talking incoming SMS callback
          POST /api/sms/delivery      Africa's Talking delivery-report callback
          POST /api/ussd              Africa's Talking USSD callback
Operator: POST /api/analyze           run leak analysis now      (X-Admin-Token)
          POST /api/samples           enter a lab / field test   (X-Admin-Token)
          POST /api/testers           register a field tester    (X-Admin-Token)
          POST /api/alerts/<id>/resolve                          (X-Admin-Token)
          GET  /api/reports           recent community reports   (X-Admin-Token)
          GET  /api/outbox            outgoing SMS + delivery    (X-Admin-Token)
          POST /api/admin/seed-demo   load demo data (X-Admin-Token, MAJILINDA_ALLOW_DEMO_SEED=1)
Scheduler:POST /api/tasks/run         leak analysis + SMS sending (X-Task-Token or X-Admin-Token)
Health:   GET  /api/health
"""
import hmac
import json
import os
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import africastalking as at
from . import config, db, service

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
MAX_BODY = 256 * 1024


class Handler(BaseHTTPRequestHandler):
    server_version = "MajiLinda/1.0"

    # ---- plumbing ---------------------------------------------------------
    def log_message(self, fmt, *args):
        if os.environ.get("MAJILINDA_QUIET") != "1":
            super().log_message(fmt, *args)

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if not isinstance(body, (bytes, str)):
            body = json.dumps(body, default=str)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("body too large")
        raw = self.rfile.read(n).decode("utf-8", "replace") if n else ""
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip()
        if ctype == "application/json":
            return json.loads(raw or "{}"), raw
        if ctype == "application/x-www-form-urlencoded":
            return {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}, raw
        return None, raw

    def _admin(self):
        tok = self.headers.get("X-Admin-Token", "")
        return hmac.compare_digest(tok, config.ADMIN_TOKEN)

    def _task_ok(self):
        tok = self.headers.get("X-Task-Token", "")
        if config.TASK_TOKEN and hmac.compare_digest(tok, config.TASK_TOKEN):
            return True
        return self._admin()

    def _send_sms_now(self, conn):
        """Local: wake the sender thread. Cloud Run: send before the response is returned,
        because the container gets no CPU once the request has finished."""
        if config.SMS_SEND_MODE == "inline":
            service.flush_outbox(conn)
        else:
            SENDER.wake()

    def _callback_ok(self, query):
        return not config.CALLBACK_SECRET or hmac.compare_digest(
            query.get("secret", [""])[0], config.CALLBACK_SECRET)

    def _route(self, method):
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        conn = get_store()
        try:
            return self._dispatch(method, url.path.rstrip("/") or "/", q, conn)
        except (ValueError, KeyError, json.JSONDecodeError) as e:
            return self._send(400, {"error": f"bad request: {e}"})
        except Exception:
            traceback.print_exc()
            return self._send(500, {"error": "internal error"})
        finally:
            conn.close()

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    # ---- routes -----------------------------------------------------------
    def _dispatch(self, method, path, q, conn):
        if method == "GET":
            if path in ("/", "/index.html"):
                with open(os.path.join(STATIC, "index.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if path == "/api/health":
                return self._send(200, {"ok": True, "store": config.STORE})
            if path == "/api/summary":
                return self._send(200, service.summary(conn))
            if path == "/api/network":
                return self._send(200, service.network_json(conn, q["dma"][0]))
            if path == "/api/nightflow":
                return self._send(200, service.night_flow_for_dma(conn, q["dma"][0]) or {})
            if path == "/api/reports":
                if not self._admin():
                    return self._send(401, {"error": "admin token required"})
                lim = min(500, int(q.get("limit", ["100"])[0]))
                return self._send(200, conn.recent_reports(lim))
            if path == "/api/outbox":
                if not self._admin():
                    return self._send(401, {"error": "admin token required"})
                keep = ("id", "ts", "phone", "message", "status", "attempts", "status_code", "cost",
                        "at_message_id", "delivery_status", "failure_reason", "error")
                out = [{k: r.get(k) for k in keep} for r in conn.recent_outbox(100)]
                for r in out:
                    r["phone"] = service.mask_phone(r["phone"])
                return self._send(200, {"stats": service.sms_stats(conn), "messages": out})
            return self._send(404, {"error": "not found"})

        data, raw = self._body()

        if path == "/api/readings":
            dev = service.auth_device(conn, self.headers.get("X-Device-Key"))
            if not dev:
                return self._send(401, {"error": "unknown device key"})
            if data is None:
                entries = service.parse_compact(raw)
            elif "batch" in data:
                entries = [(e.get("ts"), e.get("readings", {})) for e in data["batch"]]
            else:
                entries = [(data.get("ts"), data.get("readings", {}))]
            n = service.ingest(conn, dev, entries)
            return self._send(200, {"stored": n, "server_time": int(time.time())})

        if path == "/api/sms":
            if not self._callback_ok(q):
                return self._send(403, {"error": "forbidden"})
            m = at.parse_incoming_sms(data or {})
            if not m["phone"]:
                return self._send(400, {"error": "missing 'from'"})
            reply = service.handle_sms(conn, m["phone"], m["text"])
            self._send_sms_now(conn)             # reply goes out via the AT API, not this response
            return self._send(200, {"reply": reply})

        if path == "/api/sms/delivery":
            if not self._callback_ok(q):
                return self._send(403, {"error": "forbidden"})
            return self._send(200, {"updated": service.handle_delivery_report(conn, data or {})})

        if path == "/api/ussd":
            if not self._callback_ok(q):
                return self._send(403, "END Forbidden", "text/plain")
            u = at.parse_ussd(data or {})
            out = service.handle_ussd(conn, u["phone"], u["text"])
            self._send_sms_now(conn)
            return self._send(200, out, "text/plain; charset=utf-8")

        if path == "/api/tasks/run":
            if not self._task_ok():
                return self._send(401, {"error": "task token required"})
            return self._send(200, service.run_tasks(conn))

        # ---- operator endpoints ----
        if not self._admin():
            return self._send(401, {"error": "admin token required"})
        if not isinstance(data, dict):
            data = {}
        if path == "/api/analyze":
            res = service.analyze_all(conn)
            self._send_sms_now(conn)
            return self._send(200, res)
        if path == "/api/samples":
            res = service.add_quality_sample(conn, data["values"], area_id=data.get("area_id"),
                                             node_id=data.get("node_id"), source=data.get("source", "lab"))
            conn.commit()
            self._send_sms_now(conn)
            return self._send(200, res)
        if path == "/api/testers":
            service.add_tester(conn, data["phone"], data.get("name", ""), data.get("area_id"))
            return self._send(200, {"ok": True})
        if path == "/api/admin/seed-demo":
            if not config.ALLOW_DEMO_SEED:
                return self._send(403, {"error": "demo seeding disabled (set MAJILINDA_ALLOW_DEMO_SEED=1)"})
            from . import demo
            res = demo.reset_and_build(conn)
            service.flush_outbox(conn, client=None)    # demo SMS are only logged, never sent
            return self._send(200, res)
        parts = path.split("/")
        if len(parts) == 5 and parts[2] == "alerts" and parts[4] == "resolve":
            return self._send(200, {"resolved": service.resolve_alert(conn, parts[3])})
        return self._send(404, {"error": "not found"})


class OutboxSender(threading.Thread):
    """Sends queued SMS through Africa's Talking in the background, so AT callbacks
    get an immediate HTTP 200 (AT times out slow callbacks) and retries happen
    even when no one is using the system."""

    def __init__(self, interval=10):
        super().__init__(daemon=True, name="sms-sender")
        self.interval = interval
        self._wake = threading.Event()
        self._stop = threading.Event()

    def wake(self):
        self._wake.set()

    def stop(self):
        self._stop.set()
        self._wake.set()

    def run(self):
        while not self._stop.is_set():
            self._wake.wait(self.interval)
            self._wake.clear()
            conn = get_store()
            try:
                service.flush_outbox(conn)
            except Exception:
                traceback.print_exc()
            finally:
                conn.close()


SENDER = OutboxSender()
_SHARED_STORE = None
_STORE_LOCK = threading.Lock()


def get_store():
    """SQLite: a connection per request. Firestore: one shared, thread-safe client
    (creating a gRPC channel per request would add ~100 ms to every call)."""
    global _SHARED_STORE
    if config.STORE != "firestore":
        return db.connect()
    with _STORE_LOCK:
        if _SHARED_STORE is None:
            _SHARED_STORE = db.connect()
        return _SHARED_STORE


def _background_loop(stop):
    while not stop.wait(config.ANALYSIS_INTERVAL):
        conn = get_store()
        try:
            service.analyze_all(conn)
            SENDER.wake()
        except Exception:
            traceback.print_exc()
        finally:
            conn.close()


def start_background(stop):
    """Start the SMS sender and periodic analysis threads."""
    if config.SMS_SEND_MODE != "inline" and not SENDER.is_alive():
        SENDER.start()
    if config.ANALYSIS_INTERVAL > 0:
        threading.Thread(target=_background_loop, args=(stop,), daemon=True).start()


def main():
    conn = get_store()
    db.init(conn)
    conn.close()
    stop = threading.Event()
    start_background(stop)
    httpd = ThreadingHTTPServer((config.HOST, config.PORT), Handler)
    if config.STORE == "firestore":
        where = f"Firestore project {config.GCP_PROJECT or '(default)'}"
        if os.environ.get("FIRESTORE_EMULATOR_HOST"):
            where += f" via emulator {os.environ['FIRESTORE_EMULATOR_HOST']}"
    else:
        where = config.DB_PATH
    print(f"MajiLinda running on http://localhost:{config.PORT}  (storage: {where})", flush=True)
    client = at.client_from_config(config)
    print(f"SMS via Africa's Talking: {client.base_url} (user {client.username})" if client
          else "SMS: no AT_USERNAME/AT_API_KEY set - outgoing SMS are printed to the console")
    if config.ADMIN_TOKEN_GENERATED:
        print(f"Operator token for this session: {config.ADMIN_TOKEN}  (set MAJILINDA_ADMIN_TOKEN to fix it)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        SENDER.stop()
        httpd.server_close()


if __name__ == "__main__":
    main()
