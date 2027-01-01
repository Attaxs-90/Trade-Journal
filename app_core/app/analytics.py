"""Modulare Auswertungslogik fuer die "Auswertungen"-Seite.

Kernidee: eine einzige generische Gruppierung (breakdown()) bedient beliebig
viele Dimension x Metrik-Kombinationen, statt fuer jede Auswertung einen
eigenen Endpoint/eine eigene Query zu bauen. Jede Dimension liefert pro Trade
einen oder mehrere Bucket-Schluessel (Tags: ein Trade kann zu mehreren
gehoeren); jede Kennzahl wird aus derselben trade_summary()-Berechnung
gelesen, die auch die Kern-KPI-Kachel speist - eine Berechnung, mehrfach
verwendet, statt Duplikate je Auswertung.
"""

from datetime import date, datetime as dt
from statistics import median

from . import db

WEEKDAY_LABELS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]

DURATION_BUCKETS = [
    (0, 5, "< 5 Min"),
    (5, 15, "5-15 Min"),
    (15, 30, "15-30 Min"),
    (30, 60, "30-60 Min"),
    (60, 120, "1-2 Std"),
    (120, 240, "2-4 Std"),
    (240, None, "> 4 Std"),
]

VOLUME_BUCKETS = [
    (0, 1, "< 1"),
    (1, 2, "1-2"),
    (2, 3, "2-3"),
    (3, 5, "3-5"),
    (5, 10, "5-10"),
    (10, None, "10+"),
]


def _duration_minutes(t: dict) -> float:
    e = dt.fromisoformat(t["entry_time"])
    x = dt.fromisoformat(t["exit_time"])
    return (x - e).total_seconds() / 60


def _bucket_weekday(t: dict, ctx: dict) -> list[tuple[str, str, object]]:
    idx = date.fromisoformat(t["day"]).weekday()
    return [(str(idx), WEEKDAY_LABELS[idx], idx)]


def _bucket_hour(t: dict, ctx: dict) -> list[tuple[str, str, object]]:
    h = dt.fromisoformat(t["entry_time"]).hour
    return [(f"{h:02d}", f"{h:02d}:00", h)]


def _bucket_month(t: dict, ctx: dict) -> list[tuple[str, str, object]]:
    m = t["day"][:7]
    return [(m, m, m)]


def _bucket_instrument(t: dict, ctx: dict) -> list[tuple[str, str, object]]:
    i = t["instrument"]
    return [(i, i, i)]


def _bucket_direction(t: dict, ctx: dict) -> list[tuple[str, str, object]]:
    d = t["direction"]
    return [(d, d, 0 if d == "Long" else 1)]


def _bucket_account(t: dict, ctx: dict) -> list[tuple[str, str, object]]:
    aid = t.get("account_id")
    if aid is None:
        return [("csv", "Nicht zugeordnet", 9999)]
    name = ctx["accounts"].get(aid, f"Konto {aid}")
    return [(str(aid), name, aid)]


def _bucket_strategy(t: dict, ctx: dict) -> list[tuple[str, str, object]]:
    sid = t.get("strategy_id")
    if sid is None:
        # Eigener Eimer statt Weglassen - "Ohne Strategie" ist eine Aussage,
        # analog zu "Nicht zugeordnet" beim Konto.
        return [("none", "Ohne Strategie", 9999)]
    return [(str(sid), ctx["strategies"].get(sid, f"Strategie {sid}"), sid)]


def _bucket_tag(t: dict, ctx: dict) -> list[tuple[str, str, object]]:
    tags = t.get("tags") or []
    if not tags:
        return [("none", "Ohne Tag", 9999)]
    return [(str(tag["id"]), tag["name"], tag["id"]) for tag in tags]


def _bucket_duration(t: dict, ctx: dict) -> list[tuple[str, str, object]]:
    minutes = _duration_minutes(t)
    for i, (lo, hi, label) in enumerate(DURATION_BUCKETS):
        if minutes >= lo and (hi is None or minutes < hi):
            return [(str(i), label, i)]
    last = len(DURATION_BUCKETS) - 1
    return [(str(last), DURATION_BUCKETS[-1][2], last)]


