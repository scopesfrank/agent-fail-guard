# agent-fail-guard

## English

Event-based Fail-Guard capture as a Hermes plugin (DESIGN.md v1.6, A2).
It writes failed tool calls and kanban worker lifecycle events to the shared
store `logs/fail_guard/events.jsonl`; stdlib only, offline, no auto-fix.
The core scripts under `scripts/` are harness-neutral (see "Storage and harness
integration" below).

### Hooks
- `post_tool_call` (observer, fail-open): suppressed only when `status` is
  exactly `"ok"`. A missing, empty or `None` status still writes an event; the
  status is then `""` in `klassen_hinweis` and `meta.status`. Event carries
  `tool_name`, `status`, `error_type`, `error_message` (redacted, then at most
  500 characters), `session_id`, `task_id`. `args` and `result` are never read
  and never stored.
- `on_kanban_worker_exited`: `outcome`, `exit_kind`, `exit_code`, `worker_pid`,
  `task_id`. `exit_kind` and `worker_pid` are carried in the event `text` only,
  not in `meta` (the meta whitelist has no such keys); `exit_code` stays an
  `int` in `meta`.
- `on_kanban_worker_stale_claim`: `task_id`, `heartbeat_stale` (a `bool` in
  `meta`), `retry_status`.

### References
Without `tool_call_id` (and without `run_id` for kanban hooks) the reference is
`<session_id>#<n>` with a monotonic per-session run counter; kanban hooks
without `session_id` use `<task_id>#<n>` - confirmed by the owner (DESIGN.md A2,
lines 97-98). The counter is process-local and starts at 1.

### meta whitelist
Only these keys reach `meta`: `job_id`, `task_id`, `profile`, `session_id`,
`tool_name`, `status`, `outcome`, `exit_code`, `error_type`, `heartbeat_stale`,
`retry_status`, `invalid_lines`, `dropped_min`. Every other key is dropped on
write.

### Lock rule and line limit
The hook writes under the same lock as collect: `events.jsonl.lock` via
`msvcrt.locking(fd, LK_NBLCK, 1)` - exactly one attempt, no retry, no sleep.
One event is one line of at most 64 KiB (64 * 1024 bytes); a larger line is
rejected before anything is written. If the lock is busy or the write fails,
the event is dropped and counted in `hook_dropped.counter` next to the store
(`{"n": N, "seit": ts}`, read-modify-write without lock, minimum semantics).
On the next successful lock the counter emits one complete `hook_dropped`
record (`meta.dropped_min = n`) and is reset. No event without the lock, no
silent loss.

Known limit: if the reset of `hook_dropped.counter` fails after the
`hook_dropped` record was appended, the next successful lock emits the same
count again - `dropped_min` can then double count (minimum semantics, no
exactly-once guarantee).

### Second copy of the §4 helpers
The §4 helpers in `__init__.py` (redaction, `event_id`, meta whitelist, append
contract, lock, drop counter) are a deliberate second copy of
`scripts/fail_guard_collect.py`; the plugin does not import from the scripts
directory because it is installed into `$HERMES_HOME/plugins`. Sync duty: any
change to the §4 contract must be applied to both files in the same change.

### Core scripts
The repository also carries the two-stage core under `scripts/`:

- `scripts/fail_guard_collect.py` - stage A1, read-only ingest of the live
  sources (`executions.db` of cron, `kanban.db`) plus the hook events the plugin
  writes into `logs/fail_guard/events.jsonl`. Full scan with a seen view
  (`ingest_state.json`, 70 days), retention, drop counter, written under the
  same lock as the plugin; flags `--cron-db`, `--kanban-db`, `--events`,
  `--state`, `--json`, `--reset-state`.
- `scripts/fail_guard_analyze.py` - stage B, reads the store once and writes
  `fail-guard/reports/fail_guard_YYYY-MM-DD.md` and `.json` (schema
  `fail-guard-report/1`): signatures, classes (`quota_blocked`, `turn_cap`,
  `contract_error`, `capability_blocked`, `gate_failed`, `hypothesis_wrong`,
  `technique_failed`, `unclassified`), correlation, trend, previous period and
  one suggestion per class. It writes nothing but the report; flags `--events`,
  `--state`, `--out-dir`, `--tage`, `--seit`, `--bezugsdatum`, `--json`.
- `scripts/tests/test_fail_guard.py`.

### Storage and harness integration (harness-neutral)

The core scripts know no harness. The default store is
`$FAIL_GUARD_HOME/events.jsonl`; without that variable it is
`%LOCALAPPDATA%/fail-guard/events.jsonl` on Windows, else
`$XDG_DATA_HOME/fail-guard/events.jsonl` (or
`~/.local/share/fail-guard/events.jsonl`). State (`ingest_state.json`) and the
drop counter sit next to it. Reports default to `fail-guard/reports/` inside the
repository. Every path has a flag: `--events`, `--state`, `--cron-db`,
`--kanban-db`, `--out-dir`.

The two source readers (`--cron-db`, `--kanban-db`) are adapters for the Hermes
layout (`<hermes home>/cron/executions.db`, `<hermes home>/kanban.db`); without
the flag the source is skipped.

`scripts/` is the repository snapshot of the working scripts; the §4 helpers
stay a second copy on purpose (see above).

### Wiring other harnesses (examples)

The store is a single NDJSON file; any harness that runs a command and hands it
a JSON payload on stdin can feed it. The adapter command (yours, not shipped)
maps the payload to one event line (`event_id`, `ts`, `quelle`, `referenz`,
`objekt`, `klassen_hinweis`, `text`, `meta` - see `scripts/fail_guard_collect.py`)
and appends it under `events.jsonl.lock`.

- **Hermes** (this repository): plugin hooks `post_tool_call`,
  `on_kanban_worker_exited`, `on_kanban_worker_stale_claim` in `__init__.py`;
  default store `%LOCALAPPDATA%/hermes/logs/fail_guard/events.jsonl`. To share it
  with the neutral scripts set
  `FAIL_GUARD_HOME=%LOCALAPPDATA%\hermes\logs\fail_guard`, then run
  `fail_guard_collect.py --cron-db <hermes home>/cron/executions.db
  --kanban-db <hermes home>/kanban.db`.
- **Claude Code**: hooks live in `.claude/settings.json` (project) or
  `~/.claude/settings.json` (user); an event (e.g. `PostToolUse`) holds matcher
  groups whose handlers are `{"type": "command", "command": "..."}`. The command
  gets JSON on stdin with `hook_event_name`, `tool_name`, `tool_input`,
  `tool_response`, `session_id`, `cwd`.
- **Codex CLI**: hooks are configured in `~/.codex/hooks.json` (or inline in
  `~/.codex/config.toml`); events include `PreToolUse`, `PostToolUse`,
  `UserPromptSubmit`, `Stop`, `SessionStart`; the command gets the event JSON on
  stdin. The older `notify` key in `config.toml` only fires `agent-turn-complete`.
- **Cursor**: `.cursor/hooks.json` (project) or `~/.cursor/hooks.json` (user),
  e.g. `{"version": 1, "hooks": {"afterFileEdit": [{"command": "..."}]}}`; events
  include `beforeShellExecution`, `afterFileEdit`, `preToolUse`, `postToolUse`,
  `postToolUseFailure`, `stop`; JSON on stdin.

### Tests
Plugin tests, from the repository root `agent-fail-guard/`:

    python -m unittest discover -s tests -v

Core tests, from the repository root:

    python -m unittest discover -s scripts/tests -p "test_fail_guard.py" -v

The integration test `test_integration_analyze_reads_plugin_and_hook_dropped_events`
needs `scripts/fail_guard_analyze.py` beside the plugin directory or under
`scripts/` inside it, and therefore runs only in the repository layout. In an
installed copy under `$HERMES_HOME/plugins` it skips itself (`skipTest`, only
visible with `-v`); the `totals.invalid_lines == 0` and
`quellen.hook_dropped == 1` assertions are then not executed. That is a skip,
not a regression.

Syntax check:

    python -m py_compile __init__.py scripts/fail_guard_collect.py scripts/fail_guard_analyze.py

### Open point
`__pycache__/` in `agent-fail-guard/` and `agent-fail-guard/tests/` is left
untouched (not part of this delivery, not cleaned up).

## Deutsch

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
Das Repo enthält zusätzlich den zweistufigen Kern unter `scripts/`:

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
- `scripts/tests/test_fail_guard.py`.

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

Der Integrationstest `test_integration_analyze_reads_plugin_and_hook_dropped_events`
braucht `scripts/fail_guard_analyze.py` neben dem Plugin-Verzeichnis oder unter
`scripts/` darin und läuft daher nur in der Repo-Lage. In einer installierten
Kopie unter `$HERMES_HOME/plugins` überspringt er sich selbst (`skipTest`, nur
mit `-v` sichtbar); die Prüfungen `totals.invalid_lines == 0` und
`quellen.hook_dropped == 1` laufen dann nicht. Das ist ein Skip, kein
Regressionsbefund.

Syntaxprüfung:

    python -m py_compile __init__.py scripts/fail_guard_collect.py scripts/fail_guard_analyze.py

### Offener Punkt
`__pycache__/` in `agent-fail-guard/` und `agent-fail-guard/tests/` bleibt
unangetastet (nicht Teil dieser Lieferung, nicht aufgeräumt).
