# agent-fail-guard

[English](README.md) | Deutsch

Ereignisbasierte Fail-Guard-Erfassung als Hermes-Plugin (DESIGN.md v1.6, A2).
Schreibt fehlgeschlagene Tool-Aufrufe und
Kanban-Worker-Lebenszyklus-Ereignisse in den gemeinsamen Store
`logs/fail_guard/events.jsonl`; stdlib-only, offline, kein Auto-Fix.
Die Kernskripte unter `scripts/` sind harness-neutral (siehe "Speicherorte und
Harness-Anbindung" unten).

### Hooks
- `post_tool_call` (Observer, fail-open): unterdrückt nur, wenn `status` exakt
  `"ok"` ist. Fehlt `status`, ist er leer oder `None`, wird trotzdem ein Ereignis
  geschrieben; `klassen_hinweis` und `meta.status` sind dann `""`. Ereignis trägt
  `tool_name`, `status`, `error_type`, `error_message` (redigiert, danach
  höchstens 500 Zeichen), `session_id`, `task_id`. `args` und `result` werden
  nie gelesen und nie gespeichert.
- `on_kanban_worker_exited`: `outcome`, `exit_kind`, `exit_code`, `worker_pid`,
  `task_id`. `exit_kind` und `worker_pid` stehen nur im Ereignis-`text`, nicht in
  `meta` (die meta-Whitelist kennt diese Schlüssel nicht); `exit_code` bleibt in
  `meta` ein `int`.
- `on_kanban_worker_stale_claim`: `task_id`, `heartbeat_stale` (ein `bool` in
  `meta`), `retry_status`.

### Referenzen
Ohne `tool_call_id` (und ohne `run_id` bei Kanban-Hooks) ist die Referenz
`<session_id>#<n>` mit einem monotonen Laufzähler je Session; Kanban-Hooks ohne
`session_id` nutzen `<task_id>#<n>` - vom Owner bestätigt (DESIGN.md A2,
Zeilen 97-98). Der Zähler ist prozesslokal und beginnt bei 1.

### meta-Whitelist
Nur diese Schlüssel gelangen in `meta`: `job_id`, `task_id`, `profile`,
`session_id`, `tool_name`, `status`, `outcome`, `exit_code`, `error_type`,
`heartbeat_stale`, `retry_status`, `invalid_lines`, `dropped_min`. Jeder andere
Schlüssel wird beim Schreiben verworfen.

### Lock-Regel und Zeilenlimit
Der Hook schreibt unter demselben Lock wie collect: `events.jsonl.lock` per
`msvcrt.locking(fd, LK_NBLCK, 1)` - genau ein Versuch, kein Retry, kein Sleep.
Ein Ereignis ist eine Zeile mit höchstens 64 KiB (64 * 1024 Bytes); eine
größere Zeile wird abgelehnt, bevor etwas geschrieben wird. Ist der Lock belegt
oder schlägt das Schreiben fehl, wird das Ereignis verworfen und in
`hook_dropped.counter` neben dem Store gezählt (`{"n": N, "seit": ts}`,
Read-Modify-Write ohne Lock, Semantik Mindestwert). Beim nächsten erfolgreichen
Lock erzeugt der Zähler genau ein vollständiges `hook_dropped`-Ereignis
(`meta.dropped_min = n`) und wird zurückgesetzt. Kein Ereignis ohne Lock, kein
stiller Verlust.

Bekannte Grenze: Schlägt das Zurücksetzen von `hook_dropped.counter` nach dem
Anhängen des `hook_dropped`-Ereignisses fehl, erzeugt der nächste erfolgreiche
Lock denselben Zählerstand erneut - `dropped_min` kann dann doppelt zählen
(Semantik Mindestwert, keine Exactly-once-Garantie).

### Zweitkopie der §4-Helfer
Die §4-Helfer in `__init__.py` (Redaktion, `event_id`, meta-Whitelist,
Append-Vertrag, Lock, Drop-Zähler) sind eine bewusste Zweitkopie von
`scripts/fail_guard_collect.py`; das Plugin importiert nichts aus dem
scripts-Verzeichnis, weil es nach `$HERMES_HOME/plugins` installiert wird.
Synchronpflicht: Jede Änderung am §4-Vertrag muss in derselben Änderung in
beiden Dateien nachgezogen werden.

### Kernskripte
Das Repo enthält zusätzlich den dreistufigen Kern unter `scripts/`:

- `scripts/fail_guard_collect.py` - Stufe A1, lesender Ingest der Live-Quellen
  (`executions.db` von cron, `kanban.db`) plus der Hook-Ereignisse, die das
  Plugin in `logs/fail_guard/events.jsonl` schreibt. Vollscan mit gesehen-Sicht
  (`ingest_state.json`, 70 Tage), Retention, Drop-Zähler, Schreiben unter
  demselben Lock wie das Plugin; Flags `--cron-db`, `--kanban-db`, `--events`,
  `--state`, `--json`, `--reset-state`.
- `scripts/fail_guard_analyze.py` - Stufe B, liest den Store genau einmal und
  schreibt `fail-guard/reports/fail_guard_YYYY-MM-DD.md` und `.json` (Schema
  `fail-guard-report/1`): Signaturen, Klassen (`quota_blocked`, `turn_cap`,
  `contract_error`, `capability_blocked`, `gate_failed`, `hypothesis_wrong`,
  `technique_failed`, `unclassified`), Korrelation, Trend, Vorperiode und einen
  Vorschlag je Klasse. Schreibt nichts außer dem Report; Flags `--events`,
  `--state`, `--out-dir`, `--tage`, `--seit`, `--bezugsdatum`, `--json`.
- `scripts/fail_guard_wiki.py` - Stufe C, macht freigegebene Report-Signaturen
  zu Wiki-Seiten und leitet `decisions.jsonl` ab (siehe "Stufe C" unten); Flags
  `--report`, `--wiki`, `--approvals`, `--decisions`, `--apply`, `--active`,
  `--scope`, `--text`, `--limit`, `--today`.
- `scripts/tests/test_fail_guard.py` und `scripts/tests/test_fail_guard_wiki.py`.

### Stufe C: freigegebene Erkenntnisse im Wiki

`scripts/fail_guard_wiki.py` legt je freigegebener Signatur eine Wiki-Seite an,
dazu eine Indexseite und eine abgeleitete `decisions.jsonl`. Ohne `--apply` gibt
das Skript nur eine Vorschau aus (neu, unverändert, übersprungen, Kandidat) und
schreibt nichts.

Flags: `--report <json>` (Pflicht außer bei `--active`), `--wiki <dir>`
(Zielordner der Seiten, z. B. `memory/default` des Wikis), `--approvals <path>`,
`--decisions <path>` (JSONL; Standard `decisions.jsonl` neben `--approvals`),
`--apply`, `--active [--scope global|project:<name>] [--text "<Fehlertext>"]
[--limit N, Standard 3]`, `--today YYYY-MM-DD` (Tests/Determinismus, Standard
heute). Exitcodes wie Stufe B: 0 ok, 1 Eingabefehler, 2 Werkzeugfehler.

`approvals.json`:
`{"signatures": {"<sig>": {"approved_at": "YYYY-MM-DD", "note": "..."}}}`.
Optional je Eintrag: `shelf_life` (`durable`|`dated`), `ttl_days`, `scope`
(`global`|`project:<name>`), `statement` (Standard: die Signatur). Nicht
gelistete Signaturen werden nicht geschrieben und im Laufbericht als Kandidaten
gezählt.

Shelf-Life (deterministisch, first-match): 1 Override im Approval-Eintrag;
2 `quota_blocked` -> dated, 7 Tage; 3 `gate_failed` -> dated, 30 Tage;
4 Textsignal in Signatur oder Statement (Ziffer, ISO-Datum, Version `x.y`,
credit/quota/kontingent/guthaben, Modellname mit `/`, Port, Pfad) -> dated,
14 Tage; 5 `contract_error`, `capability_blocked`, `hypothesis_wrong`,
`technique_failed` -> durable; 6 alles andere nur mit Override, sonst
übersprungen und gemeldet. Dated: `expires_at = approved_at + ttl_days`,
`review_interval_days = ttl_days`. Durable: `ttl_days` null, `expires_at` null,
`review_interval_days` 365.

Jede Seite heißt `fail-guard-<slug>.md` in `--wiki` (Slug aus der Signatur:
klein, Nicht-Alphanumerisches zu `-`, Mehrfachstriche zusammengezogen, höchstens
48 Zeichen; bei Slug-Kollision 8 Hex aus `sha256(sig)` angehängt). Frontmatter:
`title` (ohne Zeichen aus `<>:"/\|?*#`), `spine: memory`, `type: memory`,
`status: verified`, `owner: default`, `source: fail-guard`, `last_verified`,
`review_interval_days`, `tags: [fail-guard, <class>]`, `signature`, `class`,
`shelf_life`, `expires_at`, `approved_at`, `report` (Dateistamm des Reports),
`event_ids` falls im Report vorhanden. Body: `## Regel` (Statement),
`## Vorschlag` (Vorschlag der Klasse aus dem Report), `## Belege` (Signatur,
Klasse, Anzahl, Quellen), `## Historie` (nur anhängend:
`- **YYYY-MM-DD**: freigegeben (note)`). Die Indexseite
`fail-guard-erkenntnisse.md` listet `- [[fail-guard-<slug>]] - <Statement>`
nach Signatur sortiert. Zweimal angewendet ändert der zweite Lauf nichts.

`decisions.jsonl` ist abgeleitet und wird nie von Hand gepflegt: eine Zeile je
freigegebener Signatur mit `id`, `signature`, `statement`, `class`, `scope`,
`expires_at`, `ttl_days`, `approved_at`, `wiki` (relativer Pfad
`memory/default/fail-guard-<slug>.md`), `occurrences`, `event_ids`. Bei jedem
`--apply` wird die ganze Datei neu geschrieben, sortiert nach `id`, ohne
Duplikate. Freigaben aus früheren Läufen, die nicht mehr im Report stehen,
bleiben erhalten, solange ihre Freigabe existiert.

Abfrage: `--active` liest `decisions.jsonl`, behält Einträge, deren `expires_at`
null oder später als `--today` ist und deren Scope `global` oder der angefragte
`--scope` ist, filtert `--text` über Stichwort-Überlappung (Signatur +
Statement, kleingeschrieben, Wörter ab 4 Zeichen) und gibt höchstens `--limit`
Zeilen als `id | signature | statement | scope | expires_at` aus. Exit 0 auch
bei 0 Treffern. Tests laufen nur in temporären Verzeichnissen; der echte
Wiki-Ordner wird von der Testsuite nie beschrieben.

### Speicherorte und Harness-Anbindung (harness-neutral)

Die Kernskripte kennen keinen Harness. Standard-Store ist
`$FAIL_GUARD_HOME/events.jsonl`; ohne diese Variable
`%LOCALAPPDATA%/fail-guard/events.jsonl` unter Windows, sonst
`$XDG_DATA_HOME/fail-guard/events.jsonl` (bzw.
`~/.local/share/fail-guard/events.jsonl`). Zustand (`ingest_state.json`) und
Drop-Zähler liegen daneben. Reports landen standardmäßig unter
`fail-guard/reports/` im Repo. Jeder Pfad hat einen Flag: `--events`, `--state`,
`--cron-db`, `--kanban-db`, `--out-dir`.

Die beiden Quellenleser (`--cron-db`, `--kanban-db`) sind Adapter für das
Hermes-Layout (`<hermes home>/cron/executions.db`, `<hermes home>/kanban.db`);
ohne Flag wird die Quelle übersprungen.

`scripts/` ist die Repo-Momentaufnahme der laufenden Skripte; die §4-Helfer
bleiben bewusst eine Zweitkopie (siehe oben).

### Andere Harnesses anbinden (Beispiele)

Der Store ist eine einzelne NDJSON-Datei; jeder Harness, der ein Kommando startet
und ihm JSON auf stdin übergibt, kann ihn füttern. Der Adapter (deiner, nicht
mitgeliefert) mappt die Nutzlast auf eine Ereigniszeile (`event_id`, `ts`,
`quelle`, `referenz`, `objekt`, `klassen_hinweis`, `text`, `meta` - siehe
`scripts/fail_guard_collect.py`) und hängt sie unter `events.jsonl.lock` an.

- **Hermes** (dieses Repo): Plugin-Hooks `post_tool_call`,
  `on_kanban_worker_exited`, `on_kanban_worker_stale_claim` in `__init__.py`;
  Standard-Store `%LOCALAPPDATA%/hermes/logs/fail_guard/events.jsonl`. Damit die
  neutralen Skripte denselben Store nutzen:
  `FAIL_GUARD_HOME=%LOCALAPPDATA%\hermes\logs\fail_guard` setzen, dann
  `fail_guard_collect.py --cron-db <hermes home>/cron/executions.db
  --kanban-db <hermes home>/kanban.db`.
- **Claude Code**: Hooks in `.claude/settings.json` (Projekt) oder
  `~/.claude/settings.json` (Nutzer); ein Ereignis (z. B. `PostToolUse`) enthält
  Matcher-Gruppen mit Handlern `{"type": "command", "command": "..."}`. Das
  Kommando bekommt JSON auf stdin mit `hook_event_name`, `tool_name`,
  `tool_input`, `tool_response`, `session_id`, `cwd`.
- **Codex CLI**: Hooks in `~/.codex/hooks.json` (oder inline in
  `~/.codex/config.toml`); Ereignisse u. a. `PreToolUse`, `PostToolUse`,
  `UserPromptSubmit`, `Stop`, `SessionStart`; das Kommando bekommt das
  Ereignis-JSON auf stdin. Der ältere Schlüssel `notify` in `config.toml` feuert
  nur `agent-turn-complete`.
- **Cursor**: `.cursor/hooks.json` (Projekt) oder `~/.cursor/hooks.json` (Nutzer),
  z. B. `{"version": 1, "hooks": {"afterFileEdit": [{"command": "..."}]}}`;
  Ereignisse u. a. `beforeShellExecution`, `afterFileEdit`, `preToolUse`,
  `postToolUse`, `postToolUseFailure`, `stop`; JSON auf stdin.

### Testaufruf
Plugin-Tests, aus dem Projektverzeichnis `agent-fail-guard/`:

    python -m unittest discover -s tests -v

Kern-Tests, aus dem Projektverzeichnis:

    python -m unittest discover -s scripts/tests -p "test_fail_guard.py" -v
    python -m unittest scripts/tests/test_fail_guard_wiki.py -v

Der Integrationstest `test_integration_analyze_reads_plugin_and_hook_dropped_events`
braucht `scripts/fail_guard_analyze.py` neben dem Plugin-Verzeichnis oder unter
`scripts/` darin und läuft daher nur in der Repo-Lage. In einer installierten
Kopie unter `$HERMES_HOME/plugins` überspringt er sich selbst (`skipTest`, nur
mit `-v` sichtbar); die Prüfungen `totals.invalid_lines == 0` und
`quellen.hook_dropped == 1` laufen dann nicht. Das ist ein Skip, kein
Regressionsbefund.

Syntaxprüfung:

    python -m py_compile __init__.py scripts/fail_guard_collect.py scripts/fail_guard_analyze.py scripts/fail_guard_wiki.py

### Offener Punkt
`__pycache__/` in `agent-fail-guard/` und `agent-fail-guard/tests/` bleibt
unangetastet (nicht Teil dieser Lieferung, nicht aufgeräumt).
