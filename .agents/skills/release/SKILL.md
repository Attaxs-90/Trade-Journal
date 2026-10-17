---
name: release
description: Neue Version des Trade Journals veroeffentlichen (VERSION, CHANGELOG, update.zip, GitHub-Release). Nutzen, wenn ein Release gebaut oder verteilt werden soll.
---

# Release

Der Ablauf steht in `app_core/README_DEV.md` unter „Update bauen und verteilen“: `VERSION` hochzählen, `CHANGELOG.md` ergänzen, `app_core/build_release.ps1` ausführen, dann `gh release create`.

Fallen:
- Das Repo `Attaxs-90/Trade-Journal` ist öffentlich. Vor Push und Release prüfen, dass weder `data/` noch `config.json` noch `github_token.txt` mitgeht.
- Das Update spiegelt `app/` und `static/` per `robocopy /MIR`. Was im Release fehlt, wird beim Nutzer gelöscht. Entfernte Dateien verschwinden dadurch also wirklich, aber auch versehentlich nicht gepackte.
