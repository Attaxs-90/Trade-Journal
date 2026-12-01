"""Endpunkte und Hilfsfunktionen aus main.py. temp_db() laeuft vor dem Import
von app.main, damit dessen db.init_db() die Temp-Datenbank trifft."""
import unittest

from .helpers import call, insert, make_trade, temp_db

TMP = temp_db()

from app import backup, db, main  # noqa: E402


class LocalOnlyTest(unittest.TestCase):
    def test_lokaler_zugriff_erlaubt(self):
        self.assertEqual(call(main.app, "GET", "/api/accounts")[0], 200)

    def test_fremder_host_abgelehnt(self):
        self.assertEqual(call(main.app, "GET", "/api/accounts", {"host": "evil.example:8420"})[0], 403)

    def test_schreiben_von_fremder_seite_abgelehnt(self):
        tag = {"name": "x", "color": "#ffffff"}
        self.assertEqual(call(main.app, "POST", "/api/tags", {"origin": "https://evil.example"}, tag)[0], 403)
        self.assertEqual(call(main.app, "POST", "/api/tags", {"sec-fetch-site": "cross-site"}, tag)[0], 403)

    def test_schreiben_aus_der_app_erlaubt(self):
        tag = {"name": "ok", "color": "#ffffff"}
        self.assertEqual(call(main.app, "POST", "/api/tags", {"origin": "http://localhost:8420"}, tag)[0], 200)


class EquityRangeTest(unittest.TestCase):
    def test_zeitraum_startet_beim_echten_kontostand(self):
        temp_db()
        account_id = db.add_account("A", "ninjatrader", "", "", "", starting_balance=1000)
        insert([make_trade(1, day="2026-08-01", net=500), make_trade(2, day="2026-09-01", net=100),
                make_trade(3, day="2026-09-02", net=-50)], account_id=account_id)
        status, data = call(main.app, "GET", "/api/analytics/equity?start=2026-09-01")
        self.assertEqual(status, 200)
        self.assertEqual(data["start_balance"], 1500)
        self.assertEqual(data["curve"][0]["cum_net"], 1600)
        self.assertEqual(data["trading_days"], 2)


class FollowedPlanTest(unittest.TestCase):
    def test_ableitung(self):
        strategy = {"ungrouped_rules": [{"id": 1}], "groups": [{"rules": [{"id": 2}]}]}
        self.assertIsNone(main._derive_followed_plan(None, {}))
        self.assertIsNone(main._derive_followed_plan(strategy, {}))
        self.assertTrue(main._derive_followed_plan(strategy, {"1": 1}))
        self.assertFalse(main._derive_followed_plan(strategy, {"1": 1, "2": 0}))
        self.assertTrue(main._derive_followed_plan(strategy, {"1": 1, "99": 0}))  # fremde Regel zaehlt nicht


class BackupTest(unittest.TestCase):
    def test_backup_mit_passwort_leeren_im_eigenen_ordner(self):
        import sqlite3

        tmp = temp_db()
        images = tmp / "images"
        images.mkdir()
        (images / "a.webp").write_bytes(b"x")
        backup.DB_PATH = db.DB_PATH
        backup.IMAGES_DIR = images
        db.add_account("A", "mt5", "1", "geheim", "srv")
        target = tmp / "extern"
        db.set_app_setting("backup_dir", str(target))

        result = backup.run_backup()
        self.assertEqual(result["images_copied"], 1)
        self.assertTrue((target / "images" / "a.webp").exists())
        conn = sqlite3.connect(result["file"])
        try:
            self.assertEqual(conn.execute("SELECT password FROM broker_accounts").fetchone()[0], "")
        finally:
            conn.close()
        self.assertEqual(backup.run_backup()["images_copied"], 0)  # inkrementell
        self.assertIsNone(backup.maybe_run_daily())  # heute schon gesichert


if __name__ == "__main__":
    unittest.main()


class DayReviewApiTest(unittest.TestCase):
    def setUp(self):
        temp_db()

    def test_chip_anlegen_fazit_speichern_chip_loeschen(self):
        status, res = call(main.app, "POST", "/api/review-chips", json_body={"name": "Gegen Trend", "polarity": "bad"})
        self.assertEqual(status, 200)
        chip_id = res["chip"]["id"]
        status, res = call(main.app, "PUT", "/api/days/2026-09-01/review",
                           json_body={"bad_text": "Angst", "chip_ids": [chip_id], "missed_setup": True, "missed_win": 2})
        self.assertEqual(status, 200)
        self.assertEqual(res["review"]["missed_win"], 2)
        self.assertEqual(call(main.app, "DELETE", f"/api/review-chips/{chip_id}")[0], 200)
        _, res = call(main.app, "GET", "/api/review-chips")
        self.assertNotIn(chip_id, [c["id"] for c in res["chips"]])
        _, res = call(main.app, "GET", "/api/days/2026-09-01/review")
        self.assertEqual([c["id"] for c in res["review"]["chips"]], [chip_id])

    def test_ungueltige_eingaben(self):
        self.assertEqual(call(main.app, "POST", "/api/review-chips", json_body={"name": "x", "polarity": "neutral"})[0], 422)
        self.assertEqual(call(main.app, "PUT", "/api/days/kein-datum/review", json_body={})[0], 400)
        self.assertEqual(call(main.app, "PUT", "/api/days/2026-09-01/review", json_body={"missed_win": -1})[0], 422)
