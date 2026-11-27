import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("MAJILINDA_QUIET", "1")

from majilinda import config, db, demo, leaks, quality, service, sms  # noqa: E402


class QualityTests(unittest.TestCase):
    def test_safe(self):
        r = quality.assess({"ph": 7.2, "turbidity": 0.5, "cl": 0.4, "tds": 300})
        self.assertEqual(r["status"], quality.SAFE)

    def test_intrusion_escalates(self):
        r = quality.assess({"turbidity": 3, "cl": 0.05})
        self.assertEqual(r["status"], quality.UNSAFE)
        self.assertIn("intrusion", r["flags"])

    def test_saline_from_conductivity(self):
        r = quality.assess({"ec": 2600})
        self.assertEqual(r["status"], quality.UNSAFE)
        self.assertIn("saline", r["flags"])

    def test_faecal(self):
        self.assertEqual(quality.assess({"h2s": 1})["status"], quality.UNSAFE)

    def test_low_chlorine_caution(self):
        self.assertEqual(quality.assess({"cl": 0.1})["status"], quality.CAUTION)


class LeakTests(unittest.TestCase):
    def setUp(self):
        # simple line + branch:  A --1000-- B --1000-- C,   B --800-- D
        self.net = leaks.Network(
            {n: {"lat": 0, "lon": i * 0.01} for i, n in enumerate("ABCD")},
            [{"id": "AB", "node_a": "A", "node_b": "B", "length_m": 1000},
             {"id": "BC", "node_a": "B", "node_b": "C", "length_m": 1000},
             {"id": "BD", "node_a": "B", "node_b": "D", "length_m": 800}])

    def test_classify(self):
        self.assertEqual(leaks.classify_drops({"A": 0.05, "B": 0.1}), "normal")
        self.assertEqual(leaks.classify_drops({"A": 2.9, "B": 3.0, "C": 2.8, "D": 3.0}), "supply_interruption")
        self.assertEqual(leaks.classify_drops({"A": 0.1, "B": 0.6, "C": 0.2, "D": 0.1}), "leak")

    def test_localise_finds_pipe(self):
        # leak on BC, 600 m from B
        def d(n):
            return {"A": 1600, "B": 600, "C": 400, "D": 1400}[n]
        drops = {n: 0.8 / (1 + d(n) / 300) for n in "ABCD"}
        best = leaks.localise(self.net, drops)[0]
        self.assertEqual(best["pipe_id"], "BC")
        self.assertLess(abs(best["offset_m"] - 600), 150)

    def test_toa(self):
        # leak 300 m from A on a 1000 m PVC pipe, c = 450 m/s
        ta, tb = 300 / 450, 700 / 450
        self.assertAlmostEqual(leaks.toa_locate(1000, 450, ta, tb), 300, places=6)

    def test_night_flow_alert(self):
        import datetime as dt
        base = dt.datetime(2026, 11, 1, 23, 30, tzinfo=dt.timezone.utc).timestamp()  # 02:30 EAT
        samples = [(base + d * 86400, 10 if d < 5 else 18) for d in range(7)]
        r = leaks.night_flow(samples, connections=1000)
        self.assertTrue(r["alert"])
        self.assertEqual(len(r["nights"]), 7)


