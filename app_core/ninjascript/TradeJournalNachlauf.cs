// TradeJournalNachlauf - NinjaScript-AddOn fuer Trade Journal (Kurse NACH dem Exit).
//
// EINRICHTUNG (einmalig, TradeJournalSync muss bereits laufen):
//   1. NinjaTrader 8 -> Neu -> NinjaScript-Editor -> Rechtsklick auf "AddOns" ->
//      Neu -> "AddOn" -> Name "TradeJournalNachlauf" -> den GESAMTEN generierten Code
//      loeschen und den Inhalt dieser Datei komplett einfuegen.
//   2. Compile (F5). Nur dann, wenn keine Position offen ist.
//   3. NinjaTrader neu starten.
//   4. Die Dateien erscheinen ab ca. 1 Minute nach dem Start (bei bestehender
//      Datenverbindung) in Dokumente\NinjaTrader 8\trade-journal-sync\nachlauf\.
//
// WAS DIE ADDON TUT:
//   Liest alle Exits aus der executions.csv des Sync-AddOns, laedt fuer jeden per
//   BarsRequest die 1-Sekunden-Balken von Exit - 5 s bis Exit + 31 min und schreibt sie
//   als "<Kontrakt>_yyyyMMdd_HHmmss.csv" (Zeit des Exits), ohne Kopfzeile:
//       yyyyMMdd HHmmss;high;low;close
//   ACHTUNG: Der Zeitstempel ist unveraendert der von NinjaTrader, also das ENDE der
//   Sekunde. Das Trade Journal zieht beim Einlesen 1 s ab.
//   Alle Zeiten (Exit und Balken) sind in der in NinjaTrader eingestellten Zeitzone.
//
//   Es werden NUR Kurse gelesen und Dateien geschrieben - niemals Orders gesendet,
//   geaendert oder geloescht.
//
// GRENZEN:
//   - Geladen wird nur, wenn KEIN Konto (auch kein Simulationskonto) eine offene
//     Position hat, eine Datenverbindung steht und der Exit mindestens 32 Minuten
//     zurueckliegt. Waehrend Playback oder "Simulated Data Feed" passiert nichts
//     (dort waeren die Kurse nicht echt bzw. unvollstaendig).
//   - Liegt der Marktschluss innerhalb der 31 Minuten, entsteht keine Datei.
//   - Ob es alte 1-Sekunden-Daten gibt, haengt vom Datenanbieter ab (Sekundenbalken
//     werden aus Tickdaten gebaut). Der erste Versuch nimmt den lokalen Bestand; ist er
//     unvollstaendig (NinjaTrader bemerkt Luecken mitten im Bestand nicht), fragen die
//     naechsten beiden direkt den Anbieter, was die lokale Datenbank ergaenzt. Danach
//     wird bis zum naechsten NinjaTrader-Start aufgegeben.
//   - Vorhandene Dateien werden nie neu geladen. Zum Neuladen die Datei loeschen.

#region Using declarations
using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text;
using System.Threading;
using NinjaTrader.Cbi;
using NinjaTrader.Data;
using NinjaTrader.NinjaScript;
#endregion

