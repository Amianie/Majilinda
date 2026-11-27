import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("MAJILINDA_QUIET", "1")

from majilinda import africastalking as at  # noqa: E402
from majilinda import config, db, server, service, simulator  # noqa: E402


def start(httpd):
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{httpd.server_address[1]}"


def wait_for(cond, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


class HelperTests(unittest.TestCase):
    def test_normalize_phone(self):
        for raw in ("0712345678", "+254712345678", "254712345678", "712345678", "0712 345 678", "00254712345678"):
            self.assertEqual(at.normalize_phone(raw), "+254712345678", raw)

    def test_segments(self):
        self.assertEqual(at.sms_segments("a" * 160), 1)
        self.assertEqual(at.sms_segments("a" * 161), 2)
        self.assertEqual(at.sms_segments("ü" * 71), 2)

    def test_callback_parsing(self):
        m = at.parse_incoming_sms({"from": "0712345678", "to": "22384", "text": "HALI Chaani", "linkId": "x"})
        self.assertEqual((m["phone"], m["text"], m["link_id"]), ("+254712345678", "HALI Chaani", "x"))
        u = at.parse_ussd({"sessionId": "s", "phoneNumber": "0712345678", "text": "1*2", "serviceCode": "*384#"})
        self.assertEqual((u["phone"], u["text"]), ("+254712345678", "1*2"))


class MockApiTests(unittest.TestCase):
    """ATClient against the simulator's mock of POST /version1/messaging."""

    @classmethod
    def setUpClass(cls):
        cls.state = simulator.SimState("http://127.0.0.1:9", "22384", "*384*4242#", dlr_delay=60)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), simulator.make_handler(cls.state))
        cls.base = start(cls.httpd)

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def test_send_and_parse(self):
        c = at.ATClient("sandbox", simulator.SIM_API_KEY, base_url=self.base, sender_id="22384")
        res = c.send_sms(["0712000001", "+254733000002", "12"], "Habari")
        self.assertIn("Sent to 2/3", res["summary"])
        codes = [r["status_code"] for r in res["recipients"]]
        self.assertEqual(codes, [101, 101, 403])
        self.assertTrue(res["recipients"][0]["message_id"].startswith("ATXid_"))
        self.assertEqual(self.state.threads["+254712000001"][-1]["text"], "Habari")

    def test_bad_key(self):
        c = at.ATClient("sandbox", "wrong", base_url=self.base)
        with self.assertRaises(at.ATError):
            c.send_sms("+254712000001", "x")


class FakeClient:
    def __init__(self, codes=None, error=None):
        self.calls, self.codes, self.error = [], codes or {}, error

    def send_sms(self, recipients, message, enqueue=False):
        self.calls.append((list(recipients), message))
        if self.error:
            raise at.ATError(self.error)
        out = []
        for r in recipients:
            code = self.codes.get(r, 101)
            out.append({"number": r, "status_code": code, "status": at.STATUS_CODES.get(code), "ok": code in at.ACCEPTED,
                        "message_id": f"id-{r}", "cost": "KES 0.8000"})
        return {"summary": "", "recipients": out}


