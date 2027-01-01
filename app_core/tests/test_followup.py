"""Nachlauf nach dem Exit: Rechenfunktion, Tickdatei-Decoder, Quellen,
Speicherung und Endpunkte. Kurse und Dateien sind selbst gebaut."""
import struct
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from .helpers import call, insert, make_trade, temp_db

temp_db()

from app import db, followup, main  # noqa: E402

EXIT = datetime(2025, 3, 10, 11, 10, 30)
E = followup.to_seconds(EXIT)
S = followup._NET_TICKS


def bars(prices: dict, base: float = 100.0, start: int = -10, end: int = 400, exit_sec: int = E) -> list:
    """Sekundenbalken um den Exit; prices: Versatz -> Preis oder (high, low, close)."""
    out = []
    for off in range(start, end):
        p = prices.get(off, base)
        out.append((exit_sec + off, *(p if isinstance(p, tuple) else (p, p, p))))
    return out


class EvaluateTest(unittest.TestCase):
    def ev(self, data, direction="Long", candle=60, exit_sec=E, price=100.0):
        return followup.evaluate(data, exit_sec, price, direction, candle)

    def test_long_und_short(self):
        data = bars({10: 105.0, 20: 97.0, 70: 110.0})
        long = self.ev(data)
        self.assertEqual([s["n"] for s in long], [1, 2, 3, 4, 5])
        self.assertEqual([s["fav"] for s in long], [10.0] * 5)
        self.assertEqual(long[0], {"n": 1, "fav": 10.0, "heat": 3.0, "close": 0.0})
        short = self.ev(data, "Short")
        self.assertEqual((short[0]["fav"], short[0]["heat"]), (3.0, 5.0))

    def test_heat_nur_bis_zum_hoch(self):
        data = bars({5: 99.0, 10: 104.0, 20: 90.0})
        self.assertEqual(self.ev(data)[0]["heat"], 1.0)
        # Hoch spaeter erneut erreicht: es zaehlt das erste Mal
        self.assertEqual(self.ev(bars({10: 104.0, 20: 90.0, 30: 104.0}))[0]["heat"], 0.0)

    def test_heat_im_selben_balken_konservativ(self):
        self.assertEqual(self.ev(bars({10: (104.0, 98.0, 101.0)}))[0]["heat"], 2.0)

    def test_fav_null(self):
        step = self.ev(bars({0: 100.0, 10: 99.0, 50: 96.0, 89: 98.0}, base=99.5))[0]
        self.assertEqual((step["fav"], step["heat"], step["close"]), (0.0, 4.0, -2.0))

    def test_exit_sekunde_zaehlt_nicht(self):
        self.assertEqual(self.ev(bars({0: (103.0, 100.0, 100.0)}))[0]["fav"], 0.0)

    def test_kerzengrenze_exakt(self):
        # Exit 11:10:30, Exit-Kerze bis 11:11:00, Fenster 1 bis 11:12:00 (+90 s)
        steps = self.ev(bars({89: 101.0, 90: 102.0}))
        self.assertEqual([s["fav"] for s in steps[:2]], [1.0, 2.0])
        self.assertEqual(steps[0]["close"], 1.0)

    def test_exit_genau_auf_der_grenze(self):
        e = E + 30  # 11:11:00 gehoert zur Kerze bis 11:12:00
        steps = self.ev(bars({119: 101.0, 120: 102.0}, exit_sec=e), exit_sec=e)
        self.assertEqual([s["fav"] for s in steps[:2]], [1.0, 2.0])

    def test_20_sekunden_kerzen(self):
        # Exit-Kerze endet bei +10, Fenster 1 bei +30
        steps = self.ev(bars({29: 101.0, 30: 102.0, 109: 103.0, 110: 200.0}), candle=20)
        self.assertEqual([s["fav"] for s in steps], [1.0, 2.0, 2.0, 2.0, 3.0])

    def test_ueber_mitternacht(self):
        e = followup.to_seconds(datetime(2025, 3, 10, 23, 59, 30))
        steps = self.ev(bars({89: 101.0, 90: 102.0}, exit_sec=e), exit_sec=e)
        self.assertEqual([s["fav"] for s in steps[:2]], [1.0, 2.0])

    def test_luecken(self):
        data = bars({})
        ok = [b for b in data if not E + 100 < b[0] < E + 190]  # genau 90 s
        self.assertIsNotNone(self.ev(ok))
        self.assertIsNone(self.ev([b for b in data if not E + 100 < b[0] < E + 192]))
        self.assertIsNone(self.ev(bars({}, end=200)))    # Ende fehlt
        self.assertIsNone(self.ev(bars({}, start=100)))  # Anfang fehlt
        self.assertIsNone(self.ev([]))

    def test_quelle_bricht_vor_fensterende_ab(self):
        # 10-s-Kerzen: das ganze Fenster ist nur 60 s lang, also kuerzer als MAX_GAP
        self.assertIsNone(self.ev(bars({}, end=6), candle=10))
        self.assertIsNone(self.ev(bars({}, end=45), candle=10))
        self.assertIsNotNone(self.ev(bars({}, end=55), candle=10))  # Rest unter END_TOL
        weiter = [b for b in bars({}) if not E + 40 < b[0] < E + 100]
        self.assertIsNotNone(self.ev(weiter, candle=10))  # ruhiger Markt, danach Kurse

    def test_plausibilitaet(self):
        data = bars({})
        self.assertIsNotNone(self.ev(data, price=100.015))  # innerhalb 0,02 %
        self.assertIsNone(self.ev(data, price=100.05))
        self.assertIsNone(self.ev(data, price=250.0))


