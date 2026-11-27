"""Runs the core scenarios against the Firestore backend.

Needs the Firestore emulator (skipped otherwise):
    firebase emulators:start --only firestore --project demo-majilinda
    set FIRESTORE_EMULATOR_HOST=127.0.0.1:8085 and GOOGLE_CLOUD_PROJECT=demo-majilinda
    .venv\\Scripts\\python -m unittest tests.test_firestore
"""
import os
import sys
import threading
import time
import unittest
import uuid
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("MAJILINDA_QUIET", "1")

try:
    from majilinda.store_firestore import FirestoreStore
    HAVE_LIB = True
except ImportError:
    HAVE_LIB = False

from majilinda import africastalking as at  # noqa: E402
from majilinda import config, db, demo, server, service, simulator  # noqa: E402

ENABLED = HAVE_LIB and bool(os.environ.get("FIRESTORE_EMULATOR_HOST"))
PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT", "demo-majilinda")


def new_store():
    st = FirestoreStore(project=PROJECT, prefix=f"t{uuid.uuid4().hex[:8]}_")
    db.init(st)
    return st


class Fake:
    def __init__(self):
        self.calls = []

    def send_sms(self, recipients, message, enqueue=False):
        self.calls.append(list(recipients))
        return {"summary": "", "recipients": [{"number": r, "status_code": 101, "status": "Success", "ok": True,
                                               "message_id": f"m-{r}-{len(self.calls)}", "cost": "KES 0.8"}
                                              for r in recipients]}


@unittest.skipUnless(ENABLED, "Firestore emulator not configured (FIRESTORE_EMULATOR_HOST)")
class FirestoreScenarioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.st = new_store()
        cls.demo = demo.build(cls.st, verbose=False)

    @classmethod
    def tearDownClass(cls):
        cls.st.wipe()

    def test_demo_leak_localised(self):
        res = self.demo["result"]
        self.assertEqual(res["classification"], "leak")
        self.assertEqual(res["candidates"][0]["pipe_id"], self.demo["true_pipe"])
        self.assertLess(abs(res["candidates"][0]["offset_m"] - self.demo["true_offset"]), 200)
        self.assertTrue(res["night_flow"]["alert"])

    def test_summary_and_status(self):
        s = service.summary(self.st)
        by = {a["id"]: a for a in s["areas"]}
        self.assertEqual(by["chaani"]["quality"], "unsafe")
        self.assertEqual(by["miritini"]["quality"], "unsafe")
        self.assertTrue(by["jomvu_kuu"]["supply_out"])
        self.assertEqual(by["jomvu_kuu"]["vendor_price_kes_20l"], 50)
        self.assertTrue(any(a["kind"] == "leak" for a in s["alerts"]))
        self.assertIn("Jomvu Kuu", service.status_text(self.st, "jomvu_kuu", "en"))

    def test_device_ingest_and_auth(self):
        key = service.register_device(self.st, "fs-dev", "N1", "quality")
        dev = service.auth_device(self.st, key)
        self.assertEqual(dev["node_id"], "N1")
        self.assertIsNone(service.auth_device(self.st, "nope"))
        n = service.ingest(self.st, dev, service.parse_compact("0 ph=7.1 turb=0.3 bat=3.9"))
        self.assertEqual(n, 2)


