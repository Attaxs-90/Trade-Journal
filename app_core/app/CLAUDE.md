# Backend (app/)

Wird geladen, sobald unter `app_core/app/` gearbeitet wird. Allgemeine Regeln stehen in der `CLAUDE.md` im Projekt-Root.

## News-Verlauf für die Monatsübersicht

Der Verlauf (`marked_news`-Tabelle, Name historisch) wird nicht live vom ForexFactory-Feed befüllt (der deckt nur die aktuelle/nächste Woche ab), sondern per `news.scrape_month()` monatlich je Monat aus der öffentlichen Kalenderseite gescrapt (eingebettetes JSON `window.calendarComponentStates`, kein offizielles API) und dauerhaft gespeichert — nur High-Impact und Feiertage. Läuft automatisch einmal pro Kalendermonat beim App-Start (`_maybe_scrape_news_history`, Fenster ab `NEWS_HISTORY_START_YEAR/MONTH` bis zwölf Monate voraus, wandert mit jedem Monat weiter), der Button in der Monatsübersicht ist nur der manuelle Sofort-Anstoß. `app_core/app/news_history_seed.json` ist ein mitgelieferter Exportstand dieser Tabelle (`_seed_news_history_from_bundle`, läuft vor dem Scrape bei jedem Start) — damit ein frischer Nutzer die Termine sofort und offline hat und die Daten auch erhalten bleiben, falls ForexFactory die Seite irgendwann so ändert, dass der Scraper nicht mehr funktioniert. Diese Seed-Datei ist ein manueller Snapshot, kein automatischer Export — bei Bedarf erneut aus `data/trades.db` (Tabelle `marked_news`) exportieren und im Repo aktualisieren.