def _bucket_volume(t: dict, ctx: dict) -> list[tuple[str, str, object]]:
    v = t.get("volume")
    if v is None:
        return [("none", "Ohne Angabe", 9999)]
    for i, (lo, hi, label) in enumerate(VOLUME_BUCKETS):
        if v >= lo and (hi is None or v < hi):
            return [(str(i), label, i)]
    last = len(VOLUME_BUCKETS) - 1
    return [(str(last), VOLUME_BUCKETS[-1][2], last)]


def _bucket_rating(t: dict, ctx: dict) -> list[tuple[str, str, object]]:
    j = ctx["journal"].get(t["day"])
    r = j["rating"] if j else None
    if r is None:
        return [("none", "Kein Eintrag", 9999)]
    return [(str(r), f"{r} / 5", r)]


def _bucket_mood(t: dict, ctx: dict) -> list[tuple[str, str, object]]:
    j = ctx["journal"].get(t["day"])
    m = j["mood"] if j else None
    if m is None:
        return [("none", "Kein Eintrag", 9999)]
    return [(str(m), f"{m} / 5", m)]


def _bucket_followed_plan(t: dict, ctx: dict) -> list[tuple[str, str, object]]:
    j = ctx["journal"].get(t["day"])
    fp = j["followed_plan"] if j else None
    if fp is None:
        return [("none", "Kein Eintrag", 9999)]
    return [("yes", "Ja", 0)] if fp else [("no", "Nein", 1)]


def _bucket_missed_setup(t: dict, ctx: dict) -> list[tuple[str, str, object]]:
    """Trades von Tagen, an denen ein Setup gesehen, aber nicht genommen wurde -
    aufgeschluesselt nach Grund (bei mehreren zaehlt der Trade zu jedem). Tage ganz ohne Trade tauchen hier nicht auf
    (die Auswertung laeuft ueber Trades); sie zeigt der Kalender."""
    j = ctx["journal"].get(t["day"])
    if not j or not j["missed_setup"]:
        return [("no", "Nicht markiert", 0)]
    if not j["missed_reason"]:
        return [("yes", "Verpasst: ohne Grund", 9999)]
    order = ctx["missed_reasons"]
    return [(f"reason:{name}", f"Verpasst: {name}", 1 + order.get(name, 9000)) for name in j["missed_reason"].split("\n")]


def _bucket_review_chip(t: dict, ctx: dict) -> list[tuple[str, str, object]]:
    """Trades nach den Chips des Tagesfazits (gut/schlecht). Ein Trade zaehlt
    zu jedem Chip seines Tages - wie bei Trade-Tags."""
    chips = ctx["review_chips"].get(t["day"])
    if not chips:
        return [("none", "Kein Fazit-Chip", 9999)]
    return [(str(c["id"]), ("Gut: " if c["polarity"] == "good" else "Fehler: ") + c["name"], c["id"]) for c in chips]


def _bucket_rules(t: dict, ctx: dict) -> list[tuple[str, str, object]]:
    """Regel-Einhaltung am Trade selbst (trade_rule_status), nicht das
    Tagesjournal wie followed_plan - gleiche Ableitung wie "Plan befolgt" auf
    der Trade-Seite: eingehalten, wenn jede beantwortete Regel auf Ja steht."""
    v = ctx["rules"].get(t["id"])
    if v is None:
        return [("none", "Nicht bewertet", 9999)]
    return [("yes", "Alle eingehalten", 0)] if v else [("no", "Regel gebrochen", 1)]