@unittest.skipUnless(ENABLED, "Firestore emulator not configured (FIRESTORE_EMULATOR_HOST)")
class FirestoreMessagingTests(unittest.TestCase):
    def setUp(self):
        self.st = new_store()

    def tearDown(self):
        self.st.wipe()

    def test_sms_flow_alert_batch_and_delivery(self):
        for p in ("0711000001", "0711000002"):
            service.handle_sms(self.st, p, "JIUNGE Chaani")
        service.handle_ussd(self.st, "0711000003", "2*5*5")
        fake = Fake()
        service.flush_outbox(self.st, client=fake)          # three confirmations
        service.add_quality_sample(self.st, {"turbidity_ntu": 9, "chlorine_mgl": 0}, area_id="chaani", source="lab")
        service.flush_outbox(self.st, client=fake)
        alert_calls = fake.calls[-2:]                         # one call per language
        self.assertEqual(sorted(len(c) for c in alert_calls), [1, 2])
        mid = next(m["at_message_id"] for m in self.st.recent_outbox(20) if m["phone"] == "+254711000003"
                   and "Unsafe" in m["message"])
        self.assertEqual(service.handle_delivery_report(self.st, {"id": mid, "status": "Success"}), 1)
        self.assertEqual(self.st.outbox_by_message_id(mid)[0]["status"], "delivered")
        stats = service.sms_stats(self.st)
        self.assertEqual(stats.get("delivered"), 1)
        self.assertEqual(stats.get("sent"), 5)

    def test_claim_is_exclusive(self):
        for i in range(12):
            service.queue_sms(self.st, f"07110000{i:02d}", "hello")
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.st.claim_outbox(time.time(), 100)))
                   for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        ids = [m["id"] for r in results for m in r]
        self.assertEqual(len(ids), 12)
        self.assertEqual(len(set(ids)), 12)                   # nobody claimed the same SMS twice

    def test_alert_dedup_and_resolve(self):
        a1, created1 = service.raise_alert(self.st, "leak", "high", "x", "x", dma_id="d1", notify=False)
        a2, created2 = service.raise_alert(self.st, "leak", "high", "y", "y", dma_id="d1", notify=False)
        self.assertEqual((a1, created1, created2), (a2, True, False))
        self.assertEqual(service.resolve_alert(self.st, a1), 1)
        self.assertEqual(self.st.open_alerts(), [])

    def test_tester_and_reports(self):
        service.add_tester(self.st, "0711999999", "Omar", "miritini")
        self.assertIn("Kipimo", service.handle_sms(self.st, "0711999999", "PIMA Miritini TDS 1800"))
        self.assertIn("haijasajiliwa", service.handle_sms(self.st, "0711888888", "PIMA Miritini TDS 1800"))
        for p in ("0711000101", "0711000102", "0711000103"):
            service.handle_sms(self.st, p, "maji machafu kipevu")
        self.assertTrue(any(a["kind"] == "community_dirty" for a in self.st.open_alerts()))
        self.assertEqual(len(self.st.recent_reports(10)), 3)


@unittest.skipUnless(ENABLED, "Firestore emulator not configured (FIRESTORE_EMULATOR_HOST)")
class FirestoreHttpEndToEnd(unittest.TestCase):
    """Phone simulator -> MajiLinda HTTP server (Firestore, inline SMS like Cloud Run) -> mock AT."""

    @classmethod
    def setUpClass(cls):
        names = ("STORE", "FIRESTORE_PREFIX", "GCP_PROJECT", "SMS_SEND_MODE", "AT_USERNAME", "AT_API_KEY",
                 "AT_API_BASE")
        cls.saved = {k: getattr(config, k) for k in names}
        config.STORE, config.GCP_PROJECT, config.SMS_SEND_MODE = "firestore", PROJECT, "inline"
        config.FIRESTORE_PREFIX = f"h{uuid.uuid4().hex[:8]}_"
        server._SHARED_STORE = None
        cls.ml = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=cls.ml.serve_forever, daemon=True).start()
        ml_url = f"http://127.0.0.1:{cls.ml.server_address[1]}"
        cls.state = simulator.SimState(ml_url, "22384", "*384*4242#", admin_token=config.ADMIN_TOKEN, dlr_delay=0.05)
        cls.sim = ThreadingHTTPServer(("127.0.0.1", 0), simulator.make_handler(cls.state))
        threading.Thread(target=cls.sim.serve_forever, daemon=True).start()
        config.AT_USERNAME, config.AT_API_KEY = "sandbox", simulator.SIM_API_KEY
        config.AT_API_BASE = f"http://127.0.0.1:{cls.sim.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        server.get_store().wipe()
        for s in (cls.ml, cls.sim):
            s.shutdown()
            s.server_close()
        for k, v in cls.saved.items():
            setattr(config, k, v)
        server._SHARED_STORE = None

    def test_round_trip(self):
        amina = "+254712345001"
        self.assertEqual(self.state.phone_sends_sms(amina, "JIUNGE Chaani"), 200)
        # inline mode: the confirmation was sent through the mock AT API before the callback returned
        self.assertIn("Umejiunga", self.state.threads[amina][-1]["text"])
        simulator.run_scenario(self.state, "contamination", "chaani")
        self.assertIn("si salama", self.state.threads[amina][-1]["text"].lower())
        st = server.get_store()
        end = time.time() + 5
        while time.time() < end and not any(m.get("status") == "delivered" for m in st.recent_outbox(10)):
            time.sleep(0.1)
        self.assertTrue(any(m.get("status") == "delivered" for m in st.recent_outbox(10)))
        r = self.state.phone_ussd(amina, None, "")
        r = self.state.phone_ussd(amina, r["session_id"], "1")
        r = self.state.phone_ussd(amina, r["session_id"], "4")
        r = self.state.phone_ussd(amina, r["session_id"], "5")
        self.assertEqual(r["kind"], "END")
        self.assertIn("Chaani", r["screen"])


if __name__ == "__main__":
    unittest.main()
