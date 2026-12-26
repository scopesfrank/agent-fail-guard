"""Fail-Guard plugin for Hermes: event-based error capture (DESIGN.md v1.6, A2).

Three observer hooks, fail-open and offline (stdlib only, no network, no pip):

  post_tool_call              -> quelle "hook_tool"   (suppressed only for status == "ok")
  on_kanban_worker_exited     -> quelle "hook_kanban"
  on_kanban_worker_stale_claim-> quelle "hook_kanban"

Every event is written to the shared store
``<LOCALAPPDATA>/hermes/logs/fail_guard/events.jsonl`` (or
``$FAIL_GUARD_HOME/events.jsonl`` when that variable is set) under the SAME lock as
collect (``events.jsonl.lock``, ``msvcrt.locking(fd, LK_NBLCK, 1)``). The hook
path uses exactly one lock attempt, no retry and no sleep; if the lock is busy
or the write fails the event is dropped and counted in
``hook_dropped.counter`` next to the store. On the next successful lock the
counter produces one complete ``hook_dropped`` record (with ``meta.dropped_min``)
and is reset. No silent loss, no event without the lock.

Only ``status == "ok"`` is suppressed on ``post_tool_call``; a missing, empty or
``None`` status still writes an event (status is then ``""``).

Deliberate second copy (sync duty): the DESIGN.md §4 helpers in this module
(redaction, ``event_id``, meta whitelist, append contract, lock, drop counter)
are an independent copy of ``scripts/fail_guard_collect.py``, NOT an import.
The plugin is installed into ``$HERMES_HOME/plugins`` and must not depend on
the scripts directory. Every change to the §4 contract has to be applied to
both files in the same change.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

try:  # Windows lock, single mechanism (DESIGN.md §4)
    import msvcrt
except ImportError:  # pragma: no cover - Hermes runs on Windows here
    msvcrt = None

log = logging.getLogger("agent-fail-guard")

TEXT_MAX = 500
ZEILE_MAX_BYTES = 64 * 1024
DROP_ZAEHLER_NAME = "hook_dropped.counter"

# meta whitelist (DESIGN.md §4): every other key is dropped on write.
META_WHITELIST = ("job_id", "task_id", "profile", "session_id", "tool_name", "status",
                  "outcome", "exit_code", "error_type", "heartbeat_stale", "retry_status",
                  "invalid_lines", "dropped_min")

_HOME = Path(os.path.expanduser("~"))
_APP = Path(os.environ.get("LOCALAPPDATA") or (_HOME / "AppData" / "Local")) / "hermes"
# One store for all writers (DESIGN.md §4). FAIL_GUARD_HOME wins over the Hermes
# default so the harness-neutral scripts share the same events.jsonl.
_EVENTS_PATH = ((Path(os.environ["FAIL_GUARD_HOME"]).expanduser()
                 if os.environ.get("FAIL_GUARD_HOME") else _APP / "logs" / "fail_guard")
                / "events.jsonl")

_TZ = datetime.now().astimezone().tzinfo or timezone.utc

# Redaction before truncation, fixed order (DESIGN.md §4): Bearer first, then JWT,
# then keyword/secret, then e-mail.
_REDAKTION = (
    (re.compile(r"Bearer\s+\S+", re.I), "<REDACTED>"),
    (re.compile(r"[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), "<REDACTED>"),
    (re.compile(r"(api[_-]?key|token|secret|password|passwd|authorization|bearer"
                r"|sk-[A-Za-z0-9_-]{8,})\s*[:=]?\s*\S*", re.I), "<REDACTED>"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "<MAIL>"),
)

# Monotonic per-session run counter for the reference (DESIGN.md §4).
_ZAEHLER: dict[str, int] = {}
_ZAEHLER_LOCK = threading.Lock()


class SperreBelegt(Exception):
    """Lock not acquired (the hook path turns that into a counted drop)."""


def _jetzt() -> str:
    return datetime.now(_TZ).isoformat(timespec="seconds")


def _events_pfad() -> Path:
    return _EVENTS_PATH


def _wert(v: object) -> object:
    """meta value: keep scalars, turn None into ''."""
    if v is None:
        return ""
    if isinstance(v, (bool, int, float)):
        return v
    return str(v)


def _s(v: object) -> str:
    return "" if v is None else str(v)


def _redigiere(text: object) -> str:
    s = "" if text is None else str(text)
    for muster, ersatz in _REDAKTION:
        s = muster.sub(ersatz, s)
    return s


def _saeubern(text: object) -> str:
    """Redact, then newlines/tabs to spaces, then cut to 500 characters."""
    s = _redigiere(text)
    for alt, neu in (("\r\n", " "), ("\n", " "), ("\r", " "), ("\t", " ")):
        s = s.replace(alt, neu)
    return s.strip()[:TEXT_MAX]


def _event_id(quelle: str, referenz: str, ts: str, text: str) -> str:
    roh = f"{quelle}|{referenz}|{ts}|{text}".encode("utf-8")
    return hashlib.sha256(roh).hexdigest()[:32]


def _meta_gefiltert(meta: dict | None) -> dict:
    return {k: v for k, v in (meta or {}).items() if k in META_WHITELIST}


def _naechste_referenz(basis: str) -> str:
    """session_id (or task_id) plus monotonic run counter: ``<basis>#<n>``."""
    schluessel = str(basis or "")
    with _ZAEHLER_LOCK:
        naechste = _ZAEHLER.get(schluessel, 0) + 1
        _ZAEHLER[schluessel] = naechste
    return f"{schluessel}#{naechste}"