class OutboxTests(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(os.path.join(tempfile.mkdtemp(), "o.db"))
        db.init(self.conn)

    def tearDown(self):
        self.conn.close()

    def status(self, phone):
        return self.conn.execute("SELECT status FROM outbox WHERE phone=?", (phone,)).fetchone()[0]

    def test_alert_batched_into_one_request(self):
        for p in ("0711000001", "0711000002", "0711000003"):
            self.conn.execute("INSERT INTO subscribers(phone,area_id,lang,created) VALUES (?,?,?,0)",
                              (at.normalize_phone(p), "chaani", "sw"))
        service.notify_area(self.conn, "chaani", "Chemsha maji", "Boil water")
        fake = FakeClient(codes={"+254711000003": 403})
        service.flush_outbox(self.conn, client=fake)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(len(fake.calls[0][0]), 3)
        self.assertEqual(self.status("+254711000001"), "sent")
        self.assertEqual(self.status("+254711000003"), "failed")   # invalid number: no retry

    def test_retry_then_give_up(self):
        service.queue_sms(self.conn, "0711000009", "hello")
        fake = FakeClient(error="network error")
        service.flush_outbox(self.conn, client=fake)
        self.assertEqual(self.status("+254711000009"), "queued")
        self.conn.execute("UPDATE outbox SET attempts=?, sent_ts=0", (config.SMS_MAX_ATTEMPTS - 1,))
        service.flush_outbox(self.conn, client=fake)
        self.assertEqual(self.status("+254711000009"), "failed")

    def test_insufficient_balance_is_retried(self):
        service.queue_sms(self.conn, "0711000010", "hello")
        service.flush_outbox(self.conn, client=FakeClient(codes={"+254711000010": 405}))
        self.assertEqual(self.status("+254711000010"), "queued")

    def test_delivery_report(self):
        service.queue_sms(self.conn, "0711000004", "hello")
        service.flush_outbox(self.conn, client=FakeClient())
        n = service.handle_delivery_report(self.conn, {"id": "id-+254711000004", "status": "Failed",
                                                       "failureReason": "AbsentSubscriber"})
        self.assertEqual(n, 1)
        r = self.conn.execute("SELECT status, delivery_status, failure_reason FROM outbox").fetchone()
        self.assertEqual(tuple(r), ("failed", "Failed", "AbsentSubscriber"))

    def test_ussd_back_and_length(self):
        self.assertIn("Choose area", service.handle_ussd(self.conn, "0711", "2*1*0*1"))   # back, re-pick
        self.assertIn("1. No water", service.handle_ussd(self.conn, "0711", "2*3*0"))
        for text in ("", "1", "2", "1*1", "2*4", "1*4*5", "2*4*6"):
            self.assertLessEqual(len(service.handle_ussd(self.conn, "0711", text)), at.USSD_MAX_CHARS, text)

    def test_ussd_subscribe_sends_sms_confirmation(self):
        out = service.handle_ussd(self.conn, "0711000005", "1*5*5")
        self.assertTrue(out.startswith("END"))
        self.assertEqual(self.status("+254711000005"), "queued")


class EndToEndTests(unittest.TestCase):
    """Virtual phone -> MajiLinda callbacks -> AT send API (mock) -> phone + delivery report."""

    @classmethod
    def setUpClass(cls):
        cls.saved = {k: getattr(config, k) for k in ("DB_PATH", "AT_USERNAME", "AT_API_KEY", "AT_API_BASE")}
        config.DB_PATH = os.path.join(tempfile.mkdtemp(), "e2e.db")
        conn = db.connect()
        db.init(conn)
        conn.close()
        cls.ml = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        ml_url = start(cls.ml)
        cls.state = simulator.SimState(ml_url, "22384", "*384*4242#", admin_token=config.ADMIN_TOKEN, dlr_delay=0.05)
        cls.sim = ThreadingHTTPServer(("127.0.0.1", 0), simulator.make_handler(cls.state))
        sim_url = start(cls.sim)
        config.AT_USERNAME, config.AT_API_KEY, config.AT_API_BASE = "sandbox", simulator.SIM_API_KEY, sim_url

    @classmethod
    def tearDownClass(cls):
        for s in (cls.ml, cls.sim):
            s.shutdown()
            s.server_close()
        for k, v in cls.saved.items():
            setattr(config, k, v)

    def flush(self):
        conn = db.connect()
        try:
            service.flush_outbox(conn)
        finally:
            conn.close()

    def outbox(self, phone):
        conn = db.connect()
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM outbox WHERE phone=? ORDER BY id", (phone,))]
        finally:
            conn.close()

    def test_sms_subscribe_then_alert(self):
        amina, juma = "+254712345001", "+254733345002"
        self.assertEqual(self.state.phone_sends_sms(amina, "JIUNGE Chaani"), 200)
        r = self.state.phone_ussd(juma, None, "")
        self.assertEqual(r["kind"], "CON")
        for choice in ("2", "5"):
            r = self.state.phone_ussd(juma, r["session_id"], choice)
            self.assertEqual(r["kind"], "CON")
        r = self.state.phone_ussd(juma, r["session_id"], "5")       # Chaani
        self.assertEqual(r["kind"], "END")
        self.flush()
        self.assertIn("Umejiunga", self.state.threads[amina][-1]["text"])
        self.assertIn("alerts for Chaani", self.state.threads[juma][-1]["text"])

        self.state.offline.add(juma)
        simulator.run_scenario(self.state, "contamination", "chaani")
        self.flush()
        self.assertIn("si salama", self.state.threads[amina][-1]["text"].lower())
        self.assertTrue(wait_for(lambda: self.outbox(juma)[-1]["delivery_status"] == "Failed"))
        self.assertTrue(wait_for(lambda: self.outbox(amina)[-1]["status"] == "delivered"))
        self.assertEqual(self.outbox(juma)[-1]["failure_reason"], "AbsentSubscriber")

    def test_status_query_reply_arrives_on_phone(self):
        phone = "+254770345003"
        self.state.phone_sends_sms(phone, "HALI Jomvu")
        self.flush()
        self.assertIn("Jomvu Kuu", self.state.threads[phone][-1]["text"])
        self.assertEqual(self.state.threads[phone][-1]["dir"], "in")


if __name__ == "__main__":
    unittest.main()