def record(time=(0, b""), price=(0, b""), extra=0, volume=1):
    """Ein Satz: (Zeit-Code, Bytes), (Preis-Art, Bytes bzw. 5-Bit-Delta),
    Bid/Ask-Code, Volumen-Code."""
    kind, data = price
    c = volume << 5
    if kind == 1:
        c |= data[0] + 16
        data = b""
    a = time[0] | (extra << 3) | (kind << 6)
    pad = followup._EXTRA[extra]
    return bytes([a, c]) + time[1] + data + b"\x00" * pad + b"\x00" * followup._VOLUME[volume]


HOUR_END = followup.to_seconds(datetime(2025, 3, 10, 12, 0))


def ncd(records, start_sec=HOUR_END - 3600, price=100.0, tick=0.25, version=1) -> bytes:
    return struct.pack("<Iddq", version, tick, price, start_sec * S) + b"".join(records)


class DecodeTest(unittest.TestCase):
    def test_alle_kodierungen(self):
        recs = [record(),
                record(time=(1, bytes([200])), price=(1, [3])),
                record(time=(2, (60000).to_bytes(2, "big")), price=(1, [-2])),
                record(time=(3, S.to_bytes(4, "big")), price=(2, bytes([128 + 40]))),
                record(time=(4, (2 * S).to_bytes(8, "big")), price=(3, (2**31 - 8).to_bytes(4, "big"))),
                record(time=(5, bytes([5])), extra=6),
                record(time=(6, (300).to_bytes(2, "big")), extra=7),
                record(time=(7, (10).to_bytes(4, "big")))]
        recs += [record(volume=v) for v in range(8)]
        ticks = followup.decode_ncd(ncd(recs), HOUR_END)
        start = HOUR_END - 3600
        self.assertEqual([t[0] - start for t in ticks[:8]], [0, 0, 0, 1, 3, 8, 308, 318])
        self.assertEqual([t[1] for t in ticks[:8]], [100.0, 100.75, 100.25, 110.25, 108.25, 108.25, 108.25, 108.25])
        self.assertEqual(len(ticks), 16)

    def test_streng(self):
        good = ncd([record(volume=2), record(time=(3, S.to_bytes(4, "big")), volume=3)])
        self.assertEqual(len(followup.decode_ncd(good, HOUR_END)), 2)
        bad = [good[:-1], good[:-9], good[:20], good + b"\x01",
               ncd([], version=2), ncd([], tick=0.0), ncd([], start_sec=HOUR_END + 3600),
               ncd([record(time=(7, (7200).to_bytes(4, "big")))]),     # Zeit laeuft aus der Stunde
               ncd([record(price=(3, (2**31 + 1000).to_bytes(4, "big")))])]  # Preissprung
        for data in bad:
            with self.assertRaises(followup.NcdError):
                followup.decode_ncd(data, HOUR_END)


def write_ncd(path: Path, hour_end: datetime, ticks: list):
    """ticks: (Zeitpunkt, Preis), aufsteigend."""
    end = followup.to_seconds(hour_end)
    last_t, last_p = end - 3600, round(ticks[0][1] / 0.25)
    recs = []
    for when, price in ticks:
        sec, px = followup.to_seconds(when), round(price / 0.25)
        recs.append(record(time=(7, (sec - last_t).to_bytes(4, "big")),
                           price=(3, (px - last_p + 2**31).to_bytes(4, "big"))))
        last_t, last_p = sec, px
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(ncd(recs, start_sec=end - 3600, price=ticks[0][1]))


def series(start: datetime, seconds: int, price: float = 100.0, special: dict | None = None) -> list:
    special = special or {}
    return [(start + timedelta(seconds=i), special.get(i, price)) for i in range(seconds)]


