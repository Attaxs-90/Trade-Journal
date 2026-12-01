"""OneNote-Aufbau: Seitenbaum des Tagebuchs, Standardvorlagen, Import-Zuordnung."""
import unittest
import xml.etree.ElementTree as ET

from app import db, diary
from app import onenote_import as oi

from .helpers import insert, make_trade, temp_db


class DiaryMonthTest(unittest.TestCase):
    def setUp(self):
        temp_db()
        insert([
            make_trade(1, day="2026-09-28", net=-100, risk=50),   # KW 40, aber September
            make_trade(2, day="2026-09-28", net=50),               # ohne Risiko
            make_trade(3, day="2026-10-05", net=200, risk=100),
            make_trade(4, day="2026-09-21", net=10, risk=10),
        ])

    def test_tage_im_kalendermonat_kw_geteilt(self):
        sep, oct_ = diary.build_month(2026, 9), diary.build_month(2026, 10)
        self.assertEqual(sep["weeks"][-1]["ref"], "2026-W40")
        self.assertEqual([d["date"] for d in sep["weeks"][-1]["days"]], ["2026-09-28", "2026-09-29", "2026-09-30"])
        self.assertEqual(oct_["weeks"][0]["ref"], "2026-W40")
        self.assertEqual(oct_["weeks"][0]["days"][0]["date"], "2026-10-01")
        self.assertEqual((sep["stats"]["trades"], oct_["stats"]["trades"]), (3, 1))

    def test_fazit_fehlt_nur_an_handelstagen_ab_einfuehrung(self):
        db.set_app_setting("day_review_since", "2026-09-25")
        days = {d["date"]: d for w in diary.build_month(2026, 9)["weeks"] for d in w["days"]}
        self.assertFalse(days["2026-09-21"]["needs_review"])   # vor Einfuehrung
        self.assertTrue(days["2026-09-28"]["needs_review"])
        self.assertFalse(days["2026-09-29"]["needs_review"])   # kein Handelstag
        self.assertEqual((days["2026-09-21"]["review_due"], days["2026-09-28"]["review_due"]), (False, True))
        db.save_day_review("2026-09-28", good_text="SL respektiert")
        days = {d["date"]: d for w in diary.build_month(2026, 9)["weeks"] for d in w["days"]}
        self.assertFalse(days["2026-09-28"]["needs_review"])

    def test_ergebnisse_in_dollar_und_r(self):
        w40 = diary.build_month(2026, 9)["weeks"][-1]
        day = w40["days"][0]
        self.assertEqual(day["stats"]["net"], -50.0)
        self.assertEqual(day["stats"]["r"], -2.0)            # nur der Trade mit Risiko
        self.assertFalse(day["stats"]["r_complete"])
        self.assertEqual(w40["stats"]["net"], -50.0)        # KW-Summe nur aus Tagen dieses Monats
        self.assertEqual(day["cum"]["net"], -40.0)

    def test_wochenende_nur_mit_inhalt(self):
        m = diary.build_month(2026, 10)
        self.assertEqual([d["weekday"] for d in m["weeks"][0]["days"]], ["Do", "Fr"])
        db.upsert_journal_entry("day", "2026-10-03", title="Wochenende", content_html="<p>x</p>", plain_text="x")
        m = diary.build_month(2026, 10)
        self.assertIn("Sa", [d["weekday"] for d in m["weeks"][0]["days"]])

    def test_kw_nur_mit_leerem_wochenende_entfaellt(self):
        # 01.08.2026 ist ein Samstag - KW 31 beruehrt August nur mit leerem Wochenende
        self.assertEqual(diary.build_month(2026, 8)["weeks"][0]["monday"], "2026-08-03")

    def test_abschnitte_rechnen_wie_seitenliste(self):
        sections = {s["month"]: s for s in diary.build_sections()["months"]}
        for m in (9, 10):
            self.assertEqual(sections[f"2026-{m:02d}"]["net"], diary.build_month(2026, m)["stats"]["net"])
        self.assertEqual(sections["2026-09"]["net"], -40.0)

    def test_monat_im_voraus_anlegen(self):
        before = diary.build_sections()["months"][-1]["month"]
        new = diary.add_month()
        months = [m["month"] for m in diary.build_sections()["months"]]
        self.assertEqual(months[-1], new)
        self.assertGreater(new, before)
        self.assertEqual(diary.add_month() > new, True)   # weiter in die Zukunft, auch ueber den Jahreswechsel

    def test_jahr_anlegen_hat_zwoelf_monate(self):
        year = diary.add_year()
        months = [m["month"] for m in diary.build_sections()["months"] if m["month"].startswith(str(year))]
        self.assertEqual(months, [f"{year}-{m:02d}" for m in range(1, 13)])
        jan = diary.build_month(year, 1)
        self.assertTrue(jan["weeks"])                         # KWs samt Tagen stehen bereit

    def test_monat_loeschen_entfernt_eintraege_nicht_trades(self):
        db.upsert_journal_entry("day", "2026-10-01", content_html="<p>x</p>", plain_text="x")
        db.upsert_journal_entry("week", "2026-W40", content_html="<p>w</p>", plain_text="w")   # Donnerstag 01.10. -> Oktober
        db.upsert_journal_entry("month", "2026-10", content_html="<p>Ziel</p>", plain_text="Ziel")
        db.upsert_journal_entry("day", "2026-09-28", content_html="<p>y</p>", plain_text="y")   # September bleibt
        self.assertEqual(diary.delete_months(["2026-10"], dry_run=True), 3)
        self.assertEqual(diary.delete_months(["2026-10"]), 3)
        self.assertNotIn("2026-10", [m["month"] for m in diary.build_sections()["months"]])
        self.assertIsNone(db.get_journal_entry("month", "2026-10"))
        self.assertIsNotNone(db.get_journal_entry("day", "2026-09-28"))
        self.assertEqual(len(db.get_trades_in_range("2026-09-28", "2026-10-05")), 3)
        diary.add_year(2026)                                  # wieder anlegen macht ihn sichtbar
        self.assertIn("2026-10", [m["month"] for m in diary.build_sections()["months"]])

    def test_seitentitel_und_eintrag_in_der_liste(self):
        db.upsert_journal_entry("week", "2026-W40", title="RETRACEMENT", content_html="<p>Woche</p>", plain_text="Woche")
        m = diary.build_month(2026, 10)
        self.assertEqual(m["weeks"][0]["title"], "RETRACEMENT")
        self.assertTrue(m["weeks"][0]["has_entry"])


