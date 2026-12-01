"""Datenbanklogik gegen eine frische Temp-Datenbank (siehe helpers.temp_db)."""
import unittest

from app import db

from .helpers import insert, make_trade, temp_db


class RuleStatusTest(unittest.TestCase):
    def setUp(self):
        temp_db()
        self.t1, self.t2 = insert([make_trade(1, net=100), make_trade(2, net=-50)])
        self.strategy = db.create_strategy("Test")
        self.rule = db.create_rule(self.strategy["id"], "Nur mit Trend")
        for t in (self.t1, self.t2):
            db.set_trade_strategy(t, self.strategy["id"])
        db.set_trade_rule_status(self.t1, self.rule["id"], True)
        db.set_trade_rule_status(self.t2, self.rule["id"], False)

    def test_loeschen_entfernt_bewertungen(self):
        db.delete_trade(self.t2)
        stats = db.strategy_rule_stats(self.strategy["id"])[0]
        self.assertEqual(stats["answered"], 1)
        self.assertEqual(stats["compliance_pct"], 100)

    def test_regel_einhaltung_je_trade(self):
        self.assertEqual(db.trade_rule_compliance(), {self.t1: True, self.t2: False})

    def test_archivierte_regel_zaehlt_nicht(self):
        db.update_rule(self.rule["id"], archived=True)
        self.assertEqual(db.trade_rule_compliance(), {})


class MissedSetupTest(unittest.TestCase):
    def setUp(self):
        temp_db()

    def test_nur_markierung_ist_kein_leerer_eintrag(self):
        entry = db.upsert_journal_entry("day", "2026-09-01", missed_setup=True, missed_reason="angst")
        self.assertEqual(entry["missed_setup"], 1)
        self.assertEqual(entry["missed_reason"], "angst")
        # Markierung weg + sonst leer -> Eintrag verschwindet
        self.assertIsNone(db.upsert_journal_entry("day", "2026-09-01"))
        self.assertIsNone(db.get_journal_entry("day", "2026-09-01"))

    def test_grund_nur_mit_markierung_und_nur_bekannte(self):
        entry = db.upsert_journal_entry("day", "2026-09-01", plain_text="x", missed_reason="angst")
        self.assertIsNone(entry["missed_setup"])
        self.assertIsNone(entry["missed_reason"])
        entry = db.upsert_journal_entry("day", "2026-09-01", plain_text="x", missed_setup=True, missed_reason="gibts-nicht")
        self.assertEqual(entry["missed_setup"], 1)
        self.assertIsNone(entry["missed_reason"])

    def test_kalender_und_details_liefern_markierung(self):
        db.upsert_journal_entry("day", "2026-09-01", missed_setup=True, missed_reason="zweifel")
        db.upsert_journal_entry("day", "2026-09-02", plain_text="x")
        jm = db.journal_map("day")
        self.assertEqual(jm["2026-09-01"]["missed_reason"], "zweifel")
        self.assertIsNone(jm["2026-09-02"]["missed_setup"])
        self.assertEqual(db.journal_day_details()["2026-09-01"]["missed_setup"], 1)

    def test_auswertung_nach_grund(self):
        from app import analytics
        insert([make_trade(1, day="2026-09-01", net=100), make_trade(2, day="2026-09-02", net=-50)])
        db.upsert_journal_entry("day", "2026-09-01", missed_setup=True, missed_reason="angst")
        trades = db.get_trades_in_range("2026-09-01", "2026-09-02")
        ctx = analytics.build_context(trades, "missed_setup")
        labels = [r["label"] for r in analytics.breakdown(trades, "missed_setup", ctx)]
        self.assertEqual(labels, ["Nicht markiert", "Verpasst: Angst"])


class Mt5KeyTest(unittest.TestCase):
    def setUp(self):
        temp_db()

    def test_alt_geloeschter_trade_kommt_nicht_zurueck(self):
        # Vor dem Login im Schluessel geloescht -> Fingerprint im alten Format
        with db.get_conn() as conn:
            conn.execute("INSERT INTO deleted_trade_keys VALUES ('mt5:11:22', 'mt5:11:33')")
        trade = make_trade(1, entry_order_id="mt5:999:11:22", exit_order_id="mt5:999:11:33", source="mt5")
        self.assertEqual(db.insert_trades([trade], skip_deleted=True), 0)
        self.assertEqual(db.insert_trades([trade], skip_deleted=False), 1)

    def test_migration_schreibt_bestandsschluessel_um(self):
        account_id = db.add_account("FTMO", "mt5", "999", "pw", "srv")
        insert([make_trade(1, entry_order_id="mt5:11:22", exit_order_id="mt5:11:33", source="mt5")],
               account_id=account_id)
        with db.get_conn() as conn:
            conn.execute(db.MIGRATIONS[39])
            conn.execute(db.MIGRATIONS[39])  # zweimal ausgefuehrt darf nichts doppelt umschreiben
            row = conn.execute("SELECT entry_order_id, exit_order_id FROM trades").fetchone()
        self.assertEqual(tuple(row), ("mt5:999:11:22", "mt5:999:11:33"))
        # Neuer Sync liefert denselben Trade im neuen Format -> keine Dublette
        again = make_trade(1, entry_order_id="mt5:999:11:22", exit_order_id="mt5:999:11:33", source="mt5")
        self.assertEqual(db.insert_trades([again], account_id=account_id), 0)