# sort: "sort_key" ordnet nach dem dritten Tupel-Element (natuerliche Ordnung,
# z.B. Wochentag/Uhrzeit/Bewertung), "net_desc" nach bestem Netto-Ergebnis
# zuerst (z.B. Instrument/Konto/Tag, wo es keine natuerliche Reihenfolge gibt).
DIMENSIONS: dict[str, dict] = {
    "weekday": {"label": "Wochentag", "bucket": _bucket_weekday, "sort": "sort_key"},
    "hour": {"label": "Uhrzeit (Entry)", "bucket": _bucket_hour, "sort": "sort_key"},
    "month": {"label": "Monat", "bucket": _bucket_month, "sort": "sort_key"},
    "instrument": {"label": "Instrument", "bucket": _bucket_instrument, "sort": "net_desc"},
    "direction": {"label": "Richtung (Long/Short)", "bucket": _bucket_direction, "sort": "sort_key"},
    "account": {"label": "Konto", "bucket": _bucket_account, "sort": "net_desc"},
    "strategy": {"label": "Strategie", "bucket": _bucket_strategy, "sort": "net_desc"},
    "tag": {"label": "Tag", "bucket": _bucket_tag, "sort": "net_desc"},
    "duration": {"label": "Haltedauer", "bucket": _bucket_duration, "sort": "sort_key"},
    "volume": {"label": "Positionsgroesse", "bucket": _bucket_volume, "sort": "sort_key"},
    "rating": {"label": "Tagesbewertung", "bucket": _bucket_rating, "sort": "sort_key"},
    "mood": {"label": "Verfassung", "bucket": _bucket_mood, "sort": "sort_key"},
    "followed_plan": {"label": "Plan befolgt (Tagesjournal)", "bucket": _bucket_followed_plan, "sort": "sort_key"},
    "missed_setup": {"label": "Setup nicht genommen (Tagesjournal)", "bucket": _bucket_missed_setup, "sort": "sort_key"},
    "rules": {"label": "Regeln eingehalten (Trade)", "bucket": _bucket_rules, "sort": "sort_key"},
    "review_chip": {"label": "Tagesfazit (gut/Fehler)", "bucket": _bucket_review_chip, "sort": "net_desc"},
}

# Kennzeichnet Dimensionen, die Journal-Tagesdaten brauchen - baut build_context()
# den Journal-Anteil nur dann, wenn eine Auswertung ihn tatsaechlich benutzt.
JOURNAL_DIMENSIONS = {"rating", "mood", "followed_plan", "missed_setup"}


def build_context(trades: list[dict], dimension: str | None = None) -> dict:
    """Gemeinsamer Kontext fuer breakdown(): Konto-Namen, Journal-Tagesdaten und
    Regel-Einhaltung, je einmal geladen statt pro Dimension/Trade neu. Journal
    und Regeln nur, wenn die Dimension sie braucht (dimension=None laedt alles)."""
    with db.get_conn():  # alle Abfragen ueber eine Verbindung
        # Auch archivierte Konten/Strategien, sonst stuenden deren Trades ohne Namen da.
        accounts = {a["id"]: a["name"] for a in db.list_accounts(include_archived=True)}
        strategies = {s["id"]: s["name"] for s in db.list_strategies(include_archived=True)}
        journal: dict = {}
        rules: dict = {}
        missed_reasons: dict = {}
        if trades and dimension in (None, "missed_setup"):
            missed_reasons = {r["name"]: i for i, r in enumerate(db.list_missed_reasons(include_archived=True))}
        review_chips: dict = {}
        if trades and dimension in (None, "review_chip"):
            days = [t["day"] for t in trades]
            review_chips = db.review_chips_by_day(min(days), max(days))
        if trades and (dimension is None or dimension in JOURNAL_DIMENSIONS):
            days = [t["day"] for t in trades]
            journal = db.journal_day_details(min(days), max(days))
        if trades and dimension in (None, "rules"):
            rules = db.trade_rule_compliance()
        return {"accounts": accounts, "strategies": strategies, "journal": journal, "rules": rules,
                "review_chips": review_chips, "missed_reasons": missed_reasons}


def r_multiple(t: dict) -> float | None:
    """Netto-Ergebnis in Vielfachen des Risikos - wie auf der Trade-Seite
    (siehe trades.js). None ohne hinterlegtes Risiko."""
    risk = t.get("risk_usd")
    if not risk or risk <= 0:
        return None
    return t["net_usd"] / risk