class TemplateDefaultTest(unittest.TestCase):
    def setUp(self):
        temp_db()

    def test_leitfragen_sind_standard(self):
        defaults = {t["default_for"]: t for t in db.list_journal_templates() if t["default_for"]}
        self.assertEqual(set(defaults), {"day", "week", "month", "review"})
        self.assertIn("Mein Ziel:", defaults["day"]["content_html"])

    def test_nur_eine_standardvorlage_je_seitenart(self):
        new_id = db.add_journal_template("Neu", "<p>x</p>", default_for="day")
        days = [t["id"] for t in db.list_journal_templates() if t["default_for"] == "day"]
        self.assertEqual(days, [new_id])


NS = 'xmlns:one="http://schemas.microsoft.com/office/onenote/2013/onenote"'


class OneNoteImportTest(unittest.TestCase):
    def test_zuordnung_der_seiten(self):
        ctx = (2026, 10)
        self.assertEqual(oi.classify("22.09 -1R (0R)", (2026, 9)), ("day", "2026-09-22", "-1R (0R)"))
        self.assertEqual(oi.classify("02.10 - kein Trade -NFP", ctx), ("day", "2026-10-02", "kein Trade -NFP"))
        self.assertEqual(oi.classify("Kein Trade - 15.08", (2024, 8)), ("day", "2024-08-15", "Kein Trade"))
        self.assertEqual(oi.classify("29.12 -1R", (2026, 1)), ("day", "2025-12-29", "-1R"))
        self.assertEqual(oi.classify("KW 40", ctx), ("week", "2026-W40", ""))
        self.assertEqual(oi.classify("KW 1", (2026, 1)), ("week", "2026-W01", ""))
        self.assertEqual(oi.classify("Oktober +1R", ctx), ("month", "2026-10", "+1R"))
        self.assertEqual(oi.classify("Review", ctx), ("review", "2026-10", ""))
        self.assertIsNone(oi.classify("FTMO", ctx))
        self.assertIsNone(oi.classify("22.09", None))

    def test_monatsabschnitt_erkennen(self):
        path = [dict(name="2. Tagebuch"), dict(name="3. 2026"), dict(name="Quartal 4"), dict(name="27. Oktober")]
        self.assertEqual(oi.diary_context(path), (2026, 10))
        path = [dict(name="2. Tagebuch"), dict(name="2. 2025"), dict(name="10. Mai ^M $121^J--")]
        self.assertEqual(oi.diary_context(path), (2025, 5))
        self.assertIsNone(oi.diary_context([dict(name="1. Edge"), dict(name="Playbook")]))
        self.assertIsNone(oi.diary_context([dict(name="2. 2025"), dict(name="2025")]))

    def test_sensible_bereiche(self):
        for name in ("4. Accounts", "5. Gewerbe", "7. Privat", "Logins"):
            self.assertTrue(oi.is_sensitive(name), name)
        self.assertFalse(oi.is_sensitive("1. Edge"))

    def test_inhalt_und_leere_vorlagen(self):
        page = ET.fromstring(f"""<one:Page {NS} name="x">
          <one:Outline><one:Position x="36" y="86"/><one:OEChildren>
            <one:OE><one:T><![CDATA[Mein Ziel:]]></one:T>
              <one:OEChildren><one:OE><one:List><one:Bullet bullet="2"/></one:List><one:T><![CDATA[<span style='font-weight:bold'>Nur LOC</span>]]></one:T></one:OE></one:OEChildren>
            </one:OE>
            <one:OE><one:Table><one:Row><one:Cell><one:OEChildren><one:OE><one:T><![CDATA[Datum]]></one:T></one:OE></one:OEChildren></one:Cell>
              <one:Cell><one:OEChildren><one:OE><one:T><![CDATA[W]]></one:T></one:OE></one:OEChildren></one:Cell></one:Row></one:Table></one:OE>
          </one:OEChildren></one:Outline></one:Page>""")
        conv = oi.PageConverter("t", save_images=False)
        out = conv.convert(page)
        self.assertIn('<li data-list="bullet" class="ql-indent-1"><span style=\'font-weight:bold\'>Nur LOC</span></li>', out)
        self.assertIn("<p><strong>Datum | W</strong></p>", out)
        self.assertFalse(conv.is_empty("x"))

        empty = ET.fromstring(f"""<one:Page {NS}><one:Outline><one:OEChildren>
            <one:OE><one:T><![CDATA[Mein Ziel:]]></one:T></one:OE>
            <one:OE><one:T><![CDATA[Wie war der Tag bisher?]]></one:T></one:OE>
          </one:OEChildren></one:Outline></one:Page>""")
        conv = oi.PageConverter("t", save_images=False)
        conv.convert(empty)
        self.assertTrue(conv.is_empty("Mein Ziel:"))

    def test_import_haengt_an_bestehenden_eintrag_an(self):
        temp_db()
        db.upsert_journal_entry("day", "2026-10-01", title="", content_html="<p>App</p>", plain_text="App")
        with db.get_conn() as conn:
            self.assertEqual(oi._save_journal(conn, "day", "2026-10-01", "+1R", "<p>ON</p>", "ON", "{p1}"), "merged")
            self.assertTrue(oi._already(conn, "journal_entries", "{p1}"))
        e = db.get_journal_entry("day", "2026-10-01")
        self.assertIn("<p>App</p>", e["content_html"])
        self.assertIn("<p>ON</p>", e["content_html"])
        self.assertEqual(e["title"], "+1R")


if __name__ == "__main__":
    unittest.main()
