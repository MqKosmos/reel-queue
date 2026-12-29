# reel-queue

Öffentliches Repo nur für die Instagram-Warteschlange von reel-kit (Task 16). Nichts Sensibles hier: kein Rohmaterial, keine Logs, kein Token.
Quelle dieses Ordners: `reel-kit/github/reel-queue/` (dort ändern, dann hierher kopieren).

## So läuft es
1. HQ, Tab Veröffentlichen, Knopf **Planen (GitHub)**: Freigabe-Prüfung (inkl. Zensur-Prüfung), Instagram-Kopie, Upload als Release-Datei (Tag `q-<video>-<n>`), Eintrag `queue/q-<video>-<n>.json` mit Status `queued`.
2. Workflow **publish queue** startet sofort beim Planen und zusätzlich nach Zeitplan (stündlich eingestellt, GitHub startet real nur alle 3 bis 7 h). Ein Lauf bleibt wach, bis alle Slots der nächsten 12 h gepostet sind, liest die Warteschlange alle 5 min neu und startet nach 5 h seinen Nachfolger. Zum Slot legt er den Container mit `video_url` an, schreibt die Container-ID ins Repo (Doppel-Schutz), wartet bis 10 min auf `FINISHED`, prüft die letzten Posts auf gleiche Beschreibung, dann `media_publish`. Steht dort ein Post mit gleicher Beschreibung, vergleicht er die Länge der beiden Videos: mehr als 2 s Unterschied ist ein anderes Reel, sonst (dasselbe Video von Hand gepostet, oder wenn sich die Länge nicht lesen lässt) wird nichts gepostet und der Eintrag bekommt `error`.
3. Netzfehler: der Eintrag bleibt stehen und wird alle 2 min neu versucht (ein schon geposteter Container wird dabei erkannt). Erfolg: Status `published` + Media-ID + Link, Release-Datei wird gelöscht. Fehler: Status `error`, Datei bleibt, der Lauf schlägt fehl (GitHub schickt dir eine Mail).
4. Lief bis Slot + 30 min kein Lauf: Status `missed`, nichts wird gepostet. Das HQ zeigt es in „Verpasste Uploads“, sobald der Laptop wieder an ist. Kein automatisches Nachholen.
   Unklar, ob gepostet (keine Antwort von Instagram): Der Eintrag bleibt `processing` und bekommt den Grund in `unclear`. Spätere Läufe sehen nur einmal nach, posten ihn nie und schlagen deswegen nicht fehl. Das HQ fragt nach.
   `status.json`: Solange etwas geplant ist, halten die Läufe darin fest, welche Einträge sie gelesen haben, wann der Token abläuft (nur bei Token aus der Facebook-Anmeldung) und was das Posten verhindern wird (Token abgelaufen oder fehlt, falsches Konto). Das HQ zeigt es vor dem Slot. Die Datei ist öffentlich: nur Kürzel, Zeiten und die Namen der Einträge, kein Konto, kein Text.
   Token abgelaufen: Der Lauf schlägt schon beim Start fehl (Mail von GitHub), solange etwas geplant ist, und lässt die Warteschlange, wie sie ist. Neuen Token als Secret `IG_TOKEN` eintragen, dann Actions > "publish queue" > Run workflow, `dry_run` aus.
5. Aufräumen nach jedem Lauf: Release-Dateien der Warteschlange (Tag `q-...` und „reel-kit Warteschlange“ im Text) älter als 48 h werden gelöscht, egal welcher Status. Ausnahme: ein noch geplantes Reel, dessen Slot in der Zukunft liegt. Andere Releases bleiben unberührt. Fertige Einträge löscht das HQ samt Datei, sobald es das Ergebnis übernommen hat.

Wichtig: Eine geplante Release-Datei ist bis zum Posten **öffentlich herunterladbar** (Repo ist öffentlich). Das HQ plant deshalb höchstens 14 Tage voraus (`max_lead_days` in `config/reel_queue.json`). Gelöschte Einträge bleiben im Versionsverlauf lesbar.

## Einrichten (einmal)
1. Dateien hochladen: `run_queue.py`, `.github/workflows/publish.yml`, `README.md` (probe.* dürfen bleiben).
2. Secret `IG_TOKEN` ist schon gesetzt (Schritt 0). Repo-Variable `IG_USER_ID`: optional (spart einen API-Aufruf). Jeder Eintrag nennt das Konto, für das er geplant ist (`ig_user_id`). Ist GitHub für ein anderes angemeldet, wird nichts gepostet (Status `error`). Name und Nummer des Kontos stehen im Protokoll jedes Laufs, auch beim Test ohne Posten.
3. Settings > Actions > General > Workflow permissions: „Read and write permissions“ (der Workflow schreibt `queue/` und löscht Release-Dateien).
4. Test ohne Posten: Reel im HQ planen, dann Actions > "publish queue" > Run workflow, `dry_run` angehakt lassen, `only` = Tag (z. B. `q-2026-12-12_0011-3`). Legt nur einen Container an, postet nie, ändert die Warteschlange nicht.

## Hinweise
- Zeitplan-Workflows in öffentlichen Repos schaltet GitHub nach 60 Tagen ohne Commit ab. Jeder gepostete Reel ist ein Commit, also nur bei langer Pause relevant: dann unter Actions wieder einschalten.
- API-Budget: höchstens 90 Instagram-Aufrufe pro Reel (200/h teilen sich reel-queue und ig-collector).
