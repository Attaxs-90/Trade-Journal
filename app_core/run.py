import json
import logging.handlers
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

import uvicorn

from app.config import DATA_DIR

HOST = "127.0.0.1"
PORT = 8420
URL = f"http://{HOST}:{PORT}"

LOG_PATH = DATA_DIR / "server.log"


def _setup_logging():
    # Rotierendes File-Log statt unbegrenzt wachsender Konsolen-Umleitung -
    # data/server.log liegt im Nutzerdaten-Verzeichnis (Laufzeitdaten, kein Code-Artefakt).
    # log_config=None bei uvicorn.run() verhindert, dass uvicorn diese Handler
    # beim Start per dictConfig() wieder entfernt.
    file_handler = logging.handlers.RotatingFileHandler(
        LOG_PATH, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    file_handler.setFormatter(formatter)
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    # Handler nur am Parent-Logger "uvicorn" anhaengen - "uvicorn.error" und
    # "uvicorn.access" sind Kindlogger und propagieren dorthin von selbst.
    # Handler zusaetzlich an den Kindern haette jede Zeile doppelt geloggt.
    root = logging.getLogger("uvicorn")
    root.addHandler(file_handler)
    root.addHandler(console_handler)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logging.getLogger(name).setLevel(logging.INFO)


def _already_running() -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((HOST, PORT)) == 0


def _open_browser():
    webbrowser.open(URL)


def _wait_and_open_browser():
    # Poll auf denselben Verbindungstest statt eines festen Timers: der Browser
    # oeffnet, sobald der Server Anfragen annimmt. Der Start-Sync laeuft danach
    # im Hintergrund weiter (siehe app.main._startup_tasks), das Frontend
    # aktualisiert sich selbst, sobald er fertig ist.
    while not _already_running():
        time.sleep(0.3)
    _open_browser()


def _code_mtime() -> float:
    """Neuester Stand des Server-Codes (nur .py - static/ liefert der Server
    ohnehin bei jedem Laden frisch aus)."""
    app_dir = Path(__file__).resolve().parent / "app"
    return max(p.stat().st_mtime for p in app_dir.rglob("*.py"))


def _running_server_is_current() -> bool:
    try:
        with urllib.request.urlopen(f"{URL}/api/server-info", timeout=3) as r:
            info = json.load(r)
    except Exception:
        return False  # alter Server ohne diesen Endpunkt -> veraltet
    return info.get("started_at", 0) >= _code_mtime()


def _port_owner_pid() -> int | None:
    out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, errors="replace").stdout
    for line in out.splitlines():
        parts = line.split()
        # Zustand ist lokalisiert ("LISTENING"/"ABHOEREN") - am Gegenueber 0.0.0.0:0 erkennbar
        if len(parts) >= 5 and parts[1] == f"{HOST}:{PORT}" and parts[2] == "0.0.0.0:0":
            return int(parts[-1])
    return None


def _stop_running_server():
    """Beendet einen laufenden Server mit veraltetem Code: erst hoeflich ueber
    den eigenen Endpunkt, sonst gezielt den Prozess auf dem Port - aber nur,
    wenn es wirklich dieses run.py ist (nie pauschal python.exe)."""
    try:
        req = urllib.request.Request(f"{URL}/api/server-shutdown", method="POST")
        urllib.request.urlopen(req, timeout=3).close()
    except Exception:
        pid = _port_owner_pid()
        if pid:
            cmd = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"],
                capture_output=True, text=True, errors="replace",
            ).stdout
            if "run.py" in cmd:
                subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
    for _ in range(40):
        if not _already_running():
            return True
        time.sleep(0.25)
    return False


if __name__ == "__main__":
    if _already_running():
        if _running_server_is_current():
            print(f"Trade Journal laeuft bereits unter {URL} - oeffne Browser.")
            _open_browser()
            sys.exit(0)
        # Laeuft noch mit altem Code (z. B. Fenster vom letzten Start offen
        # geblieben) - sonst saehe der Nutzer nach einem Update die neuen
        # Funktionen nicht und bekaeme "Not Found" fuer neue Endpunkte.
        print("Trade Journal laeuft noch mit altem Stand - starte neu ...")
        if not _stop_running_server():
            print(f"Der laufende Server liess sich nicht beenden. Bitte sein Fenster schliessen und neu starten.")
            sys.exit(1)

    _setup_logging()
    threading.Thread(target=_wait_and_open_browser, daemon=True).start()
    uvicorn.run("app.main:app", host=HOST, port=PORT, reload=False, log_config=None)
