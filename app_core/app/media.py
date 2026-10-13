"""Aufzeichnungen und Begleitdateien (Videos, Reports, Exporte) aus Ordnern des
Nutzers den Tagebuch-Seiten zuordnen.

Die Ordner werden AUSSCHLIESSLICH gelesen (os.walk, stat, Datei zum Abspielen
oeffnen) - nie verschoben, umbenannt oder geschrieben. Die Zuordnung lebt
deshalb nicht in den Dateien, sondern wird bei jedem Scan aus Datei- und
Ordnernamen abgeleitet; nur manuelle Korrekturen stehen in media_links (DB).

Erkennung (erste passende Regel gewinnt):
- Dateiname beginnt mit Datum ("2026-09-22 -0,25 Punkte.mkv", "03.09.2024 ...")
- ein Ordner auf dem Weg nach oben beginnt mit Datum ("03.09.2024 -9R ...")
- "KW 9" im Datei- oder Ordnernamen + Jahr aus dem Pfad -> Woche
- Monatsname als Dateiname ("Februar.mp4") oder Monatsordner ("03 - März ...")
  + Jahr aus dem Pfad -> Monat
Ohne Treffer bleibt eine Datei unzugeordnet (manuell in den Einstellungen)."""
import hashlib
import json
import os
import re
import subprocess
import threading
import time
from datetime import date
from pathlib import Path

from . import db, transcribe

MEDIA_DIRS_KEY = "media_dirs"
SCAN_TTL_SECONDS = 30

VIDEO_EXT = {".mkv", ".mp4", ".webm", ".mov", ".m4v", ".avi"}
KINDS = {
    ".pdf": "pdf", ".png": "image", ".jpg": "image", ".jpeg": "image", ".webp": "image", ".gif": "image",
    ".xlsx": "sheet", ".xls": "sheet", ".csv": "sheet", ".html": "html", ".htm": "html",
    ".pptx": "slides", ".docx": "doc", ".txt": "text",
}
SKIP_EXT = {".lnk", ".ini", ".db", ".tmp"}
MIME = {
    # Matroska mit AV1/VP9/Opus spielt Chromium ueber seinen WebM-Demuxer ab -
    # "video/x-matroska" lehnt <video> dagegen teils sofort ab.
    ".mkv": "video/webm", ".webm": "video/webm", ".mp4": "video/mp4", ".m4v": "video/mp4",
    ".mov": "video/quicktime", ".avi": "video/x-msvideo",
    ".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif", ".html": "text/html", ".htm": "text/html",
    ".csv": "text/plain; charset=utf-8", ".txt": "text/plain; charset=utf-8",
}

MONTHS = {
    "januar": 1, "jänner": 1, "februar": 2, "märz": 3, "maerz": 3, "april": 4, "mai": 5, "juni": 6,
    "juli": 7, "august": 8, "september": 9, "oktober": 10, "november": 11, "dezember": 12,
}
RE_ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
RE_DE = re.compile(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})")
RE_KW = re.compile(r"\bKW\s*(\d{1,2})\b", re.I)
RE_YEAR = re.compile(r"^(20\d{2})$")
RE_MONTH_DIR = re.compile(r"^(?:\d{1,2}\s*-\s*)?([A-Za-zÄÖÜäöüß]+)")

_lock = threading.Lock()
_cache: dict = {"key": None, "at": 0.0, "files": []}


# ---------- Einstellungen ----------

def get_dirs() -> list[str]:
    try:
        dirs = json.loads(db.get_app_setting(MEDIA_DIRS_KEY) or "[]")
        return [d for d in dirs if isinstance(d, str) and d.strip()]
    except (ValueError, TypeError):
        return []


def set_dirs(dirs: list[str]) -> list[str]:
    clean = []
    for d in dirs:
        d = d.strip().strip('"')
        if not d:
            continue
        if not os.path.isdir(d):
            raise ValueError(f"Ordner nicht gefunden: {d}")
        clean.append(os.path.normpath(d))
    db.set_app_setting(MEDIA_DIRS_KEY, json.dumps(clean, ensure_ascii=False))
    invalidate()
    return clean


def invalidate():
    with _lock:
        _cache["key"] = None


# ---------- Erkennung ----------

def _valid_day(y: int, m: int, d: int) -> str | None:
    try:
        return str(date(y, m, d))
    except ValueError:
        return None


