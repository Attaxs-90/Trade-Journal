---
name: release
description: Neue Version des Trade Journals veroeffentlichen (VERSION, CHANGELOG, update.zip, GitHub-Release). Nutzen, wenn ein Release gebaut oder verteilt werden soll.
---

# Release

`VERSION` hochzählen, `CHANGELOG.md` ergänzen, `app_core/build_release.ps1` baut `update.zip`. Verteilung läuft über ein öffentliches GitHub-Release (`gh release create`, Repo `Attaxs-90/Trade-Journal` — bewusst öffentlich, damit Beta-Tester ohne eigenen GitHub-Account Code ansehen und Updates beziehen können) — `app_core/update_check.ps1` prüft das beim Start automatisch und fragt vor dem Einspielen nach. `update.bat`/`update_check.ps1` spiegeln dabei `app/` und `static/` per `robocopy /MIR` (nicht nur `/E`), damit im neuen Release entfernte Dateien wirklich verschwinden statt liegen zu bleiben; die losen Root-Dateien (`update.bat` selbst, `dev_reset.*`, `build_release.ps1`) werden nur kopiert, nie gespiegelt. Exakter Ablauf inkl. Skript-Reihenfolge und einmaliger GitHub-Einrichtung steht in `app_core/README_DEV.md`; Update-Anleitung für Nutzer steht in `app_core/README.md`.
