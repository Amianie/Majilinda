"""MajiLinda <-> Africa's Talking simulator.

Demonstrates the complete Africa's Talking integration without a telco, an AT
account, airtime or a public URL. It plays two roles:

  1. Mock Africa's Talking API   POST /version1/messaging
     Same request (form fields, apiKey header) and same JSON response
     ("SMSMessageData" / per-recipient statusCode) as the real API. After each
     message it POSTs a delivery report back to MajiLinda, like AT does.

  2. Virtual phones (web UI)     http://localhost:8090
     Each phone sends SMS to the shortcode and dials the USSD code. The simulator
     forwards them to MajiLinda's callbacks with exactly the fields AT uses
     (from/to/text/date/id/linkId/networkCode; sessionId/serviceCode/phoneNumber/text).

Every request in both directions is shown in the traffic log.

    python -m majilinda.simulator                      # starts MajiLinda too, fresh demo data
    python -m majilinda.simulator --majilinda-url http://localhost:8080 --admin-token TOKEN
        (then start MajiLinda with AT_API_BASE=http://localhost:8090 AT_USERNAME=sandbox
         AT_API_KEY=atsk_simulator)
"""
import argparse
import collections
import contextlib
import datetime as dt
import io
import itertools
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import africastalking as at

SIM_USERNAME = "sandbox"
SIM_API_KEY = "atsk_simulator"
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
E164 = re.compile(r"^\+\d{10,15}$")

PHONES = [
    {"name": "Amina", "phone": "+254712345001", "network": "63902", "home": "chaani"},
    {"name": "Juma", "phone": "+254733345002", "network": "63903", "home": "jomvu_kuu"},
    {"name": "Mwanaisha", "phone": "+254770345003", "network": "63907", "home": "changamwe"},
]