def _baue_event(quelle: str, *, referenz: str, ts: str, objekt: str = "",
                klassen_hinweis: str = "", text: object = "",
                meta: dict | None = None) -> dict:
    text_fertig = _saeubern(text)
    return {
        "v": 1,
        "event_id": _event_id(quelle, referenz, ts, text_fertig),
        "ts": ts,
        "quelle": quelle,
        "referenz": referenz,
        "objekt": str(objekt or ""),
        "klassen_hinweis": str(klassen_hinweis or ""),
        "text": text_fertig,
        "meta": _meta_gefiltert(meta),
    }


def _hook_dropped_event(zaehler: int, ts: str, referenz: str) -> dict:
    """Complete hook_dropped record from the A2 special form."""
    return {
        "v": 1,
        "event_id": _event_id("hook_dropped", str(referenz), ts, ""),
        "ts": ts,
        "quelle": "hook_dropped",
        "referenz": str(referenz),
        "objekt": "",
        "klassen_hinweis": "",
        "text": "",
        "meta": {"dropped_min": int(zaehler)},
    }


class _HookLock:
    """events.jsonl.lock via one msvcrt.locking(fd, LK_NBLCK, 1) call.

    No retry, no sleep (hook path, DESIGN.md §4). The lock lives on the open
    file handle and vanishes on process crash; the lock file itself stays.
    """

    def __init__(self, pfad: Path) -> None:
        self.pfad = pfad
        self._fd: int | None = None

    def __enter__(self) -> "_HookLock":
        self.pfad.parent.mkdir(parents=True, exist_ok=True)
        if msvcrt is None:  # pragma: no cover - Windows-only
            raise SperreBelegt("msvcrt fehlt - Fail-Guard ist Windows-only")
        try:
            fd = os.open(str(self.pfad), os.O_CREAT | os.O_RDWR)
        except OSError as exc:
            raise SperreBelegt(f"Lock-Datei nicht anlegbar: {exc}") from exc
        try:
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            os.close(fd)
            raise SperreBelegt(f"Schreibsperre {self.pfad.name} belegt: {exc}") from exc
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._fd is not None:
            try:
                try:
                    os.lseek(self._fd, 0, os.SEEK_SET)
                    msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            finally:
                os.close(self._fd)
                self._fd = None