class PropLimitTest(unittest.TestCase):
    def setUp(self):
        temp_db()

    def test_auslastung(self):
        from datetime import date
        from app.stats import prop_limit_status

        account_id = db.add_account("FTMO 10k", "mt5", "1", "pw", "srv", starting_balance=10000)
        db.set_account_limits(account_id, 500, 1000)
        today = date.today().isoformat()
        insert([make_trade(1, day="2026-01-05", net=-600), make_trade(2, day=today, net=-400)], account_id=account_id)
        status = prop_limit_status(None)[0]
        self.assertEqual(status["daily"]["used"], 400)
        self.assertEqual(status["daily"]["pct"], 80)
        self.assertEqual(status["max"]["used"], 1000)
        self.assertEqual(status["max"]["remaining"], 0)
        self.assertEqual(prop_limit_status(["999"]), [])


if __name__ == "__main__":
    unittest.main()


class DefaultRiskTest(unittest.TestCase):
    """Standard-SL je Konto -> risk_usd (siehe db.apply_default_risk)."""

    def setUp(self):
        temp_db()
        self.acc = db.add_account("Lucid", "ninjatrader", "", "", "")
        # MNQ: 2 $/Punkt je Kontrakt; t3 ist Breakeven (points = 0), t4 hat manuelles Risiko
        self.t1, self.t2, self.t3, self.t4 = insert([
            make_trade(1, instrument="MNQ", points=5, gross_usd=10, volume=1),
            make_trade(2, day="2026-09-02", instrument="MNQ", points=-5, gross_usd=-20, volume=2),
            make_trade(3, instrument="MNQ", points=0, gross_usd=0, volume=3),
            make_trade(4, instrument="MNQ", points=5, gross_usd=10, volume=1, risk=99.0),
        ], account_id=self.acc)

    def risks(self):
        return [db.get_trade(t)["risk_usd"] for t in (self.t1, self.t2, self.t3, self.t4)]

    def test_standard_sl_fuellt_nur_leere(self):
        self.assertEqual(db.set_account_limits(self.acc, None, None, 5), 3)
        self.assertEqual(self.risks(), [10.0, 20.0, 30.0, 99.0])

    def test_tages_sl_ueberschreibt_standard(self):
        db.set_account_limits(self.acc, None, None, 5)
        db.set_day_sl(self.acc, "2026-09-02", 10)
        self.assertEqual(self.risks(), [10.0, 40.0, 30.0, 99.0])
        db.set_day_sl(self.acc, "2026-09-02", None)
        self.assertEqual(self.risks()[1], 20.0)

    def test_standard_entfernen_leert_nur_auto_werte(self):
        db.set_account_limits(self.acc, None, None, 5)
        db.set_account_limits(self.acc, None, None, None)
        self.assertEqual(self.risks(), [None, None, None, 99.0])

    def test_manuell_bleibt_leeren_setzt_zurueck(self):
        db.set_account_limits(self.acc, None, None, 5)
        db.update_trade_risk(self.t1, 15.0)
        db.set_day_sl(self.acc, "2026-09-01", 10)
        self.assertEqual(db.get_trade(self.t1)["risk_usd"], 15.0)
        db.update_trade_risk(self.t1, None)
        self.assertEqual(db.get_trade(self.t1)["risk_usd"], 20.0)

    def test_broker_sl_schlaegt_auto_wert(self):
        db.set_account_limits(self.acc, None, None, 5)
        db.insert_trades([make_trade(1, instrument="MNQ", points=5, gross_usd=10, volume=1, risk=7.0)],
                         account_id=self.acc)
        t = db.get_trade(self.t1)
        self.assertEqual((t["risk_usd"], t["risk_auto"]), (7.0, 0))