class SimState:
    def __init__(self, majilinda_url, shortcode, ussd_code, admin_token="", callback_secret="",
                 api_key=SIM_API_KEY, username=SIM_USERNAME, dlr_delay=1.5):
        self.majilinda_url = majilinda_url.rstrip("/")
        self.shortcode = shortcode
        self.ussd_code = ussd_code
        self.admin_token = admin_token
        self.callback_secret = callback_secret
        self.api_key = api_key
        self.username = username
        self.dlr_delay = dlr_delay
        self.lock = threading.Lock()
        self.threads = collections.defaultdict(list)   # phone -> messages
        self.log = collections.deque(maxlen=150)
        self.sessions = {}                               # USSD sessionId -> accumulated text
        self.offline = set()
        self.seq = itertools.count(1)
        self.version = 0
        self.networks = {p["phone"]: p["network"] for p in PHONES}

    # ---- helpers ----------------------------------------------------------
    def _bump(self):
        self.version += 1

    def add_log(self, kind, title, request=None, status=None, response=None):
        with self.lock:
            self.log.appendleft({"n": next(self.seq), "ts": time.time(), "kind": kind, "title": title,
                                 "request": request, "status": status, "response": response})
            self._bump()

    def add_msg(self, phone, direction, text, **extra):
        with self.lock:
            m = {"id": next(self.seq), "ts": time.time(), "dir": direction, "text": text, **extra}
            self.threads[phone].append(m)
            self._bump()
            return m

    def _cb_url(self, path):
        url = self.majilinda_url + path
        if self.callback_secret:
            url += "?secret=" + urllib.parse.quote(self.callback_secret)
        return url

    def post_form(self, path, form, title, kind):
        """POST an AT-style callback to MajiLinda and log the exchange."""
        req = urllib.request.Request(self._cb_url(path), data=urllib.parse.urlencode(form).encode(),
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                code, body = r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            code, body = e.code, e.read().decode("utf-8", "replace")
        except (urllib.error.URLError, OSError) as e:
            code, body = 0, f"MajiLinda unreachable: {e}"
        self.add_log(kind, title, request={"POST": path, "form": form}, status=code, response=body[:600])
        return code, body

    def post_admin(self, path, payload):
        req = urllib.request.Request(self.majilinda_url + path, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json",
                                              "X-Admin-Token": self.admin_token})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                code, body = r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            code, body = e.code, e.read().decode("utf-8", "replace")
        except (urllib.error.URLError, OSError) as e:
            code, body = 0, str(e)
        self.add_log("operator", f"Operator action {path}", request={"POST": path, "json": payload},
                     status=code, response=body[:400])
        return code, body

    # ---- phone -> MajiLinda ----------------------------------------------
    def phone_sends_sms(self, phone, text):
        phone = at.normalize_phone(phone)
        msg = self.add_msg(phone, "out", text, status="Sent")
        form = {"from": phone, "to": self.shortcode, "text": text,
                "date": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                "id": "ATMid_" + secrets.token_hex(8), "linkId": "ATLnk_" + secrets.token_hex(6),
                "networkCode": self.networks.get(phone, "63902")}
        code, _ = self.post_form("/api/sms", form, f"Incoming SMS {phone} → {self.shortcode}", "sms_in")
        with self.lock:
            msg["status"] = "Delivered" if code == 200 else f"Failed (HTTP {code})"
            self._bump()
        return code

    def phone_ussd(self, phone, session_id, user_input):
        phone = at.normalize_phone(phone)
        with self.lock:
            if not session_id or session_id not in self.sessions:
                session_id = "ATUid_" + secrets.token_hex(8)
                text = ""
            else:
                prev = self.sessions[session_id]
                text = f"{prev}*{user_input}" if prev != "" else str(user_input)
            self.sessions[session_id] = text
        form = {"sessionId": session_id, "serviceCode": self.ussd_code, "phoneNumber": phone,
                "text": text, "networkCode": self.networks.get(phone, "63902")}
        code, body = self.post_form("/api/ussd", form, f"USSD {phone} text='{text}'", "ussd")
        if code != 200 or not (body.startswith("CON ") or body.startswith("END ")):
            body = "END Connection problem or invalid MMI code."
        kind, screen = body[:3], body[4:]
        if kind == "END":
            with self.lock:
                self.sessions.pop(session_id, None)
        return {"session_id": session_id, "kind": kind, "screen": screen}

    # ---- mock Africa's Talking API ----------------------------------------
    def at_send(self, headers, form):
        """Implements POST /version1/messaging. Returns (http_status, body, content_type)."""
        req_log = {"POST": "/version1/messaging", "headers": {"apiKey": "***" if headers.get("apiKey") else None},
                   "form": form}
        if headers.get("apiKey") != self.api_key:
            body = "The supplied authentication is invalid"
            self.add_log("at_api", "AT API: rejected (bad apiKey)", req_log, 401, body)
            return 401, body, "text/plain"
        if form.get("username") != self.username:
            body = "The supplied authentication is invalid"
            self.add_log("at_api", "AT API: rejected (wrong username)", req_log, 401, body)
            return 401, body, "text/plain"
        if not form.get("to") or not form.get("message"):
            body = "Request is missing required form field 'to' or 'message'"
            self.add_log("at_api", "AT API: bad request", req_log, 400, body)
            return 400, body, "text/plain"

        message = form["message"]
        parts = at.sms_segments(message)
        recipients, total = [], 0.0
        for number in [n.strip() for n in form["to"].split(",") if n.strip()]:
            if not E164.match(number):
                recipients.append({"statusCode": 403, "number": number, "status": "InvalidPhoneNumber",
                                   "cost": "0", "messageId": "None"})
                continue
            mid = "ATXid_" + secrets.token_hex(12)
            cost = 0.8 * parts
            total += cost
            recipients.append({"statusCode": 101, "number": number, "status": "Success",
                               "cost": f"KES {cost:.4f}", "messageId": mid})
            m = self.add_msg(number, "in", message, status="Sent", message_id=mid,
                             sender=form.get("from") or self.shortcode)
            threading.Timer(self.dlr_delay, self._deliver, args=(number, mid, m)).start()
        ok = sum(1 for r in recipients if r["statusCode"] == 101)
        body = {"SMSMessageData": {"Message": f"Sent to {ok}/{len(recipients)} Total Cost: KES {total:.4f}",
                                   "Recipients": recipients}}
        self.add_log("at_api", f"AT API: send SMS to {len(recipients)} recipient(s)", req_log, 201, body)
        return 201, json.dumps(body), "application/json"

    def _deliver(self, number, mid, msg):
        off = number in self.offline
        status = "Failed" if off else "Success"
        form = {"id": mid, "status": status, "phoneNumber": number,
                "networkCode": self.networks.get(number, "63902"), "retryCount": "0"}
        if off:
            form["failureReason"] = "AbsentSubscriber"
        with self.lock:
            msg["status"] = "Failed: phone off" if off else "Delivered"
            if off:
                msg["hidden"] = True     # the phone never received it
            self._bump()
        self.post_form("/api/sms/delivery", form, f"Delivery report {status} for {number}", "dlr")

    def snapshot(self):
        with self.lock:
            return {"version": self.version, "shortcode": self.shortcode, "ussd_code": self.ussd_code,
                    "majilinda_url": self.majilinda_url, "phones": PHONES, "offline": sorted(self.offline),
                    "threads": {k: list(v) for k, v in self.threads.items()}, "log": list(self.log),
                    "operator": bool(self.admin_token)}


