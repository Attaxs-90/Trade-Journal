import asyncio
import concurrent.futures
import csv
import io
import json
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.base import BaseHTTPMiddleware

from . import backup, db, diary, earnings, followup, media, news, onenote_import, weights
from .brokers import sync_account, ERRORS as BROKER_ERRORS, ALL_PLATFORMS, MANUAL_PLATFORMS
from .config import IMAGES_DIR
from .images import save_image, delete_image_files, thumb_name_for
from .parser import parse_csv, pair_trades
from .stats import day_stats, build_week_payload, build_month_payload, compute_start_balance, prop_limit_status
from . import analytics as an

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

logger = logging.getLogger("uvicorn.error")

# Sicherheitsnetz gegen einen haengenden Broker-Login beim Start-Sync (siehe
# _startup_sync_mt5_accounts) - kein Bremsklotz im Normalfall, da der Sync
# sowieso zurueckkehrt, sobald er fertig ist.
STARTUP_SYNC_TIMEOUT = 25


async def _earnings_scan_loop():
    """Nasdaq veroeffentlicht einen Earnings-Termin oft erst wenige Wochen
    vorher (siehe earnings.py) - ein Symbol, das beim Start noch fehlte, kann
    schon am naechsten Tag im Kalender auftauchen. _maybe_scan_earnings()
    laeuft deshalb nicht nur einmal beim Start, sondern alle paar Stunden
    erneut, damit ein fehlender Termin nicht auf den naechsten Server-Neustart
    warten muss - dank des Tages-Gates in _maybe_scan_earnings() kostet ein
    Aufruf nach einem bereits vollstaendigen Scan praktisch nichts."""
    while True:
        await asyncio.sleep(6 * 60 * 60)
        await asyncio.to_thread(_maybe_scan_earnings)


async def _weights_sync_loop():
    """Analog zu _earnings_scan_loop, aber fuer den Nasdaq-100-Gewichtungs-
    abgleich (siehe _maybe_sync_weights) - Indexgewichte schwanken nicht
    stuendlich, ein Blick alle paar Stunden reicht, um den woechentlichen
    Turnus zuverlaessig einzuhalten, auch wenn der Server ueber Tage
    durchlaeuft statt neu zu starten."""
    while True:
        await asyncio.sleep(12 * 60 * 60)
        await asyncio.to_thread(_maybe_sync_weights)


async def _news_calendar_loop():
    """Haelt news.fetch_calendar() dauerhaft im Hintergrund warm, statt es nur
    auf Zuruf ueber /api/news/calendar zu fuellen. Ohne diese Schleife wuerde
    "naechste Woche" erst beim ersten Seitenaufruf nach Montag 00:00 Uhr
    nachgeladen - schlaegt genau dieser eine Live-Scrape fehl (Netzwerk,
    ForexFactory kurzzeitig nicht erreichbar), saehe der Nutzer eine leere
    Woche. Der Nutzer will ausdruecklich nie ein leeres Wochenfeld sehen,
    die Termine sollen "im Vorfeld" bereitstehen - deshalb wird hier
    regelmaessig im Hintergrund aktualisiert, unabhaengig davon, ob gerade
    jemand die Newsbar ansieht. Intervall = news._CACHE_TTL, also genau die
    Feed-Aktualitaet, die fetch_calendar() ohnehin garantiert."""
    while True:
        await asyncio.sleep(news._CACHE_TTL.total_seconds())
        try:
            # im Thread: blockierende HTTP-Abfragen, die sonst den Event-Loop
            # (und damit jede Anfrage an die App) fuer ihre Dauer anhielten
            await asyncio.to_thread(news.fetch_calendar)
        except Exception:
            logger.exception("Hintergrund-Refresh des Newskalenders fehlgeschlagen")


# Zustand der Start-Aufgaben fuer /api/startup-status - das Frontend zeigt
# waehrenddessen "Sync laeuft" und laedt die Ansicht neu, sobald neue Trades da
# sind. Nur von _startup_tasks geschrieben.
STARTUP_STATE = {"running": False, "finished_at": None, "inserted": 0}


def _startup_tasks():
    """Backup, Konten-Sync und die externen Abgleiche. Laeuft in einem eigenen
    Thread statt in der Lifespan: frueher nahm der Server erst Verbindungen an,
    wenn alles durch war - bei mehreren Konten (bis zu STARTUP_SYNC_TIMEOUT je
    Konto) und dem monatlichen News-Abgleich (bis zu NEWS_SCRAPE_STARTUP_TIMEOUT)
    wartete der Nutzer so teils ueber eine Minute auf das Browserfenster.
    Jetzt oeffnet die App sofort mit dem letzten Stand und aktualisiert sich,
    sobald der Sync fertig ist (siehe startup-Polling in main.js)."""
    STARTUP_STATE["running"] = True
    try:
        try:
            backup.maybe_run_daily()  # vor dem Sync: sichert den Stand vor neuen Daten
        except Exception as e:
            logger.warning("Taegliches Backup fehlgeschlagen: %s", e)
        STARTUP_STATE["inserted"] = _startup_sync_accounts()
        _maybe_scrape_news_history()
        _maybe_sync_weights()
        _maybe_scan_earnings()
    except Exception:
        logger.exception("Start-Aufgaben abgebrochen")
    finally:
        STARTUP_STATE["running"] = False
        STARTUP_STATE["finished_at"] = datetime.now().isoformat(timespec="seconds")


# Startzeit des Prozesses - run.py vergleicht sie mit dem Stand der .py-Dateien
# und startet einen Server mit veraltetem Code neu (siehe /api/server-info).
SERVER_STARTED_AT = time.time()


@asynccontextmanager
async def lifespan(app: FastAPI):
    _seed_news_history_from_bundle()  # rein lokal und schnell, darf vor dem Serving laufen
    STARTUP_STATE["running"] = True   # schon hier, damit der erste Seitenaufruf den Sync sieht
    threading.Thread(target=_startup_tasks, name="startup-tasks", daemon=True).start()
    # Im Hintergrund-Thread, nicht direkt aufgerufen: fetch_calendar() macht
    # zwei blockierende HTTP-Requests (Feed + Scrape), die den Start sonst um
    # mehrere Sekunden verzoegern wuerden (siehe STARTUP_SYNC_TIMEOUT-Kommentar
    # oben zum selben Prinzip bei _maybe_scan_earnings).
    threading.Thread(target=news.fetch_calendar, daemon=True).start()
    scan_task = asyncio.create_task(_earnings_scan_loop())
    weights_task = asyncio.create_task(_weights_sync_loop())
    news_task = asyncio.create_task(_news_calendar_loop())
    yield
    scan_task.cancel()
    weights_task.cancel()
    news_task.cancel()


app = FastAPI(title="Trade Journal", lifespan=lifespan)
db.init_db()


# HTML/CSS/JS aendern sich bei jedem Update, haben aber keine versionierte
# URL (bewusst kein Build-Schritt, siehe CLAUDE.md) - ohne Cache-Control
# entscheidet der Browser per Heuristik selbst, wie lange er sie ungefragt
# aus dem Cache statt vom Server serviert, und ein einfaches Neuladen zeigt
# dann trotz geaenderter Datei auf der Platte noch den alten Stand (wiederholt
# in dieser Session aufgetreten, u.a. beim Lightbox-Fix). no-cache erzwingt
# eine Revalidierung (If-Modified-Since) bei jedem Laden - der Server
# antwortet bei unveraendertem Inhalt weiterhin schnell mit 304, es wird also
# nicht bei jedem Laden neu heruntergeladen, nur immer geprueft. Bilder unter
# /media sind davon bewusst ausgenommen (Dateiname enthaelt bereits eine neue
# UUID pro Upload, aggressives Caching ist dort unproblematisch).
class NoCacheStaticMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        if not request.url.path.startswith("/media"):
            response.headers["Cache-Control"] = "no-cache"
        return response


app.add_middleware(NoCacheStaticMiddleware)


_LOCAL_HOSTNAMES = {"127.0.0.1", "localhost"}


def _is_local_host(host_header: str) -> bool:
    return urlsplit(f"//{host_header}").hostname in _LOCAL_HOSTNAMES


def _is_local_origin(origin: str) -> bool:
    parts = urlsplit(origin)
    return parts.scheme == "http" and parts.hostname in _LOCAL_HOSTNAMES


class LocalOnlyMiddleware(BaseHTTPMiddleware):
    """Der Server lauscht nur auf 127.0.0.1, war aber trotzdem von jeder im
    Browser geoeffneten Webseite aus erreichbar:
    - DNS-Rebinding: eine fremde Domain, die auf 127.0.0.1 umgebogen wird,
      koennte Trades und Journal auslesen. Dagegen hilft nur der Host-Header -
      bei so einem Angriff steht dort die fremde Domain.
    - CSRF: ein Formular einer fremden Seite koennte per multipart-POST CSVs
      oder Bilder importieren (die JSON-Endpunkte schuetzt FastAPI bereits,
      es parst JSON nur bei passendem Content-Type). Schreibende Anfragen
      muessen deshalb von der App selbst kommen (Origin bzw. Sec-Fetch-Site)."""

    async def dispatch(self, request, call_next):
        if not _is_local_host(request.headers.get("host", "")):
            return PlainTextResponse("Nur lokaler Zugriff erlaubt.", status_code=403)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin is not None:
                if not _is_local_origin(origin):
                    return PlainTextResponse("Anfrage von fremder Seite abgelehnt.", status_code=403)
            elif request.headers.get("sec-fetch-site") == "cross-site":
                return PlainTextResponse("Anfrage von fremder Seite abgelehnt.", status_code=403)
        return await call_next(request)


# Zuletzt hinzugefuegt = aeusserste Middleware: abgelehnte Anfragen erreichen nichts anderes.
app.add_middleware(LocalOnlyMiddleware)

MAX_CSV_BYTES = 25 * 1024 * 1024   # 25 MB - grosszuegig fuer Tages-/Wochenexporte
MAX_IMAGE_BYTES = 20 * 1024 * 1024  # 20 MB - deckt auch hochaufgeloeste Screenshots ab


def _parse_keys(raw: str | None) -> list[str] | None:
    """Zerlegt einen kommaseparierten Filter-Parameter (?accounts=2,5,csv,
    ?tags=1,4, ?strategies=3,none) in seine Schluessel. None/leer = keine
    Einschraenkung. Alle drei Filter teilen sich dieselbe Zerlegung - die
    Bedeutung der Schluessel unterscheiden erst db._account_filter(),
    db._tag_filter() und db._strategy_filter()."""
    if not raw:
        return None
    keys = [k for k in raw.split(",") if k]
    return keys or None


def _check_day(day: str) -> str:
    """Validiert einen Tages-Parameter als ISO-Datum. Ohne das landen ueber die
    URL beliebige Zeichenketten als images.day/journal ref_key in der Datenbank
    und tauchen danach in keiner Kalender- oder Tagesansicht mehr auf."""
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, "Datum muss im Format JJJJ-MM-TT vorliegen.")
    return day