def _day_from_name(name: str) -> str | None:
    m = RE_ISO.match(name)
    if m:
        return _valid_day(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = RE_DE.match(name)
    if m:
        return _valid_day(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    return None


def detect(rel_parts: list[str]) -> tuple[str, str] | None:
    """(entry_type, ref_key) aus dem Pfad relativ zum Wurzelordner
    (letztes Element = Dateiname). Reine Funktion - ohne Dateizugriff testbar."""
    name = rel_parts[-1]
    stem = os.path.splitext(name)[0].strip()
    folders = rel_parts[:-1]
    day = _day_from_name(stem)
    if day:
        return "day", day
    for folder in reversed(folders):
        day = _day_from_name(folder.strip())
        if day:
            return "day", day
    year = None
    for folder in folders:
        m = RE_YEAR.match(folder.strip())
        if m:
            year = int(m.group(1))
    if year is None:
        return None
    for text in [stem] + list(reversed(folders)):
        m = RE_KW.search(text)
        if m:
            week = int(m.group(1))
            try:
                date.fromisocalendar(year, week, 1)
            except ValueError:
                continue
            return "week", f"{year:04d}-W{week:02d}"
    word = re.match(r"([A-Za-zÄÖÜäöüß]+)$", stem)
    if word and word.group(1).lower() in MONTHS:
        return "month", f"{year:04d}-{MONTHS[word.group(1).lower()]:02d}"
    for folder in reversed(folders):
        m = RE_MONTH_DIR.match(folder.strip())
        if m and m.group(1).lower() in MONTHS:
            return "month", f"{year:04d}-{MONTHS[m.group(1).lower()]:02d}"
    return None


def _file_id(path: str) -> str:
    return hashlib.sha1(path.lower().encode("utf-8")).hexdigest()[:16]


def _own_transcript(path: str) -> bool:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.readline().startswith(transcribe.TRANSCRIPT_MARK)
    except OSError:
        return False


def _scan_dirs(dirs: list[str]) -> list[dict]:
    """Ein Durchlauf je Ordner. Ein Transkript (<Video>.txt mit unserer
    Kopfzeile) wird nicht als eigene Datei gefuehrt, sondern am Video vermerkt
    (transcript = Pfad) - neben dem Video oder am Ausweichort."""
    out = []
    for root in dirs:
        root_path = Path(root)
        for dirpath, _dirnames, filenames in os.walk(root):
            names = set(filenames)
            transcripts: set[str] = set()
            for fn in filenames:
                stem, ext = os.path.splitext(fn)
                if ext.lower() in VIDEO_EXT and stem + ".txt" in names \
                        and _own_transcript(os.path.join(dirpath, stem + ".txt")):
                    transcripts.add(stem + ".txt")
            for fn in filenames:
                ext = os.path.splitext(fn)[1].lower()
                if ext in SKIP_EXT or fn.startswith("~$") or fn in transcripts or fn.endswith(".part"):
                    continue
                full = os.path.join(dirpath, fn)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                rel_parts = list(Path(full).relative_to(root_path).parts)
                kind = "video" if ext in VIDEO_EXT else KINDS.get(ext, "other")
                transcript = None
                if kind == "video":
                    stem = os.path.splitext(fn)[0]
                    if stem + ".txt" in transcripts:
                        transcript = os.path.join(dirpath, stem + ".txt")
                    else:
                        fb = transcribe.fallback_path(Path(full))
                        transcript = str(fb) if fb.exists() and _own_transcript(str(fb)) else None
                out.append(dict(
                    id=_file_id(full), path=full, root=root, name=fn,
                    folder=os.sep.join(rel_parts[:-1]), ext=ext, kind=kind,
                    size=st.st_size, mtime=int(st.st_mtime), auto=detect(rel_parts),
                    transcript=transcript,
                ))
    return out


def files() -> list[dict]:
    """Alle Dateien mit wirksamer Zuordnung (manuell vor automatisch).
    Der Ordner-Scan wird kurz zwischengespeichert - die Seitenliste fragt ihn
    bei jedem Monatswechsel ab."""
    dirs = get_dirs()
    key = tuple(dirs)
    with _lock:
        if _cache["key"] == key and time.time() - _cache["at"] < SCAN_TTL_SECONDS:
            scanned = _cache["files"]
        else:
            scanned = _scan_dirs(dirs)
            _cache.update(key=key, at=time.time(), files=scanned)
    links = db.media_links()
    result = []
    for f in scanned:
        link = links.get(f["path"])
        target = (link["entry_type"], link["ref_key"]) if link else f["auto"]
        if target and target[0] == "none":
            target = None
        result.append(dict(f, target=target, manual=link is not None))
    return result


def public(f: dict) -> dict:
    """Ohne absoluten Pfad nach aussen - der Client adressiert Dateien nur per id."""
    return dict(
        id=f["id"], name=f["name"], folder=f["folder"], ext=f["ext"], kind=f["kind"], size=f["size"],
        entry_type=f["target"][0] if f["target"] else None, ref_key=f["target"][1] if f["target"] else None,
        manual=f["manual"], has_transcript=bool(f.get("transcript")),
    )


RE_TS_LINE = re.compile(r"^\[(\d{2}):(\d{2}):(\d{2})\]\s?(.*)$")


def read_transcript(f: dict) -> list[dict]:
    """Zeilen eines Transkripts als {t: Sekunden, text} (Kopfzeilen weg)."""
    if not f.get("transcript"):
        return []
    lines = []
    with open(f["transcript"], encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            m = RE_TS_LINE.match(raw.rstrip("\n"))
            if m:
                lines.append(dict(t=int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)), text=m.group(4)))
    return lines


# ---------- Transkripte im Hintergrund erstellen ----------
# Ein einziger Arbeiter-Thread mit Warteschlange: whisper belegt die GPU, zwei
# Laeufe gleichzeitig waeren nur langsamer. Ergebnis landet neben dem Video.
_tjob_lock = threading.Lock()
_tjob: dict = {"running": False, "queue": [], "current": None, "done": 0, "failed": 0, "error": None}


def transcribe_status() -> dict:
    missing = transcribe.missing()
    with _tjob_lock:
        return dict(running=_tjob["running"], queued=len(_tjob["queue"]), current=_tjob["current"],
                    done=_tjob["done"], failed=_tjob["failed"], error=_tjob["error"],
                    available=not missing, missing=missing)


def queue_transcripts(file_ids: list[str] | None = None) -> int:
    """file_ids None = alle Videos ohne Transkript. Liefert die Zahl neu eingereihter."""
    missing = transcribe.missing()
    if missing:
        raise RuntimeError("Transkription nicht eingerichtet, es fehlt: " + "; ".join(missing))
    videos = [f for f in files() if f["kind"] == "video" and not f.get("transcript")
              and (file_ids is None or f["id"] in file_ids)]
    with _tjob_lock:
        known = {p for p, _n in _tjob["queue"]} | ({_tjob["current_path"]} if _tjob.get("current_path") else set())
        new = [(f["path"], f["name"]) for f in videos if f["path"] not in known]
        _tjob["queue"].extend(new)
        if not _tjob["running"] and _tjob["queue"]:
            _tjob.update(running=True, done=0, failed=0, error=None)
            threading.Thread(target=_tjob_worker, daemon=True, name="transcribe").start()
    return len(new)


def _tjob_worker():
    while True:
        with _tjob_lock:
            if not _tjob["queue"]:
                _tjob.update(running=False, current=None, current_path=None)
                return
            path, name = _tjob["queue"].pop(0)
            _tjob.update(current=name, current_path=path)
        try:
            transcribe.transcribe(Path(path))
            with _tjob_lock:
                _tjob["done"] += 1
        except Exception as e:  # weiter mit dem naechsten Video
            with _tjob_lock:
                _tjob["failed"] += 1
                _tjob["error"] = f"{name}: {e}"
        invalidate()


def for_refs(refs: set[tuple[str, str]]) -> list[dict]:
    return sorted((public(f) for f in files() if f["target"] in refs),
                  key=lambda x: (x["kind"] != "video", x["folder"], x["name"]))


def day_counts(start: str, end: str) -> dict[str, dict]:
    """Tag -> {videos, files} fuer die Seitenliste, ein Durchlauf."""
    out: dict[str, dict] = {}
    for f in files():
        t = f["target"]
        if t and t[0] == "day" and start <= t[1] <= end:
            c = out.setdefault(t[1], dict(videos=0, files=0))
            c["videos" if f["kind"] == "video" else "files"] += 1
    return out


def ref_counts(refs: list[tuple[str, str]]) -> dict[tuple[str, str], int]:
    wanted = set(refs)
    out: dict[tuple[str, str], int] = {}
    for f in files():
        if f["target"] in wanted:
            out[f["target"]] = out.get(f["target"], 0) + 1
    return out


def get(file_id: str) -> dict | None:
    """Nur Dateien aus dem aktuellen Scan - so kann ueber die id nie etwas
    ausserhalb der eingestellten Ordner geoeffnet werden."""
    for f in files():
        if f["id"] == file_id:
            return f
    return None


def open_external(f: dict, reveal: bool = False):
    """Im Standardprogramm oeffnen bzw. im Explorer markieren - beides nur lesend."""
    if reveal:
        subprocess.Popen(["explorer", "/select,", f["path"]])
    else:
        os.startfile(f["path"])  # noqa: S606 - lokale Desktop-App, Pfad stammt aus dem Scan
