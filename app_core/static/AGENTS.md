# Frontend (static/)

Wird geladen, sobald unter `app_core/static/` gearbeitet wird. Allgemeine Regeln stehen in der `AGENTS.md` im Projekt-Root.

## Raster-Layout (`board.js`)

 Übersicht, Monat, Konten & Sync, Export und Einstellungen liegen in einem 24-Spalten-Raster (Lücke 12 px) mit **fester Zeilenhöhe** (`ROW` = 20 px, muss zu `grid-auto-rows`/`padding-bottom` in `.board`/`.board-block` passen). Jeder Block hat eine absolute Position `{x, y, w, h}` und bleibt, wo er losgelassen wird — **kein** automatisches Nachrutschen; nur Kollisionen schieben den Überdeckten nach unten, die Vorschau rechnet dabei immer vom Stand bei Ziehbeginn (nichts „wandert“ mit). `h = null` = Höhe folgt dem Inhalt. Vorgängerversion mit Auto-Zeilen und Bruch-Zeilennummern war genau deshalb unbrauchbar (Blöcke sprangen) — nicht wieder einführen. `BOARD_VIEWS` mappt Template → Key/Standardbreiten, `mountView()` hängt es ein; Blöcke sind die direkten Kinder von `.board`, Key aus `data-block`/`data-settings-card`/`id`, sonst Position (`b0` …) — Template-Reihenfolge also nicht ändern. Layout in `localStorage` (`boardLayout3:<key>`), bedienbar nur im Layout-Modus (ganzer Block ziehen, Kanten = Größe, Pfeiltasten/Umschalt+Pfeile, WCAG 2.5.7). Übersichts-Kacheln sind einzelne Blöcke (`data-w="2" data-h="8"`). Nicht umgestellt: Auswertungen (eigenes Widget-System), Journal/Strategie, To-Do, Trades.
