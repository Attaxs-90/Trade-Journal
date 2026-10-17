"""Transkripte fuer Session-Videos (lokal, offline): ffmpeg holt die Tonspur,
whisper.cpp (CUDA) schreibt den gesprochenen Text mit Zeitmarken.

Ergebnis ist eine .txt neben dem Video ("<Videoname>.txt") - der Nutzer hat
dafuer ausdruecklich Schreibrecht im Videoordner gegeben, aber NUR fuer diese
Transkripte: Videos werden ausschliesslich gelesen, nichts wird verschoben,
umbenannt oder ueberschrieben. Eine vorhandene .txt wird nur ersetzt, wenn sie
von hier stammt (Kopfzeile TRANSCRIPT_MARK) und force gesetzt ist.

Aufruf zum Testen:  python -m app.transcribe "<Ordner oder Video>" [--force]"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def _whisper_dir() -> Path:
    """Erster Ort mit whisper-cli.exe. %USERPROFILE% steht mit drin, weil
    gepackte Apps (MSIX, z. B. die Claude-App) Schreibzugriffe auf AppData in
    eine private Kopie umleiten - von dort installiert sieht ein normal
    gestarteter Server den Ordner unter %LOCALAPPDATA% nicht."""
    dirs = [Path(os.environ.get(v, "")) / "whisper.cpp" for v in ("LOCALAPPDATA", "USERPROFILE")]
    return next((d for d in dirs if (d / "Release" / "whisper-cli.exe").is_file()), dirs[0])


LOCAL = _whisper_dir()
WHISPER_CLI = LOCAL / "Release" / "whisper-cli.exe"
MODEL = LOCAL / "models" / "ggml-large-v3-turbo.bin"
VAD_MODEL = LOCAL / "models" / "ggml-silero-v5.1.2.bin"
VIDEO_EXT = {".mkv", ".mp4", ".webm", ".mov", ".m4v", ".avi"}
TRANSCRIPT_MARK = "# Transkript (Trade Journal, whisper large-v3-turbo)"

# Fachbegriffe des Nutzers als Vorgabe - ohne verhoerte Whisper "Volatilitaet"
# zu "Natalitaet", "SMC" zu "SME", "Profit-Faktor" zu "Feedfaktor".
VOCAB_PROMPT = ("Trading-Session im NQ und MNQ. Begriffe: SMC, FVG, LOC, IMAN-Strategie, Orderblock, Liquidität, "
                "Pullback, Range, Trend, Long, Short, Stop-Loss, Take-Profit, Break-Even, Volatilität, "
                "Profit-Faktor, Trefferquote, FTMO, Lucid, Spread, Wick, Retest, Punkte, R.")

# Was Whisper trotz Vorgabe regelmaessig verhoert (Probelauf Oktober 2026) -
# nach der Erkennung ersetzt, ganze Woerter, Gross-/Kleinschreibung egal.
CORRECTIONS = [
    (r"\bNatalität\b", "Volatilität"), (r"\bFeedfaktor\b", "Profit-Faktor"), (r"\bErfaktquote\b", "Trefferquote"),
    (r"\bSM[BE]\b", "SMC"), (r"\bLock mich aus\b", "Log mich aus"), (r"\bHandelszage\b", "Handelstage"),
    (r"\bTop-Loss\b", "Stop-Loss"), (r"\bStopp-Loss\b", "Stop-Loss"),
]

# Typische Whisper-Halluzinationen in Stille/Musik - werden verworfen.
HALLUCINATIONS = (
    "untertitel", "copyright", "amara.org", "vielen dank fürs zuschauen", "danke fürs zuschauen",
    "swr ", "zdf", "bis zum nächsten mal", "abonniert",
)


def _ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    pkgs = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
    for p in pkgs.glob("Gyan.FFmpeg*/**/bin/ffmpeg.exe"):
        return str(p)
    raise RuntimeError("ffmpeg nicht gefunden.")


def missing() -> list[str]:
    """Was zur Transkription fehlt - leer = eingerichtet. Wird bei jedem Aufruf
    neu geprueft, damit die Meldung den konkreten Teil samt Pfad nennt statt
    pauschal "ffmpeg/whisper.cpp fehlen"."""
    out = []
    try:
        _ffmpeg()
    except RuntimeError:
        out.append("ffmpeg")
    for label, path in (("whisper-cli", WHISPER_CLI), ("Whisper-Modell", MODEL)):
        try:
            path.stat()
        except OSError as e:
            out.append(f"{label} ({path}: {e.strerror or e})")
    return out


def available() -> bool:
    return not missing()


# Ausweichort, wenn Windows das Schreiben neben dem Video verbietet
# (ueberwachter Ordnerzugriff/Ransomware-Schutz sperrt "Dokumente" fuer
# python.exe - Freigabe kann nur der Nutzer in der Windows-Sicherheit erteilen).
FALLBACK_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "transcripts"


def transcript_path(video: Path) -> Path:
    return video.with_suffix(".txt")


def fallback_path(video: Path) -> Path:
    return FALLBACK_DIR / video.parent.name / (video.stem + ".txt")


def find_transcript(video: Path) -> Path | None:
    """Vorhandenes Transkript: neben dem Video oder am Ausweichort."""
    for p in (transcript_path(video), fallback_path(video)):
        if p.exists() and p.read_text(encoding="utf-8", errors="replace").startswith(TRANSCRIPT_MARK):
            return p
    return None


def _write(path: Path, text: str):
    # Erst als .part, dann umbenennen - nie eine halbe .txt.
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    part.write_text(text, encoding="utf-8")
    os.replace(part, path)


def _fmt(ms: int) -> str:
    s = ms // 1000
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def correct(text: str) -> str:
    for pattern, repl in CORRECTIONS:
        text = re.sub(pattern, repl, text, flags=re.IGNORECASE)
    return text


def _is_hallucination(text: str) -> bool:
    low = text.lower().strip()
    return not low or any(h in low for h in HALLUCINATIONS) or set(low) <= set(".,!?- ♪*")


def transcribe(video: Path, force: bool = False) -> dict:
    """Schreibt <video>.txt. Liefert {status, segments, seconds, path}."""
    video = Path(video)
    out = transcript_path(video)
    if out.exists() and not out.read_text(encoding="utf-8", errors="replace").startswith(TRANSCRIPT_MARK):
        return dict(status="skipped_foreign", path=str(out))   # fremde Datei gleichen Namens - nie anfassen
    existing = find_transcript(video)
    if existing and not force:
        return dict(status="exists", path=str(existing))
    started = time.time()
    with tempfile.TemporaryDirectory(prefix="tj_transcribe_") as tmp:
        wav = Path(tmp) / "audio.wav"
        # Nur lesen: Tonspur als 16 kHz Mono in den Temp-Ordner.
        subprocess.run([_ffmpeg(), "-v", "error", "-nostdin", "-i", str(video), "-vn", "-ac", "1", "-ar", "16000",
                        "-c:a", "pcm_s16le", str(wav)], check=True, creationflags=_NO_WINDOW)
        base = Path(tmp) / "out"
        cmd = [str(WHISPER_CLI), "-m", str(MODEL), "-f", str(wav), "-l", "de", "-oj", "-of", str(base),
               "-np", "-sns"]
        cmd += ["--prompt", VOCAB_PROMPT]
        if VAD_MODEL.exists():
            # Lange Redeschwaelle in <= 15 s teilen - sonst stehen Minuten unter einer Zeitmarke.
            cmd += ["--vad", "-vm", str(VAD_MODEL), "-vmsd", "15"]
        subprocess.run(cmd, check=True, capture_output=True, creationflags=_NO_WINDOW)
        data = json.loads((base.with_suffix(".json")).read_text(encoding="utf-8", errors="replace"))
    lines = []
    for seg in data.get("transcription", []):
        text = seg.get("text", "").strip()
        if _is_hallucination(text):
            continue
        lines.append(f"[{_fmt(seg['offsets']['from'])}] {correct(text)}")
    header = [
        TRANSCRIPT_MARK,
        f"# Video: {video.name}",
        f"# Erstellt: {time.strftime('%d.%m.%Y %H:%M')}",
        "",
    ]
    text = "\n".join(header + (lines or ["(Keine Sprache erkannt.)"])) + "\n"
    try:
        _write(out, text)
    except OSError:
        out = fallback_path(video)
        _write(out, text)
    return dict(status="done", segments=len(lines), seconds=round(time.time() - started, 1), path=str(out))


_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _videos(target: Path) -> list[Path]:
    if target.is_file():
        return [target]
    return sorted(p for p in target.rglob("*") if p.suffix.lower() in VIDEO_EXT)


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    force = "--force" in sys.argv
    for v in _videos(Path(args[0])):
        print(f"-> {v.name}", flush=True)
        try:
            print("   ", transcribe(v, force=force), flush=True)
        except subprocess.CalledProcessError as e:
            print("    FEHLER:", e, (e.stderr or b"")[-500:].decode("utf-8", "replace"), flush=True)
