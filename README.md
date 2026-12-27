# agent-fail-guard

English | [Deutsch](README.de.md)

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
The repository also carries the three-stage core under `scripts/`:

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
- `scripts/fail_guard_wiki.py` - stage C, turns approved report signatures into
  wiki pages and derives `decisions.jsonl` (see "Stage C" below); flags
  `--report`, `--wiki`, `--approvals`, `--decisions`, `--apply`, `--active`,
  `--scope`, `--text`, `--limit`, `--today`.
- `scripts/tests/test_fail_guard.py` and `scripts/tests/test_fail_guard_wiki.py`.

### Stage C: approved findings in the wiki

`scripts/fail_guard_wiki.py` writes one wiki page per approved signature plus
an index page and a derived `decisions.jsonl`. Without `--apply` it prints a
preview (what would be new, unchanged, skipped, candidate) and writes nothing.

Flags: `--report <json>` (required unless `--active`), `--wiki <dir>` (target
folder for the pages, e.g. `memory/default` of the wiki), `--approvals <path>`,
`--decisions <path>` (JSONL; default `decisions.jsonl` next to
`--approvals`), `--apply`, `--active [--scope global|project:<name>]
[--text "<error text>"] [--limit N, default 3]`, `--today YYYY-MM-DD` (tests
and determinism, default today). Exit codes as in stage B: 0 ok, 1 input
error, 2 tool error.

`approvals.json` has the shape
`{"signatures": {"<sig>": {"approved_at": "YYYY-MM-DD", "note": "..."}}}`.
Optional per entry: `shelf_life` (`durable`|`dated`), `ttl_days`, `scope`
(`global`|`project:<name>`), `statement` (defaults to the signature).
Signatures not listed are not written and are counted as candidates in the run
report.

Shelf life (deterministic, first match): 1 approval override; 2 `quota_blocked`
-> dated, 7 days; 3 `gate_failed` -> dated, 30 days; 4 text signal in signature
or statement (digit, ISO date, version `x.y`, credit/quota/kontingent/guthaben,
model name with `/`, port, path) -> dated, 14 days; 5 `contract_error`,
`capability_blocked`, `hypothesis_wrong`, `technique_failed` -> durable; 6
anything else only with an override, otherwise skipped and reported. Dated:
`expires_at = approved_at + ttl_days`, `review_interval_days = ttl_days`.
Durable: `ttl_days` null, `expires_at` null, `review_interval_days` 365.

Each page is `fail-guard-<slug>.md` in `--wiki` (slug from the signature,
lowercased, non-alphanumeric to `-`, collapsed, 48 characters max; on slug
collision 8 hex of `sha256(sig)` are appended). Frontmatter: `title` (no
characters from `<>:"/\|?*#`), `spine: memory`, `type: memory`,
`status: verified`, `owner: default`, `source: fail-guard`, `last_verified`,
`review_interval_days`, `tags: [fail-guard, <class>]`, `signature`, `class`,
`shelf_life`, `expires_at`, `approved_at`, `report` (file stem of the report),
`event_ids` when present in the report. Body sections: `## Regel` (statement),
`## Vorschlag` (suggestion for the class from the report), `## Belege` (signature,
class, count, sources), `## Historie` (append-only
`- **YYYY-MM-DD**: freigegeben (note)`). The index page
`fail-guard-erkenntnisse.md` lists `- [[fail-guard-<slug>]] - <statement>`
sorted by signature. Applying the same input twice changes nothing on the
second run.

`decisions.jsonl` is derived and never edited by hand: one line per approved
signature with `id`, `signature`, `statement`, `class`, `scope`, `expires_at`,
`ttl_days`, `approved_at`, `wiki` (relative path
`memory/default/fail-guard-<slug>.md`), `occurrences`, `event_ids`. On every
`--apply` the whole file is rebuilt, sorted by `id`, without duplicates.
Approved signatures from earlier runs that are no longer in the report are
kept as long as their approval exists.

Query: `--active` reads `decisions.jsonl`, keeps entries where `expires_at` is
null or later than `--today` and whose scope is `global` or equals the requested
`--scope`, filters `--text` by keyword overlap (signature + statement,
lowercased, words of 4+ characters) and prints at most `--limit` lines of
`id | signature | statement | scope | expires_at`. Exit 0 also with zero hits.
Tests only work in temporary directories; the real wiki folder is never
written by the test suite.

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
    python -m unittest scripts/tests/test_fail_guard_wiki.py -v

The integration test `test_integration_analyze_reads_plugin_and_hook_dropped_events`
needs `scripts/fail_guard_analyze.py` beside the plugin directory or under
`scripts/` inside it, and therefore runs only in the repository layout. In an
installed copy under `$HERMES_HOME/plugins` it skips itself (`skipTest`, only
visible with `-v`); the `totals.invalid_lines == 0` and
`quellen.hook_dropped == 1` assertions are then not executed. That is a skip,
not a regression.

Syntax check:

    python -m py_compile __init__.py scripts/fail_guard_collect.py scripts/fail_guard_analyze.py scripts/fail_guard_wiki.py

### Open point
`__pycache__/` in `agent-fail-guard/` and `agent-fail-guard/tests/` is left
untouched (not part of this delivery, not cleaned up).
