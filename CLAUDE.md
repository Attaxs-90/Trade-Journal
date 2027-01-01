# CLAUDE.md

Nur was sich nicht aus Code, Kommentaren oder README ableiten laesst: dateiuebergreifende Regeln, Fallen, Grenzen. Begruendungen einzelner Stellen stehen als Kommentar am Code.

## Dauerregeln

- **Vor neuen Funktionen prüfen, ob es sie schon gibt** und vorhandene Helper erweitern (z. B. `db._trade_filters()`, `withFilter()`, `_read_upload()`, die Helfer in `core.js`).
- **Keine mehrfachen Iterationen über dieselben Daten:** einmal laden, einmal durchlaufen. Kein Query pro Tag, wenn ein Range-Query reicht.
- Kommentare auf Deutsch ohne Umlaute; UI und Nutzerkommunikation auf Deutsch mit Umlauten.
- Die App muss **ohne Netz** laufen: kein CDN, kein Build-Schritt (Quill liegt in `static/vendor/`, Frontend = native ES-Module).

## Betrieb

- Start: `cd app_core && python run.py` (127.0.0.1:8420). **Kein Auto-Reload** — nach Änderungen an `app/*.py` Server neu starten; `static/` braucht nur Browser-Reload.
- Port blockiert: `netstat -ano | findstr :8420`, dann `taskkill /F /PID <pid>`. Nie `taskkill /IM python.exe`.
- Tests: `cd app_core && python -m unittest discover -s tests -t .` (nur Standardbibliothek, Temp-DB; nie gegen `data/trades.db`).
- Die Claude-App ist eine MSIX-App: was aus ihr nach `%LOCALAPPDATA%` geschrieben wird, landet in einer privaten Kopie, die ein normal gestarteter Server nicht sieht. Werkzeuge fuer den Nutzer deshalb nicht dorthin installieren.

## Code vs. Nutzerdaten

| Code — wird bei Updates ersetzt | Nutzerdaten — niemals anfassen |
|---|---|
| alles unter `app_core/` | `data/`, `config.json`, `github_token.txt` |

- `start.bat` am Root wird nie von einem Update ueberschrieben (eine laufende .bat ersetzt sich nicht selbst). Keine Code-Artefakte nach `data/`, keine Nutzerdaten ausserhalb.
- `trades.db` enthaelt Broker-Passwoerter im Klartext (bewusst, rein lokal).
- Repo `Attaxs-90/Trade-Journal` ist **öffentlich**: vor jedem Push pruefen, dass keine Nutzerdaten dabei sind. Release-Ablauf: Skill `release`.

## Migrationen: append-only

`db.MIGRATIONS` wird ueber `PRAGMA user_version` getrackt, **der Listenindex ist die Versionsnummer**. Eintraege nie aendern, umsortieren oder loeschen, nur anhaengen. Indizes auf Spalten, die erst eine Migration anlegt, gehoeren in die Migration, nicht ins `SCHEMA` (das laeuft vorher; `idx_trades_strategy` brach so den Start ab). Reparaturen alter Daten laufen ueber Sync/Upsert, nicht ueber Migrationen.

## Filter, Konten, Strategien

- **Ein Filtersatz** (Konto, Tag, Strategie): Backend nur in `db._trade_filters()`, Frontend nur in `withFilter()` (`withAnalyticsFilter()` haengt nur den Zeitraum an). Nie den Querystring nachbauen — so zeigte die Auswertung einmal den Strategie-Filter nicht.
- Magic Keys fuer „nicht zugeordnet“: `"csv"` = `account_id IS NULL`, `"none"` = keine Strategie.
- `platform` (mt5, ninjatrader) ≠ Konto (`broker_accounts`); mehrere Konten koennen eine Plattform teilen.
- **Löschen archiviert** (`archived = 1`) bei Konten, Strategien und Regeln; Trades behalten ihre Zuordnung. `list_account_options()` liefert archivierte Konten bewusst mit („(gelöscht)“). Eine Gruppe loeschen loest sie nur auf.
- **Gelöschte Trades bleiben gelöscht** (`deleted_trade_keys`); nur „Vollständig neu synchronisieren“ (`full=True`) holt sie zurueck.
- Regeln: keine Zeile in `trade_rule_status` = unbeantwortet und faellt aus jeder Quote heraus (≠ 0 %). `update_rule()` (Tippfehler) und `replace_rule()` (inhaltlich, archiviert die alte) nicht zusammenlegen. „Plan befolgt“ am Trade wird abgeleitet; im Tages-Journal ist `followed_plan` eine Eingabe — getrennt halten.
- Import und Sync setzen nie eine Strategie; `is_default` ist nur Vorauswahl.

