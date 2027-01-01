"""Nachlauf: wie weit waere der Kurs nach dem Exit in den naechsten 1-5 Kerzen
noch in Trade-Richtung gelaufen?

Die Rechenfunktion (evaluate) kennt keine Quelle: sie bekommt Balken
(sekunde, high, low, close), ein Tick ist ein Balken mit drei gleichen Preisen.
Sekunden zaehlen ab 0001-01-01 00:00 in naiver lokaler Zeit (wie die Trades).

Quellen fuer NinjaTrader, in dieser Reihenfolge:
  A) Dateien des AddOns TradeJournalNachlauf: <Sync-Ordner>/nachlauf/
     "<Kontrakt>_yyyyMMdd_HHmmss.csv" (Exit-Zeit), 1-Sekunden-Balken mit dem
     ENDE der Sekunde als Zeitstempel.
  B) NinjaTraders lokale Tick-Datenbank <NinjaTrader 8>/db/tick/<Kontrakt>/
     yyyyMMddHH00.Last.ncd, je Stunde eine Datei, Name = ENDE der Stunde. Live
     mitlaufende Ticks stehen dort NICHT, Dateien enden oft mitten in der Stunde.

Grundsatz: lieber kein Wert als ein falscher."""
import logging
import math
import os
import struct
from bisect import bisect_left
from collections import OrderedDict
from datetime import datetime, timedelta
from pathlib import Path

from . import db

logger = logging.getLogger("uvicorn.error")

WINDOWS = 5            # Kerzen nach der Exit-Kerze
MAX_GAP = 90           # groesste erlaubte Kursluecke in Sekunden
END_TOL = 10           # so frueh duerfen die Kurse enden, wenn danach nichts mehr kommt
PRICE_TOL = 0.0002     # Exit-Preis darf 0,02 % ausserhalb der Kurse um den Exit liegen
CACHE_FILES = 6        # Tickdateien im Speicher (bis ~150.000 Ticks je Datei)


def to_seconds(d: datetime) -> int:
    return (d.toordinal() - 1) * 86400 + d.hour * 3600 + d.minute * 60 + d.second