def _append(pfad: Path, events: list[dict]) -> None:
    """Append contract (DESIGN.md §4): O_APPEND|O_BINARY, one write per event."""
    if not events:
        return
    daten_liste: list[bytes] = []
    for ev in events:
        zeile = json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n"
        daten = zeile.encode("utf-8")
        if len(daten) > ZEILE_MAX_BYTES:
            raise ValueError(f"Event-Zeile > {ZEILE_MAX_BYTES} Bytes")
        daten_liste.append(daten)
    braucht_umbruch = False
    if pfad.is_file() and pfad.stat().st_size > 0:
        with pfad.open("rb") as fh:
            fh.seek(-1, os.SEEK_END)
            braucht_umbruch = fh.read(1) != b"\n"
    fd = os.open(str(pfad),
                 os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o644)
    try:
        if braucht_umbruch:
            os.write(fd, b"\n")
        for daten in daten_liste:
            os.write(fd, daten)
    finally:
        os.close(fd)


def _drop_zaehler_pfad(events_pfad: Path) -> Path:
    return events_pfad.with_name(DROP_ZAEHLER_NAME)


def _drop_zaehler_lesen(zaehler_pfad: Path) -> int:
    if not zaehler_pfad.is_file():
        return 0
    try:
        daten = json.loads(zaehler_pfad.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return 0
    if not isinstance(daten, dict):
        return 0
    n = daten.get("n")
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        return 0
    return n


def _drop_zaehler_setzen(zaehler_pfad: Path, n: int, seit: str) -> None:
    try:
        zaehler_pfad.parent.mkdir(parents=True, exist_ok=True)
        zaehler_pfad.write_text(
            json.dumps({"n": int(n), "seit": seit}, ensure_ascii=False) + "\n",
            encoding="utf-8", newline="\n")
    except OSError:
        pass


def _drop_zaehlen(zaehler_pfad: Path, seit: str) -> int:
    """Read-modify-write without lock (minimum semantics); never raises."""
    try:
        n = _drop_zaehler_lesen(zaehler_pfad) + 1
        alt_seit = seit
        try:
            alt = json.loads(zaehler_pfad.read_text(encoding="utf-8"))
            if isinstance(alt, dict) and isinstance(alt.get("seit"), str) and alt["seit"]:
                alt_seit = alt["seit"]
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            pass
        _drop_zaehler_setzen(zaehler_pfad, n, alt_seit)
        return n
    except Exception:  # fail-open: a broken counter must never break the caller
        return 0


def _hook_append(events_pfad: Path, event: dict, *, session_id: str = "") -> bool:
    """Hook write path: (a) lock, (b) dropped record + reset, (c) event, (d) unlock.

    Any failure ends as a counted drop (minimum semantics), never as silent loss
    and never as an event written without the lock.
    """
    zp = _drop_zaehler_pfad(events_pfad)
    moment = _jetzt()
    try:
        with _HookLock(events_pfad.with_name(events_pfad.name + ".lock")):
            stand = _drop_zaehler_lesen(zp)
            if stand > 0:
                ref = _naechste_referenz(session_id or "hook")
                _append(events_pfad, [_hook_dropped_event(stand, moment, ref)])
                _drop_zaehler_setzen(zp, 0, moment)
            _append(events_pfad, [event])
        return True
    except Exception as exc:  # lock busy, write error or any other failure -> drop
        log.debug("agent-fail-guard: Drop statt Verlust: %s", exc)
        _drop_zaehlen(zp, moment)
        return False


# ---------------------------------------------------------------------------
# Hooks (A2)
# ---------------------------------------------------------------------------
def _on_post_tool_call(**kwargs: object) -> None:
    """Observer, fail-open: only status == "ok" is suppressed.

    A missing, empty or None status still produces an event; status is then ""
    in klassen_hinweis and meta. args and result are never read, so they can
    never reach the event.
    """
    try:
        status = kwargs.get("status")
        if status == "ok":
            return None
        status_text = _s(status)
        tool_name = _s(kwargs.get("tool_name"))
        error_type = _s(kwargs.get("error_type"))
        error_message = kwargs.get("error_message")
        session_id = _s(kwargs.get("session_id"))
        task_id = _s(kwargs.get("task_id"))
        tool_call_id = kwargs.get("tool_call_id")
        if tool_call_id:
            referenz = str(tool_call_id)
        else:
            referenz = _naechste_referenz(session_id or "hook")
        event = _baue_event(
            "hook_tool",
            referenz=referenz,
            ts=_jetzt(),
            objekt=task_id,
            klassen_hinweis=status_text,
            text=error_message,
            meta={"tool_name": tool_name, "status": status_text, "error_type": error_type,
                  "session_id": session_id, "task_id": task_id},
        )
        _hook_append(_events_pfad(), event, session_id=session_id)
    except Exception as exc:  # observer must never block the caller
        log.debug("agent-fail-guard: post_tool_call Hook-Fehler: %s", exc)
    return None


def _on_kanban_worker_exited(**kwargs: object) -> None:
    """Observer: outcome, exit_kind, exit_code, worker_pid, task_id."""
    try:
        task_id = _s(kwargs.get("task_id"))
        outcome = _s(kwargs.get("outcome"))
        exit_kind = _s(kwargs.get("exit_kind"))
        exit_code = kwargs.get("exit_code")
        worker_pid = kwargs.get("worker_pid")
        run_id = kwargs.get("run_id")
        if run_id not in (None, ""):
            referenz = str(run_id)
        else:
            referenz = _naechste_referenz(task_id or "kanban")
        text = f"outcome={outcome} exit_kind={exit_kind} exit_code={exit_code} worker_pid={worker_pid}"
        event = _baue_event(
            "hook_kanban",
            referenz=referenz,
            ts=_jetzt(),
            objekt=task_id,
            klassen_hinweis=outcome,
            text=text,
            meta={"task_id": task_id, "outcome": outcome, "exit_code": _wert(exit_code)},
        )
        _hook_append(_events_pfad(), event, session_id=task_id)
    except Exception as exc:
        log.debug("agent-fail-guard: on_kanban_worker_exited Hook-Fehler: %s", exc)
    return None


def _on_kanban_worker_stale_claim(**kwargs: object) -> None:
    """Observer: task_id, heartbeat_stale, retry_status."""
    try:
        task_id = _s(kwargs.get("task_id"))
        heartbeat_stale = kwargs.get("heartbeat_stale")
        retry_status = _s(kwargs.get("retry_status"))
        run_id = kwargs.get("run_id")
        if run_id not in (None, ""):
            referenz = str(run_id)
        else:
            referenz = _naechste_referenz(task_id or "kanban")
        text = f"heartbeat_stale={heartbeat_stale} retry_status={retry_status}"
        event = _baue_event(
            "hook_kanban",
            referenz=referenz,
            ts=_jetzt(),
            objekt=task_id,
            klassen_hinweis=retry_status,
            text=text,
            meta={"task_id": task_id, "heartbeat_stale": _wert(heartbeat_stale),
                  "retry_status": retry_status},
        )
        _hook_append(_events_pfad(), event, session_id=task_id)
    except Exception as exc:
        log.debug("agent-fail-guard: on_kanban_worker_stale_claim Hook-Fehler: %s", exc)
    return None


def register(ctx: object) -> None:
    """Register the three A2 hooks; never raises into the host."""
    hooks = (
        ("post_tool_call", _on_post_tool_call),
        ("on_kanban_worker_exited", _on_kanban_worker_exited),
        ("on_kanban_worker_stale_claim", _on_kanban_worker_stale_claim),
    )
    for name, callback in hooks:
        try:
            ctx.register_hook(name, callback)
        except Exception as exc:
            log.warning("agent-fail-guard: Hook %s nicht registriert: %s", name, exc)