def trade_summary(trades: list[dict]) -> dict:
    """Kern-Kennzahlen einer Trade-Menge - Basis sowohl der KPI-Kachel-Auswertung
    als auch jeder Zeile eines breakdown()-Ergebnisses."""
    n = len(trades)
    if not n:
        return dict(
            trade_count=0, total_net=0.0, total_points=0.0, win_rate=0.0,
            profit_factor=None, avg_win=0.0, avg_loss=0.0, expectancy=0.0,
            best_trade=0.0, worst_trade=0.0, gross_profit=0.0, gross_loss=0.0,
            avg_duration_sec=0.0, long_count=0, short_count=0,
            r_trade_count=0, avg_r=None, total_r=None,
        )
    nets = [t["net_usd"] for t in trades]
    wins = [v for v in nets if v > 0]
    losses = [v for v in nets if v < 0]
    total_net = sum(nets)
    gross_profit = sum(wins)
    gross_loss = -sum(losses)
    profit_factor = (gross_profit / gross_loss) if gross_loss else None
    durations = [_duration_minutes(t) * 60 for t in trades]
    r_values = [r for r in (r_multiple(t) for t in trades) if r is not None]
    return dict(
        trade_count=n,
        total_net=round(total_net, 2),
        total_points=round(sum(t["points"] for t in trades), 2),
        win_rate=round(100 * len(wins) / n, 1),
        profit_factor=round(profit_factor, 2) if profit_factor is not None else None,
        avg_win=round(gross_profit / len(wins), 2) if wins else 0.0,
        avg_loss=round(gross_loss / len(losses), 2) if losses else 0.0,
        expectancy=round(total_net / n, 2),
        best_trade=round(max(nets), 2),
        worst_trade=round(min(nets), 2),
        gross_profit=round(gross_profit, 2),
        gross_loss=round(gross_loss, 2),
        avg_duration_sec=round(sum(durations) / n, 1),
        long_count=sum(1 for t in trades if t["direction"] == "Long"),
        short_count=sum(1 for t in trades if t["direction"] == "Short"),
        # R nur ueber Trades mit hinterlegtem Risiko - r_trade_count zeigt,
        # auf wie vielen Trades der Wert steht (Rest fehlt, nicht 0 R)
        r_trade_count=len(r_values),
        avg_r=round(sum(r_values) / len(r_values), 2) if r_values else None,
        total_r=round(sum(r_values), 2) if r_values else None,
    )


def breakdown(trades: list[dict], dimension: str, ctx: dict) -> list[dict]:
    """Gruppiert trades nach einer Dimension und haengt an jede Gruppe ihre
    trade_summary() an. Ein Trade kann in mehrere Buckets fallen (Tags)."""
    spec = DIMENSIONS[dimension]
    bucket_fn = spec["bucket"]
    buckets: dict[str, dict] = {}
    order: dict[str, object] = {}
    for t in trades:
        for key, label, sort_key in bucket_fn(t, ctx):
            b = buckets.setdefault(key, {"label": label, "trades": []})
            b["trades"].append(t)
            order[key] = sort_key
    rows = []
    for key, b in buckets.items():
        rows.append({"key": key, "label": b["label"], "_sort": order[key], **trade_summary(b["trades"])})
    if spec["sort"] == "sort_key":
        rows.sort(key=lambda r: r["_sort"])
    else:
        rows.sort(key=lambda r: r["total_net"], reverse=True)
    for r in rows:
        del r["_sort"]
    return rows


def pnl_distribution(trades: list[dict], bins: int = 10, metric: str = "net") -> dict:
    """Histogramm der Netto-Ergebnisse je Trade - macht sichtbar, ob Gewinne/
    Verluste eher gleichmaessig oder von wenigen Ausreissern getragen sind.
    metric="r" rechnet in R-Multiples (nur Trades mit hinterlegtem Risiko)."""
    if metric == "r":
        nets = [r for r in (r_multiple(t) for t in trades) if r is not None]
        label_fmt = "{:.1f}"
    else:
        nets = [t["net_usd"] for t in trades]
        label_fmt = "{:,.0f}"
    if not nets:
        return {"metric": metric, "bins": [], "avg_win": 0.0, "avg_loss": 0.0, "largest_win": 0.0, "largest_loss": 0.0, "trade_count": 0}
    lo, hi = min(nets), max(nets)
    if lo == hi:
        lo, hi = lo - 1, hi + 1
    width = (hi - lo) / bins
    counts = [0] * bins
    for v in nets:
        idx = min(bins - 1, int((v - lo) / width))
        counts[idx] += 1
    bucket_rows = []
    for i in range(bins):
        b_lo = lo + i * width
        b_hi = b_lo + width
        bucket_rows.append({
            "label": f"{label_fmt.format(b_lo)} … {label_fmt.format(b_hi)}".replace(",", "X").replace(".", ",").replace("X", ".")
                     if metric == "r" else f"{b_lo:,.0f} … {b_hi:,.0f}".replace(",", "."),
            "range_lo": round(b_lo, 2), "range_hi": round(b_hi, 2), "count": counts[i],
        })
    wins = [v for v in nets if v > 0]
    losses = [v for v in nets if v < 0]
    return {
        "metric": metric,
        "bins": bucket_rows,
        "trade_count": len(nets),
        "avg_win": round(sum(wins) / len(wins), 2) if wins else 0.0,
        "avg_loss": round(sum(losses) / len(losses), 2) if losses else 0.0,
        "largest_win": round(max(nets), 2),
        "largest_loss": round(min(nets), 2),
    }