def evaluate(bars: list, exit_sec: int, exit_price: float, direction: str, candle_seconds: int) -> list[dict] | None:
    """Nachlauf fuer N = 1..5 in einem Durchlauf ueber die (nach Zeit sortierten)
    Balken. Fenster N = [Exit + 1 s, Ende der Exit-Kerze + N Kerzen).

    fav = groesster Lauf in Trade-Richtung (>= 0), heat = groesster Gegenlauf bis
    einschliesslich des Balkens, der fav erstmals erreicht (ohne fav: im ganzen
    Fenster), close = Stand am Fensterende mit Vorzeichen.

    None, wenn die Kurse nicht zum Exit-Preis passen (falscher Kontrakt, falsche
    Zeitzone, Dekodierfehler) oder bis zum Ende des 5. Fensters eine Luecke
    groesser MAX_GAP bleibt. Am Fensterende gilt MAX_GAP nur, wenn danach noch
    Kurse kommen: bricht die Quelle vorher ab (typisch fuer Tickdateien), fehlen
    bei kleinen Kerzen sonst unbemerkt ganze Kerzen. Kerzen-Raster: Vielfache seit Mitternacht (alle
    erlaubten Laengen teilen einen Tag)."""
    sign = 1 if direction == "Long" else -1
    candle_end = (exit_sec // candle_seconds + 1) * candle_seconds
    ends = [candle_end + n * candle_seconds for n in range(1, WINDOWS + 1)]
    last_end = ends[-1]
    near_lo, near_hi = math.inf, -math.inf
    prev = exit_sec
    fav = heat = worst = close = 0.0
    steps: list[dict] = []
    end_gap = END_TOL

    def snapshot():
        steps.append({"n": len(steps) + 1, "fav": round(fav, 4),
                      "heat": round(heat if fav > 0 else worst, 4), "close": round(close, 4) + 0.0})  # + 0.0: aus -0.0 wird 0.0

    for i in range(bisect_left(bars, (exit_sec - 3,)), len(bars)):
        t, high, low, last = bars[i]
        if t >= last_end:
            end_gap = MAX_GAP
            break
        if t <= exit_sec + 3:
            near_lo, near_hi = min(near_lo, low), max(near_hi, high)
        if t > exit_sec:
            if t - prev > MAX_GAP:
                return None
            while t >= ends[len(steps)]:
                snapshot()
            worst = max(worst, (exit_price - low) if sign > 0 else (high - exit_price))
            up = (high - exit_price) if sign > 0 else (exit_price - low)
            if up > fav:
                fav, heat = up, worst
        if t >= exit_sec:
            prev = t
        close = (last - exit_price) * sign
    tol = abs(exit_price) * PRICE_TOL
    if not near_lo - tol <= exit_price <= near_hi + tol or last_end - prev > end_gap:
        return None
    while len(steps) < WINDOWS:
        snapshot()
    return steps


# ---------- Tickdatei (.ncd) ----------

class NcdError(Exception):
    """Datei entspricht nicht dem bekannten Aufbau - gilt als nicht lesbar."""


_NET_TICKS = 10_000_000  # .NET-Ticks (100 ns) je Sekunde
# Satz-Kopf (a, c): a & 7 = Zeitdelta als (Byte-Breite, Einheit in .NET-Ticks)
_TIME = ((0, 0), (1, 1), (2, 1), (4, 1), (8, 1), (1, _NET_TICKS), (2, _NET_TICKS), (4, _NET_TICKS))
_EXTRA = (0, 0, 0, 0, 0, 0, 1, 2)    # (a >> 3) & 7: Bytes Bid/Ask-Zusatz
_VOLUME = (0, 1, 4, 8, 1, 2, 1, 1)   # c >> 5: Bytes Volumen (wird nur uebersprungen)
_HEADER = struct.Struct("<Iddq")     # Version, Tickgroesse, Startpreis, Startzeit
_HOUR_TOL = 60


def decode_ncd(data: bytes, hour_end: int) -> list[tuple]:
    """Ticks einer Stundendatei als (sekunde, preis, preis, preis). hour_end ist
    das Stundenende aus dem Dateinamen in Sekunden. Undokumentiertes Format:
    jede Abweichung (Kopf, Satzlaenge, Zeit ausserhalb der Stunde, Preissprung
    ueber 20 %) verwirft die ganze Datei."""
    if len(data) < _HEADER.size:
        raise NcdError("Kopf unvollstaendig")
    version, tick, start, time = _HEADER.unpack_from(data)
    if version != 1 or not 0 < tick <= 1000 or not 0 < start < 1e8:
        raise NcdError("Kopf unplausibel")
    lo = (hour_end - 3600 - _HOUR_TOL) * _NET_TICKS
    hi = (hour_end + _HOUR_TOL) * _NET_TICKS
    if not lo <= time <= hi:
        raise NcdError("Startzeit ausserhalb der Stunde")
    price = first = round(start / tick)
    max_move = abs(first) // 5
    from_bytes = int.from_bytes
    ticks = []
    i, n = _HEADER.size, len(data)
    try:
        while i < n:
            a, c = data[i], data[i + 1]
            i += 2
            width, unit = _TIME[a & 7]
            if width:
                time += from_bytes(data[i:i + width], "big") * unit
                i += width
            kind = a >> 6
            if kind == 1:
                price += (c & 31) - 16
            elif kind == 2:
                price += data[i] - 128
                i += 1
            elif kind == 3:
                price += from_bytes(data[i:i + 4], "big") - 2**31
                i += 4
            i += _EXTRA[(a >> 3) & 7] + _VOLUME[c >> 5]
            if time > hi or abs(price - first) > max_move:
                raise NcdError("Zeit oder Preis unplausibel")
            p = price * tick
            ticks.append((time // _NET_TICKS, p, p, p))
    except IndexError:
        raise NcdError("Datei abgeschnitten")
    if i != n:
        raise NcdError("letzter Satz passt nicht ans Dateiende")
    return ticks


# ---------- Quellen ----------

def read_addon_file(path: Path) -> list[tuple] | None:
    """1-Sekunden-Balken des AddOns; None, wenn nicht lesbar."""
    try:
        lines = path.read_text(encoding="utf-8-sig").split("\n")
        # Letztes Element ist leer (Zeilenende) oder eine halb geschriebene Zeile
        bars = []
        for line in lines[:-1]:
            if not line.strip():
                continue
            stamp, high, low, close = line.strip().split(";")
            # Zeitstempel = Ende der Sekunde
            sec = to_seconds(datetime.strptime(stamp, "%Y%m%d %H%M%S")) - 1
            bars.append((sec, float(high), float(low), float(close)))
    except (OSError, ValueError) as e:
        logger.warning("Nachlauf-Datei %s nicht lesbar: %s", path.name, e)
        return None
    bars.sort()
    return bars


def _listdir(path: Path) -> list[str]:
    try:
        return os.listdir(path)
    except OSError:
        return []


class NinjaSource:
    """Beide Quellen eines NinjaTrader-Kontos; Ordner werden je Lauf nur einmal
    aufgelistet, Tickdateien in einem kleinen Cache gehalten."""

    def __init__(self, sync_path: str):
        path = Path(sync_path)
        sync_dir = path if path.is_dir() else path.parent
        self.addon_dir = sync_dir / "nachlauf"
        self.tick_dir = sync_dir.parent / "db" / "tick"
        self.addon_files: dict[str, list[str]] = {}  # "yyyyMMdd_HHmmss" -> Dateinamen
        for name in _listdir(self.addon_dir):
            if name.lower().endswith(".csv"):
                self.addon_files.setdefault(name[:-4][-15:], []).append(name)
        self.contracts = _listdir(self.tick_dir)
        self.cache: OrderedDict[Path, list | None] = OrderedDict()

    def _ticks(self, path: Path, hour_end: int) -> list | None:
        if path in self.cache:
            self.cache.move_to_end(path)
            return self.cache[path]
        ticks = None
        try:
            ticks = decode_ncd(path.read_bytes(), hour_end)
        except FileNotFoundError:
            pass
        except (OSError, NcdError) as e:
            logger.warning("Tickdatei %s/%s nicht lesbar: %s", path.parent.name, path.name, e)
        self.cache[path] = ticks
        if len(self.cache) > CACHE_FILES:
            self.cache.popitem(last=False)
        return ticks

    def candidates(self, instrument: str, exit_dt: datetime, window_end: datetime):
        """(quelle, balken) je passender Datei bzw. passendem Kontrakt - in der
        Rollwoche koennen es mehrere sein, evaluate() verwirft den falschen."""
        prefix = instrument + " "
        for name in self.addon_files.get(exit_dt.strftime("%Y%m%d_%H%M%S"), []):
            if name.startswith(prefix):
                bars = read_addon_file(self.addon_dir / name)
                if bars:
                    yield "addon", bars
        hour = (exit_dt - timedelta(seconds=3)).replace(minute=0, second=0, microsecond=0)
        hours = []
        while hour < window_end:
            hour += timedelta(hours=1)
            hours.append(hour)
        for contract in self.contracts:
            if not contract.startswith(prefix):
                continue
            bars = []
            for end in hours:
                bars += self._ticks(self.tick_dir / contract / f"{end:%Y%m%d%H%M}.Last.ncd", to_seconds(end)) or []
            if bars:
                yield "ticks", bars


def update_account(account: dict) -> int:
    """Berechnet fehlende bzw. veraltete Nachlaeufe eines NinjaTrader-Kontos und
    gibt ihre Zahl zurueck. Ohne sync_path gibt es keine Kursquelle."""
    if account["platform"] != "ninjatrader" or not account["sync_path"]:
        return 0
    candle = account["candle_seconds"] or 60
    trades = db.open_followups(account["id"])  # nach Exit-Zeit, passend zum Cache
    if not trades:
        return 0
    source = NinjaSource(account["sync_path"])
    now = datetime.now()
    rows = []
    for t in trades:
        exit_dt = datetime.fromisoformat(t["exit_time"]).replace(microsecond=0)
        exit_sec = to_seconds(exit_dt)
        window_end = exit_dt + timedelta(seconds=(exit_sec // candle + 1 + WINDOWS) * candle - exit_sec)
        if window_end > now:
            continue  # Fenster laeuft noch
        for name, bars in source.candidates(t["instrument"], exit_dt, window_end):
            steps = evaluate(bars, exit_sec, t["exit_price"], t["direction"], candle)
            if steps:
                rows.append((t["id"], t["exit_time"], t["exit_price"], candle, steps, name))
                break
    db.save_followups(rows)
    return len(rows)