async def _read_upload(file: UploadFile, max_bytes: int) -> bytes:
    """Liest einen Upload mit harter Groessengrenze, statt beliebig grosse
    Dateien komplett in den Speicher zu laden."""
    raw = await file.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise HTTPException(413, f"Datei zu gross (Limit: {max_bytes // (1024 * 1024)} MB).")
    return raw


class NotesUpdate(BaseModel):
    notes: str


class RiskUpdate(BaseModel):
    risk_usd: float | None = None


class AccountCreate(BaseModel):
    name: str
    platform: str  # "mt5" (Auto-Sync) oder eine manuelle Plattform wie "ninjatrader"
    login: str = ""
    password: str = ""
    server: str = ""
    starting_balance: float = 0
    sync_path: str = ""  # nur "ninjatrader": Pfad zur Datei von TradeJournalSync.cs


class StartingBalanceUpdate(BaseModel):
    starting_balance: float


class AccountRename(BaseModel):
    name: str


class AccountLimitsUpdate(BaseModel):
    daily_loss_limit: float | None = Field(default=None, gt=0)
    max_loss_limit: float | None = Field(default=None, gt=0)
    default_sl_points: float | None = Field(default=None, gt=0)


# Kerzenlaengen fuer den Nachlauf. Obergrenze 300 s: die Dateien des AddOns
# reichen nur 31 Minuten, mehr als 6 Kerzen passen darueber nicht hinein.
CANDLE_SECONDS = (10, 15, 20, 30, 60, 120, 180, 300)


class CandleSecondsUpdate(BaseModel):
    candle_seconds: int


class DaySlUpdate(BaseModel):
    sl_points: float | None = Field(default=None, gt=0)


class BackupSettingsUpdate(BaseModel):
    backup_dir: str = ""


class AccountConnectionUpdate(BaseModel):
    login: str = ""
    sync_path: str = ""


class ReassignTrades(BaseModel):
    account_id: int
    source: str | None = None  # z.B. "ninjatrader" - None = alle nicht zugeordneten Trades


