"""Transkripte (app/transcribe.py): Nachkorrektur, Halluzinationsfilter, Schutz fremder Dateien."""
import tempfile
import unittest
from pathlib import Path

from app import transcribe


class TranscribeHelpersTest(unittest.TestCase):
    def test_fachbegriffe_werden_korrigiert(self):
        self.assertEqual(transcribe.correct("Natalität nimmt ab, SME endet, Feedfaktor 1,65"),
                         "Volatilität nimmt ab, SMC endet, Profit-Faktor 1,65")
        self.assertEqual(transcribe.correct("SMEs"), "SMEs")          # nur ganze Woerter

    def test_halluzinationen_fallen_raus(self):
        self.assertTrue(transcribe._is_hallucination("Untertitel im Auftrag des ZDF"))
        self.assertTrue(transcribe._is_hallucination("..."))
        self.assertFalse(transcribe._is_hallucination("Stop-Loss muss über der Kerze sein"))

    def test_fremde_txt_wird_nie_ueberschrieben(self):
        folder = Path(tempfile.mkdtemp(prefix="tj_tr_"))
        video = folder / "2026-10-06 Test.mkv"
        video.write_bytes(b"x")
        own_notes = folder / "2026-10-06 Test.txt"
        own_notes.write_text("Meine eigenen Notizen", encoding="utf-8")
        result = transcribe.transcribe(video, force=True)
        self.assertEqual(result["status"], "skipped_foreign")
        self.assertEqual(own_notes.read_text(encoding="utf-8"), "Meine eigenen Notizen")


if __name__ == "__main__":
    unittest.main()