## Sync

- Alle Syncs laufen durch `_SYNC_LOCK` (Start-Sync im Hintergrund und Knopf koennen gleichzeitig kommen; MetaTrader5 ist nicht threadsicher).
- MT5: ein laufendes Terminal wird nie umgeschaltet oder per `/IM` beendet — nur selbst gestartete (PID-Vergleich). Trade-Schluessel enthalten den Login.
- NinjaTrader synct nur mit `sync_path` (AddOn `ninjascript/TradeJournalSync.cs` schreibt die Datei); `MANUAL_PLATFORMS` steuert nur Formularfelder.
- Nachlauf (`app/followup.py`): lieber kein Wert als ein falscher. In `ninjascript/TradeJournalNachlauf.cs`-Dateien ist der Zeitstempel das **Ende** der Sekunde, bei `db/tick/*.ncd` der Dateiname das Ende der Stunde; live mitlaufende Ticks stehen nicht in `db/tick` (Dateien enden mitten in der Stunde).

## Tagebuch (OneNote-Aufbau)

- **Tage stehen in ihrem Kalendermonat; eine KW am Monatswechsel erscheint in beiden Monaten** (je nur mit deren Tagen/Summe). Gleich gerechnet in `diary.build_month()`, `db.diary_month_totals()` und `monthForDay()` (pages.js) — zusammen aendern. Nur beim Monat-Loeschen gehoert der KW-Eintrag zum Monat ihres Donnerstags (`_month_weeks`).
- Sidebar-Monate = Grundbereich + `diary_months_extra` − `diary_months_hidden`. Monat/Jahr loeschen entfernt nur Journal-Eintraege, **nie Trades**.
- Journal-Eintraege haengen an `entry_type` + `ref_key`; `day_notes` ist abgeloest und bleibt nur wegen der Migrationen.
- Vorbefuellte Vorlagen gelten nicht als geaendert (Quill-Quelle `api`).
- Bilder im Editor nur ueber `imageUploaderModule()` hochladen, nie Quills base64.
- Fremde Ordner (`media_dirs`, OneNote) werden nur gelesen. Einzige Ausnahme: Transkript-`.txt` mit `TRANSCRIPT_MARK` neben dem Video (Ausweichort `data/transcripts`); fremde .txt nie ersetzen. Der OneNote-Import schreibt nie nach OneNote und laesst Bereiche mit Zugangsdaten aus.

## Frontend-Fallen

- **`core.js` importiert nichts.** Modulzyklen sind fuer Funktionen ok, fuer `const`/`let`, die beim Laden ausgewertet werden, nicht (TDZ) — modulübergreifende Konstanten gehoeren nach `core.js`.
- Importierte `let`-Bindings sind schreibgeschuetzt: `clearActiveJournal()`, `clearActiveNotebookNote()`, `clearNbDrag()`, `setModalOnClose()` benutzen.
- `theme`, `fontOption`, `sidebarCollapsed`, `newsbarCollapsed` liegen als rohe Strings im localStorage (Inline-Skript im `<head>`), nicht auf `writeStored` umstellen.
- Spalten-/Feld-/Kachelauswahl speichert die **ausgeblendeten** Eintraege, sonst blieben neue fuer Bestandsnutzer unsichtbar.
- Tagesansicht nutzt Klassen-Selektoren statt IDs (existiert gleichzeitig als Seite und im Modal).
- Layout in festen px, ab 2200/3200 px per CSS `zoom` skaliert — neue Komponenten muessen dazu passen.
- Fehler zentral ueber `showAppError()`/`unhandledrejection`, kein `alert()`. `confirmDelete()`/`confirmContinue()`/`promptDialog()` escapen selbst.