class SmsParseTests(unittest.TestCase):
    def check(self, text, kind, area):
        p = sms.parse(text)
        self.assertEqual((p["kind"], p["area"]), (kind, area), text)
        return p

    def test_swahili(self):
        self.check("Hakuna maji Chaani tangu jana", "no_water", "chaani")
        self.check("Bomba limepasuka Jomvu karibu na shule", "leak", "jomvu_kuu")
        self.check("bomba linavuja port reitz", "leak", "port_reitz")
        self.check("maji machafu yana harufu kipevu", "dirty", "kipevu")
        self.check("Maji yamerudi Mikindani", "restored", "mikindani")
        self.check("JIUNGE Changamwe", "subscribe", "changamwe")
        self.check("maji katika Chaani", "unknown", "chaani")

    def test_english(self):
        p = self.check("No water in Miritini", "no_water", "miritini")
        self.assertEqual(p["lang"], "en")
        self.check("STATUS portreitz", "status", "port_reitz")

    def test_price_and_test(self):
        self.assertEqual(self.check("BEI 50 Jomvu", "price", "jomvu_kuu")["value"], 50)
        p = self.check("PIMA Kipevu CL 0.1 TURB 8 PH 7.2", "test", "kipevu")
        self.assertEqual(p["metrics"], {"chlorine_mgl": 0.1, "turbidity_ntu": 8, "ph": 7.2})


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.conn = db.connect(os.path.join(self.tmp, "t.db"))
        db.init(self.conn)

    def tearDown(self):
        self.conn.close()

    def test_demo_localises_burst(self):
        out = demo.build(self.conn, verbose=False)
        res = out["result"]
        self.assertEqual(res["classification"], "leak")
        best = res["candidates"][0]
        self.assertEqual(best["pipe_id"], out["true_pipe"])
        self.assertLess(abs(best["offset_m"] - out["true_offset"]), 200)
        self.assertTrue(res["night_flow"]["alert"])
        st = service.area_status(self.conn, "chaani")
        self.assertEqual(st["quality"], "unsafe")
        self.assertTrue(service.area_status(self.conn, "jomvu_kuu")["supply_out"])
        self.assertEqual(service.area_status(self.conn, "miritini")["quality"], "unsafe")

    def test_supply_cut_not_leak_and_restore_notifies(self):
        demo.build(self.conn, verbose=False)
        t = service.now()
        for n in demo.PRESSURE_SENSORS:   # everything goes to ~0 bar: rationing
            self.conn.execute("INSERT INTO readings(device_id,node_id,ts,metric,value) VALUES (?,?,?,?,?)",
                              ("x", n, t + 60, "pressure_bar", 0.05))
        self.conn.execute("DELETE FROM readings WHERE metric='pressure_bar' AND ts>? AND ts<?", (t - 1200, t + 1))
        res = service.analyze_dma(self.conn, "changamwe_dma", t + 61)
        self.assertEqual(res["classification"], "supply_interruption")
        self.assertTrue(service.area_status(self.conn, "kipevu")["supply_out"])
        # pressure comes back to normal -> alert resolved, subscribers told
        t2 = t + 1300
        for n in res["drops"]:
            self.conn.execute("INSERT INTO readings(device_id,node_id,ts,metric,value) VALUES (?,?,?,?,?)",
                              ("x", n, t2 - 10, "pressure_bar", service.baseline_for(self.conn, n, t2)))
        self.assertEqual(service.analyze_dma(self.conn, "changamwe_dma", t2)["classification"], "normal")
        self.assertFalse(service.area_status(self.conn, "kipevu")["supply_out"])
        msgs = [r[0] for r in self.conn.execute("SELECT message FROM outbox")]
        self.assertTrue(any("Maji yamerudi Chaani" in m for m in msgs))

    def test_ussd_flow(self):
        self.assertTrue(service.handle_ussd(self.conn, "+254700000000", "").startswith("CON"))
        self.assertIn("Choose area", service.handle_ussd(self.conn, "+254700000000", "2*1"))
        out = service.handle_ussd(self.conn, "+254700000000", "2*1*6")
        self.assertTrue(out.startswith("END Thank you"))
        n = self.conn.execute("SELECT COUNT(*) FROM reports WHERE kind='no_water' AND area_id='jomvu_kuu'").fetchone()[0]
        self.assertEqual(n, 1)

    def test_untrusted_tester_rejected(self):
        msg = service.handle_sms(self.conn, "+254799999999", "PIMA Chaani CL 0.0 TURB 9")
        self.assertIn("haijasajiliwa", msg)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM quality_samples").fetchone()[0], 0)

    def test_phone_privacy(self):
        service.handle_sms(self.conn, "+254712345678", "hakuna maji chaani")
        r = self.conn.execute("SELECT phone_hash, phone_masked FROM reports").fetchone()
        self.assertNotIn("12345", r["phone_masked"] + r["phone_hash"])


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from http.server import ThreadingHTTPServer
        from majilinda import server
        cls.tmp = tempfile.mkdtemp()
        config.DB_PATH = os.path.join(cls.tmp, "http.db")
        conn = db.connect()
        db.init(conn)
        cls.key = service.register_device(conn, "dev1", None, "quality")
        conn.close()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def req(self, path, data=None, headers=None, ctype="application/json"):
        body = None
        if data is not None:
            body = (json.dumps(data) if ctype == "application/json" else data).encode()
        r = urllib.request.Request(self.base + path, data=body, headers={"Content-Type": ctype, **(headers or {})})
        try:
            with urllib.request.urlopen(r) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def test_dashboard_and_summary(self):
        self.assertEqual(self.req("/")[0], 200)
        code, body = self.req("/api/summary")
        self.assertEqual(code, 200)
        self.assertEqual(len(json.loads(body)["areas"]), len(config.AREAS))

    def test_device_auth_and_compact(self):
        self.assertEqual(self.req("/api/readings", {"readings": {"ph": 7}}, {"X-Device-Key": "bad"})[0], 401)
        code, body = self.req("/api/readings", "0 ph=7.1 turb=0.4 bat=3.9\n0 ph=7.0",
                              {"X-Device-Key": self.key}, ctype="text/plain")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["stored"], 3)

    def test_admin_required(self):
        self.assertEqual(self.req("/api/analyze", {})[0], 401)
        self.assertEqual(self.req("/api/analyze", {}, {"X-Admin-Token": config.ADMIN_TOKEN})[0], 200)

    def test_sms_and_ussd_callbacks(self):
        code, body = self.req("/api/sms", "from=%2B254700111222&text=BEI+50+Jomvu", ctype="application/x-www-form-urlencoded")
        self.assertEqual(code, 200)
        self.assertIn("Bei", json.loads(body)["reply"])
        code, body = self.req("/api/ussd", "sessionId=1&phoneNumber=%2B254700&text=1", ctype="application/x-www-form-urlencoded")
        self.assertTrue(body.startswith("CON"))


if __name__ == "__main__":
    unittest.main()