class SourceTest(unittest.TestCase):
    """Ordnerbaum wie bei NinjaTrader in einem Temp-Ordner."""

    def setUp(self):
        self.tmp = temp_db()
        self.nt = self.tmp / "NinjaTrader 8"
        sync = self.nt / "trade-journal-sync"
        sync.mkdir(parents=True)
        (sync / "executions.csv").write_text("x", encoding="utf-8")
        self.account_id = db.add_account("NT", "ninjatrader", "", "", "", sync_path=str(sync / "executions.csv"))

    def trade(self, n=1, exit_dt=EXIT, **extra):
        data = dict(day=exit_dt.date().isoformat(), instrument="MNQ", exit_time=exit_dt.isoformat(),
                    exit_price=100.0, volume=2.0, net=50.0, risk=40.0)
        data.update(extra)
        return insert([make_trade(n, **data)], account_id=self.account_id, source="ninjatrader")[-1]

    def run_update(self) -> int:
        return followup.update_account(db.get_account(self.account_id))

    def ticks(self, contract="MNQ 03-25", price=100.0, special=None):
        write_ncd(self.nt / "db" / "tick" / contract / "202503101200.Last.ncd", datetime(2025, 3, 10, 12),
                  series(EXIT - timedelta(seconds=10), 500, price, special))

    def test_tickdatei_samt_usd_und_r(self):
        trade_id = self.trade()
        self.ticks(special={20: 103.0})  # 10 s nach dem Exit
        self.assertEqual(self.run_update(), 1)
        f = db.get_trade(trade_id)["followup"]
        self.assertEqual((f["source"], f["candle_seconds"]), ("ticks", 60))
        self.assertEqual(f["steps"][0]["fav"], 3.0)
        self.assertEqual(f["steps"][0]["fav_usd"], 12.0)  # 3 Pkt x 2 $ x 2 Kontrakte
        self.assertEqual(f["steps"][0]["fav_r"], 0.3)
        self.assertEqual(self.run_update(), 0)  # nichts mehr offen
        self.assertTrue(db.list_trades()[0][0]["followup"])
        self.assertTrue(db.get_day_trades("2025-03-10")[0]["followup"])

    def test_fenster_ueber_zwei_stundendateien(self):
        exit_dt = datetime(2025, 3, 10, 11, 58, 0)
        self.trade(exit_dt=exit_dt)
        base = self.nt / "db" / "tick" / "MNQ 03-25"
        write_ncd(base / "202503101200.Last.ncd", datetime(2025, 3, 10, 12), series(exit_dt - timedelta(seconds=10), 130))
        self.assertEqual(self.run_update(), 0)  # zweite Datei fehlt
        write_ncd(base / "202503101300.Last.ncd", datetime(2025, 3, 10, 13), series(datetime(2025, 3, 10, 12), 400))
        self.assertEqual(self.run_update(), 1)

    def test_falscher_kontrakt_wird_verworfen(self):
        trade_id = self.trade()
        self.ticks("MNQ 06-25", price=250.0)
        self.ticks("NQ 03-25")  # andere Wurzel
        self.assertEqual(self.run_update(), 0)
        self.assertIsNone(db.get_trade(trade_id)["followup"])
        self.ticks("MNQ 03-25", special={20: 101.0})
        self.assertEqual(self.run_update(), 1)
        self.assertEqual(db.get_trade(trade_id)["followup"]["steps"][0]["fav"], 1.0)

    def test_kaputte_datei(self):
        self.trade()
        self.ticks()
        path = self.nt / "db" / "tick" / "MNQ 03-25" / "202503101200.Last.ncd"
        path.write_bytes(path.read_bytes()[:-2])
        self.assertEqual(self.run_update(), 0)

    def test_addon_datei_hat_vorrang_und_endzeiten(self):
        trade_id = self.trade()
        self.ticks()
        folder = self.nt / "trade-journal-sync" / "nachlauf"
        folder.mkdir()
        lines = []
        for i in range(-5, 500):
            end = EXIT + timedelta(seconds=i + 1)  # Zeitstempel = Ende der Sekunde
            high = 102.0 if i == 1 else 101.0 if i == 0 else 100.0
            lines.append(f"{end:%Y%m%d %H%M%S};{high};100;100")
        (folder / f"MNQ 03-25_{EXIT:%Y%m%d_%H%M%S}.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertEqual(self.run_update(), 1)
        f = db.get_trade(trade_id)["followup"]
        self.assertEqual((f["source"], f["steps"][0]["fav"]), ("addon", 2.0))

    def test_neuberechnung_und_ungueltige_zeile(self):
        trade_id = self.trade()
        self.ticks(special={20: 103.0, 100: 105.0})
        self.run_update()
        db.set_candle_seconds(self.account_id, 20)
        self.assertIsNone(db.get_trade(trade_id)["followup"])  # alte Zeile gilt nicht mehr
        self.assertEqual(self.run_update(), 1)
        self.assertEqual(db.get_trade(trade_id)["followup"]["candle_seconds"], 20)
        with db.get_conn() as conn:  # Exit nachtraeglich erweitert
            conn.execute("UPDATE trades SET exit_time = ?", ((EXIT + timedelta(seconds=5)).isoformat(),))
        self.assertIsNone(db.get_trade(trade_id)["followup"])
        self.assertEqual(self.run_update(), 1)

    def test_loeschen(self):
        trade_id = self.trade()
        self.ticks()
        self.run_update()
        db.delete_trade(trade_id)
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM trade_followups").fetchone()[0], 0)

    def test_tageskarten_mit_nachlauf_und_regeln(self):
        first = self.trade(1)
        second = self.trade(2, direction="Short")
        sid = db.create_strategy("Test")["id"]
        rid = db.create_rule(sid, "Trend")["id"]
        for tid in (first, second):
            db.set_trade_strategy(tid, sid)
        db.set_trade_rule_status(first, rid, False)
        self.ticks()
        self.run_update()
        status, data = call(main.app, "GET", "/api/days/2025-03-10")
        self.assertEqual(status, 200)
        self.assertEqual(list(data["rule_trees"]), [str(sid)])
        trades = {t["id"]: t for t in data["trades"]}
        self.assertIs(trades[first]["followed_plan"], False)
        self.assertIsNone(trades[second]["followed_plan"])
        for t in trades.values():
            self.assertEqual([step["n"] for step in t["followup"]["steps"]], [1, 2, 3, 4, 5])

    def test_endpunkte(self):
        self.trade(1)
        self.trade(2, net=-30.0, direction="Short")
        self.trade(3, exit_dt=datetime(2025, 3, 11, 9, 0))  # ohne Kursdaten
        insert([make_trade(4, day="2025-03-10")], source="mt5")
        self.ticks(special={20: 103.0})
        url = f"/api/accounts/{self.account_id}/candle-seconds"
        self.assertEqual(call(main.app, "PUT", url, json_body={"candle_seconds": 45})[0], 400)
        self.assertEqual(call(main.app, "PUT", "/api/accounts/999/candle-seconds",
                              json_body={"candle_seconds": 60})[0], 404)
        self.assertEqual(call(main.app, "PUT", url, json_body={"candle_seconds": 30}), (200, {"followups": 2}))
        self.assertEqual(call(main.app, "GET", "/api/accounts")[1][0]["candle_seconds"], 30)

        status, data = call(main.app, "GET", "/api/analytics/followup")
        self.assertEqual((status, data["total"], data["covered"]), (200, 3, 2))
        self.assertEqual([data["groups"][k]["count"] for k in ("all", "wins", "losses")], [2, 1, 1])
        self.assertEqual([s["n"] for s in data["groups"]["wins"]["steps"]], [2, 3, 4, 5])
        self.assertEqual(data["groups"]["wins"]["steps"][0]["avg_fav"], 3.0)
        self.assertEqual(data["groups"]["losses"]["steps"][0]["avg_fav"], 0.0)
        for query in ("?start=2025-03-11", "?accounts=csv"):
            self.assertEqual(call(main.app, "GET", "/api/analytics/followup" + query)[1]["covered"], 0)
        self.assertEqual(call(main.app, "GET", f"/api/analytics/followup?accounts={self.account_id}&end=2025-03-10")[1]["total"], 2)

    def test_sync_scheitert_nicht_am_nachlauf(self):
        self.trade()
        original_sync, original_update = main.sync_account, followup.update_account

        def broken(account):
            raise RuntimeError("Quelle kaputt")

        main.sync_account = lambda *a: {"trades": [], "balance": None}
        try:
            followup.update_account = broken
            with self.assertLogs("uvicorn.error", "WARNING"):
                status, data = call(main.app, "POST", f"/api/accounts/{self.account_id}/sync")
            self.assertEqual((status, data["followups"]), (200, 0))
            followup.update_account = original_update
            self.ticks()
            self.assertEqual(call(main.app, "POST", f"/api/accounts/{self.account_id}/sync")[1]["followups"], 1)
        finally:
            main.sync_account, followup.update_account = original_sync, original_update


if __name__ == "__main__":
    unittest.main()