def make_handler(state):
    class Handler(BaseHTTPRequestHandler):
        server_version = "MajiLindaSim/1.0"

        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            if not isinstance(body, (str, bytes)):
                body = json.dumps(body, default=str)
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n).decode("utf-8", "replace") if n else ""
            if (self.headers.get("Content-Type") or "").startswith("application/json"):
                return json.loads(raw or "{}")
            return {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}

        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path
            if path in ("/", "/index.html", "/simulator", "/simulator.html"):
                with open(os.path.join(STATIC, "simulator.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if path == "/sim/state":
                return self._send(200, state.snapshot())
            return self._send(404, {"error": "not found"})

        def do_POST(self):
            path = urllib.parse.urlparse(self.path).path
            try:
                data = self._read()
                if path == "/version1/messaging":
                    code, body, ctype = state.at_send(self.headers, data)
                    return self._send(code, body, ctype)
                if path == "/sim/sms":
                    if not data.get("text", "").strip():
                        return self._send(400, {"error": "empty message"})
                    return self._send(200, {"status": state.phone_sends_sms(data["phone"], data["text"])})
                if path == "/sim/ussd":
                    return self._send(200, state.phone_ussd(data["phone"], data.get("session_id"),
                                                            data.get("input", "")))
                if path == "/sim/power":
                    p = at.normalize_phone(data["phone"])
                    with state.lock:
                        state.offline.symmetric_difference_update({p})
                        state._bump()
                    return self._send(200, {"offline": p in state.offline})
                if path == "/sim/scenario":
                    return self._send(200, run_scenario(state, data.get("name"), data.get("area", "chaani")))
                return self._send(404, {"error": "not found"})
            except (KeyError, ValueError) as e:
                return self._send(400, {"error": f"bad request: {e}"})
    return Handler


SCENARIOS = {
    "contamination": {"turbidity_ntu": 9.0, "chlorine_mgl": 0.0, "ph": 7.1},
    "saline": {"tds_mgl": 1900, "ph": 7.8},
    "all_clear": {"turbidity_ntu": 0.4, "chlorine_mgl": 0.4, "ph": 7.2, "tds_mgl": 400},
}


def run_scenario(state, name, area):
    if not state.admin_token:
        return {"error": "Scenarios need the operator token (--admin-token)"}
    if name == "analyze":
        code, body = state.post_admin("/api/analyze", {})
    elif name in SCENARIOS:
        code, body = state.post_admin("/api/samples", {"area_id": area, "values": SCENARIOS[name],
                                                        "source": f"simulator:{name}"})
    else:
        return {"error": f"unknown scenario {name}"}
    return {"status": code}


def _embedded_majilinda(args):
    """Run MajiLinda in this process, wired to the simulator's mock AT API."""
    from . import config, db, demo, server, service

    config.DB_PATH = args.db or os.path.join(config.BASE_DIR, "majilinda_sim.db")
    if not args.keep:
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(config.DB_PATH + suffix):
                os.remove(config.DB_PATH + suffix)
    conn = db.connect()
    db.init(conn)
    if not conn.list_dmas():
        with contextlib.redirect_stdout(io.StringIO()):     # demo prints its own SMS log
            demo.build(conn, verbose=False)
            service.flush_outbox(conn, client=None)          # demo SMS are only logged
    # demo testers/subscribers for the virtual phones
    service.add_tester(conn, PHONES[0]["phone"], "Amina (Chaani kiosk)", "chaani")
    conn.commit()
    conn.close()

    config.AT_USERNAME = SIM_USERNAME
    config.AT_API_KEY = SIM_API_KEY
    config.AT_API_BASE = f"http://127.0.0.1:{args.port}"
    config.AT_SENDER_ID = args.shortcode
    if args.admin_token:
        config.ADMIN_TOKEN = args.admin_token
    os.environ["MAJILINDA_QUIET"] = "1"

    httpd = ThreadingHTTPServer(("0.0.0.0", args.majilinda_port), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    server.start_background(threading.Event())
    return f"http://127.0.0.1:{args.majilinda_port}", config.ADMIN_TOKEN, config.CALLBACK_SECRET


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    env = os.environ.get
    ap.add_argument("--port", type=int, default=int(env("SIM_PORT") or env("PORT") or 8090),
                    help="simulator port (default 8090; $PORT on Cloud Run)")
    ap.add_argument("--majilinda-url", default=env("MAJILINDA_URL"),
                    help="use an already-running MajiLinda instead of starting one ($MAJILINDA_URL)")
    ap.add_argument("--majilinda-port", type=int, default=8080, help="port for the embedded MajiLinda")
    ap.add_argument("--admin-token", default=env("MAJILINDA_ADMIN_TOKEN", ""),
                    help="MajiLinda operator token (enables scenario buttons)")
    ap.add_argument("--callback-secret", default=env("MAJILINDA_CALLBACK_SECRET", ""),
                    help="MAJILINDA_CALLBACK_SECRET of the target server")
    ap.add_argument("--shortcode", default=os.environ.get("AT_SHORTCODE", "22384"))
    ap.add_argument("--ussd-code", default=os.environ.get("AT_USSD_CODE", "*384*4242#"))
    ap.add_argument("--db", help="database file for the embedded MajiLinda (default majilinda_sim.db)")
    ap.add_argument("--keep", action="store_true", help="keep the existing simulator database")
    args = ap.parse_args()

    if args.majilinda_url:
        ml_url, token, secret = args.majilinda_url, args.admin_token, args.callback_secret
    else:
        ml_url, token, secret = _embedded_majilinda(args)

    state = SimState(ml_url, args.shortcode, args.ussd_code, token, secret)
    httpd = ThreadingHTTPServer(("0.0.0.0", args.port), make_handler(state))
    print(f"Phone simulator      : http://localhost:{args.port}")
    print(f"Mock Africa's Talking: http://localhost:{args.port}/version1/messaging "
          f"(username={SIM_USERNAME}, apiKey={SIM_API_KEY})")
    print(f"MajiLinda            : {ml_url}" + ("" if args.majilinda_url else "  (embedded, demo data)"))
    if token:
        print(f"Operator token       : {token}")
    print("Ctrl+C to stop.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
