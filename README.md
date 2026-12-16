# reel-queue

Öffentliches Repo nur für die Instagram-Warteschlange von reel-kit (Task 16). Nichts Sensibles hier: kein Rohmaterial, keine Logs, kein Token.
Quelle dieses Ordners: `reel-kit/github/reel-queue/`.

## Schritt 0: Probe (veröffentlicht nichts)

Prüft, ob Instagram ein Video von GitHub holt (`video_url`). Der Workflow legt nur einen Container an und fragt bis 5 min den Status ab. Kein `media_publish`, der Container verfällt von selbst.

1. Auf github.com ein **öffentliches** Repo `reel-queue` anlegen, den Inhalt dieses Ordners hochladen (`.github/workflows/probe.yml`, `probe.py`, `README.md`).
2. Repo > Settings > Secrets and variables > Actions > New repository secret: Name `IG_TOKEN`, Token selbst einfügen (derselbe wie bei ig-collector).
3. Test-Datei: ein **schon veröffentlichtes** Reel (zensiert), am besten unter 100 MB, umbenannt in `probe.mp4`.
   - Repo > Releases > Draft a new release, Tag `probe`, `probe.mp4` anhängen, Publish.
   - Optional für Variante raw: `probe.mp4` zusätzlich ins Repo hochladen (Add file > Upload files).
4. Actions > "probe video_url" > Run workflow:
   - release_url: `https://github.com/<user>/reel-queue/releases/download/probe/probe.mp4`
   - raw_url (optional): `https://raw.githubusercontent.com/<user>/reel-queue/main/probe.mp4`
5. Ergebnis steht in der Job-Zusammenfassung (Tabelle: Host, Content-Type, Weiterleitungen, IG-Status). Grün = mindestens eine Variante `FINISHED`.

Danach Release `probe` und ggf. `probe.mp4` im Repo wieder löschen.
