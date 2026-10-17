"""NinjaTrader-Fills -> Trades, v. a. mehrere Kontrakte je Order."""
import unittest

from app import db
from app.parser import pair_trades, parse_csv
from tests.helpers import temp_db

HEADER = "Instrument;Action;Quantity;Price;Time;ID;E/X;Position;Order ID;Name;Commission;Rate;Account display name;Connection;\n"


def csv_rows(*rows: str) -> str:
    return HEADER + "".join(r + ";1;LFE1;Sync;\n" for r in rows)


class PairTradesTest(unittest.TestCase):
    def test_zwei_kontrakte_ein_trade(self):
        # Echter Fall vom 14.10.2026: 2 MNQ short, 5,5 Pkt -> 22 $ brutto, 20 $ netto
        fills = parse_csv(csv_rows(
            "MNQ 12-26;Sell;2;30151;14102026 20:03:52;a_1;Entry;-;3377;Entry;1.00 $",
            "MNQ 12-26;BuyToCover;2;30145.5;14102026 20:04:02;b_1;Exit;-;3379;Target1;1.00 $",
        ))
        trades = pair_trades(fills)
        self.assertEqual(len(trades), 1)
        t = trades[0]
        self.assertEqual(t["volume"], 2)
        self.assertEqual(t["points"], 5.5)
        self.assertEqual(t["gross_usd"], 22.0)
        self.assertEqual(t["commission_usd"], 2.0)
        self.assertEqual(t["net_usd"], 20.0)

    def test_exit_in_zwei_teilfills_derselben_order(self):
        fills = parse_csv(csv_rows(
            "MNQ 12-26;Buy;2;100;09102026 19:45:54;a_1;Entry;-;1;Entry;1.00 $",
            "MNQ 12-26;Sell;1;95;09102026 19:46:28;b_1;Exit;-;2;Stop1;0.50 $",
            "MNQ 12-26;Sell;1;95;09102026 19:46:28;b_2;Exit;-;2;Stop1;0.50 $",
        ))
        trades = pair_trades(fills)
        self.assertEqual(len(trades), 1)
        self.assertEqual((trades[0]["volume"], trades[0]["net_usd"]), (2, -22.0))

    def test_teilausstiege_mit_eigener_order_bleiben_getrennt(self):
        fills = parse_csv(csv_rows(
            "MNQ 12-26;Buy;2;100;09102026 19:00:00;a_1;Entry;-;1;Entry;1.00 $",
            "MNQ 12-26;Sell;1;105;09102026 19:01:00;b_1;Exit;-;2;Target1;0.50 $",
            "MNQ 12-26;Sell;1;110;09102026 19:02:00;c_1;Exit;-;3;Target2;0.50 $",
        ))
        trades = pair_trades(fills)
        self.assertEqual([(t["volume"], t["points"]) for t in trades], [(1, 5.0), (1, 10.0)])


class InsertRepairTest(unittest.TestCase):
    def setUp(self):
        temp_db()

    def test_resync_korrigiert_verlorenen_kontrakt(self):
        fills = parse_csv(csv_rows(
            "MNQ 12-26;Sell;2;30151;14102026 20:03:52;a_1;Entry;-;3377;Entry;1.00 $",
            "MNQ 12-26;BuyToCover;2;30145.5;14102026 20:04:02;b_1;Exit;-;3379;Target1;1.00 $",
        ))
        correct = pair_trades(fills)[0]
        # So stand der Trade bisher in der DB: nur ein Kontrakt
        half = dict(correct, volume=1, gross_usd=11.0, commission_usd=1.0, net_usd=10.0)
        db.insert_trades([half], source="ninjatrader")
        self.assertEqual(db.insert_trades([correct], source="ninjatrader"), 0)
        with db.get_conn() as conn:
            row = conn.execute("SELECT volume, gross_usd, net_usd FROM trades").fetchone()
        self.assertEqual(tuple(row), (2, 22.0, 20.0))


if __name__ == "__main__":
    unittest.main()