namespace NinjaTrader.NinjaScript.AddOns
{
    public class TradeJournalNachlauf : AddOnBase
    {
        private static readonly string SyncDir = Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.MyDocuments),
            "NinjaTrader 8", "trade-journal-sync");

        private static readonly TimeSpan FirstRun = TimeSpan.FromSeconds(60);
        private static readonly TimeSpan CheckInterval = TimeSpan.FromMinutes(3);
        private static readonly TimeSpan RequestPause = TimeSpan.FromSeconds(5);
        private static readonly TimeSpan RequestTimeout = TimeSpan.FromMinutes(10);  // ganzer Tag Ticks vom Anbieter
        private static readonly TimeSpan RetryDelay = TimeSpan.FromMinutes(10);
        private const int MaxAttempts = 3;

        // Eine laufende Anfrage (alle faelligen Exits eines Kontrakts an einem Tag).
        private class Job
        {
            public string Contract;
            public List<DateTime> Exits;
            public bool FromProvider;  // lokaler Bestand hat schon einmal nicht gereicht
            public DateTime StartedUtc;
            public Instrument Instrument;
            public BarsRequest Request;
        }

        // _gate schuetzt alle folgenden Felder (Timer, Callback und Terminated
        // koennen sich ueberschneiden).
        private readonly object _gate = new object();
        private Timer _timer;
        private Job _current;
        private bool _stopped;
        private int _written;
        private string _lastError;
        private readonly Dictionary<string, int> _attempts = new Dictionary<string, int>();
        private readonly Dictionary<string, DateTime> _retryAfterUtc = new Dictionary<string, DateTime>();
        // Exits, deren Datei unter einem anderen Namen liegt als in der executions.csv.
        private readonly HashSet<string> _done = new HashSet<string>();

        protected override void OnStateChange()
        {
            if (State == State.SetDefaults)
            {
                Name = "TradeJournalNachlauf";
            }
            else if (State == State.Active)
            {
                lock (_gate)
                {
                    _stopped = false;
                    if (_timer == null)
                        _timer = new Timer(OnTimer, null, FirstRun, Timeout.InfiniteTimeSpan);
                }
            }
            else if (State == State.Terminated)
            {
                Job job;
                lock (_gate)
                {
                    _stopped = true;
                    if (_timer != null)
                        _timer.Dispose();
                    _timer = null;
                    job = _current;
                    _current = null;
                }
                DisposeRequest(job);
            }
        }

        // Nur unter _gate aufrufen.
        private void Schedule(TimeSpan due)
        {
            if (!_stopped && _timer != null)
                _timer.Change(due, Timeout.InfiniteTimeSpan);
        }

        private void OnTimer(object state)
        {
            try
            {
                Tick();
            }
            catch (Exception ex)
            {
                LogError("Fehler: " + ex.Message);
                lock (_gate)
                    Schedule(CheckInterval);
            }
        }

        private void Tick()
        {
            Job timedOut = null;
            lock (_gate)
            {
                if (_stopped)
                    return;
                if (_current != null)
                {
                    TimeSpan age = DateTime.UtcNow - _current.StartedUtc;
                    if (age < RequestTimeout)
                    {
                        Schedule(RequestTimeout - age);
                        return;
                    }
                    timedOut = _current;
                    _current = null;
                }
            }

            if (timedOut != null)
            {
                DisposeRequest(timedOut);
                Fail(timedOut, timedOut.Exits, "Anfrage ohne Antwort");
                lock (_gate)
                    Schedule(RequestPause);
                return;
            }

            Job job = HasConnection() && !HasOpenPosition() ? NextJob() : null;
            lock (_gate)
            {
                if (_stopped)
                    return;
                if (job == null)
                {
                    if (_written > 0)
                        Log("TradeJournalNachlauf: " + _written + " Nachlauf-Datei(en) geschrieben.", LogLevel.Information);
                    _written = 0;
                    Schedule(CheckInterval);
                    return;
                }
                job.StartedUtc = DateTime.UtcNow;
                _current = job;
                Schedule(RequestTimeout);
            }

            Core.Globals.RandomDispatcher.InvokeAsync(() => Resolve(job));
        }

        // Neuester Tag zuerst; null, wenn nichts faellig ist.
        private Job NextJob()
        {
            string csv = Path.Combine(SyncDir, "executions.csv");
            if (!File.Exists(csv))
                return null;

            var lines = new List<string>();
            using (var stream = new FileStream(csv, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
            using (var reader = new StreamReader(stream, Encoding.UTF8))
            {
                string line;
                while ((line = reader.ReadLine()) != null)
                    lines.Add(line);
            }

            // Exit-Zeiten stehen in der NinjaTrader-Zeitzone, "jetzt" muss dazu passen.
            DateTime now = Core.Globals.ToApplicationTime(DateTime.Now);
            string outDir = Path.Combine(SyncDir, "nachlauf");

            List<TradeJournalNachlaufLogik.Exit> due;
            lock (_gate)
            {
                due = TradeJournalNachlaufLogik.ReadExits(lines).Where(x =>
                {
                    string key = TradeJournalNachlaufLogik.FileName(x.Contract, x.Time);
                    int attempts;
                    DateTime retryAfter;
                    return TradeJournalNachlaufLogik.IsDue(x.Time, now)
                        && !_done.Contains(key)
                        && !(_attempts.TryGetValue(key, out attempts) && attempts >= MaxAttempts)
                        && !(_retryAfterUtc.TryGetValue(key, out retryAfter) && DateTime.UtcNow < retryAfter)
                        && !File.Exists(Path.Combine(outDir, key));
                }).ToList();
            }

            var group = TradeJournalNachlaufLogik.Group(due).FirstOrDefault();
            if (group == null)
                return null;
            var job = new Job { Contract = group[0].Contract, Exits = group.Select(x => x.Time).ToList() };
            lock (_gate)
                job.FromProvider = job.Exits.Any(t =>
                    _attempts.ContainsKey(TradeJournalNachlaufLogik.FileName(job.Contract, t)));
            return job;
        }

        // Laeuft auf einem NinjaTrader-Dispatcher.
        private void Resolve(Job job)
        {
            try
            {
                if (!IsCurrent(job))
                    return;
                Instrument instrument = Instrument.GetInstrument(job.Contract);
                if (instrument == null)
                {
                    string converted = TradeJournalNachlaufLogik.NormalizeContract(job.Contract);
                    instrument = Instrument.GetInstrument(converted);
                }
                if (instrument == null)
                {
                    Finish(job, job.Exits, "Instrument unbekannt");
                    return;
                }
                job.Instrument = instrument;
                instrument.Dispatcher.InvokeAsync(() => StartRequest(job));
            }
            catch (Exception ex)
            {
                Finish(job, job.Exits, ex.Message);
            }
        }

        // Laeuft auf dem Dispatcher des Instruments.
        private void StartRequest(Job job)
        {
            try
            {
                if (!IsCurrent(job))
                    return;
                // BarsRequest mit Datumsangaben liefert ganze Handelstage. Ein Exit am
                // Abend gehoert schon zum Handelstag des Folgedatums, daher +1 Tag.
                DateTime from = job.Exits.Min().Add(-TradeJournalNachlaufLogik.Before).Date;
                DateTime to = job.Exits.Max().Add(TradeJournalNachlaufLogik.After).Date.AddDays(1);

                var request = new BarsRequest(job.Instrument, from, to);
                request.BarsPeriod = new BarsPeriod
                {
                    BarsPeriodType = BarsPeriodType.Second,
                    Value = 1,
                    MarketDataType = MarketDataType.Last,
                };
                request.TradingHours = job.Instrument.MasterInstrument.TradingHours;
                // Nie zusammengefuegte/rueckadjustierte Kontrakte: die Kurse muessen zu den
                // Fill-Preisen passen.
                request.MergePolicy = MergePolicy.DoNotMerge;
                // Sonst fragt NinjaTrader den Anbieter nur, wenn am ENDE des Bestands etwas fehlt.
                if (job.FromProvider)
                    request.LookupPolicy = LookupPolicies.Provider;
                lock (_gate)
                {
                    if (_current != job)
                    {
                        request.Dispose();
                        return;
                    }
                    job.Request = request;
                }
                request.Request((r, errorCode, errorMessage) => OnBars(job, r, errorCode, errorMessage));
            }
            catch (Exception ex)
            {
                DisposeRequest(job);
                Finish(job, job.Exits, ex.Message);
            }
        }

        private void OnBars(Job job, BarsRequest request, ErrorCode errorCode, string errorMessage)
        {
            try
            {
                if (!IsCurrent(job))
                    return;  // Abgebrochen oder beendet; DisposeRequest raeumt auf.

                if (errorCode != ErrorCode.NoError)
                {
                    request.Dispose();
                    Finish(job, job.Exits, errorCode + " " + errorMessage);
                    return;
                }

                // Nur kopieren, das Schreiben soll den Instrument-Thread nicht aufhalten.
                DateTime first = job.Exits.Min().Add(-TradeJournalNachlaufLogik.Before);
                DateTime last = job.Exits.Max().Add(TradeJournalNachlaufLogik.After);
                var bars = new List<TradeJournalNachlaufLogik.Bar>();
                for (int i = 0; i < request.Bars.Count; i++)
                {
                    DateTime time = request.Bars.GetTime(i);
                    if (time < first || time > last)
                        continue;
                    bars.Add(new TradeJournalNachlaufLogik.Bar
                    {
                        Time = time,
                        High = request.Bars.GetHigh(i),
                        Low = request.Bars.GetLow(i),
                        Close = request.Bars.GetClose(i),
                    });
                }
                request.Dispose();
                ThreadPool.QueueUserWorkItem(_ => Write(job, bars));
            }
            catch (Exception ex)
            {
                DisposeRequest(job);
                Finish(job, job.Exits, ex.Message);
            }
        }

        private void Write(Job job, List<TradeJournalNachlaufLogik.Bar> bars)
        {
            var incomplete = new List<DateTime>();
            try
            {
                string outDir = Path.Combine(SyncDir, "nachlauf");
                foreach (DateTime exit in job.Exits)
                {
                    List<TradeJournalNachlaufLogik.Bar> window = TradeJournalNachlaufLogik.Window(bars, exit);
                    if (!TradeJournalNachlaufLogik.IsComplete(window, exit))
                    {
                        incomplete.Add(exit);
                        continue;
                    }

                    string name = TradeJournalNachlaufLogik.FileName(job.Instrument.FullName, exit);
                    string target = Path.Combine(outDir, name);
                    lock (_gate)
                    {
                        // Nach Terminated oder Zeitueberschreitung nichts mehr schreiben.
                        if (_stopped || _current != job)
                            return;
                        _done.Add(TradeJournalNachlaufLogik.FileName(job.Contract, exit));
                        if (File.Exists(target))
                            continue;
                        Directory.CreateDirectory(outDir);
                        File.WriteAllLines(target + ".tmp", window.Select(TradeJournalNachlaufLogik.FormatBar));
                        File.Move(target + ".tmp", target);
                        _written++;
                    }
                }
                Finish(job, incomplete, "Kurse leer oder unvollstaendig");
            }
            catch (Exception ex)
            {
                Finish(job, job.Exits, "Schreiben fehlgeschlagen: " + ex.Message);
            }
        }

        private bool IsCurrent(Job job)
        {
            lock (_gate)
                return !_stopped && _current == job;
        }

        // Anfrage abschliessen und die naechste nach einer Pause einplanen.
        private void Finish(Job job, List<DateTime> failed, string reason)
        {
            lock (_gate)
            {
                if (_stopped || _current != job)
                    return;
                _current = null;
                Schedule(RequestPause);
            }
            Fail(job, failed, reason);
        }

        // Fehlversuche zaehlen; geloggt wird nur einmal, beim letzten Versuch.
        private void Fail(Job job, List<DateTime> failed, string reason)
        {
            var givenUp = new List<DateTime>();
            lock (_gate)
            {
                foreach (DateTime exit in failed)
                {
                    string key = TradeJournalNachlaufLogik.FileName(job.Contract, exit);
                    int attempts;
                    _attempts.TryGetValue(key, out attempts);
                    _attempts[key] = attempts + 1;
                    // Nach dem ersten Fehlschlag (nur lokal) sofort beim Anbieter nachfragen.
                    if (attempts > 0)
                        _retryAfterUtc[key] = DateTime.UtcNow + RetryDelay;
                    if (attempts + 1 == MaxAttempts)
                        givenUp.Add(exit);
                }
            }
            if (givenUp.Count > 0)
                Log("TradeJournalNachlauf: keine Datei fuer " + job.Contract + ", Exit(s) "
                    + string.Join(", ", givenUp.Select(x => x.ToString("dd.MM.yyyy HH:mm:ss", CultureInfo.InvariantCulture)))
                    + " (" + reason + ", auch nach Anfrage beim Datenanbieter).", LogLevel.Warning);
        }

        // Gibt die Anfrage auf ihrem Instrument-Thread frei.
        private void DisposeRequest(Job job)
        {
            if (job == null)
                return;
            try
            {
                BarsRequest request;
                lock (_gate)
                    request = job.Request;
                if (request == null || job.Instrument.Dispatcher.HasShutdownStarted)
                    return;
                job.Instrument.Dispatcher.InvokeAsync(() =>
                {
                    try { request.Dispose(); }
                    catch (Exception ex) { LogError("Dispose fehlgeschlagen: " + ex.Message); }
                });
            }
            catch (Exception ex)
            {
                LogError("Dispose fehlgeschlagen: " + ex.Message);
            }
        }

        // Echte Datenverbindung vorhanden? Bei Playback oder Simulator: nein.
        private static bool HasConnection()
        {
            if (Connection.PlaybackConnection != null)
                return false;
            lock (Connection.Connections)
            {
                List<Connection> active = Connection.Connections
                    .Where(c => c.PriceStatus == ConnectionStatus.Connected).ToList();
                return active.Count > 0 && !active.Any(c => c.Options.Provider == Provider.Simulator);
            }
        }

        private static bool HasOpenPosition()
        {
            List<Account> accounts;
            lock (Account.All)
                accounts = Account.All.ToList();
            foreach (Account account in accounts)
            {
                lock (account.Positions)
                {
                    if (account.Positions.Any(p => p.MarketPosition != MarketPosition.Flat))
                        return true;
                }
            }
            return false;
        }

        // Dieselbe Meldung nicht alle paar Minuten wiederholen.
        private void LogError(string message)
        {
            lock (_gate)
            {
                if (message == _lastError)
                    return;
                _lastError = message;
            }
            Log("TradeJournalNachlauf: " + message, LogLevel.Error);
        }

        private static new void Log(string message, LogLevel level)
        {
            try { NinjaTrader.NinjaScript.NinjaScript.Log(message, level); }
            catch (Exception) { }  // Logging darf NinjaTrader nie stoeren.
        }
    }

    // Reine Logik ohne NinjaTrader-Laufzeit (ausserhalb von NinjaTrader pruefbar).
    public static class TradeJournalNachlaufLogik
    {
        public static readonly TimeSpan Before = TimeSpan.FromSeconds(5);
        public static readonly TimeSpan After = TimeSpan.FromMinutes(31);
        private static readonly TimeSpan Tolerance = TimeSpan.FromMinutes(2);
        private static readonly TimeSpan MinAge = TimeSpan.FromMinutes(32);

        public class Exit
        {
            public string Contract;  // in "MM-JJ"-Form
            public DateTime Time;
        }

        public class Bar
        {
            public DateTime Time;
            public double High, Low, Close;
        }

        // Exit-Zeilen der executions.csv; defekte Zeilen und Doppelte fallen weg.
        public static List<Exit> ReadExits(IEnumerable<string> lines)
        {
            var exits = new List<Exit>();
            var seen = new HashSet<string>();
            foreach (string line in lines)
            {
                string[] f = line.TrimStart('\uFEFF').Split(';');
                DateTime time;
                if (f.Length < 7 || f[6] != "Exit" || f[0].Trim().Length == 0
                    || !DateTime.TryParseExact(f[4], "ddMMyyyy HH:mm:ss", CultureInfo.InvariantCulture,
                                               DateTimeStyles.None, out time))
                    continue;
                string contract = NormalizeContract(f[0].Trim());
                if (seen.Add(FileName(contract, time)))
                    exits.Add(new Exit { Contract = contract, Time = time });
            }
            return exits;
        }

        // "NQ SEP26" -> "NQ 09-26"; alles andere bleibt unveraendert.
        public static string NormalizeContract(string name)
        {
            int space = name.LastIndexOf(' ');
            if (space < 0 || name.Length - space - 1 != 5)
                return name;
            string month = name.Substring(space + 1, 3).ToUpperInvariant();
            string year = name.Substring(space + 4);
            if (!char.IsDigit(year[0]) || !char.IsDigit(year[1]))
                return name;

            string[] months = { "JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC" };
            int number = Array.IndexOf(months, month) + 1;
            if (number == 0)
                number = month == "MRZ" || month == "M\u00C4R" ? 3
                    : month == "MAI" ? 5 : month == "OKT" ? 10 : month == "DEZ" ? 12 : 0;
            return number == 0 ? name
                : name.Substring(0, space + 1) + number.ToString("00", CultureInfo.InvariantCulture) + "-" + year;
        }

        public static string FileName(string contract, DateTime exit)
        {
            foreach (char c in Path.GetInvalidFileNameChars())
                contract = contract.Replace(c, '-');
            return contract + "_" + exit.ToString("yyyyMMdd_HHmmss", CultureInfo.InvariantCulture) + ".csv";
        }

        public static bool IsDue(DateTime exit, DateTime now)
        {
            return now - exit >= MinAge;
        }

        // Je Kontrakt und Tag eine Gruppe, neueste Tage zuerst.
        public static List<List<Exit>> Group(IEnumerable<Exit> exits)
        {
            return exits.GroupBy(x => new { x.Time.Date, x.Contract })
                .OrderByDescending(g => g.Key.Date).ThenBy(g => g.Key.Contract, StringComparer.Ordinal)
                .Select(g => g.ToList()).ToList();
        }

        // Balken von Exit - 5 s bis Exit + 31 min; "bars" ist zeitlich aufsteigend.
        public static List<Bar> Window(List<Bar> bars, DateTime exit)
        {
            DateTime from = exit - Before, to = exit + After;
            int lo = 0, hi = bars.Count;
            while (lo < hi)
            {
                int mid = (lo + hi) / 2;
                if (bars[mid].Time < from)
                    lo = mid + 1;
                else
                    hi = mid;
            }
            var window = new List<Bar>();
            for (int i = lo; i < bars.Count && bars[i].Time <= to; i++)
                window.Add(bars[i]);
            return window;
        }

        // Anfang und Ende muessen (bis auf 2 Minuten) abgedeckt sein - eine geschriebene
        // Datei wird nie mehr neu geladen.
        public static bool IsComplete(List<Bar> window, DateTime exit)
        {
            return window.Count > 0
                && window[0].Time <= exit + Tolerance
                && window[window.Count - 1].Time >= exit + After - Tolerance;
        }

        public static string FormatBar(Bar bar)
        {
            return string.Join(";",
                bar.Time.ToString("yyyyMMdd HHmmss", CultureInfo.InvariantCulture),
                bar.High.ToString(CultureInfo.InvariantCulture),
                bar.Low.ToString(CultureInfo.InvariantCulture),
                bar.Close.ToString(CultureInfo.InvariantCulture));
        }
    }
}
