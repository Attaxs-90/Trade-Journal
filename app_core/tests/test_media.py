"""Zuordnung von Aufzeichnungen/Dateien aus Nutzer-Ordnern (app/media.py)."""
import os
import tempfile
import unittest

from app import db, media, transcribe

from .helpers import temp_db


class DetectTest(unittest.TestCase):
    def test_datum_im_dateinamen(self):
        self.assertEqual(media.detect(["2026", "September", "2026-09-22 -0,25 Punkte - Warte auf deinen ENTRY!.mkv"]),
                         ("day", "2026-09-22"))
        self.assertEqual(media.detect(["2024", "07 - Juli", "2024-07-18 20-31-48 - KEIN TRADE.mkv"]), ("day", "2024-07-18"))

    def test_datum_im_tagesordner(self):
        self.assertEqual(media.detect(["2024", "09 - September", "03.09.2024 -9R -45Pkt - 12 Trades", "Topstep.pdf"]),
                         ("day", "2024-09-03"))

    def test_woche_und_monat(self):
        self.assertEqual(media.detect(["2025", "00 - Wöchentliche Reviews", "KW 9 +312Pkt +$51", "export.xlsx"]),
                         ("week", "2025-W09"))
        self.assertEqual(media.detect(["2026", "Februar", "KW9.mp4"]), ("week", "2026-W09"))
        self.assertEqual(media.detect(["2026", "Februar", "Februar.mp4"]), ("month", "2026-02"))
        self.assertEqual(media.detect(["2025", "03 - März - LOC TRADING", "Zusammenfassung.xlsx"]), ("month", "2025-03"))

    def test_ohne_bezug(self):
        self.assertIsNone(media.detect(["Zum Einbrennen!", "Merksatz.png"]))
        self.assertIsNone(media.detect(["2024-13-40 kaputt.mkv"]))


class ScanTest(unittest.TestCase):
    def setUp(self):
        temp_db()
        self.root = tempfile.mkdtemp(prefix="tj_media_")
        day_dir = os.path.join(self.root, "2026", "Oktober")
        os.makedirs(day_dir)
        for name in ("2026-10-05 +5Pkt Super.mkv", "Report.pdf"):
            with open(os.path.join(day_dir, name), "wb") as fh:
                fh.write(b"x")
        with open(os.path.join(self.root, "lose.png"), "wb") as fh:
            fh.write(b"x")
        media.set_dirs([self.root])

    def test_einlesen_und_seite(self):
        files = media.for_refs({("day", "2026-10-05")})
        self.assertEqual([f["kind"] for f in files], ["video"])
        self.assertNotIn("path", files[0])                      # kein absoluter Pfad nach aussen
        self.assertEqual(media.day_counts("2026-10-01", "2026-10-31"), {"2026-10-05": {"videos": 1, "files": 0}})
        self.assertEqual(media.ref_counts([("month", "2026-10")]), {("month", "2026-10"): 1})   # Report.pdf

    def test_manuelle_zuordnung_hat_vorrang(self):
        loose = next(f for f in media.files() if f["name"] == "lose.png")
        self.assertIsNone(loose["target"])
        db.set_media_link(loose["path"], "day", "2026-10-05")
        self.assertEqual(len(media.for_refs({("day", "2026-10-05")})), 2)
        db.set_media_link(loose["path"], "none", None)
        self.assertIsNone(media.get(loose["id"])["target"])

    def test_dateien_bleiben_unveraendert(self):
        before = sorted((dp, sorted(fn)) for dp, _d, fn in os.walk(self.root))
        media.files()
        media.for_refs({("day", "2026-10-05")})
        self.assertEqual(sorted((dp, sorted(fn)) for dp, _d, fn in os.walk(self.root)), before)

    def test_fremde_id_liefert_nichts(self):
        self.assertIsNone(media.get("0" * 16))

    def test_unbekannter_ordner_wird_abgelehnt(self):
        with self.assertRaises(ValueError):
            media.set_dirs([os.path.join(self.root, "gibt-es-nicht")])


class TranscriptLinkTest(unittest.TestCase):
    def setUp(self):
        temp_db()
        self.root = tempfile.mkdtemp(prefix="tj_media_tr_")
        d = os.path.join(self.root, "2026", "Oktober")
        os.makedirs(d)
        open(os.path.join(d, "2026-10-06 Trend.mkv"), "wb").close()
        with open(os.path.join(d, "2026-10-06 Trend.txt"), "w", encoding="utf-8") as fh:
            fh.write(f"{transcribe.TRANSCRIPT_MARK}\n# Video: x\n\n[00:00:02] Erster Satz\n[00:01:05] Stop-Loss nachziehen\n")
        with open(os.path.join(d, "Notizen.txt"), "w", encoding="utf-8") as fh:
            fh.write("eigene Notizen")
        media.set_dirs([self.root])

    def test_transkript_haengt_am_video(self):
        files = media.for_refs({("day", "2026-10-06")})
        self.assertEqual([f["name"] for f in files], ["2026-10-06 Trend.mkv"])
        self.assertTrue(files[0]["has_transcript"])
        self.assertIn("Notizen.txt", [f["name"] for f in media.files()])     # fremde .txt bleibt Datei

    def test_zeilen_mit_sekunden(self):
        video = next(f for f in media.files() if f["kind"] == "video")
        self.assertEqual(media.read_transcript(video),
                         [{"t": 2, "text": "Erster Satz"}, {"t": 65, "text": "Stop-Loss nachziehen"}])


class ImageInTextTest(unittest.TestCase):
    def setUp(self):
        temp_db()

    def test_bild_im_journal_wird_erkannt(self):
        db.upsert_journal_entry("day", "2026-10-08", content_html='<p><img src="/media/2026-10-08_tag_x.webp"></p>', plain_text="")
        self.assertTrue(db.image_in_text("2026-10-08_tag_x.webp"))
        self.assertFalse(db.image_in_text("anderes.webp"))


if __name__ == "__main__":
    unittest.main()