class TagCreate(BaseModel):
    name: str
    # Die Farbe wird im Frontend direkt in ein style="background:..."-Attribut
    # geschrieben. Ohne feste Form koennte hier beliebiger Text stehen und aus
    # dem Attribut ausbrechen - deshalb nur echte Hex-Farben zulassen (der
    # Farbwaehler der Tag-Verwaltung liefert ohnehin genau dieses Format).
    color: str = Field(pattern=r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
    tag_group: str = ""


class TradeTagsUpdate(BaseModel):
    tag_ids: list[int]


class BulkTagAssign(BaseModel):
    trade_ids: list[int]
    tag_id: int


class BulkTradeDelete(BaseModel):
    trade_ids: list[int]


class JournalEntryUpdate(BaseModel):
    title: str = ""
    content_html: str = ""
    plain_text: str = ""      # Textfassung von content_html, nur fuer die Volltextsuche
    rating: int | None = None
    mood: int | None = None
    followed_plan: int | None = None
    # Setup gesehen, aber nicht genommen - None = unveraendert lassen (der
    # Editor schickt es nicht mehr, es gehoert zum Tagesfazit)
    missed_setup: bool | None = None
    missed_reasons: list[str] = []   # optional, Namen aus db.list_missed_reasons()
    tag_ids: list[int] = []


class DayReviewUpdate(BaseModel):
    good_text: str = ""
    bad_text: str = ""
    chip_ids: list[int] = []
    missed_setup: bool = False
    missed_reasons: list[str] = []
    missed_win: int | None = Field(default=None, ge=0)
    missed_be: int | None = Field(default=None, ge=0)
    missed_loss: int | None = Field(default=None, ge=0)


class ReviewChipCreate(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    polarity: str = Field(pattern=r"^(good|bad)$")


class MissedReasonCreate(BaseModel):
    name: str = Field(min_length=1, max_length=60, pattern=r"\S")


class JournalBulkDelete(BaseModel):
    ref_keys: list[str]


class JournalTemplateUpdate(BaseModel):
    name: str
    content_html: str = ""
    position: int = 0
    default_for: str | None = None   # 'day', 'week', 'month', 'review' oder None


class NotebookNodeCreate(BaseModel):
    parent_id: int | None = None
    node_type: str  # "folder" oder "note"
    name: str


class NotebookNodeUpdate(BaseModel):
    name: str | None = None
    content_html: str | None = None
    plain_text: str | None = None
    color: str | None = None   # Abschnittsfarbe, "" entfernt sie


class MediaDirsUpdate(BaseModel):
    dirs: list[str]


class MediaLinkUpdate(BaseModel):
    entry_type: str | None = None   # day/week/month/review, "none" = keiner Seite, None = automatisch
    ref_key: str | None = None


class OneNoteImportRequest(BaseModel):
    groups: list[str] | None = None   # oberste OneNote-Bereiche; None = alle nicht sensiblen


class NotebookNodeMove(BaseModel):
    parent_id: int | None = None


class TodoListCreate(BaseModel):
    name: str


class TodoListUpdate(BaseModel):
    name: str | None = None
    visible: bool | None = None


class TodoItemCreate(BaseModel):
    text: str


class TodoItemUpdate(BaseModel):
    text: str | None = None
    done: bool | None = None


class StrategyCreate(BaseModel):
    name: str


class StrategyUpdate(BaseModel):
    name: str | None = None
    archived: bool | None = None
    is_default: bool | None = None


class OrderUpdate(BaseModel):
    order: list[int]


class RuleGroupCreate(BaseModel):
    name: str


class RuleCreate(BaseModel):
    text: str
    group_id: int | None = None


class RuleUpdate(BaseModel):
    text: str | None = None
    group_id: int | None = None
    clear_group: bool = False   # None allein hiesse "nicht aendern", siehe db.update_rule
    archived: bool | None = None


class RuleReplace(BaseModel):
    text: str


class TradeStrategyUpdate(BaseModel):
    strategy_id: int | None = None


class TradeRuleStatusUpdate(BaseModel):
    rule_id: int
    followed: bool | None = None   # None = Bewertung zuruecknehmen (unbeantwortet)


class BulkStrategyAssign(BaseModel):
    trade_ids: list[int]
    strategy_id: int | None = None


@app.post("/api/import")
async def import_csv(file: UploadFile = File(...), account_id: int | None = Form(None)):
    raw = await _read_upload(file, MAX_CSV_BYTES)
    # Parsen und Einfuegen sind synchron - im Threadpool statt direkt in der
    # async-Funktion, sonst steht waehrenddessen der ganze Server (Event-Loop).
    return await run_in_threadpool(_import_csv_sync, raw, account_id)


def _import_csv_sync(raw: bytes, account_id: int | None) -> dict:
    content = raw.decode("utf-8-sig", errors="replace")
    try:
        fills = parse_csv(content)
        trades = pair_trades(fills)
    except Exception as e:
        raise HTTPException(400, f"Fehler beim Parsen der CSV: {e}")
    if not trades:
        raise HTTPException(400, "Keine gepaarten Trades in der CSV gefunden.")
    if account_id is not None and not db.get_account(account_id):
        raise HTTPException(400, "Ausgewaehltes Konto existiert nicht.")
    inserted = db.insert_trades(trades, account_id=account_id)
    risk_filled = db.apply_default_risk(account_id) if account_id is not None else 0
    days_touched = sorted(set(t["day"] for t in trades))
    return {"parsed": len(trades), "inserted": inserted, "skipped": len(trades) - inserted, "days": days_touched,
            "risk_filled": risk_filled}


@app.get("/api/days")
def api_list_days(accounts: str | None = None, tags: str | None = None, tag_logic: str = "or",
                   strategies: str | None = None):
    return db.list_days(_parse_keys(accounts), _parse_keys(tags), tag_logic, _parse_keys(strategies))


@app.get("/api/trades")
def api_list_trades(accounts: str | None = None, tags: str | None = None, tag_logic: str = "or",
                     page: int = 1, page_size: int = 50, sort: str = "day", dir: str = "desc",
                     strategies: str | None = None):
    page = max(page, 1)
    page_size = min(max(page_size, 1), 200)
    trades, total = db.list_trades(
        _parse_keys(accounts), _parse_keys(tags), tag_logic,
        offset=(page - 1) * page_size, limit=page_size, sort=sort, direction=dir,
        strategy_keys=_parse_keys(strategies),
    )
    return {"trades": trades, "total": total, "page": page, "page_size": page_size}


@app.get("/api/trades/export/count")
def api_export_count(accounts: str | None = None, tags: str | None = None, tag_logic: str = "or",
                      strategies: str | None = None, start: str | None = None, end: str | None = None):
    count = db.count_trades_for_export(
        _parse_keys(accounts), _parse_keys(tags), tag_logic, _parse_keys(strategies), start, end,
    )
    return {"count": count}


@app.get("/api/trades/export")
def api_export_trades(accounts: str | None = None, tags: str | None = None, tag_logic: str = "or",
                       strategies: str | None = None, start: str | None = None, end: str | None = None,
                       fields: str | None = None, format: str = "csv"):
    requested = _parse_keys(fields) or db.EXPORT_FIELDS
    allowed_fields = db.EXPORT_FIELDS + db.EXPORT_COMPUTED_FIELDS
    cols = [f for f in requested if f in allowed_fields]
    if not cols:
        raise HTTPException(400, "Keine gueltigen Felder ausgewaehlt.")
    trades = db.get_trades_for_export(
        _parse_keys(accounts), _parse_keys(tags), tag_logic, _parse_keys(strategies), start, end,
    )
    rows = [{k: t[k] for k in cols} for t in trades]
    filename = f"trades_export_{date.today().isoformat()}"

    if format == "json":
        body = json.dumps(rows, ensure_ascii=False, indent=2)
        return Response(content=body, media_type="application/json",
                         headers={"Content-Disposition": f'attachment; filename="{filename}.json"'})

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=cols)
    writer.writeheader()
    writer.writerows(rows)
    return Response(content=buf.getvalue(), media_type="text/csv",
                     headers={"Content-Disposition": f'attachment; filename="{filename}.csv"'})


@app.get("/api/days/{day}")
def api_day_detail(day: str, accounts: str | None = None, tags: str | None = None, tag_logic: str = "or",
                    strategies: str | None = None):
    trades = db.get_day_trades(day, _parse_keys(accounts), _parse_keys(tags), tag_logic,
                               _parse_keys(strategies))
    images = db.get_images_for_day(day)
    # Kein 404 mehr fuer einen komplett leeren Tag: das Journal-Icon der
    # Monatsuebersicht (siehe calendar.js) oeffnet ueber openDayModal() bewusst
    # auch Tage ganz ohne Trade/Bild/Journal-Eintrag, um dort den allerersten
    # Eintrag anzulegen - mit demselben Tagesdetail-Template wie ueberall sonst.
    stats = day_stats(trades)
    sl = db.day_sl_settings(day, {t["account_id"] for t in trades if t["account_id"] is not None})
    trees = {}
    answers = db.trade_rule_statuses([t["id"] for t in trades if t["strategy_id"]])
    for trade in trades:
        sid = trade["strategy_id"]
        if sid and sid not in trees:
            trees[sid] = db.get_strategy_tree(sid)
        trade["rule_status"] = answers.get(trade["id"], {})
        trade["followed_plan"] = _derive_followed_plan(trees.get(sid), trade["rule_status"])
    return {"trades": trades, "stats": stats, "images": images, "sl_settings": sl, "rule_trees": trees}


@app.put("/api/trades/{trade_id}/notes")
def api_update_trade_notes(trade_id: int, payload: NotesUpdate):
    db.update_trade_notes(trade_id, payload.notes)
    return {"ok": True}


@app.put("/api/trades/{trade_id}/risk")
def api_update_trade_risk(trade_id: int, payload: RiskUpdate):
    if not db.get_trade(trade_id):
        raise HTTPException(404, "Trade nicht gefunden.")
    db.update_trade_risk(trade_id, payload.risk_usd)
    t = db.get_trade(trade_id)
    return {"risk_usd": t["risk_usd"], "risk_auto": t["risk_auto"]}


@app.delete("/api/trades/{trade_id}")
def api_delete_trade(trade_id: int):
    if not db.get_trade(trade_id):
        raise HTTPException(404, "Trade nicht gefunden.")
    for image in db.delete_trade(trade_id):
        delete_image_files(image["filename"], image["thumb_filename"])
    return {"ok": True}


@app.post("/api/trades/bulk-delete")
def api_bulk_delete_trades(payload: BulkTradeDelete):
    for trade_id in payload.trade_ids:
        for image in db.delete_trade(trade_id):
            delete_image_files(image["filename"], image["thumb_filename"])
    return {"ok": True}


@app.get("/api/trades/{trade_id}")
def api_get_trade(trade_id: int):
    trade = db.get_trade(trade_id)
    if not trade:
        raise HTTPException(404, "Trade nicht gefunden.")
    return trade


@app.get("/api/trades/{trade_id}/images")
def api_trade_images(trade_id: int):
    return db.get_images_for_trade(trade_id)


@app.get("/api/trades/{trade_id}/neighbor")
def api_trade_neighbor(trade_id: int, to: str = "next", accounts: str | None = None,
                        tags: str | None = None, tag_logic: str = "or",
                        sort: str = "day", dir: str = "desc", strategies: str | None = None):
    if to not in ("next", "prev"):
        raise HTTPException(400, "to muss 'next' oder 'prev' sein.")
    neighbor_id = db.adjacent_trade_id(
        trade_id, to, _parse_keys(accounts), _parse_keys(tags), tag_logic, sort, dir,
        _parse_keys(strategies)
    )
    return {"id": neighbor_id}


@app.get("/api/overview")
def api_overview(accounts: str | None = None, tags: str | None = None, tag_logic: str = "or",
                  strategies: str | None = None):
    keys = _parse_keys(accounts)
    strategy_keys = _parse_keys(strategies)
    days = db.list_days(keys, _parse_keys(tags), tag_logic, strategy_keys)

    # Startkapital: bei einer Konto-Auswahl nur deren Startkapital summieren
    # (der Magic-Key "csv" fuer nicht zugeordnete Trades hat keins), sonst
    # alle verbundenen Konten - die Kurve/der Kontostand sollen dann bei
    # diesem Basiswert starten statt bei 0.
    start_balance = compute_start_balance(keys)

    # equity_and_drawdown() sortiert die Tage und baut daraus bereits die
    # kumulierte Kurve - die wird hier uebernommen statt ein zweites Mal
    # aufgebaut. Alles Uebrige (Summen, bester/schwaechster Tag) faellt in
    # einem einzigen Durchlauf ueber dieselbe Liste mit ab.
    equity = an.equity_and_drawdown(days, start_balance)
    total_net = 0.0
    total_trades = 0
    best_day = worst_day = None
    for d in days:
        total_net += d["net_usd"]
        total_trades += d["trade_count"]
        if best_day is None or d["net_usd"] > best_day["net_usd"]:
            best_day = d
        if worst_day is None or d["net_usd"] < worst_day["net_usd"]:
            worst_day = d
    total_net = round(total_net, 2)

    trades = db.list_trades_for_analytics(keys, _parse_keys(tags), tag_logic,
                                          strategy_keys=strategy_keys)
    summary = an.trade_summary(trades)
    win_loss_ratio = round(summary["avg_win"] / summary["avg_loss"], 2) if summary["avg_loss"] else None
    return {
        "days": days,
        "curve": equity["curve"],
        "total_net": total_net,
        "total_trades": total_trades,
        "trading_days": len(days),
        "best_day": best_day,
        "worst_day": worst_day,
        "win_rate": summary["win_rate"],
        "profit_factor": summary["profit_factor"],
        "win_days_pct": equity["win_days_pct"],
        "win_loss_ratio": win_loss_ratio,
        "avg_win": summary["avg_win"],
        "avg_loss": summary["avg_loss"],
        "expectancy": summary["expectancy"],
        "start_balance": round(start_balance, 2),
        "current_balance": round(start_balance + total_net, 2),
        "prop_limits": prop_limit_status(keys),
    }


@app.get("/api/analytics/dimensions")
def api_analytics_dimensions():
    return [{"key": k, "label": v["label"]} for k, v in an.DIMENSIONS.items()]


@app.get("/api/analytics/summary")
def api_analytics_summary(accounts: str | None = None, tags: str | None = None, tag_logic: str = "or",
                           start: str | None = None, end: str | None = None,
                           strategies: str | None = None):
    trades = db.list_trades_for_analytics(_parse_keys(accounts), _parse_keys(tags), tag_logic, start, end,
                                          _parse_keys(strategies))
    return an.trade_summary(trades)


@app.get("/api/analytics/followup")
def api_analytics_followup(accounts: str | None = None, tags: str | None = None, tag_logic: str = "or",
                            start: str | None = None, end: str | None = None,
                            strategies: str | None = None):
    trades = db.list_trades_for_analytics(_parse_keys(accounts), _parse_keys(tags), tag_logic, start, end,
                                          _parse_keys(strategies), with_followup=True)
    return an.followup_summary(trades)


@app.get("/api/analytics/equity")
def api_analytics_equity(accounts: str | None = None, tags: str | None = None, tag_logic: str = "or",
                          start: str | None = None, end: str | None = None,
                          strategies: str | None = None):
    keys = _parse_keys(accounts)
    days = db.list_days(keys, _parse_keys(tags), tag_logic, _parse_keys(strategies))
    # Tage vor dem Zeitraum fliessen in den Startwert ein, statt wegzufallen -
    # sonst begann die Kurve eines Zeitraums beim Startkapital und zeigte nicht
    # den tatsaechlichen Kontostand (der Drawdown stimmte trotzdem, er ist relativ).
    before = 0.0
    in_range = []
    for d in days:
        if start and d["day"] < start:
            before += d["net_usd"]
        elif not end or d["day"] <= end:
            in_range.append(d)
    return an.equity_and_drawdown(in_range, compute_start_balance(keys) + before)


@app.get("/api/analytics/breakdown")
def api_analytics_breakdown(dimension: str, accounts: str | None = None, tags: str | None = None,
                             tag_logic: str = "or", start: str | None = None, end: str | None = None,
                             strategies: str | None = None):
    if dimension not in an.DIMENSIONS:
        raise HTTPException(400, f"Unbekannte Dimension '{dimension}'.")
    trades = db.list_trades_for_analytics(_parse_keys(accounts), _parse_keys(tags), tag_logic, start, end,
                                          _parse_keys(strategies))
    ctx = an.build_context(trades, dimension)
    return {"dimension": dimension, "label": an.DIMENSIONS[dimension]["label"], "rows": an.breakdown(trades, dimension, ctx)}


@app.get("/api/analytics/distribution")
def api_analytics_distribution(accounts: str | None = None, tags: str | None = None, tag_logic: str = "or",
                                start: str | None = None, end: str | None = None, bins: int = 10,
                                strategies: str | None = None, metric: str = "net"):
    if metric not in ("net", "r"):
        raise HTTPException(400, "metric muss 'net' oder 'r' sein.")
    trades = db.list_trades_for_analytics(_parse_keys(accounts), _parse_keys(tags), tag_logic, start, end,
                                          _parse_keys(strategies))
    return an.pnl_distribution(trades, min(max(bins, 4), 24), metric)


@app.get("/api/week/{iso_year}/{iso_week}")
def api_week(iso_year: int, iso_week: int, accounts: str | None = None, tags: str | None = None,
              tag_logic: str = "or", strategies: str | None = None):
    try:
        date.fromisocalendar(iso_year, iso_week, 1)
    except ValueError:
        raise HTTPException(400, "Ungültige Kalenderwoche.")
    return build_week_payload(iso_year, iso_week, _parse_keys(accounts), _parse_keys(tags), tag_logic,
                              _parse_keys(strategies))


@app.get("/api/month/{year}/{month}")
def api_month(year: int, month: int, accounts: str | None = None, tags: str | None = None,
               tag_logic: str = "or", strategies: str | None = None):
    if not (1 <= month <= 12 and 1 <= year <= 9999):
        raise HTTPException(400, "Ungültiger Monat.")
    return build_month_payload(year, month, _parse_keys(accounts), _parse_keys(tags), tag_logic,
                               _parse_keys(strategies))


@app.get("/api/accounts")
def api_list_accounts():
    return db.list_accounts()


@app.get("/api/account-options")
def api_account_options():
    return db.list_account_options()


@app.get("/api/platforms")
def api_platforms():
    return [{"key": k, "name": v, "manual": k in MANUAL_PLATFORMS} for k, v in ALL_PLATFORMS.items()]


@app.post("/api/accounts")
def api_add_account(payload: AccountCreate):
    if payload.platform not in ALL_PLATFORMS:
        raise HTTPException(400, f"Unbekannte Plattform '{payload.platform}'.")
    account_id = db.add_account(
        payload.name, payload.platform, payload.login, payload.password, payload.server, payload.starting_balance,
        payload.sync_path,
    )
    return {"id": account_id}


@app.put("/api/accounts/{account_id}/starting-balance")
def api_update_starting_balance(account_id: int, payload: StartingBalanceUpdate):
    if not db.get_account(account_id):
        raise HTTPException(404, "Konto nicht gefunden.")
    db.set_starting_balance(account_id, payload.starting_balance)
    return {"ok": True}


@app.put("/api/accounts/{account_id}/connection")
def api_update_account_connection(account_id: int, payload: AccountConnectionUpdate):
    if not db.get_account(account_id):
        raise HTTPException(404, "Konto nicht gefunden.")
    db.update_account_connection(account_id, payload.login, payload.sync_path)
    return {"ok": True}


@app.put("/api/accounts/{account_id}/name")
def api_rename_account(account_id: int, payload: AccountRename):
    if not db.get_account(account_id):
        raise HTTPException(404, "Konto nicht gefunden.")
    name = payload.name.strip()
    if not name:
        raise HTTPException(400, "Name darf nicht leer sein.")
    db.rename_account(account_id, name)
    return {"ok": True}


@app.put("/api/accounts/{account_id}/limits")
def api_update_account_limits(account_id: int, payload: AccountLimitsUpdate):
    if not db.get_account(account_id):
        raise HTTPException(404, "Konto nicht gefunden.")
    changed = db.set_account_limits(account_id, payload.daily_loss_limit, payload.max_loss_limit,
                                    payload.default_sl_points)
    return {"risk_changed": changed}


@app.put("/api/accounts/{account_id}/candle-seconds")
def api_set_candle_seconds(account_id: int, payload: CandleSecondsUpdate):
    if payload.candle_seconds not in CANDLE_SECONDS:
        raise HTTPException(400, "Unzulässige Kerzengröße.")
    if not db.get_account(account_id):
        raise HTTPException(404, "Konto nicht gefunden.")
    if not _SYNC_LOCK.acquire(timeout=_SYNC_LOCK_WAIT):
        raise HTTPException(409, "Es läuft bereits ein Sync – bitte kurz warten und erneut versuchen.")
    try:
        db.set_candle_seconds(account_id, payload.candle_seconds)
        return {"followups": _update_followups(db.get_account(account_id))}
    finally:
        _SYNC_LOCK.release()


@app.put("/api/accounts/{account_id}/day-sl/{day}")
def api_set_day_sl(account_id: int, day: str, payload: DaySlUpdate):
    _check_day(day)
    if not db.get_account(account_id):
        raise HTTPException(404, "Konto nicht gefunden.")
    return {"risk_changed": db.set_day_sl(account_id, day, payload.sl_points)}


@app.post("/api/trades/reassign")
def api_reassign_trades(payload: ReassignTrades):
    if not db.get_account(payload.account_id):
        raise HTTPException(404, "Konto nicht gefunden.")
    updated = db.reassign_unassigned_trades(payload.account_id, payload.source)
    return {"updated": updated}


@app.delete("/api/accounts/{account_id}")
def api_delete_account(account_id: int):
    db.delete_account(account_id)
    return {"ok": True}


class SyncBusy(Exception):
    pass


# Das MetaTrader5-Paket haelt eine einzige globale Terminal-Verbindung und ist
# nicht threadsicher. Seit der Start-Sync im Hintergrund laeuft (siehe
# _startup_tasks), koennte ein Klick auf "Jetzt synchronisieren" sonst
# gleichzeitig ein zweites initialize() absetzen.
_SYNC_LOCK = threading.Lock()
_SYNC_LOCK_WAIT = 30


def _run_account_sync(account: dict, full: bool = False) -> dict:
    if not _SYNC_LOCK.acquire(timeout=_SYNC_LOCK_WAIT):
        raise SyncBusy("Es läuft bereits ein Sync – bitte kurz warten und erneut versuchen.")
    try:
        return _run_account_sync_locked(account, full)
    finally:
        _SYNC_LOCK.release()


def _update_followups(account: dict) -> int:
    """Nachlauf ist Beiwerk: ein Fehler darin darf den Sync nie scheitern lassen."""
    try:
        return followup.update_account(account)
    except Exception:
        logger.warning("Nachlauf für '%s' fehlgeschlagen", account["name"], exc_info=True)
        return 0


def _run_account_sync_locked(account: dict, full: bool = False) -> dict:
    """Fuehrt den Sync fuer ein einzelnes Konto aus und schreibt Trades, last_sync und
    Kontostand in die DB. Gemeinsam genutzt vom manuellen Sync-Button (api_sync_account)
    und vom automatischen Start-Sync (_startup_sync_mt5_accounts) - Fehlerbehandlung ist
    bewusst Sache der jeweiligen Aufrufer (HTTPException dort, stilles Logging hier)."""
    # Bewusst naiv (tzinfo entfernt): MT5 erwartet naive Zeitstempel, und
    # last_sync wird als naives ISO-Datum gespeichert - ein aware datetime hier
    # wuerde beim naechsten Sync in fromisoformat(last_sync) - timedelta auf
    # einen Vergleich aware/naiv laufen. datetime.utcnow() lieferte genau das
    # (naives UTC), ist aber seit Python 3.12 deprecated und zur Entfernung
    # vorgemerkt - now(UTC) plus explizites Abstreifen ist der Ersatz.
    to_date = datetime.now(UTC).replace(tzinfo=None)
    if account["last_sync"] and not full:
        from_date = datetime.fromisoformat(account["last_sync"]) - timedelta(days=1)
    else:
        from_date = to_date - timedelta(days=365)

    # Abfragefenster nach oben einen Tag offen lassen: MT5-Deal-Zeiten sind
    # Broker-Zeit (FTMO: UTC+3), das MetaTrader5-Paket rechnet ein naives
    # datetime zudem ueber die lokale Zeitzone um - mit to_date als Obergrenze
    # fielen frisch geschlossene Trades der letzten Stunden aus dem Fenster und
    # tauchten erst bei einem spaeteren Sync auf. Zukuenftige Deals gibt es
    # nicht, der Puffer kostet also nichts. last_sync bleibt to_date.
    result = sync_account(account, from_date, to_date + timedelta(days=1))
    trades = result["trades"]

    inserted = db.insert_trades(trades, source=account["platform"], account_id=account["id"], skip_deleted=not full)
    risk_filled = db.apply_default_risk(account["id"])
    db.set_last_sync(account["id"], to_date.isoformat())
    if result.get("balance") is not None:
        db.set_synced_balance(account["id"], result["balance"])
    followups = _update_followups(account)
    days_touched = sorted(set(t["day"] for t in trades))
    return {"parsed": len(trades), "inserted": inserted, "skipped": len(trades) - inserted, "days": days_touched,
            "risk_filled": risk_filled, "followups": followups}


def _startup_sync_accounts():
    """Synct einmalig beim App-Start alle auto-sync-faehigen Konten, bevor run.py den
    Browser oeffnet - danach nur noch manuell per Klick auf der Konten-Seite (siehe
    CLAUDE.md). MT5-Konten sind das immer; ein NinjaTrader-Konto nur, wenn ein
    sync_path hinterlegt ist (siehe ninjatrader_adapter.py) - ohne bleibt es wie
    bisher rein manuell per CSV-Import. Ein Fehler (kein Internet, falsches Passwort,
    haengender Broker-Login, fehlende Sync-Datei) wird nur geloggt statt dem Nutzer
    angezeigt: ein Fehlerstreifen direkt beim Oeffnen der App wirkt eher wie ein Bug
    in der App als wie ein Sync-Problem, und der manuelle Sync-Button zeigt denselben
    Fehler ohnehin sofort wieder an, falls er anhaelt. Gibt die Zahl neu
    eingefuegter Trades zurueck (Frontend laedt nur dann neu)."""
    inserted = 0
    for account in db.list_accounts():
        if account["platform"] not in ("mt5", "ninjatrader"):
            continue
        if account["platform"] == "ninjatrader" and not account["sync_path"]:
            continue
        full_account = db.get_account(account["id"])  # list_accounts() liefert bewusst kein Passwort
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            inserted += pool.submit(_run_account_sync, full_account).result(timeout=STARTUP_SYNC_TIMEOUT)["inserted"]
        except concurrent.futures.TimeoutError:
            logger.warning(
                "Start-Sync '%s': nach %ss abgebrochen (haengender Broker-Login?).",
                account["name"], STARTUP_SYNC_TIMEOUT,
            )
        except Exception as e:
            logger.warning("Start-Sync '%s' fehlgeschlagen: %s", account["name"], e)
        finally:
            # wait=False: ein durch den Timeout abgebrochener Thread haengt evtl. noch in
            # einem blockierenden MT5-Aufruf - darauf warten wuerde den Start-Sync genau
            # der Situation aussetzen, vor der der Timeout eigentlich schuetzen soll.
            pool.shutdown(wait=False)
    return inserted


@app.get("/api/startup-status")
def api_startup_status():
    return STARTUP_STATE


@app.get("/api/backup")
def api_backup_status():
    return backup.status()


@app.put("/api/backup")
def api_backup_settings(payload: BackupSettingsUpdate):
    path = payload.backup_dir.strip()
    if path and not Path(path).is_absolute():
        raise HTTPException(400, "Bitte einen vollständigen Pfad angeben (z. B. D:\\Backups\\Trade-Journal).")
    db.set_app_setting("backup_dir", path)
    return backup.status()


@app.post("/api/backup/run")
def api_backup_run():
    try:
        result = backup.run_backup()
    except Exception as e:
        raise HTTPException(500, f"Backup fehlgeschlagen: {e}")
    return {**backup.status(), **result}


@app.post("/api/accounts/{account_id}/sync")
def api_sync_account(account_id: int, full: bool = False):
    account = db.get_account(account_id)
    if not account:
        raise HTTPException(404, "Konto nicht gefunden.")
    error_cls = BROKER_ERRORS.get(account["platform"], Exception)
    try:
        return _run_account_sync(account, full=full)
    except SyncBusy as e:
        raise HTTPException(409, str(e))
    except error_cls as e:
        raise HTTPException(400, str(e))


@app.post("/api/days/{day}/images")
async def api_upload_image(day: str, file: UploadFile = File(...), trade_id: int | None = Form(None)):
    _check_day(day)
    if trade_id is not None and not db.get_trade(trade_id):
        raise HTTPException(404, "Trade nicht gefunden.")
    raw = await _read_upload(file, MAX_IMAGE_BYTES)
    name_hint = f"{day}_trade{trade_id}" if trade_id is not None else f"{day}_tag"
    # WebP-Kodierung grosser Screenshots dauert spuerbar - im Threadpool, damit
    # der Event-Loop solange weiter andere Anfragen beantwortet.
    try:
        filename, thumb_filename = await run_in_threadpool(save_image, raw, name_hint)
    except Exception:
        raise HTTPException(400, "Datei konnte nicht als Bild verarbeitet werden.")
    try:
        image_id = db.add_image(day, trade_id, filename, thumb_filename)
    except Exception:
        # Ohne images-Zeile verweist nichts auf die Dateien - nicht verwaist liegen lassen
        delete_image_files(filename, thumb_filename)
        raise
    return {"id": image_id, "filename": filename, "thumb_filename": thumb_filename, "trade_id": trade_id}


@app.delete("/api/images/{image_id}")
def api_delete_image(image_id: int):
    image = db.get_image(image_id)
    if not image:
        raise HTTPException(404, "Bild nicht gefunden.")
    if db.image_in_text(image["filename"]):
        raise HTTPException(409, "Das Bild steckt im Journaltext – lösche es dort im Text.")
    db.delete_image(image_id)
    delete_image_files(image["filename"], image["thumb_filename"])
    return {"ok": True}


@app.get("/api/tags")
def api_list_tags():
    return db.list_tags()


@app.get("/api/tag-stats")
def api_tag_stats():
    return db.tag_stats()


@app.post("/api/tags")
def api_add_tag(payload: TagCreate):
    try:
        tag_id = db.add_tag(payload.name, payload.color, payload.tag_group)
    except Exception:
        raise HTTPException(400, f"Tag '{payload.name}' existiert bereits.")
    return {"id": tag_id}


@app.put("/api/tags/{tag_id}")
def api_update_tag(tag_id: int, payload: TagCreate):
    try:
        db.update_tag(tag_id, payload.name, payload.color, payload.tag_group)
    except sqlite3.IntegrityError:
        raise HTTPException(400, f"Tag '{payload.name}' existiert bereits.")
    return {"ok": True}


@app.delete("/api/tags/{tag_id}")
def api_delete_tag(tag_id: int):
    db.delete_tag(tag_id)
    return {"ok": True}


@app.put("/api/trades/{trade_id}/tags")
def api_update_trade_tags(trade_id: int, payload: TradeTagsUpdate):
    db.set_trade_tags(trade_id, payload.tag_ids)
    return {"ok": True}


@app.post("/api/trades/bulk-tag")
def api_bulk_tag(payload: BulkTagAssign):
    db.bulk_add_tag(payload.trade_ids, payload.tag_id)
    return {"ok": True}


def _check_journal_ref(entry_type: str, ref_key: str) -> tuple[str, str]:
    """Validiert Typ und Schluessel eines Journal-Eintrags. Beim Tagestyp muss
    der Schluessel ein ISO-Datum sein - sonst landen ueber die URL beliebige
    Schluessel in der Tabelle und tauchen nie wieder in einer Ansicht auf."""
    if entry_type not in db.JOURNAL_TYPES:
        raise HTTPException(400, "Unbekannter Journal-Typ.")
    if entry_type == "day":
        _check_day(ref_key)
    elif entry_type == "trade" and not ref_key.isdigit():
        raise HTTPException(400, "Trade-Bewertung braucht eine numerische Trade-ID.")
    elif entry_type == "week" and not re.fullmatch(r"\d{4}-W\d{2}", ref_key):
        raise HTTPException(400, "Kalenderwoche braucht das Format JJJJ-Www.")
    elif entry_type in ("month", "review") and not re.fullmatch(r"\d{4}-\d{2}", ref_key):
        raise HTTPException(400, "Monat braucht das Format JJJJ-MM.")
    return entry_type, ref_key


def _check_template_default(value: str | None) -> str | None:
    if value in (None, ""):
        return None
    if value not in db.JOURNAL_TEMPLATE_DEFAULTS:
        raise HTTPException(400, "Unbekannte Seitenart für die Standardvorlage.")
    return value


def _clamp_score(value: int | None) -> int | None:
    """Bewertung/Verfassung sind 1-5 - alles andere wird als 'nicht gesetzt' gewertet."""
    if value is None:
        return None
    return value if 1 <= value <= 5 else None


@app.get("/api/journal")
def api_list_journal(type: str = "day", start: str | None = None, end: str | None = None,
                      q: str | None = None, tags: str | None = None, mode: str = "all"):
    entries, truncated = db.list_journal_entries(
        type, start, end, (q or "").strip() or None, _parse_keys(tags), mode
    )
    return {"entries": entries, "truncated": truncated}


@app.get("/api/journal/texts")
def api_journal_texts(start: str | None = None, end: str | None = None, q: str | None = None,
                      tags: str | None = None, mode: str = "all"):
    entries, truncated = db.list_diary_texts(start, end, (q or "").strip() or None, _parse_keys(tags), mode)
    return {"entries": entries, "truncated": truncated}


@app.get("/api/journal/months")
def api_journal_months():
    return {"months": db.journal_month_summary()}


@app.get("/api/journal/{entry_type}/{ref_key}")
def api_get_journal(entry_type: str, ref_key: str):
    entry_type, ref_key = _check_journal_ref(entry_type, ref_key)
    return {"entry": db.get_journal_entry(entry_type, ref_key)}


@app.put("/api/journal/{entry_type}/{ref_key}")
def api_save_journal(entry_type: str, ref_key: str, payload: JournalEntryUpdate):
    entry_type, ref_key = _check_journal_ref(entry_type, ref_key)
    entry = db.upsert_journal_entry(
        entry_type, ref_key, payload.title, payload.content_html, payload.plain_text,
        _clamp_score(payload.rating), _clamp_score(payload.mood),
        payload.followed_plan, payload.tag_ids, payload.missed_setup, payload.missed_reasons,
    )
    return {"entry": entry}


@app.delete("/api/journal/{entry_type}/{ref_key}")
def api_delete_journal(entry_type: str, ref_key: str):
    entry_type, ref_key = _check_journal_ref(entry_type, ref_key)
    db.delete_journal_entry(entry_type, ref_key)
    return {"ok": True}


@app.post("/api/journal/{entry_type}/bulk-delete")
def api_bulk_delete_journal(entry_type: str, payload: JournalBulkDelete):
    ref_keys = [k for k in payload.ref_keys if k]
    for k in ref_keys:
        _check_journal_ref(entry_type, k)
    deleted = db.bulk_delete_journal_entries(entry_type, ref_keys)
    return {"deleted": deleted}


@app.get("/api/review-chips")
def api_review_chips():
    return {"chips": db.list_review_chips()}


@app.post("/api/review-chips")
def api_add_review_chip(payload: ReviewChipCreate):
    return {"chip": db.add_review_chip(payload.name, payload.polarity)}


@app.delete("/api/review-chips/{chip_id}")
def api_archive_review_chip(chip_id: int):
    db.archive_review_chip(chip_id)
    return {"ok": True}


@app.get("/api/missed-reasons")
def api_missed_reasons():
    return {"chips": db.list_missed_reasons()}


@app.post("/api/missed-reasons")
def api_add_missed_reason(payload: MissedReasonCreate):
    return {"chip": db.add_missed_reason(payload.name)}


@app.delete("/api/missed-reasons/{reason_id}")
def api_archive_missed_reason(reason_id: int):
    db.archive_missed_reason(reason_id)
    return {"ok": True}


@app.get("/api/days/{day}/review")
def api_get_day_review(day: str):
    _, day = _check_journal_ref("day", day)
    return {"review": db.get_day_review(day)}


@app.put("/api/days/{day}/review")
def api_save_day_review(day: str, payload: DayReviewUpdate):
    _, day = _check_journal_ref("day", day)
    return {"review": db.save_day_review(
        day, payload.good_text, payload.bad_text, payload.chip_ids, payload.missed_setup,
        payload.missed_reasons, payload.missed_win, payload.missed_be, payload.missed_loss,
    )}


@app.get("/api/diary/sections")
def api_diary_sections(accounts: str | None = None, tags: str | None = None, tag_logic: str = "or",
                       strategies: str | None = None):
    return diary.build_sections(_parse_keys(accounts), _parse_keys(tags), tag_logic, _parse_keys(strategies))


@app.post("/api/diary/months")
def api_diary_add_month():
    return {"month": diary.add_month()}


@app.post("/api/diary/years")
def api_diary_add_year():
    return {"year": diary.add_year()}


def _check_month_key(month: str) -> str:
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        raise HTTPException(400, "Monat braucht das Format JJJJ-MM.")
    return month


@app.delete("/api/diary/months/{month}")
def api_diary_delete_month(month: str, dry_run: bool = False):
    return {"entries": diary.delete_months([_check_month_key(month)], dry_run)}


@app.delete("/api/diary/years/{year}")
def api_diary_delete_year(year: int, dry_run: bool = False):
    if not 1900 <= year <= 9999:
        raise HTTPException(400, "Ungültiges Jahr.")
    return {"entries": diary.delete_months([f"{year:04d}-{m:02d}" for m in range(1, 13)], dry_run)}


@app.get("/api/diary/{year}/{month}")
def api_diary_month(year: int, month: int, accounts: str | None = None, tags: str | None = None,
                    tag_logic: str = "or", strategies: str | None = None):
    if not (1 <= month <= 12 and 1900 <= year <= 9999):
        raise HTTPException(400, "Ungültiger Monat.")
    return diary.build_month(year, month, _parse_keys(accounts), _parse_keys(tags), tag_logic,
                             _parse_keys(strategies))


@app.get("/api/server-info")
def api_server_info():
    return {"pid": os.getpid(), "started_at": SERVER_STARTED_AT}


@app.post("/api/server-shutdown")
def api_server_shutdown():
    """Nur fuer run.py: ein neuer Start beendet so einen Server mit altem Code,
    statt ihn stehen zu lassen. Kurz verzoegert, damit die Antwort noch rausgeht;
    SQLite schreibt je Anfrage transaktional, ein harter Ausstieg verliert nichts."""
    threading.Timer(0.5, lambda: os._exit(0)).start()
    return {"ok": True}


@app.get("/api/media/settings")
def api_media_settings():
    return {"dirs": media.get_dirs()}


@app.put("/api/media/settings")
def api_media_settings_update(payload: MediaDirsUpdate):
    try:
        return {"dirs": media.set_dirs(payload.dirs)}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/media")
def api_media_list(entry_type: str | None = None, ref_key: str | None = None, unassigned: bool = False):
    """Dateien einer Seite (entry_type + ref_key), alle unzugeordneten oder alle."""
    if unassigned:
        return {"files": [media.public(f) for f in media.files() if not f["target"]]}
    if entry_type and ref_key:
        return {"files": media.for_refs({(entry_type, ref_key)})}
    return {"files": [media.public(f) for f in media.files()]}


@app.post("/api/media/rescan")
def api_media_rescan():
    media.invalidate()
    return {"count": len(media.files())}


def _media_or_404(file_id: str) -> dict:
    f = media.get(file_id)
    if not f:
        raise HTTPException(404, "Datei nicht gefunden.")
    return f


@app.get("/api/media/{file_id}/file")
def api_media_file(file_id: str):
    # Nur lesend ausgeliefert, mit Range-Unterstuetzung (Spulen im Video).
    f = _media_or_404(file_id)
    return FileResponse(f["path"], media_type=media.MIME.get(f["ext"], "application/octet-stream"),
                        content_disposition_type="inline", filename=f["name"])


@app.get("/api/media/transcribe-status")
def api_media_transcribe_status():
    return media.transcribe_status()


@app.post("/api/media/transcribe-missing")
def api_media_transcribe_missing():
    try:
        return {"queued": media.queue_transcripts(None), **media.transcribe_status()}
    except RuntimeError as e:
        raise HTTPException(400, str(e))


@app.get("/api/media/{file_id}/transcript")
def api_media_transcript(file_id: str):
    return {"lines": media.read_transcript(_media_or_404(file_id))}


@app.post("/api/media/{file_id}/transcribe")
def api_media_transcribe(file_id: str):
    _media_or_404(file_id)
    try:
        return {"queued": media.queue_transcripts([file_id]), **media.transcribe_status()}
    except RuntimeError as e:
        raise HTTPException(400, str(e))


@app.post("/api/media/{file_id}/open")
def api_media_open(file_id: str, reveal: bool = False):
    media.open_external(_media_or_404(file_id), reveal)
    return {"ok": True}


@app.put("/api/media/{file_id}/link")
def api_media_link(file_id: str, payload: MediaLinkUpdate):
    f = _media_or_404(file_id)
    if payload.entry_type is None or payload.entry_type == "none":
        db.set_media_link(f["path"], payload.entry_type, None)
    else:
        entry_type, ref_key = _check_journal_ref(payload.entry_type, payload.ref_key or "")
        db.set_media_link(f["path"], entry_type, ref_key)
    return {"file": media.public(media.get(file_id))}


@app.get("/api/onenote/structure")
def api_onenote_structure():
    try:
        return onenote_import.structure()
    except Exception as e:
        raise HTTPException(400, str(e))


@app.post("/api/onenote/import")
def api_onenote_import(payload: OneNoteImportRequest):
    if not onenote_import.start_import(payload.groups):
        raise HTTPException(409, "Der Import läuft bereits.")
    return onenote_import.status()


@app.get("/api/onenote/status")
def api_onenote_status():
    return onenote_import.status()


@app.get("/api/journal-templates")
def api_list_journal_templates():
    return db.list_journal_templates()


@app.post("/api/journal-templates")
def api_add_journal_template(payload: JournalTemplateUpdate):
    name = payload.name.strip()
    if not name:
        raise HTTPException(400, "Name darf nicht leer sein.")
    return {"id": db.add_journal_template(name, payload.content_html, payload.position,
                                          _check_template_default(payload.default_for))}


@app.put("/api/journal-templates/{template_id}")
def api_update_journal_template(template_id: int, payload: JournalTemplateUpdate):
    name = payload.name.strip()
    if not name:
        raise HTTPException(400, "Name darf nicht leer sein.")
    db.update_journal_template(template_id, name, payload.content_html, payload.position,
                               _check_template_default(payload.default_for))
    return {"ok": True}


@app.delete("/api/journal-templates/{template_id}")
def api_delete_journal_template(template_id: int):
    db.delete_journal_template(template_id)
    return {"ok": True}


@app.get("/api/notebooks")
def api_list_notebooks():
    return {"nodes": db.list_notebook_nodes()}


@app.get("/api/notebooks/search")
def api_search_notebooks(q: str = ""):
    query = q.strip()
    if not query:
        return {"notes": []}
    return {"notes": db.search_notebook_notes(query)}


@app.get("/api/notebooks/{node_id}")
def api_get_notebook(node_id: int):
    node = db.get_notebook_node(node_id)
    if not node:
        raise HTTPException(404, "Notiz/Ordner nicht gefunden.")
    return {"node": node}


@app.post("/api/notebooks")
def api_create_notebook(payload: NotebookNodeCreate):
    name = payload.name.strip()
    if not name:
        raise HTTPException(400, "Name darf nicht leer sein.")
    if payload.node_type not in ("folder", "note"):
        raise HTTPException(400, "node_type muss 'folder' oder 'note' sein.")
    if payload.parent_id is not None:
        parent = db.get_notebook_node(payload.parent_id)
        if not parent:
            raise HTTPException(404, "Übergeordneter Ordner nicht gefunden.")
        if parent["node_type"] != "folder":
            raise HTTPException(400, "Nur Ordner können weitere Einträge enthalten.")
    return {"node": db.create_notebook_node(payload.parent_id, payload.node_type, name)}


@app.put("/api/notebooks/{node_id}")
def api_update_notebook(node_id: int, payload: NotebookNodeUpdate):
    if not db.get_notebook_node(node_id):
        raise HTTPException(404, "Notiz/Ordner nicht gefunden.")
    name = payload.name.strip() if payload.name is not None else None
    if name == "":
        raise HTTPException(400, "Name darf nicht leer sein.")
    color = payload.color
    if color and not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        raise HTTPException(400, "Farbe muss als #RRGGBB angegeben werden.")
    node = db.update_notebook_node(node_id, name, payload.content_html, payload.plain_text, color)
    return {"node": node}


@app.post("/api/notebooks/{node_id}/move")
def api_move_notebook(node_id: int, payload: NotebookNodeMove):
    if not db.get_notebook_node(node_id):
        raise HTTPException(404, "Notiz/Ordner nicht gefunden.")
    if payload.parent_id is not None:
        parent = db.get_notebook_node(payload.parent_id)
        if not parent:
            raise HTTPException(404, "Übergeordneter Ordner nicht gefunden.")
        if parent["node_type"] != "folder":
            raise HTTPException(400, "Nur Ordner können weitere Einträge enthalten.")
    try:
        node = db.move_notebook_node(node_id, payload.parent_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"node": node}


@app.delete("/api/notebooks/{node_id}")
def api_delete_notebook(node_id: int):
    _, orphan_files = db.delete_notebook_node(node_id)
    for filename in orphan_files:
        delete_image_files(filename, thumb_name_for(filename))
    return {"ok": True}


@app.post("/api/notebooks/{node_id}/images")
async def api_upload_notebook_image(node_id: int, file: UploadFile = File(...)):
    """Bilder in Notizbuch-Notizen haengen (anders als Tages-/Trade-Bilder) an
    keinem Kalendertag - kein images-Zeilen-Eintrag noetig, das Bild lebt
    ausschliesslich als <img>-Tag im content_html der Notiz (Quill haelt die
    Referenz), die Datei selbst liegt wie alle anderen Bilder unter IMAGES_DIR."""
    if not db.get_notebook_node(node_id):
        raise HTTPException(404, "Notiz nicht gefunden.")
    raw = await _read_upload(file, MAX_IMAGE_BYTES)
    try:
        filename, thumb_filename = await run_in_threadpool(save_image, raw, f"notiz_{node_id}")
    except Exception:
        raise HTTPException(400, "Datei konnte nicht als Bild verarbeitet werden.")
    return {"filename": filename, "thumb_filename": thumb_filename}


@app.get("/api/todo-lists")
def api_list_todo_lists():
    return {"lists": db.list_todo_lists()}


@app.post("/api/todo-lists")
def api_create_todo_list(payload: TodoListCreate):
    name = payload.name.strip()
    if not name:
        raise HTTPException(400, "Name darf nicht leer sein.")
    return {"list": db.create_todo_list(name)}


@app.put("/api/todo-lists/{list_id}")
def api_update_todo_list(list_id: int, payload: TodoListUpdate):
    if not db.get_todo_list(list_id):
        raise HTTPException(404, "To-Do-Liste nicht gefunden.")
    name = payload.name.strip() if payload.name is not None else None
    if name == "":
        raise HTTPException(400, "Name darf nicht leer sein.")
    return {"list": db.update_todo_list(list_id, name, payload.visible)}


@app.delete("/api/todo-lists/{list_id}")
def api_delete_todo_list(list_id: int):
    db.delete_todo_list(list_id)
    return {"ok": True}


@app.post("/api/todo-lists/{list_id}/items")
def api_create_todo_item(list_id: int, payload: TodoItemCreate):
    if not db.get_todo_list(list_id):
        raise HTTPException(404, "To-Do-Liste nicht gefunden.")
    text = payload.text.strip()
    if not text:
        raise HTTPException(400, "Text darf nicht leer sein.")
    return {"item": db.create_todo_item(list_id, text)}


@app.put("/api/todo-items/{item_id}")
def api_update_todo_item(item_id: int, payload: TodoItemUpdate):
    text = payload.text.strip() if payload.text is not None else None
    if text == "":
        raise HTTPException(400, "Text darf nicht leer sein.")
    item = db.update_todo_item(item_id, text, payload.done)
    if not item:
        raise HTTPException(404, "Eintrag nicht gefunden.")
    return {"item": item}


@app.delete("/api/todo-items/{item_id}")
def api_delete_todo_item(item_id: int):
    db.delete_todo_item(item_id)
    return {"ok": True}


# ---------- Strategien ----------
# Eine Strategie buendelt Regeln (optional gruppiert); ein Trade hat hoechstens
# eine. Loeschen ist bewusst zweigleisig: archived=1 ueber PUT ist der
# Normalfall (Trades und Auswertung bleiben), DELETE entkoppelt die Trades und
# wirft Regeln samt Bewertungen weg.

def _require_strategy(strategy_id: int) -> dict:
    strategy = db.get_strategy(strategy_id)
    if not strategy:
        raise HTTPException(404, "Strategie nicht gefunden.")
    return strategy


def _derive_followed_plan(strategy: dict | None, status: dict[str, int]) -> bool | None:
    """"Plan befolgt" wird am Trade nicht mehr eingegeben, sondern aus den
    Regeln abgeleitet: Ja, wenn jede beantwortete Regel auf Ja steht. None
    heisst "keine Aussage" - kein Trade ohne Strategie und keiner, bei dem noch
    keine Regel beantwortet ist, soll als "Plan gebrochen" gelten.
    Unbeantwortete Regeln zaehlen bewusst nicht als Verstoss (sie decken auch
    den Fall "Regel hier nicht anwendbar" ab, siehe SCHEMA in db.py)."""
    if not strategy:
        return None
    rule_ids = {str(r["id"]) for r in strategy["ungrouped_rules"]}
    for group in strategy["groups"]:
        rule_ids.update(str(r["id"]) for r in group["rules"])
    answered = [v for rid, v in status.items() if rid in rule_ids]
    if not answered:
        return None
    return all(v == 1 for v in answered)


def _require_name(name: str) -> str:
    cleaned = name.strip()
    if not cleaned:
        raise HTTPException(400, "Name darf nicht leer sein.")
    return cleaned


@app.get("/api/strategies")
def api_list_strategies(include_archived: bool = False):
    return {"strategies": db.list_strategies(include_archived)}


@app.post("/api/strategies")
def api_create_strategy(payload: StrategyCreate):
    return {"strategy": db.create_strategy(_require_name(payload.name))}


@app.get("/api/strategies/{strategy_id}")
def api_get_strategy(strategy_id: int, include_archived: bool = False):
    """Liefert Strategie, Regelbaum, Kopfzahlen und Regel-Statistik in einer
    Antwort - die Strategie-Seite braucht ohnehin alles zusammen."""
    _require_strategy(strategy_id)
    return {
        "strategy": db.get_strategy_tree(strategy_id, include_archived),
        "summary": db.strategy_summary(strategy_id),
        "rule_stats": db.strategy_rule_stats(strategy_id, include_archived=True),
    }


@app.put("/api/strategies/{strategy_id}")
def api_update_strategy(strategy_id: int, payload: StrategyUpdate):
    _require_strategy(strategy_id)
    name = _require_name(payload.name) if payload.name is not None else None
    return {"strategy": db.update_strategy(strategy_id, name, payload.archived, payload.is_default)}


@app.delete("/api/strategies/{strategy_id}")
def api_delete_strategy(strategy_id: int):
    _require_strategy(strategy_id)
    db.delete_strategy(strategy_id)
    return {"ok": True}


@app.post("/api/strategies/order")
def api_set_strategy_order(payload: OrderUpdate):
    db.set_strategy_order(payload.order)
    return {"ok": True}


@app.post("/api/strategies/{strategy_id}/groups")
def api_create_rule_group(strategy_id: int, payload: RuleGroupCreate):
    _require_strategy(strategy_id)
    return {"group": db.create_rule_group(strategy_id, _require_name(payload.name))}


@app.put("/api/rule-groups/{group_id}")
def api_rename_rule_group(group_id: int, payload: RuleGroupCreate):
    if not db.get_rule_group(group_id):
        raise HTTPException(404, "Gruppe nicht gefunden.")
    db.rename_rule_group(group_id, _require_name(payload.name))
    return {"ok": True}


@app.delete("/api/rule-groups/{group_id}")
def api_delete_rule_group(group_id: int):
    if not db.get_rule_group(group_id):
        raise HTTPException(404, "Gruppe nicht gefunden.")
    db.delete_rule_group(group_id)   # Regeln bleiben, siehe db.delete_rule_group
    return {"ok": True}


@app.post("/api/strategies/{strategy_id}/groups/order")
def api_set_rule_group_order(strategy_id: int, payload: OrderUpdate):
    _require_strategy(strategy_id)
    db.set_rule_group_order(strategy_id, payload.order)
    return {"ok": True}


@app.post("/api/strategies/{strategy_id}/rules")
def api_create_rule(strategy_id: int, payload: RuleCreate):
    _require_strategy(strategy_id)
    if payload.group_id is not None:
        group = db.get_rule_group(payload.group_id)
        if not group or group["strategy_id"] != strategy_id:
            raise HTTPException(400, "Gruppe gehoert nicht zu dieser Strategie.")
    return {"rule": db.create_rule(strategy_id, _require_name(payload.text), payload.group_id)}


@app.put("/api/rules/{rule_id}")
def api_update_rule(rule_id: int, payload: RuleUpdate):
    rule = db.get_rule(rule_id)
    if not rule:
        raise HTTPException(404, "Regel nicht gefunden.")
    if payload.group_id is not None:
        group = db.get_rule_group(payload.group_id)
        if not group or group["strategy_id"] != rule["strategy_id"]:
            raise HTTPException(400, "Gruppe gehoert nicht zu dieser Strategie.")
    text = _require_name(payload.text) if payload.text is not None else None
    return {"rule": db.update_rule(rule_id, text, payload.group_id, payload.clear_group, payload.archived)}


@app.post("/api/rules/{rule_id}/replace")
def api_replace_rule(rule_id: int, payload: RuleReplace):
    if not db.get_rule(rule_id):
        raise HTTPException(404, "Regel nicht gefunden.")
    return {"rule": db.replace_rule(rule_id, _require_name(payload.text))}


@app.delete("/api/rules/{rule_id}")
def api_delete_rule(rule_id: int):
    if not db.get_rule(rule_id):
        raise HTTPException(404, "Regel nicht gefunden.")
    db.delete_rule(rule_id)
    return {"ok": True}


@app.post("/api/strategies/{strategy_id}/rules/order")
def api_set_rule_order(strategy_id: int, payload: OrderUpdate):
    _require_strategy(strategy_id)
    db.set_rule_order(strategy_id, payload.order)
    return {"ok": True}


# ---------- Strategie am Trade ----------

@app.put("/api/trades/{trade_id}/strategy")
def api_set_trade_strategy(trade_id: int, payload: TradeStrategyUpdate):
    if not db.get_trade(trade_id):
        raise HTTPException(404, "Trade nicht gefunden.")
    if payload.strategy_id is not None:
        _require_strategy(payload.strategy_id)
    db.set_trade_strategy(trade_id, payload.strategy_id)
    return {"ok": True}


@app.get("/api/trades/{trade_id}/rule-status")
def api_get_trade_rule_status(trade_id: int):
    trade = db.get_trade(trade_id)
    if not trade:
        raise HTTPException(404, "Trade nicht gefunden.")
    status = db.get_trade_rule_status(trade_id)
    strategy = db.get_strategy_tree(trade["strategy_id"]) if trade["strategy_id"] else None
    return {"strategy": strategy, "status": status, "followed_plan": _derive_followed_plan(strategy, status)}


@app.put("/api/trades/{trade_id}/rule-status")
def api_set_trade_rule_status(trade_id: int, payload: TradeRuleStatusUpdate):
    trade = db.get_trade(trade_id)
    if not trade:
        raise HTTPException(404, "Trade nicht gefunden.")
    rule = db.get_rule(payload.rule_id)
    if not rule:
        raise HTTPException(404, "Regel nicht gefunden.")
    if rule["strategy_id"] != trade["strategy_id"]:
        raise HTTPException(400, "Regel gehoert nicht zur Strategie dieses Trades.")
    db.set_trade_rule_status(trade_id, payload.rule_id, payload.followed)
    status = db.get_trade_rule_status(trade_id)
    strategy = db.get_strategy_tree(trade["strategy_id"]) if trade["strategy_id"] else None
    return {"status": status, "followed_plan": _derive_followed_plan(strategy, status)}


@app.post("/api/trades/bulk-strategy")
def api_bulk_set_trade_strategy(payload: BulkStrategyAssign):
    if payload.strategy_id is not None:
        _require_strategy(payload.strategy_id)
    return {"updated": db.bulk_set_trade_strategy(payload.trade_ids, payload.strategy_id)}


@app.get("/api/news/calendar")
def api_news_calendar():
    result = news.fetch_calendar()
    fetched_at = result["fetched_at"].isoformat() if result["fetched_at"] else None
    return {"events": result["events"], "fetched_at": fetched_at}


@app.get("/api/news/history")
def api_list_news_history(start: str | None = None, end: str | None = None):
    return {"events": db.list_news_history(start, end)}


# Erster Monat, den der Verlaufs-Scraper holt (siehe Nutzer-Entscheidung: kein
# voller Import bis 2010, nur ab 2024 - kleinerer, aktuell relevanter Datensatz).
NEWS_HISTORY_START_YEAR = 2024
NEWS_HISTORY_START_MONTH = 1
_NEWS_SCRAPE_DELAY_SECONDS = 1.5
# Monatlicher automatischer Abgleich (siehe _maybe_scrape_news_history) darf
# den Start nicht ewig blockieren, falls ForexFactory mal haengt/langsam ist.
NEWS_SCRAPE_STARTUP_TIMEOUT = 90


NEWS_HISTORY_SEED_FILE = Path(__file__).resolve().parent / "news_history_seed.json"


def _seed_news_history_from_bundle():
    """Laedt einen mit der App ausgelieferten Datenstand (siehe
    NEWS_HISTORY_SEED_FILE, erzeugt per einmaligem Export aus marked_news) in
    die Datenbank - damit ein frischer Nutzer die Termine ab
    NEWS_HISTORY_START_YEAR/MONTH sofort und offline hat, statt erst auf einen
    vollstaendigen ForexFactory-Scrape warten zu muessen (und selbst wenn das
    Scraping irgendwann durch eine Seitenaenderung ausfaellt, bleibt dieser
    Stand als Grundlage erhalten). INSERT OR IGNORE macht das bei jedem Start
    unkritisch wiederholbar, echte Netzwerk-Anfragen bleiben ausschliesslich
    _run_news_history_scrape vorbehalten.

    Nur bereits VERGANGENE Monate werden aus dem Seed geladen: fuer den
    aktuellen/zukuenftige Monate soll ausschliesslich der Live-Scrape
    (replace_news_history_month) die Wahrheit sein - sonst koennte der Seed
    bei jedem Start einen Termin wieder aufleben lassen, den eine spaetere
    Live-Korrektur (verschoben/entfernt) bereits berichtigt hat."""
    now = datetime.now(UTC)
    current_month_prefix = f"{now.year:04d}-{now.month:02d}"
    try:
        with open(NEWS_HISTORY_SEED_FILE, "r", encoding="utf-8") as f:
            events = json.load(f)
        past_events = [e for e in events if e["day"][:7] < current_month_prefix]
        inserted = db.bulk_add_news_history(past_events)
        if inserted:
            logger.info("News-Verlauf: %d Termine aus mitgeliefertem Datenstand geladen.", inserted)
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.warning("News-Verlauf-Datenstand konnte nicht geladen werden: %s", e)


def _run_news_history_scrape(force: bool = False) -> dict:
    """Holt Monat fuer Monat (ab NEWS_HISTORY_START_YEAR/MONTH bis zwoelf
    Monate ab dem LAUFENDEN Monat - ForexFactory veroeffentlicht Feiertage/
    Termine oft schon Monate im Voraus, siehe Nutzer-Beobachtung fuer
    November) High-Impact- und Feiertagstermine von ForexFactory nach. Das
    Zwoelf-Monats-Fenster wandert mit jedem Kalendermonat einen Monat weiter
    (siehe Nutzer-Vorgabe: immer ein volles Jahr Vorlauf halten, nicht nur bis
    Ende des laufenden Jahres).

    Bereits VERGANGENE Monate werden uebersprungen, wenn schon Daten
    vorliegen (force=True erzwingt trotzdem ein erneutes Holen) - die
    Termine sind abgeschlossen, an ihrer Zeit aendert sich nichts mehr.
    Der aktuelle Monat und alle zukuenftigen im Fenster werden dagegen bei
    JEDEM Lauf komplett ersetzt (replace_news_history_month statt nur
    ergaenzen) - ForexFactory kann Termine bis zu ihrem Eintreten noch
    verschieben, entfernen oder neue hinzufuegen, siehe Nutzer-Frage dazu.
    Ein reines INSERT OR IGNORE wuerde eine verschobene Zeit nur als
    zusaetzliche Zeile stehen lassen statt die alte zu korrigieren.

    Von zwei Stellen genutzt: dem manuellen Button (api_scrape_news_history)
    und dem automatischen monatlichen Abgleich (_maybe_scrape_news_history) -
    beide sollen exakt dieselbe Monatsspanne und Ueberspring-Logik
    verwenden."""
    now = datetime.now(UTC)
    y, m = NEWS_HISTORY_START_YEAR, NEWS_HISTORY_START_MONTH
    end_total = now.year * 12 + (now.month - 1) + 12
    end_year, end_month = divmod(end_total, 12)
    end_month += 1
    inserted_total = 0
    months_scraped: list[str] = []
    months_failed: list[str] = []
    while (y, m) <= (end_year, end_month):
        is_past_month = (y, m) < (now.year, now.month)
        if not is_past_month or force or not db.has_news_history_month(y, m):
            try:
                events = news.scrape_month(y, m)
                if is_past_month:
                    inserted_total += db.bulk_add_news_history(events)
                else:
                    inserted_total += db.replace_news_history_month(y, m, events)
                months_scraped.append(f"{y:04d}-{m:02d}")
            except Exception as e:
                logger.warning("News-Verlauf %04d-%02d fehlgeschlagen: %s", y, m, e)
                months_failed.append(f"{y:04d}-{m:02d}")
            time.sleep(_NEWS_SCRAPE_DELAY_SECONDS)
        m += 1
        if m > 12:
            m = 1
            y += 1
    return {"inserted": inserted_total, "months_scraped": months_scraped, "months_failed": months_failed}


@app.post("/api/news/history/scrape")
def api_scrape_news_history(force: bool = False):
    """Laeuft synchron im Request - bei einem Erstimport ueber mehrere Jahre
    kann das eine Weile dauern, siehe Pause zwischen den Monats-Anfragen
    (kein offizielles API, siehe news.py). Fuer den laufenden Betrieb reicht
    der automatische monatliche Abgleich beim Start (siehe
    _maybe_scrape_news_history) - dieser Button ist der manuelle Fallback/
    Sofort-Anstoss."""
    return _run_news_history_scrape(force)


def _maybe_scrape_news_history():
    """Einmal pro Kalendermonat automatisch beim App-Start angestossen (siehe
    lifespan) - merkt sich den zuletzt abgeglichenen Monat in app_settings,
    damit nicht jeder Neustart innerhalb desselben Monats erneut alle Monate
    durchgeht. Fehler werden nur geloggt, nie dem Nutzer angezeigt (analog zu
    _startup_sync_accounts) - der manuelle Button bleibt der sichtbare
    Fallback, falls das mal schiefgeht."""
    now = datetime.now(UTC)
    current_ym = f"{now.year:04d}-{now.month:02d}"
    if db.get_app_setting("news_history_last_scrape_month") == current_ym:
        return
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        pool.submit(_run_news_history_scrape, False).result(timeout=NEWS_SCRAPE_STARTUP_TIMEOUT)
        db.set_app_setting("news_history_last_scrape_month", current_ym)
    except concurrent.futures.TimeoutError:
        logger.warning("Automatischer News-Verlauf-Abgleich nach %ss abgebrochen.", NEWS_SCRAPE_STARTUP_TIMEOUT)
    except Exception as e:
        logger.warning("Automatischer News-Verlauf-Abgleich fehlgeschlagen: %s", e)
    finally:
        pool.shutdown(wait=False)


# ---------- Nasdaq-100-Gewichtung (Top 10) ----------

WEIGHTS_SYNC_INTERVAL = timedelta(days=7)


def _tracked_companies() -> dict[str, str]:
    """Aktuell verfolgte Firmen (Ticker -> Name), Stand des letzten
    Gewichtungs-Abgleichs (siehe _maybe_sync_weights) - leer, bevor der erste
    Abgleich gelaufen ist (kurz nach dem allerersten Start)."""
    top10 = json.loads(db.get_app_setting("nasdaq100_top10") or "[]")
    return {c["ticker"]: c["name"] for c in top10}


def _sync_weights_now() -> dict:
    """Fragt die aktuelle Nasdaq-100-Gewichtung ab (ueber die QQQ-Holdings,
    siehe weights.py) und speichert die Top 10 dauerhaft. Firmen, die neu in
    die Top 10 aufgestiegen sind, werden separat gemerkt (nasdaq100_new_
    tickers), damit die Einstellungen sie einmalig als "NEU" markieren
    koennen - der naechste Abgleich ueberschreibt diese Markierung wieder."""
    result = weights.fetch_top10()
    previous_tickers = {c["ticker"] for c in json.loads(db.get_app_setting("nasdaq100_top10") or "[]")}
    current_tickers = {c["ticker"] for c in result["companies"]}
    new_tickers = sorted(current_tickers - previous_tickers)
    db.set_app_setting("nasdaq100_top10", json.dumps(result["companies"]))
    db.set_app_setting("nasdaq100_new_tickers", json.dumps(new_tickers))
    db.set_app_setting("nasdaq100_last_sync", datetime.now(UTC).isoformat())
    db.set_app_setting("nasdaq100_effective_date", result.get("effective_date") or "")
    return result


def _maybe_sync_weights():
    """Einmal woechentlich automatisch (siehe lifespan/_weights_sync_loop) -
    Indexgewichte schwanken nicht taeglich stark, ein woechentlicher Abgleich
    reicht (Nutzer-Entscheidung). Fehler werden nur geloggt, der zuletzt
    bekannte Stand bleibt einfach stehen, analog zu _maybe_scrape_news_history."""
    last_sync = db.get_app_setting("nasdaq100_last_sync")
    if last_sync:
        try:
            if datetime.now(UTC) - datetime.fromisoformat(last_sync) < WEIGHTS_SYNC_INTERVAL:
                return
        except ValueError:
            pass
    try:
        _sync_weights_now()
    except Exception as e:
        logger.warning("Nasdaq-100-Gewichtungsabgleich fehlgeschlagen: %s", e)
        return
    # Neu aufgenommene Firmen sofort nach einem Termin durchsuchen, statt auf
    # den naechsten 6-Stunden-Takt von _maybe_scan_earnings zu warten.
    new_tickers = set(json.loads(db.get_app_setting("nasdaq100_new_tickers") or "[]"))
    if new_tickers:
        _maybe_scan_earnings(force_symbols=new_tickers)


# ---------- Earnings-Ticker ----------


def _maybe_scan_earnings(force_symbols: set[str] | None = None):
    """Einmal pro Kalendertag automatisch beim App-Start angestossen (siehe
    lifespan) - und dabei auch nur fuer Symbole, deren zuletzt bekannter
    Termin fehlt oder schon verstrichen ist (siehe earnings.scan_upcoming).
    `force_symbols` scannt zusaetzliche Symbole auch dann, wenn der heutige
    Tages-Scan schon als erledigt markiert ist - genutzt von
    _maybe_sync_weights() fuer frisch aufgenommene Firmen, die nicht auf den
    naechsten reguraeren Lauf warten sollen.

    Laeuft bewusst in einem eigenen, nicht abgewarteten Thread statt wie
    _maybe_scrape_news_history mit Timeout im Start-Request zu warten: ein
    Scan kann bei realistischer Nasdaq-Antwortzeit auch mit paralleler
    Abfrage (siehe earnings._BATCH_SIZE) eine Weile dauern, und der App-Start
    soll darauf nicht warten muessen. Der Ticker zeigt bis dahin die
    betroffenen Firmen einfach ohne Termin an. Fehler werden nur geloggt, nie
    dem Nutzer angezeigt, analog zu _maybe_scrape_news_history."""
    today_iso = date.today().isoformat()
    tracked = _tracked_companies()
    if db.get_app_setting("earnings_last_scan_date") == today_iso and not force_symbols:
        return
    stored: dict = json.loads(db.get_app_setting("earnings_next_dates") or "{}")
    pending = {
        sym for sym in tracked
        if not stored.get(sym) or stored[sym]["date"] < today_iso
    }
    if force_symbols:
        pending |= {sym for sym in force_symbols if sym in tracked}
    if not pending:
        db.set_app_setting("earnings_last_scan_date", today_iso)
        return

    def _run():
        found: dict = {}
        try:
            earnings.scan_upcoming(pending, found)
        except Exception as e:
            logger.warning("Earnings-Scan fehlgeschlagen: %s", e)
        if found:
            current = json.loads(db.get_app_setting("earnings_next_dates") or "{}")
            current.update(found)
            db.set_app_setting("earnings_next_dates", json.dumps(current))
        missing = pending - set(found)
        if missing:
            logger.warning("Earnings-Scan unvollstaendig: %s ohne Termin im Suchfenster gefunden.", ", ".join(sorted(missing)))
        else:
            db.set_app_setting("earnings_last_scan_date", today_iso)

    threading.Thread(target=_run, name="earnings-scan", daemon=True).start()


@app.get("/api/earnings/upcoming")
def api_earnings_upcoming():
    """Alle aktuell verfolgten Firmen (Top 10 nach Gewichtung) - auch ohne
    bekannten Termin, dann mit date=None (siehe Nutzer-Entscheidung: sichtbar
    bleiben statt zu verschwinden). Welche davon der Nutzer im Ticker sehen
    will, filtert das Frontend anhand der lokal gespeicherten Abwahl."""
    stored: dict = json.loads(db.get_app_setting("earnings_next_dates") or "{}")
    today_iso = date.today().isoformat()
    items = []
    for symbol, name in _tracked_companies().items():
        entry = stored.get(symbol)
        has_date = bool(entry) and entry["date"] >= today_iso
        items.append({
            "symbol": symbol,
            "name": name,
            "date": entry["date"] if has_date else None,
            "time": (entry.get("time") or "") if has_date else "",
        })
    items.sort(key=lambda i: (i["date"] is None, i["date"] or ""))
    return {"items": items}


@app.get("/api/earnings/companies")
def api_earnings_companies():
    """Fuer die Einstellungen: die aktuellen Top 10 nach Nasdaq-100-Gewichtung
    inkl. Rang und "neu seit letztem Abgleich"-Markierung. Welche Firmen der
    Nutzer davon abgewaehlt hat, ist reine Client-Praeferenz (localStorage,
    analog zu anderen Anzeige-Einstellungen) und steht nicht hier."""
    top10 = json.loads(db.get_app_setting("nasdaq100_top10") or "[]")
    new_tickers = set(json.loads(db.get_app_setting("nasdaq100_new_tickers") or "[]"))
    return {
        "companies": [
            {**c, "rank": i + 1, "is_new": c["ticker"] in new_tickers}
            for i, c in enumerate(top10)
        ],
        "last_sync": db.get_app_setting("nasdaq100_last_sync"),
        "effective_date": db.get_app_setting("nasdaq100_effective_date") or None,
    }


@app.post("/api/earnings/companies/resync")
def api_earnings_companies_resync():
    try:
        _sync_weights_now()
    except Exception as e:
        raise HTTPException(502, f"Gewichtungsabgleich fehlgeschlagen: {e}")
    new_tickers = set(json.loads(db.get_app_setting("nasdaq100_new_tickers") or "[]"))
    _maybe_scan_earnings(force_symbols=new_tickers if new_tickers else None)
    return api_earnings_companies()


app.mount("/media", StaticFiles(directory=str(IMAGES_DIR)), name="media")
app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