def followup_summary(trades: list[dict]) -> dict:
    """Nachlauf nach dem Exit (siehe followup.py) fuer alle / Gewinner /
    Verlierer und 2-5 Kerzen. trades mit followup-Feldern aus der DB; total =
    NinjaTrader-Trades im Filter, covered = davon mit Kursdaten."""
    total = 0
    groups = {"all": [], "wins": [], "losses": []}
    for t in trades:
        if not t["followup_possible"]:
            continue
        total += 1
        if not t["followup"]:
            continue
        steps = t["followup"]["steps"]
        groups["all"].append(steps)
        if t["net_usd"] > 0:
            groups["wins"].append(steps)
        elif t["net_usd"] < 0:
            groups["losses"].append(steps)

    def summarize(rows: list) -> dict:
        result = []
        for n in range(2, 6):
            column = [steps[n - 1] for steps in rows]
            if not column:
                break
            favs = [s["fav"] for s in column]
            closes = [s["close"] for s in column]
            result.append({
                "n": n,
                "avg_fav": round(sum(favs) / len(favs), 2),
                "median_fav": round(median(favs), 2),
                "avg_close": round(sum(closes) / len(closes), 2),
                "pct_close_pos": round(100 * sum(c > 0 for c in closes) / len(closes), 1),
                "sum_close_usd": round(sum(s["close_usd"] or 0 for s in column), 2),
            })
        return {"count": len(rows), "steps": result}

    return {"total": total, "covered": len(groups["all"]),
            "groups": {key: summarize(rows) for key, rows in groups.items()}}


def equity_and_drawdown(days: list[dict], start_balance: float) -> dict:
    """Kumulierte Equity-Kurve, Drawdown-Verlauf, maximaler Drawdown sowie
    Gewinn-/Verlust-Serien (Streaks) auf Tagesbasis - days wie von
    db.list_days() geliefert (bereits nach Konten-/Tag-Filter eingeschraenkt)."""
    days_sorted = sorted(days, key=lambda d: d["day"])
    cum = start_balance
    peak = start_balance
    max_dd = 0.0
    max_dd_day = None
    curve, drawdown_series = [], []
    win_days = loss_days = 0
    cur_streak = 0
    cur_streak_type = None
    longest_win_streak = longest_loss_streak = 0

    for d in days_sorted:
        cum += d["net_usd"]
        if cum > peak:
            peak = cum
        dd = peak - cum
        if dd > max_dd:
            max_dd = dd
            max_dd_day = d["day"]
        curve.append({"day": d["day"], "cum_net": round(cum, 2)})
        drawdown_series.append({"day": d["day"], "drawdown": round(-dd, 2)})

        if d["net_usd"] > 0:
            cur_streak = cur_streak + 1 if cur_streak_type == "win" else 1
            cur_streak_type = "win"
            win_days += 1
            longest_win_streak = max(longest_win_streak, cur_streak)
        elif d["net_usd"] < 0:
            cur_streak = cur_streak + 1 if cur_streak_type == "loss" else 1
            cur_streak_type = "loss"
            loss_days += 1
            longest_loss_streak = max(longest_loss_streak, cur_streak)
        else:
            cur_streak, cur_streak_type = 0, None

    trading_days = len(days_sorted)
    return dict(
        curve=curve,
        drawdown_series=drawdown_series,
        max_drawdown=round(max_dd, 2),
        max_drawdown_day=max_dd_day,
        trading_days=trading_days,
        win_days=win_days,
        loss_days=loss_days,
        win_days_pct=round(100 * win_days / trading_days, 1) if trading_days else 0.0,
        longest_win_streak=longest_win_streak,
        longest_loss_streak=longest_loss_streak,
        current_streak=cur_streak,
        current_streak_type=cur_streak_type,
        start_balance=round(start_balance, 2),
        end_balance=round(cum, 2),
    )
