#!/usr/bin/env python3
"""Tests fuer den Fail-Guard-Kern (Lauf 1d, DESIGN.md v1.5): collect + analyze.

Neu in 1d (v1.5 §6, Aenderungen P1-P3): Still-Lauf ohne Rewrite (Hauptdatei
byte-identisch und ungeschrieben, mtime unveraendert, letzter_lauf trotzdem
aktualisiert), Still-Lauf mit Verwerfungen (volle Schrittfolge 3+4), neue Events nur
per O_APPEND, Hauptdatei ohne Schluss-Newline (Append setzt \n, Bestand unveraendert),
Zeitkonvention (Offset +01:00/+02:00 desselben Moments vergleichen identisch;
ts ohne Offset = Maschinenzone), Redaktions-Idempotenz, Ein-Lesung mit
lade_events-Aufrufszaehler, fremde Zeile mit Bearer im Roh-Text.

Alle Fixtures liegen in temporaeren Verzeichnissen; die echten DBs unter
%LOCALAPPDATA%/hermes werden nie geoeffnet. stdlib-only, kein Netz.

Pflichtabdeckung v1.3 §6: Vollscan-Dedup (zweiter Lauf schreibt nichts neu; alte-ts-Zeile
wird erfasst = A1; korrigierte Zeile -> zweite Fassung = A2), gesehen-TTL 70 Tage,
Verwerfen > 60 Tage mit Hinweis, Zeile ohne parsebaren ts bleibt, 4a-Altzeilenfilter,
trend_vorperiode null ab --tage > 30, Konkurrenztest zweigeteilt (Lock gehalten -> Drop
+ Hauptdatei byte-identisch; nach Freigabe + os.replace -> Append in der neuen Datei),
hook_dropped (Schema-valid, quellen.hook_dropped, nicht totals.events, dropped_min
fensterbezogen), kein O_EXCL-Fallback, event_id-Formel inkl. Referenz-Fallback,
alle Signatur-Regeln, jede §13a-Klasse inkl. Grenzfall, Cross-Source-Korrelation
(DB gewinnt), Wiederholfall/Trend, Redaktion, Schema-Validierung (invalid_lines),
Report-JSON-Schema (fail-guard-report/1), Exit-Codes 0/1/2 beider Skripte.

Ersetzt gegenueber v1.2 (ausdruecklich): Ueberlapp-/48-h-Dedup, 7-Tage-TTL, Rotation,
Literal-Golden. Golden-Report: scripts/tests/golden/fail_guard_report_golden.json
(Datei wird ersetzt, nicht ergaenzt; Test liest sie, kein Literal im Code).

Aufruf:  python -m unittest discover -s scripts/tests -p "test_fail_guard.py" -v
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SKRIPTE = ROOT / "scripts"
COLLECT = SKRIPTE / "fail_guard_collect.py"
ANALYZE = SKRIPTE / "fail_guard_analyze.py"
sys.path.insert(0, str(SKRIPTE))

import fail_guard_analyze as fga  # noqa: E402
import fail_guard_collect as fgc  # noqa: E402

BEZUG = "2026-12-26"
IM_FENSTER = "2026-12-25T10:00:00+01:00"
VORPERIODE = "2026-12-15T10:00:00+01:00"
AELTER_ALS_60_TAGE = "2026-11-01T10:00:00+01:00"
FENSTER_VON = "2026-12-19T23:59:59+01:00"
FENSTER_BIS = "2026-12-26T23:59:59+01:00"
GOLDEN_DATEI = SKRIPTE / "tests" / "golden" / "fail_guard_report_golden.json"
EVENT_SCHLUESSEL = {"v", "event_id", "ts", "quelle", "referenz", "objekt",
                    "klassen_hinweis", "text", "meta"}


def iso_vor_tagen(tage: float) -> str:
    """ISO-Zeitstempel relativ zu jetzt (fuer Retentionstests ohne festes Datum)."""
    return (datetime.now().astimezone() - timedelta(days=tage)).isoformat(timespec="seconds")


def lauf(skript: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(skript), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
    )


_HALTER_CODE = (
    "import sys, time\n"
    "try:\n"
    "    import msvcrt\n"
    "except ImportError:\n"
    "    msvcrt = None\n"
    "if msvcrt is None:\n"
    "    print('NOMSVCRT', flush=True)\n"
    "    sys.exit(3)\n"
    "fh = open(sys.argv[1], 'a+b')\n"
    "fh.write(b'\\0')\n"
    "fh.flush()\n"
    "fh.seek(0)\n"
    "msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)\n"
    "print('LOCKED', flush=True)\n"
    "time.sleep(30)\n"
)


def _sperre_halten(sperre: Path) -> subprocess.Popen:
    """Hilfsprozess, der den msvcrt-Lock auf sperre haelt (fuer die Sperr-/Konkurrenztests)."""
    return subprocess.Popen(
        [sys.executable, "-c", _HALTER_CODE, str(sperre)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
    )


def jetzt_epoch(versatz_sekunden: int = 0) -> int:
    return int(time.time()) + versatz_sekunden


class TempMixin:
    def mache_tmp(self) -> Path:
        tmp = tempfile.TemporaryDirectory(prefix="failguard_")
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name)


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------
def cron_db_anlegen(pfad: Path) -> None:
    conn = sqlite3.connect(str(pfad))
    try:
        conn.execute(
            "CREATE TABLE executions ("
            "id TEXT PRIMARY KEY, job_id TEXT NOT NULL, status TEXT NOT NULL, "
            "error TEXT, finished_at TEXT, claimed_at TEXT NOT NULL)")
        conn.commit()
    finally:
        conn.close()


def kanban_db_anlegen(pfad: Path) -> None:
    conn = sqlite3.connect(str(pfad))
    try:
        conn.execute(
            "CREATE TABLE task_runs ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, profile TEXT, "
            "status TEXT NOT NULL DEFAULT '', started_at INTEGER, ended_at INTEGER, "
            "outcome TEXT, summary TEXT, error TEXT)")
        conn.commit()
    finally:
        conn.close()


def cron_zeile(pfad: Path, rid: str, *, job_id: str = "job-a", status: str = "failed",
               fehler: str = "boom", finished_at: str = IM_FENSTER) -> None:
    conn = sqlite3.connect(str(pfad))
    try:
        conn.execute(
            "INSERT INTO executions (id, job_id, status, error, finished_at, claimed_at) "
            "VALUES (?,?,?,?,?,?)", (rid, job_id, status, fehler, finished_at, finished_at))
        conn.commit()
    finally:
        conn.close()


def kanban_zeile(pfad: Path, *, task_id: str = "t_1", profil: str = "gpt",
                 outcome: str = "crashed", fehler: str | None = "pid 1234 exited with code 1",
                 summary: str | None = None, ended_at: int | None = None,
                 rid: int | None = None) -> int:
    if ended_at is None:
        ended_at = jetzt_epoch(-3600)
    conn = sqlite3.connect(str(pfad))
    try:
        spalten = ("task_id, profile, status, started_at, ended_at, outcome, summary, error")
        werte = [task_id, profil, outcome, ended_at - 60, ended_at, outcome, summary, fehler]
        if rid is not None:
            spalten = "id, " + spalten
            werte = [rid] + werte
        platzhalter = ",".join("?" * len(werte))
        cur = conn.execute(f"INSERT INTO task_runs ({spalten}) VALUES ({platzhalter})", werte)
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def sql(pfad: Path, anweisung: str, parameter: tuple = ()) -> None:
    conn = sqlite3.connect(str(pfad))
    try:
        conn.execute(anweisung, parameter)
        conn.commit()
    finally:
        conn.close()


def event(ts: str, text: str, *, quelle: str = "cron_exec", ref: str = "ref-1",
          objekt: str = "job-a", hinweis: str = "failed", meta: dict | None = None) -> dict:
    meta = meta or {}
    return {"v": 1,
            "event_id": fgc.event_id(quelle, ref, ts, text),
            "ts": ts, "quelle": quelle, "referenz": ref, "objekt": objekt,
            "klassen_hinweis": hinweis, "text": text, "meta": meta}


def jsonl_schreiben(pfad: Path, events: list) -> None:
    pfad.parent.mkdir(parents=True, exist_ok=True)
    with pfad.open("w", encoding="utf-8", newline="\n") as fh:
        for ev in events:
            fh.write((ev if isinstance(ev, str) else json.dumps(ev, ensure_ascii=False)) + "\n")


def zeilen_lesen(pfad: Path) -> list[str]:
    if not pfad.is_file():
        return []
    return [z for z in pfad.read_text(encoding="utf-8").splitlines() if z.strip()]


# --------------------------------------------------------------------------
# Collector
# --------------------------------------------------------------------------
class CollectTest(TempMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = self.mache_tmp()
        self.cron = self.tmp / "executions.db"
        self.kanban = self.tmp / "kanban.db"
        cron_db_anlegen(self.cron)
        kanban_db_anlegen(self.kanban)
        self.events = self.tmp / "logs" / "events.jsonl"
        self.state = self.tmp / "logs" / "ingest_state.json"
        self.zaehler = self.tmp / "logs" / fgc.DROP_ZAEHLER_NAME
        self.basis = ["--cron-db", str(self.cron), "--kanban-db", str(self.kanban),
                      "--events", str(self.events), "--state", str(self.state)]

    def collect(self, *extra: str) -> subprocess.CompletedProcess:
        return lauf(COLLECT, *self.basis, *extra)

    def events_gelesen(self) -> list[dict]:
        return [json.loads(z) for z in zeilen_lesen(self.events)]

    def zustand(self) -> dict:
        return json.loads(self.state.read_text(encoding="utf-8"))

    # --- Vollscan / Grundverhalten -----------------------------------------
    def test_erstlauf_nimmt_alle_treffer_und_ignoriert_andere(self) -> None:
        cron_zeile(self.cron, "c1", status="failed")
        cron_zeile(self.cron, "c2", status="missed")
        cron_zeile(self.cron, "c3", status="unknown")
        cron_zeile(self.cron, "c4", status="completed")
        cron_zeile(self.cron, "c5", status="cancelled")
        kanban_zeile(self.kanban, outcome="crashed", task_id="t_1", profil="gpt")
        kanban_zeile(self.kanban, outcome="rate_limited", task_id="t_2")
        kanban_zeile(self.kanban, outcome="timed_out", task_id="t_3")
        kanban_zeile(self.kanban, outcome="gave_up", task_id="t_4")
        kanban_zeile(self.kanban, outcome="completed", task_id="t_5")
        kanban_zeile(self.kanban, outcome="blocked", task_id="t_6")

        r = self.collect()
        self.assertEqual(r.returncode, 0, r.stderr)
        evs = self.events_gelesen()
        self.assertEqual(len(evs), 7)
        for e in evs:
            self.assertEqual(set(e), EVENT_SCHLUESSEL)
            self.assertEqual(e["v"], 1)
            self.assertEqual(len(e["event_id"]), 32)

        cron_evs = [e for e in evs if e["quelle"] == "cron_exec"]
        self.assertEqual([e["referenz"] for e in cron_evs], ["c1", "c2", "c3"])
        self.assertEqual([e["klassen_hinweis"] for e in cron_evs], ["failed", "missed", "unknown"])
        self.assertEqual(cron_evs[0]["objekt"], "job-a")
        self.assertEqual(cron_evs[0]["ts"], IM_FENSTER)
        self.assertEqual(cron_evs[0]["text"], "boom")
        self.assertEqual(cron_evs[0]["meta"], {"job_id": "job-a", "status": "failed"})

        kb = [e for e in evs if e["quelle"] == "kanban_run"]
        self.assertEqual(kb[0]["objekt"], "t_1")
        self.assertEqual(kb[0]["referenz"], "1")
        self.assertEqual(kb[0]["klassen_hinweis"], "crashed")
        self.assertEqual(kb[0]["meta"]["profile"], "gpt")
        self.assertEqual(kb[0]["meta"]["outcome"], "crashed")
        self.assertIsNotNone(fga._parse_ts(kb[0]["ts"]))

        # Zustand v1.3: {schema, gesehen, letzter_lauf} - keine Altfelder
        z = self.zustand()
        self.assertEqual(set(z), {"schema", "gesehen", "letzter_lauf"})
        self.assertEqual(z["schema"], "fail-guard-ingest/1")
        self.assertEqual(len(z["gesehen"]), 7)
        for ts in z["gesehen"].values():
            self.assertIsNotNone(fga._parse_ts(ts))
        self.assertEqual(z["letzter_lauf"]["verworfen"], 0)
        self.assertIsNotNone(fga._parse_ts(z["letzter_lauf"]["ts"]))

    def test_event_id_formel(self) -> None:
        cron_zeile(self.cron, "c1", fehler="kaputt")
        self.assertEqual(self.collect().returncode, 0)
        e = self.events_gelesen()[0]
        erwartet = hashlib.sha256(f"cron_exec|c1|{IM_FENSTER}|kaputt".encode("utf-8")).hexdigest()[:32]
        self.assertEqual(e["event_id"], erwartet)

    def test_event_id_128_bit(self) -> None:
        kennung = fgc.event_id("hook_tool", "call-1", IM_FENSTER, "boom")
        self.assertEqual(len(kennung), 32)
        int(kennung, 16)  # gueltiges Hex

    def test_hook_event_ohne_tool_call_id_kollidiert_nicht(self) -> None:
        """Zwei Hook-Events gleicher Sekunde ohne tool_call_id -> verschiedene event_id."""
        zaehler: dict = {}
        a = fgc.hook_event_von("hook_tool", "sess-1", zaehler, ts=IM_FENSTER,
                               objekt="task-1", klassen_hinweis="error",
                               text="boom", meta={"tool_name": "terminal", "status": "error"})
        b = fgc.hook_event_von("hook_tool", "sess-1", zaehler, ts=IM_FENSTER,
                               objekt="task-1", klassen_hinweis="error",
                               text="boom", meta={"tool_name": "terminal", "status": "error"})
        self.assertNotEqual(a["event_id"], b["event_id"])
        self.assertEqual(a["referenz"], "sess-1#1")
        self.assertEqual(b["referenz"], "sess-1#2")
        self.assertEqual(a["ts"], b["ts"])
        self.assertEqual(a["text"], b["text"])
        self.assertEqual(a["meta"]["session_id"], "sess-1")
        # mit tool_call_id gewinnt die tool_call_id (stabile Referenz)
        c = fgc.hook_event_von("hook_tool", "sess-1", zaehler, ts=IM_FENSTER,
                               tool_call_id="call-9", text="boom")
        self.assertEqual(c["referenz"], "call-9")
        # Zaehler ist je Session getrennt monoton
        d = fgc.hook_event_von("hook_tool", "sess-2", zaehler, ts=IM_FENSTER, text="boom")
        self.assertEqual(d["referenz"], "sess-2#1")
        self.assertEqual(zaehler["sess-1"], 2)

    def test_hook_event_id_formel_mit_fallback_referenz(self) -> None:
        zaehler: dict = {}
        ev = fgc.hook_event_von("hook_tool", "s7", zaehler, ts=IM_FENSTER, text="rot",
                                meta={"status": "error", "boese": "x"})
        erwartet = hashlib.sha256(
            f"hook_tool|s7#1|{IM_FENSTER}|rot".encode("utf-8")).hexdigest()[:32]
        self.assertEqual(ev["event_id"], erwartet)
        self.assertEqual(ev["meta"], {"status": "error", "session_id": "s7"})

    def test_zweiter_lauf_schreibt_nichts_neu_vollscan_dedup(self) -> None:
        """Vollscan-Dedup: zweiter Lauf bei unveraenderten Daten schreibt nichts neu."""
        cron_zeile(self.cron, "c1")
        kanban_zeile(self.kanban, outcome="crashed")
        self.assertEqual(self.collect().returncode, 0)
        self.assertEqual(len(self.events_gelesen()), 2)

        r2 = self.collect()
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(len(self.events_gelesen()), 2)
        self.assertIn("0 neue(s) Event(s)", r2.stdout)

        cron_zeile(self.cron, "c2", fehler="neu")
        kanban_zeile(self.kanban, outcome="timed_out", task_id="t_2")
        r3 = self.collect()
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertEqual(len(self.events_gelesen()), 4)
        self.assertIn("2 neue(s) Event(s)", r3.stdout)
        self.assertEqual(len(self.zustand()["gesehen"]), 4)

    def test_vollscan_erfasst_zeile_mit_altem_ts_A1(self) -> None:
        """A1: INSERT-Backfill mit altem ts (innerhalb 60 Tagen) wird erfasst."""
        for i in range(250):
            kanban_zeile(self.kanban, outcome="crashed", task_id=f"t_{i}")
        self.assertEqual(self.collect().returncode, 0)
        self.assertEqual(len(self.events_gelesen()), 250)

        alt_ts = jetzt_epoch(-20 * 86400)
        kanban_zeile(self.kanban, outcome="crashed", task_id="t_backfill",
                     fehler="alte fehlerzeile nachgetragen", ended_at=alt_ts)
        r = self.collect()
        self.assertEqual(r.returncode, 0, r.stderr)
        evs = self.events_gelesen()
        self.assertEqual(len(evs), 251)
        self.assertEqual(evs[-1]["referenz"], "251")
        self.assertEqual(evs[-1]["text"], "alte fehlerzeile nachgetragen")
        self.assertLess(fga._parse_ts(evs[-1]["ts"]), datetime.now().astimezone())

    def test_vollscan_korrigierte_zeile_zweite_fassung_A2(self) -> None:
        """A2: UPDATE mit geaendertem Inhalt -> neue event_id, zweite Fassung wird aufgenommen."""
        cron_zeile(self.cron, "c1", fehler="alt")
        cron_zeile(self.cron, "c2", fehler="alt")
        cron_zeile(self.cron, "c3", fehler="alt")
        self.assertEqual(self.collect().returncode, 0)
        self.assertEqual(len(self.events_gelesen()), 3)

        sql(self.cron, "UPDATE executions SET error = ? WHERE id = ?", ("korrigiert", "c1"))
        r = self.collect()
        self.assertEqual(r.returncode, 0, r.stderr)
        evs = self.events_gelesen()
        self.assertEqual(len(evs), 4)
        self.assertEqual(evs[-1]["referenz"], "c1")
        self.assertEqual(evs[-1]["text"], "korrigiert")
        self.assertNotEqual(evs[-1]["event_id"], evs[0]["event_id"])

        r2 = self.collect()
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(len(self.events_gelesen()), 4)
        self.assertIn("0 neue(s) Event(s)", r2.stdout)

    def test_vollscan_ohne_ueberlappung_und_ohne_48h_fenster(self) -> None:
        """Frueher ausserhalb des 200er-Ueberlapps: Korrektur an id 1 wird ohne Fenster erfasst."""
        for i in range(250):
            kanban_zeile(self.kanban, outcome="crashed", task_id=f"t_{i}")
        r1 = self.collect()
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(len(self.events_gelesen()), 250)

        sql(self.kanban, "UPDATE task_runs SET error = ?, ended_at = ?, started_at = ? WHERE id = 1",
            ("nachtraeglich korrigiert", jetzt_epoch(-600), jetzt_epoch(-660)))
        r2 = self.collect()
        self.assertEqual(r2.returncode, 0, r2.stderr)
        evs = self.events_gelesen()
        self.assertEqual(len(evs), 251)
        self.assertEqual(evs[-1]["referenz"], "1")
        self.assertEqual(evs[-1]["text"], "nachtraeglich korrigiert")

        r3 = self.collect()
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertEqual(len(self.events_gelesen()), 251)

    def test_altzeile_aus_db_wird_beim_schreiben_gefiltert_4a(self) -> None:
        """Schritt 4a: ts < jetzt - 60 Tage wird gar nicht erst geschrieben."""
        cron_zeile(self.cron, "alt70", fehler="uralt", finished_at=iso_vor_tagen(70))
        cron_zeile(self.cron, "alt59", fehler="knapp drin", finished_at=iso_vor_tagen(59))
        r = self.collect()
        self.assertEqual(r.returncode, 0, r.stderr)
        evs = self.events_gelesen()
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["referenz"], "alt59")
        self.assertFalse(any(e["referenz"] == "alt70" for e in evs))
        self.assertEqual(self.zustand()["letzter_lauf"]["verworfen"], 0)

    def test_redaktion_vor_kuerzung_und_500_zeichen(self) -> None:
        mail = "nutzer" + "@" + "example.org"  # Muster im Test zusammengesetzt
        roh = ("secret=[SECRET] api_key=[SECRET] Bearer [SECRET] "
               f"look at aaaaaaaaaa.bbbbbbbbbb.cccccccccc and mail {mail} "
               + "x" * 900 + "\nzweite zeile")
        cron_zeile(self.cron, "c1", fehler=roh)
        self.assertEqual(self.collect().returncode, 0)
        text = self.events_gelesen()[0]["text"]
        self.assertLessEqual(len(text), 500)
        self.assertNotIn("\n", text)
        for verboten in ("SUPERSECRET", "KEY123", "Tok999", "aaaaaaaaaa.bbbbbbbbbb.cccccccccc",
                         mail):
            self.assertNotIn(verboten, text)
        self.assertIn("<REDACTED>", text)
        self.assertIn("<MAIL>", text)

    def test_meta_whitelist(self) -> None:
        self.assertEqual(fgc.meta_gefiltert({"profile": "gpt", "boese": "x", "token": "y"}),
                         {"profile": "gpt"})
        kanban_zeile(self.kanban, outcome="crashed", profil="ui-ux-genius", task_id="t_9")
        self.assertEqual(self.collect().returncode, 0)
        meta = self.events_gelesen()[0]["meta"]
        self.assertTrue(set(meta) <= set(fgc.META_WHITELIST))
        self.assertEqual(meta["task_id"], "t_9")

    def test_kanban_nutzt_summary_wenn_error_leer(self) -> None:
        kanban_zeile(self.kanban, outcome="rate_limited", fehler=None,
                     summary="pid 7 exited rate-limited")
        self.assertEqual(self.collect().returncode, 0)
        e = self.events_gelesen()[0]
        self.assertEqual(e["text"], "pid 7 exited rate-limited")

    def test_reset_state_leert_gesehen_und_letzter_lauf(self) -> None:
        cron_zeile(self.cron, "c1")
        cron_zeile(self.cron, "c2")
        self.assertEqual(self.collect().returncode, 0)
        self.assertEqual(len(self.events_gelesen()), 2)
        self.assertEqual(len(self.zustand()["gesehen"]), 2)

        r = self.collect("--reset-state")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.events_gelesen()), 4)
        z = self.zustand()
        self.assertEqual(len(z["gesehen"]), 2)  # neu aufgebaut aus dem Vollscan
        self.assertEqual(z["letzter_lauf"]["verworfen"], 0)

    def test_json_flag(self) -> None:
        cron_zeile(self.cron, "c1")
        kanban_zeile(self.kanban, outcome="gave_up")
        r = self.collect("--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        daten = json.loads(r.stdout)
        self.assertEqual(daten["neu"], 2)
        self.assertEqual(daten["verworfen"], 0)
        self.assertEqual(daten["gesehen"], 2)
        self.assertEqual(daten["quellen"]["cron_exec"]["neu"], 1)
        self.assertEqual(daten["quellen"]["kanban_run"]["neu"], 1)
        self.assertEqual(daten["fehler"], [])
        self.assertNotIn("rotation", daten)

    def test_leere_quellen_exit0(self) -> None:
        r = self.collect()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.events.exists())
        self.assertTrue(self.state.is_file())
        self.assertIn("0 neue(s) Event(s)", r.stdout)

    def test_fehlende_db_exit1(self) -> None:
        cron_zeile(self.cron, "c1")
        r = self.collect("--kanban-db", str(self.tmp / "gibtsnicht.db"))
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("Datenbank fehlt", r.stderr)
        self.assertEqual(len(self.events_gelesen()), 1)

    def test_kaputte_db_exit2(self) -> None:
        self.kanban.write_bytes(b"das ist keine sqlite datei")
        r = self.collect()
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("kanban_run", r.stderr)

    def test_schreibfehler_zielverzeichnis_exit2(self) -> None:
        """H8 (ii): nicht beschreibbares Zielverzeichnis -> Exit 2, kein Traceback."""
        blocker = self.tmp / "blocker"
        blocker.write_text("x", encoding="utf-8")
        cron_zeile(self.cron, "c1")
        r = lauf(COLLECT, "--cron-db", str(self.cron), "--kanban-db", str(self.kanban),
                 "--events", str(self.events),
                 "--state", str(blocker / "ingest_state.json"))
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("ingest_state nicht schreibbar", r.stderr)

    def test_kaputter_state_exit1_reset_state_ok(self) -> None:
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text("{kaputt", encoding="utf-8")
        r = self.collect()
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("ingest_state", r.stderr)
        cron_zeile(self.cron, "c1")
        r2 = self.collect("--reset-state")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(len(self.events_gelesen()), 1)

    def test_altfelder_im_state_werden_verworfen_nicht_migriert(self) -> None:
        """v1.2-Felder (letzte_id/letzte_pos/letzte_lesen_ts/rotation) verschwinden."""
        self.state.parent.mkdir(parents=True, exist_ok=True)
        alt_eid = fgc.event_id("cron_exec", "c1", IM_FENSTER, "boom")
        self.state.write_text(json.dumps({
            "schema": "fail-guard-ingest/1",
            "quellen": {"cron_exec": {"letzte_id": "c1", "letzte_pos": 5,
                                      "letzte_lesen_ts": IM_FENSTER, "anzahl": 1,
                                      "gesehen": {alt_eid: IM_FENSTER}}},
            "rotation": {"letzte_ts": IM_FENSTER, "rotated_out": 9, "archiv_entfernt": 3},
        }), encoding="utf-8")
        cron_zeile(self.cron, "c1")
        r = self.collect()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.events_gelesen()), 0)  # gesehen uebernommen -> kein Duplikat
        z = self.zustand()
        self.assertEqual(set(z), {"schema", "gesehen", "letzter_lauf"})
        for feld in ("letzte_id", "letzte_pos", "letzte_lesen_ts", "rotation", "quellen"):
            self.assertNotIn(feld, z)
        self.assertIn(alt_eid, z["gesehen"])

    # --- Sperre -------------------------------------------------------------
    def test_schreibsperre_belegt_exit2(self) -> None:
        """Fremdprozess haelt den msvcrt-Lock -> collect Retry <= 500 ms, dann Exit 2."""
        if fgc.msvcrt is None:
            self.skipTest("msvcrt fehlt (Nicht-Windows)")
        cron_zeile(self.cron, "c1")
        self.events.parent.mkdir(parents=True, exist_ok=True)
        sperre = self.events.with_name(self.events.name + ".lock")
        proc = _sperre_halten(sperre)
        self.addCleanup(proc.kill)
        try:
            zeile = proc.stdout.readline().strip()
        except Exception:  # pragma: no cover - Hilfsprozess
            zeile = ""
        self.assertEqual(zeile, "LOCKED", "Hilfsprozess haelt die Sperre nicht")
        self.addCleanup(proc.wait, 10)

        # Hook-Verhalten: genau ein Versuch, sofort Drop (kein Retry, kein Sleep)
        start = time.monotonic()
        with self.assertRaises(fgc.SperreNichtErhalten):
            with fgc.DateiSperre(sperre, timeout_ms=0):
                pass
        self.assertLess(time.monotonic() - start, 0.5)

        r = self.collect()
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("Schreibsperre", r.stderr)
        self.assertFalse(self.events.exists())
        self.assertFalse(self.state.exists())

        proc.kill()
        proc.wait(10)
        # nach Freigabe laeuft collect durch
        r2 = self.collect()
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(len(self.events_gelesen()), 1)

    def test_kein_o_excl_fallback_nur_msvcrt(self) -> None:
        """O_EXCL-Fallback ist ersatzlos entfernt; ohne msvcrt gibt es keine Sperre."""
        quelle = COLLECT.read_text(encoding="utf-8")
        self.assertNotIn("os.O_EXCL", quelle)
        self.assertFalse(hasattr(fgc, "LOCK_STALE_SEKUNDEN"))
        alt = fgc.msvcrt
        fgc.msvcrt = None
        try:
            with self.assertRaises(fgc.WerkzeugFehler):
                with fgc.DateiSperre(self.tmp / "x.lock", timeout_ms=0):
                    pass
        finally:
            fgc.msvcrt = alt

    def test_append_nutzt_static_o_append(self) -> None:
        """H8 (i): der Append-Pfad in collect nutzt os.O_APPEND (Quelltext-Zusicherung)."""
        quelle = COLLECT.read_text(encoding="utf-8")
        self.assertIn("os.O_APPEND", quelle)

    # --- gesehen-TTL 70 Tage ------------------------------------------------
    def test_gesehen_ttl_70_tage(self) -> None:
        jetzt = datetime.now().astimezone()
        raus = fgc.gesehen_bereinigen({"frisch": iso_vor_tagen(1),
                                       "grenzfall": iso_vor_tagen(69),
                                       "alt": iso_vor_tagen(71),
                                       "kaputt": "kein datum"}, jetzt)
        self.assertIn("frisch", raus)
        self.assertIn("grenzfall", raus)   # 69 Tage < 70 -> bleibt
        self.assertNotIn("alt", raus)      # 71 Tage > 70 -> bereinigt
        self.assertIn("kaputt", raus)
        self.assertTrue(all(isinstance(v, str) for v in raus.values()))

        # Integration: 69-Tage-Eintrag dedupliziert weiterhin (kein Duplikat)
        cron_zeile(self.cron, "c1")
        self.assertEqual(self.collect().returncode, 0)
        z = self.zustand()
        eid = next(iter(z["gesehen"]))
        z["gesehen"][eid] = iso_vor_tagen(69)
        self.state.write_text(json.dumps(z, ensure_ascii=False), encoding="utf-8")
        r = self.collect()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.events_gelesen()), 1)
        self.assertIn("0 neue(s) Event(s)", r.stdout)

        # 71 Tage alter Eintrag wird beim Schreiben bereinigt -> Vollscan schreibt neu
        z = self.zustand()
        z["gesehen"][eid] = iso_vor_tagen(71)
        self.state.write_text(json.dumps(z, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(self.collect().returncode, 0)
        self.assertNotIn(eid, [k for k, v in self.zustand()["gesehen"].items() if v == iso_vor_tagen(71)])
        self.assertEqual(len(self.events_gelesen()), 2)

    # --- Verwerfen > 60 Tage (Schritte 2-4) ---------------------------------
    def test_verwerfen_ueber_60_tage_mit_hinweis_und_ohne_archiv(self) -> None:
        jsonl_schreiben(self.events, [
            event(iso_vor_tagen(70), "vor 70 tagen", ref="alt70"),
            event(iso_vor_tagen(59), "vor 59 tagen", ref="alt59"),
        ])
        r = self.collect()
        self.assertEqual(r.returncode, 0, r.stderr)
        z = self.zustand()
        self.assertEqual(z["letzter_lauf"]["verworfen"], 1)
        text = self.events.read_text(encoding="utf-8")
        self.assertNotIn("vor 70 tagen", text)
        self.assertIn("vor 59 tagen", text)
        # kein Archiv, keine tmp-Reste
        self.assertFalse(self.events.with_name("events.older.jsonl").exists())
        self.assertFalse(self.events.with_name(self.events.name + ".tmp").exists())

        # analyze meldet die verworfene Zahl als Hinweis
        out = self.tmp / "reports"
        r2 = lauf(ANALYZE, "--events", str(self.events), "--out-dir", str(out),
                  "--bezugsdatum", BEZUG)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        b = json.loads((out / f"fail_guard_{BEZUG}.json").read_text(encoding="utf-8"))
        self.assertIn("1 Zeile(n) aelter als 60 Tage verworfen.", b["hinweise"])

        # zweiter Lauf: nichts mehr zu verwerfen
        r3 = self.collect()
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertEqual(self.zustand()["letzter_lauf"]["verworfen"], 0)

    def test_zeile_ohne_parsebaren_ts_wird_nie_verworfen(self) -> None:
        jsonl_schreiben(self.events, [
            "{kaputt",
            json.dumps({"v": 1, "quelle": "cron_exec", "text": "ohne ts"}),
            event(iso_vor_tagen(70), "vor 70 tagen", ref="alt70"),
        ])
        r = self.collect()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.zustand()["letzter_lauf"]["verworfen"], 1)
        zeilen = zeilen_lesen(self.events)
        self.assertEqual(len(zeilen), 2)
        self.assertIn("{kaputt", zeilen)
        self.assertTrue(any("ohne ts" in z for z in zeilen))

    def test_verwerfen_laesst_junge_events_stehen(self) -> None:
        jsonl_schreiben(self.events, [event(iso_vor_tagen(2), "jung"), "{kaputt"])
        r = self.collect()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.zustand()["letzter_lauf"]["verworfen"], 0)
        self.assertEqual(len(zeilen_lesen(self.events)), 2)

    # --- hook_dropped, Drop-Zaehler, Konkurrenztest ------------------------
    def test_hook_append_sonder_event_und_zaehler_reset(self) -> None:
        self.events.parent.mkdir(parents=True, exist_ok=True)
        fgc.drop_zaehler_setzen(self.zaehler, 3, IM_FENSTER)
        self.assertEqual(fgc.drop_zaehler_lesen(self.zaehler), 3)

        ev = fgc.hook_event_von("hook_tool", "sess-1", {}, ts=IM_FENSTER, text="boom",
                                meta={"tool_name": "terminal", "status": "error"})
        ok = fgc.hook_append(self.events, ev, session_id="sess-1", zaehler={},
                             jetzt=datetime.fromisoformat(IM_FENSTER))
        self.assertTrue(ok)

        zeilen = zeilen_lesen(self.events)
        self.assertEqual(len(zeilen), 2)
        sonder = json.loads(zeilen[0])
        normal = json.loads(zeilen[1])
        self.assertEqual(set(sonder), EVENT_SCHLUESSEL)
        self.assertEqual(sonder["quelle"], "hook_dropped")
        self.assertEqual(sonder["meta"], {"dropped_min": 3})
        self.assertEqual(sonder["referenz"], "sess-1#1")
        self.assertEqual(len(sonder["event_id"]), 32)
        self.assertEqual(sonder["ts"], IM_FENSTER)
        self.assertIsNotNone(fga._zeile_zu_event(zeilen[0]))  # besteht Schema-Validierung
        self.assertEqual(normal["event_id"], ev["event_id"])
        self.assertEqual(fgc.drop_zaehler_lesen(self.zaehler), 0)

        # ohne Zaehlerstand: kein Sonder-Event
        ev2 = fgc.hook_event_von("hook_tool", "sess-1", {"sess-1": 1}, ts=IM_FENSTER, text="zwei")
        self.assertTrue(fgc.hook_append(self.events, ev2, session_id="sess-1"))
        zeilen = zeilen_lesen(self.events)
        self.assertEqual(len(zeilen), 3)
        self.assertEqual([json.loads(z)["quelle"] for z in zeilen],
                         ["hook_dropped", "hook_tool", "hook_tool"])

    def test_konkurrenztest_lock_gehalten_drop_und_append_nach_replace(self) -> None:
        """Zweigeteilt: (i) Lock gehalten -> Drop, Hauptdatei byte-identisch;
        (ii) nach Freigabe + os.replace -> Append in der neuen Datei, Verwerf-Ergebnis komplett."""
        if fgc.msvcrt is None:
            self.skipTest("msvcrt fehlt (Nicht-Windows)")
        jsonl_schreiben(self.events, [
            event(iso_vor_tagen(70), "alt70", ref="alt70"),
            event(iso_vor_tagen(5), "jung", ref="jung"),
        ])
        vorher = self.events.read_bytes()
        sperre = self.events.with_name(self.events.name + ".lock")
        proc = _sperre_halten(sperre)
        self.addCleanup(proc.kill)
        try:
            zeile = proc.stdout.readline().strip()
        except Exception:  # pragma: no cover
            zeile = ""
        self.assertEqual(zeile, "LOCKED", "Hilfsprozess haelt die Sperre nicht")
        self.addCleanup(proc.wait, 10)

        # (i) Lock gehalten: genau ein Versuch -> Drop, Zaehler +1, Datei unberuehrt
        ev = fgc.hook_event_von("hook_tool", "sess-1", {}, ts=IM_FENSTER,
                                text="waehrend des locks")
        start = time.monotonic()
        ok = fgc.hook_append(self.events, ev, session_id="sess-1", zaehler={})
        self.assertFalse(ok)
        self.assertLess(time.monotonic() - start, 0.5)  # kein Retry, kein Sleep
        self.assertEqual(fgc.drop_zaehler_lesen(self.zaehler), 1)
        self.assertEqual(self.events.read_bytes(), vorher)  # byte-identisch
        self.assertEqual(len(zeilen_lesen(self.events)), 2)

        # (ii) nach Freigabe + collect (os.replace): Append landet in der NEUEN Datei
        proc.kill()
        proc.wait(10)
        r = self.collect()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.zustand()["letzter_lauf"]["verworfen"], 1)
        zwischen = self.events.read_text(encoding="utf-8")
        self.assertNotIn("alt70", zwischen)
        self.assertIn("jung", zwischen)
        self.assertFalse(self.events.with_name(self.events.name + ".tmp").exists())

        ev2 = fgc.hook_event_von("hook_tool", "sess-1", {}, ts=IM_FENSTER,
                                 text="nach dem replace")
        self.assertTrue(fgc.hook_append(self.events, ev2, session_id="sess-1", zaehler={}))
        evs = self.events_gelesen()
        self.assertEqual([e["quelle"] for e in evs].count("hook_dropped"), 1)
        self.assertIn(ev2["event_id"], [e["event_id"] for e in evs])
        sonder = next(e for e in evs if e["quelle"] == "hook_dropped")
        self.assertEqual(sonder["meta"], {"dropped_min": 1})
        # Verwerf-Ergebnis bleibt vollstaendig: alte Zeile weg, junge bleibt
        self.assertEqual([e for e in evs if e["referenz"] == "alt70"], [])
        self.assertEqual(len([e for e in evs if e["referenz"] == "jung"]), 1)
        self.assertEqual(fgc.drop_zaehler_lesen(self.zaehler), 0)

    def test_drop_zaehler_mindestwert_ohne_lock(self) -> None:
        self.assertFalse(self.zaehler.exists())
        self.assertEqual(fgc.drop_zaehlen(self.zaehler), 1)
        self.assertEqual(fgc.drop_zaehlen(self.zaehler), 2)
        daten = json.loads(self.zaehler.read_text(encoding="utf-8"))
        self.assertEqual(daten["n"], 2)
        self.assertIsNotNone(fga._parse_ts(daten["seit"]))
        # kaputter Zaehler: Neustart bei 1, kein Absturz
        self.zaehler.write_text("{kaputt", encoding="utf-8")
        self.assertEqual(fgc.drop_zaehler_lesen(self.zaehler), 0)
        self.assertEqual(fgc.drop_zaehlen(self.zaehler), 1)

    def test_argparse_fehler_exit1(self) -> None:
        r = self.collect("--gibtsnicht")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("Traceback", r.stderr)

    def test_quelldatenbanken_bleiben_unveraendert(self) -> None:
        cron_zeile(self.cron, "c1")
        kanban_zeile(self.kanban, outcome="crashed")
        vorher = [hashlib.sha256(p.read_bytes()).hexdigest() for p in (self.cron, self.kanban)]
        self.assertEqual(self.collect().returncode, 0)
        nachher = [hashlib.sha256(p.read_bytes()).hexdigest() for p in (self.cron, self.kanban)]
        self.assertEqual(vorher, nachher)

    def test_bestehende_events_ohne_zeilenumbruch(self) -> None:
        self.events.parent.mkdir(parents=True, exist_ok=True)
        self.events.write_text('{"v":1,"ts":"2026-12-25T10:00:00+01:00","quelle":"hook_tool"}',
                               encoding="utf-8")
        cron_zeile(self.cron, "c1")
        self.assertEqual(self.collect().returncode, 0)
        zeilen = zeilen_lesen(self.events)
        self.assertEqual(len(zeilen), 2)
        for z in zeilen:
            json.loads(z)

    # --- v1.5 §6: Still-Lauf, Append, Zeitkonvention ------------------------
    def test_still_lauf_hauptdatei_bleibt_ungeschrieben(self) -> None:
        """§6: Lauf ohne Verwerfungen und ohne neue Events -> Hauptdatei ungeschrieben."""
        jsonl_schreiben(self.events, [event(iso_vor_tagen(3), "jung", ref="r1")])
        alt = time.time() - 7200
        os.utime(self.events, (alt, alt))
        vorher_bytes = self.events.read_bytes()
        vorher_stat = self.events.stat()

        r = self.collect()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.events.read_bytes(), vorher_bytes)          # byte-identisch
        nachher_stat = self.events.stat()
        self.assertEqual(nachher_stat.st_mtime_ns, vorher_stat.st_mtime_ns)  # mtime gleich
        self.assertEqual(nachher_stat.st_ino, vorher_stat.st_ino)         # kein os.replace
        self.assertFalse(self.events.with_name(self.events.name + ".tmp").exists())

        # letzter_lauf wird trotzdem aktualisiert (Schritt 5)
        z = self.zustand()
        self.assertEqual(z["letzter_lauf"]["verworfen"], 0)
        stempel = fga._parse_ts(z["letzter_lauf"]["ts"])
        self.assertIsNotNone(stempel)
        self.assertLess(abs((datetime.now().astimezone() - stempel).total_seconds()), 120)
        self.assertIn("0 neue(s) Event(s)", r.stdout)

    def test_still_lauf_mit_verwerfungen_volle_schrittfolge(self) -> None:
        """§6: mit Verwerfungen greift die volle Schrittfolge (3) tmp + (4) os.replace."""
        jsonl_schreiben(self.events, [
            event(iso_vor_tagen(70), "alt70", ref="alt70"),
            event(iso_vor_tagen(2), "jung", ref="jung"),
        ])
        vorher_ino = self.events.stat().st_ino
        r = self.collect()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.zustand()["letzter_lauf"]["verworfen"], 1)
        inhalt = self.events.read_text(encoding="utf-8")
        self.assertNotIn("alt70", inhalt)
        self.assertIn("jung", inhalt)
        self.assertEqual(len(zeilen_lesen(self.events)), 1)
        # (3)+(4) sind gelaufen: neue Datei per os.replace, keine tmp-Reste
        self.assertNotEqual(self.events.stat().st_ino, vorher_ino)
        self.assertFalse(self.events.with_name(self.events.name + ".tmp").exists())

    def test_kombipfad_verwerfen_replace_und_append_in_einem_lauf(self) -> None:
        """C2: Kombipfad (3)+(4)+(4a) - Rewrite und Append in einem Lauf."""
        jsonl_schreiben(self.events, [event(iso_vor_tagen(70), "alt70", ref="alt70")])
        vorher_ino = self.events.stat().st_ino
        cron_zeile(self.cron, "c1", fehler="frisch")
        r = self.collect()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.zustand()["letzter_lauf"]["verworfen"], 1)
        zeilen = zeilen_lesen(self.events)
        self.assertEqual(len(zeilen), 1)          # genau das neue Event, kein Altbestand
        neu = json.loads(zeilen[0])
        self.assertEqual(neu["referenz"], "c1")
        self.assertEqual(neu["text"], "frisch")
        # (4) os.replace hat stattgefunden, (4a) haengt in der neuen Datei
        self.assertNotEqual(self.events.stat().st_ino, vorher_ino)
        self.assertFalse(self.events.with_name(self.events.name + ".tmp").exists())

    def test_neue_events_nur_anhang_per_append(self) -> None:
        """§6: neue Events veraendern nur den Anhang (O_APPEND); Bestand bleibt Byte fuer Byte."""
        jsonl_schreiben(self.events, [event(iso_vor_tagen(2), "bestand", ref="alt")])
        alt = time.time() - 7200
        os.utime(self.events, (alt, alt))
        vorher_bytes = self.events.read_bytes()
        vorher_ino = self.events.stat().st_ino

        cron_zeile(self.cron, "c1")
        r = self.collect()
        self.assertEqual(r.returncode, 0, r.stderr)
        nachher_bytes = self.events.read_bytes()
        self.assertEqual(nachher_bytes[:len(vorher_bytes)], vorher_bytes)
        rest = nachher_bytes[len(vorher_bytes):]
        self.assertEqual(rest.count(b"\n"), 1)
        neu = json.loads(rest.decode("utf-8"))
        self.assertEqual(neu["referenz"], "c1")
        # Anhang in derselben Datei (kein os.replace), keine tmp-Reste
        self.assertEqual(self.events.stat().st_ino, vorher_ino)
        self.assertFalse(self.events.with_name(self.events.name + ".tmp").exists())
        self.assertEqual(len(zeilen_lesen(self.events)), 2)

    def test_append_ohne_schluss_newline_setzt_newline(self) -> None:
        """B2/§6: Hauptdatei ohne Schluss-Newline -> Append setzt \\n vor dem ersten Event."""
        self.events.parent.mkdir(parents=True, exist_ok=True)
        bestand = json.dumps(event(iso_vor_tagen(2), "ohne umbruch", ref="bestand"))
        self.events.write_text(bestand, encoding="utf-8")   # kein \n am Dateiende
        alt = time.time() - 7200
        os.utime(self.events, (alt, alt))
        vorher_bytes = self.events.read_bytes()

        cron_zeile(self.cron, "c1")
        r = self.collect()
        self.assertEqual(r.returncode, 0, r.stderr)
        nachher_bytes = self.events.read_bytes()
        # Bestand davor unveraendert, dann genau ein \n, dann das neue Event
        self.assertEqual(nachher_bytes[:len(vorher_bytes)], vorher_bytes)
        self.assertTrue(nachher_bytes.startswith(vorher_bytes + b"\n"))
        rest = nachher_bytes[len(vorher_bytes) + 1:]
        self.assertEqual(rest.count(b"\n"), 1)
        self.assertEqual(json.loads(rest.decode("utf-8"))["referenz"], "c1")
        self.assertEqual(len(zeilen_lesen(self.events)), 2)

    def test_zeitkonvention_offset_desselben_moments_gleich(self) -> None:
        """B7/§6: +01:00/+02:00 desselben Moments vergleichen identisch (Retention)."""
        a = fgc._parse_iso("2026-10-27T12:00:00+01:00")
        b = fgc._parse_iso("2026-10-27T13:00:00+02:00")
        self.assertEqual(a, b)
        self.assertEqual(a.utcoffset(), b.utcoffset())
        # ts ohne Offset gilt als Maschinenzone (_TZ)
        naiv = fgc._parse_iso("2026-12-25T10:00:00")
        self.assertEqual(naiv, datetime(2026, 12, 25, 10, 0, 0, tzinfo=fgc._TZ))

        # Retention-Grenze 60 Tage: derselbe Moment, beide Schreibweisen gleich behandelt
        tf = self.tmp / "retention.jsonl"
        jetzt = datetime(2026, 12, 26, 12, 0, 0, tzinfo=fgc._TZ)
        inne_02 = event("2026-10-27T13:00:00+02:00", "innen", ref="innen")   # == Grenze
        aussen = event("2026-10-27T11:00:00+01:00", "aussen", ref="aussen")  # 1 h zu alt
        jsonl_schreiben(tf, [inne_02, aussen])
        self.assertEqual(fgc.bereinige_store(tf, jetzt), 1)
        bleibt = zeilen_lesen(tf)
        self.assertEqual(len(bleibt), 1)
        self.assertEqual(json.loads(bleibt[0])["referenz"], "innen")

        # Gegenprobe mit +01:00-Schreibweise desselben Moments -> identisches Ergebnis
        inne_01 = event("2026-10-27T12:00:00+01:00", "innen", ref="innen")
        jsonl_schreiben(tf, [inne_01, aussen])
        self.assertEqual(fgc.bereinige_store(tf, jetzt), 1)
        bleibt = zeilen_lesen(tf)
        self.assertEqual(len(bleibt), 1)
        self.assertEqual(json.loads(bleibt[0])["referenz"], "innen")


# --------------------------------------------------------------------------
# Signatur + Klassifikation (Unit-Ebene)
# --------------------------------------------------------------------------
class SignaturTest(unittest.TestCase):
    def test_regel_1_timestamp_mit_zeit_und_offset(self) -> None:
        self.assertEqual(fga.signatur("2026-12-26T12:00:00+01:00 Job 3 failed"),
                         "<ts> job <n> failed")

    def test_regel_1_timestamp_ohne_zeit(self) -> None:
        self.assertEqual(fga.signatur("Fehler am 2026-12-26 beendet"),
                         "fehler am <ts> beendet")

    def test_regel_2_pfade_windows_und_unix(self) -> None:
        self.assertEqual(
            fga.signatur("cannot open C:\\Users\\User\\Hermes\\x.json and /etc/hosts"),
            "cannot open <pfad> and <pfad>")

    def test_regel_3_hex_vor_zahlen(self) -> None:
        self.assertEqual(fga.signatur("id deadbeef1234 not found 42"),
                         "id <hex> not found <n>")

    def test_regel_3_kurzer_hexanteil_bleibt(self) -> None:
        self.assertEqual(fga.signatur("code abc123 beendet"), "code abc123 beendet")

    def test_regel_4_zahlen(self) -> None:
        self.assertEqual(fga.signatur("exit 6 nach 12 versuchen"), "exit <n> nach <n> versuchen")

    def test_regel_5_lowercase_und_leerzeichen(self) -> None:
        self.assertEqual(fga.signatur("  Foo\t\tBAR \n baz  "), "foo bar baz")

    def test_regel_5_kappung_auf_200(self) -> None:
        self.assertEqual(len(fga.signatur("z" * 250)), 200)
        self.assertEqual(fga.signatur("a" * 250), "<hex>")

    def test_none_ergibt_leere_signatur(self) -> None:
        self.assertEqual(fga.signatur(None), "")

    def test_gleiche_signatur_trotz_unterschiedlicher_zahlen(self) -> None:
        a = fga.signatur("job 5 failed at 2026-12-25T10:00:00+01:00")
        b = fga.signatur("job 77 failed at 2026-12-26T11:20:00+01:00")
        self.assertEqual(a, b)
        self.assertEqual(a, "job <n> failed at <ts>")


class KlasseTest(unittest.TestCase):
    FAELLE = (
        ("HTTP 429 too many requests", "failed", "quota_blocked"),
        ("rate_limited beim Provider", "failed", "quota_blocked"),
        ("max_turns erreicht", "failed", "turn_cap"),
        ("preflight: auftrag unvollstaendig", "failed", "contract_error"),
        ("Pfad fehlt: marker gesetzt", "failed", "contract_error"),
        ("permission denied beim Schreiben", "failed", "capability_blocked"),
        ("login firewall blockt", "failed", "capability_blocked"),
        ("Messwert unter threshold", "failed", "gate_failed"),
        ("Hypothese widerlegt", "failed", "hypothesis_wrong"),
        ("technique_failed gemeldet", "failed", "technique_failed"),
        ("irgendwas kaputt", "failed", "unclassified"),
    )

    def test_jede_klasse_wird_getroffen(self) -> None:
        for text, hinweis, erwartet in self.FAELLE:
            with self.subTest(text=text):
                self.assertEqual(fga.klassifiziere(text, hinweis)[0], erwartet)

    def test_alle_klassen_abgedeckt(self) -> None:
        getroffen = {k for _, _, k in self.FAELLE}
        self.assertEqual(getroffen, set(fga.KLASSEN_ORDNUNG))
        self.assertEqual(len(getroffen), 8)

    def test_first_match_reihenfolge(self) -> None:
        self.assertEqual(fga.klassifiziere("rate_limited plus permission denied")[0], "quota_blocked")
        self.assertEqual(fga.klassifiziere("max_turns und gate")[0], "turn_cap")
        self.assertEqual(fga.klassifiziere("permission denied und gate")[0], "capability_blocked")
        self.assertEqual(fga.klassifiziere("gate und hypothese widerlegt")[0], "gate_failed")

    def test_outcome_timed_out_ist_turn_cap_outcome_basiert(self) -> None:
        klasse, outcome, sofort = fga.klassifiziere("worker beendet", "timed_out")
        self.assertEqual(klasse, "turn_cap")
        self.assertTrue(outcome)
        self.assertFalse(sofort)
        self.assertEqual(fga.klassifiziere("run timed_out", ""), ("unclassified", False, False))

    def test_grenzfall_file_not_found_ohne_auftragskontext(self) -> None:
        self.assertEqual(fga.klassifiziere("open failed: file not found"),
                         ("unclassified", False, True))
        self.assertEqual(fga.klassifiziere("no such file or directory"),
                         ("unclassified", False, True))
        self.assertEqual(fga.klassifiziere("file not found im auftrag")[0], "contract_error")
        self.assertEqual(fga.klassifiziere("no such file beim preflight")[0], "contract_error")

    def test_grenzfall_auftragskontext_aus_objekt_und_meta(self) -> None:
        self.assertEqual(
            fga.klassifiziere("file not found", "", objekt="auftrag-42"),
            ("contract_error", False, False))
        self.assertEqual(
            fga.klassifiziere("no such file", "", meta={"task_id": "preflight-x"}),
            ("contract_error", False, False))
        self.assertEqual(
            fga.klassifiziere("file not found", "", objekt="job-a", meta={"job_id": "pfad-7"}),
            ("contract_error", False, False))
        self.assertEqual(
            fga.klassifiziere("no such file", "error", objekt="task-9",
                              meta={"tool_name": "read_file", "status": "error"}),
            ("unclassified", False, True))

    def test_crashed_und_gave_up_bleiben_unclassified(self) -> None:
        self.assertEqual(fga.klassifiziere("pid 1234 exited with code 1", "crashed")[0], "unclassified")
        self.assertEqual(fga.klassifiziere("worker gab auf", "gave_up")[0], "unclassified")

    def test_vorschlagstabelle_vollstaendig(self) -> None:
        self.assertEqual(set(fga.VORSCHLAEGE), set(fga.KLASSEN_ORDNUNG))
        for klasse, vorschlag in fga.VORSCHLAEGE.items():
            self.assertTrue(vorschlag.strip(), klasse)


# --------------------------------------------------------------------------
# Analyzer (Ende-zu-Ende ueber die CLI)
# --------------------------------------------------------------------------
def golden_erwartet() -> dict:
    """Soll-Report als Datei unter scripts/tests/golden/ (kein Literal im Code)."""
    return json.loads(GOLDEN_DATEI.read_text(encoding="utf-8"))


class AnalyzeTest(TempMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = self.mache_tmp()
        self.events = self.tmp / "events.jsonl"
        self.state = self.tmp / "ingest_state.json"
        self.out = self.tmp / "reports"

    def analyze(self, *extra: str) -> subprocess.CompletedProcess:
        return lauf(ANALYZE, "--events", str(self.events), "--out-dir", str(self.out),
                    "--bezugsdatum", BEZUG, *extra)

    def bericht(self) -> dict:
        return json.loads((self.out / f"fail_guard_{BEZUG}.json").read_text(encoding="utf-8"))

    def report_md_text(self) -> str:
        return (self.out / f"fail_guard_{BEZUG}.md").read_text(encoding="utf-8")

    # --- Golden Report ------------------------------------------------------
    def test_golden_report_komplett(self) -> None:
        self.assertTrue(GOLDEN_DATEI.is_file(), f"Golden-Datei fehlt: {GOLDEN_DATEI}")
        jsonl_schreiben(self.events, [
            event("2026-12-25T09:00:00+01:00", "HTTP 429 too many requests", ref="c1", objekt="job-a"),
            event("2026-12-25T10:00:00+01:00", "pid 1234 exited with code 1", quelle="kanban_run",
                  ref="7", objekt="t_1", hinweis="crashed"),
            event("2026-12-25T11:00:00+01:00", "preflight: auftrag fehlt", ref="c2", objekt="job-b"),
        ])
        r = self.analyze()
        self.assertEqual(r.returncode, 0, r.stderr)
        ist = self.bericht()
        self.assertIn("generated_at", ist)
        ist.pop("generated_at")
        self.assertEqual(ist, golden_erwartet())
        md = self.report_md_text()
        for ueberschrift in ("# Fail-Guard Report 2026-12-26", "## Klassenverteilung",
                             "## Top-Signaturen", "### Beispiel-Events",
                             "## Verbesserungsvorschlaege", "## Modellkandidaten (Wochenlauf)"):
            self.assertIn(ueberschrift, md)
        self.assertNotIn("rotated_out", md)

    def test_json_schema_schluessel_v13(self) -> None:
        jsonl_schreiben(self.events, [event(IM_FENSTER, "boom", ref="r1")])
        self.assertEqual(self.analyze().returncode, 0)
        b = self.bericht()
        self.assertEqual(b["schema"], "fail-guard-report/1")
        self.assertEqual(set(b), {"schema", "generated_at", "fenster", "totals", "hinweise",
                                  "quellen", "klassen", "signaturen", "vorschlaege"})
        self.assertEqual(set(b["totals"]), {"events", "invalid_lines", "dropped_min"})
        self.assertNotIn("rotated_out", b["totals"])
        self.assertEqual(b["hinweise"], [])
        self.assertEqual(set(b["quellen"]), {"cron_exec", "kanban_run", "hook_tool", "hook_kanban",
                                             "hook_dropped"})
        self.assertEqual(b["quellen"]["hook_dropped"], 0)
        self.assertEqual(set(b["signaturen"][0]), {"sig", "klasse", "anzahl", "trend_vorperiode",
                                                   "wiederholfall", "modellkandidat", "beispiel"})
        self.assertEqual(set(b["vorschlaege"][0]), {"nr", "klasse", "vorschlag", "beleg"})
        md = self.report_md_text()
        self.assertIn("Summe der Quellen kann groesser als Events sein", md)
        self.assertNotIn("rotated_out", md)

    # --- Exit-Regime --------------------------------------------------------
    def test_exit0_trotz_befunden(self) -> None:
        jsonl_schreiben(self.events, [event(IM_FENSTER, "boom", ref="r1")])
        r = self.analyze()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.bericht()["totals"]["events"], 1)

    def test_exit0_wenn_events_datei_fehlt(self) -> None:
        r = self.analyze()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("fehlt", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(self.bericht()["totals"]["events"], 0)

    def test_exit1_wenn_events_keine_datei(self) -> None:
        self.events.mkdir()
        r = self.analyze()
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("keine Datei", r.stderr)

    def test_exit1_bei_ungueltigem_seit(self) -> None:
        r = self.analyze("--seit", "26.12.2026")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("--seit", r.stderr)

    def test_exit1_bei_seit_nach_bezugsdatum(self) -> None:
        r = self.analyze("--seit", "2027-01-01")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("Traceback", r.stderr)

    def test_exit1_bei_tage_null(self) -> None:
        r = self.analyze("--tage", "0")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("Traceback", r.stderr)

    def test_exit1_bei_ungueltigem_bezugsdatum(self) -> None:
        r = self.analyze("--bezugsdatum", "26.12.2026")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("Traceback", r.stderr)

    def test_exit1_bei_argparse_fehler(self) -> None:
        r = self.analyze("--gibtsnicht")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("Traceback", r.stderr)

    def test_exit2_wenn_report_nicht_schreibbar(self) -> None:
        jsonl_schreiben(self.events, [event(IM_FENSTER, "boom", ref="r1")])
        blocker = self.tmp / "blocker"
        blocker.write_text("x", encoding="utf-8")
        r = lauf(ANALYZE, "--events", str(self.events), "--out-dir", str(blocker),
                 "--bezugsdatum", BEZUG)
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("Report nicht schreibbar", r.stderr)

    # --- Wiederholung, Trend, Modellkandidat --------------------------------
    def test_wiederholfall_ab_drei_und_trend(self) -> None:
        jsonl_schreiben(self.events, [
            event(IM_FENSTER, "preflight: auftrag fehlt", ref="r1"),
            event(IM_FENSTER, "preflight: auftrag fehlt", ref="r2"),
            event(IM_FENSTER, "preflight: auftrag fehlt", ref="r3"),
            event(VORPERIODE, "preflight: auftrag fehlt", ref="r4"),
            event(IM_FENSTER, "einmaliger fehler", ref="r5"),
        ])
        self.assertEqual(self.analyze().returncode, 0)
        b = self.bericht()
        nach_sig = {s["sig"]: s for s in b["signaturen"]}
        wieder = nach_sig["preflight: auftrag fehlt"]
        self.assertEqual(wieder["anzahl"], 3)
        self.assertEqual(wieder["trend_vorperiode"], 1)
        self.assertTrue(wieder["wiederholfall"])
        self.assertFalse(wieder["modellkandidat"])
        self.assertEqual(wieder["klasse"], "contract_error")
        einmal = nach_sig["einmaliger fehler"]
        self.assertEqual((einmal["anzahl"], einmal["trend_vorperiode"], einmal["wiederholfall"]),
                         (1, 0, False))
        md = self.report_md_text()
        self.assertIn("| 3 | 1 | +2 | ja | nein |", md)

    def test_zwei_treffer_sind_kein_wiederholfall(self) -> None:
        jsonl_schreiben(self.events, [
            event(IM_FENSTER, "gleicher fehler", ref="r1"),
            event(IM_FENSTER, "gleicher fehler", ref="r2"),
        ])
        self.assertEqual(self.analyze().returncode, 0)
        self.assertEqual(self.bericht()["signaturen"][0]["wiederholfall"], False)

    def test_modellkandidat_ab_zwei_unclassified(self) -> None:
        jsonl_schreiben(self.events, [
            event(IM_FENSTER, "unbekanntes mysterium", ref="r1"),
            event(IM_FENSTER, "unbekanntes mysterium", ref="r2"),
            event(IM_FENSTER, "nur einmal da", ref="r3"),
        ])
        self.assertEqual(self.analyze().returncode, 0)
        b = self.bericht()
        nach_sig = {s["sig"]: s for s in b["signaturen"]}
        self.assertTrue(nach_sig["unbekanntes mysterium"]["modellkandidat"])
        self.assertFalse(nach_sig["nur einmal da"]["modellkandidat"])
        md = self.report_md_text()
        self.assertIn("## Modellkandidaten (Wochenlauf)", md)
        self.assertIn("`unbekanntes mysterium` (2x, unclassified", md)

    # --- Cross-Source-Korrelation ------------------------------------------
    def test_korrelation_db_gewinnt(self) -> None:
        jsonl_schreiben(self.events, [
            event("2026-12-25T10:00:00+01:00", "no such file im auftrag", quelle="cron_exec",
                  ref="c1", objekt="job-a"),
            event("2026-12-25T12:00:00+01:00", "no such file im auftrag", quelle="hook_tool",
                  ref="call-1", objekt="job-a"),
        ])
        self.assertEqual(self.analyze().returncode, 0)
        b = self.bericht()
        self.assertEqual(b["totals"]["events"], 2)
        self.assertEqual(b["quellen"], {"cron_exec": 1, "kanban_run": 0, "hook_tool": 1,
                                        "hook_kanban": 0, "hook_dropped": 0})
        self.assertEqual(len(b["signaturen"]), 1)
        eintrag = b["signaturen"][0]
        self.assertEqual(eintrag["anzahl"], 1)
        self.assertEqual(eintrag["beispiel"]["quelle"], "cron_exec")
        self.assertEqual(eintrag["beispiel"]["quellen"], ["db", "hook"])
        self.assertIn("Quellen: db|hook", self.report_md_text())

    def test_korrelation_nur_gleiches_objekt_signatur_und_24h(self) -> None:
        jsonl_schreiben(self.events, [
            event("2026-12-25T10:00:00+01:00", "no such file im auftrag", ref="c1", objekt="job-a"),
            event("2026-12-25T10:30:00+01:00", "no such file im auftrag", quelle="hook_tool",
                  ref="h1", objekt="job-b"),
            event("2026-12-26T12:00:00+01:00", "no such file im auftrag", quelle="hook_tool",
                  ref="h2", objekt="job-a"),
        ])
        self.assertEqual(self.analyze().returncode, 0)
        eintrag = self.bericht()["signaturen"][0]
        self.assertEqual(eintrag["anzahl"], 3)
        self.assertEqual(eintrag["beispiel"]["quellen"], ["db"])

    # --- Schema-Validierung, Dubletten, Retention, hook_dropped ------------
    def test_invalid_lines_zaehlen_ohne_abbruch(self) -> None:
        jsonl_schreiben(self.events, [
            event(IM_FENSTER, "boom", ref="r1"),
            "{kein json",
            json.dumps({"v": 2, "ts": IM_FENSTER, "quelle": "cron_exec"}),
            json.dumps({"v": 1, "quelle": "cron_exec", "text": "ohne ts"}),
            json.dumps({"v": 1, "ts": IM_FENSTER, "quelle": "unbekannte_quelle"}),
        ])
        r = self.analyze()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ungueltige Zeile", r.stderr)
        b = self.bericht()
        self.assertEqual(b["totals"]["events"], 1)
        self.assertEqual(b["totals"]["invalid_lines"], 4)
        self.assertIn("- invalid_lines: 4", self.report_md_text())

    def test_doppelte_event_id_zaehlt_einmal(self) -> None:
        ev = event(IM_FENSTER, "boom", ref="r1")
        jsonl_schreiben(self.events, [ev, ev])
        self.assertEqual(self.analyze().returncode, 0)
        b = self.bericht()
        self.assertEqual(b["totals"]["events"], 1)
        self.assertIn("doppelte event_id", self.report_md_text())

    def test_analyze_rotiert_nie_und_kein_archiv(self) -> None:
        """analyze schreibt die Datei nicht um; es gibt kein Archiv und kein rotated_out."""
        jsonl_schreiben(self.events, [
            event(AELTER_ALS_60_TAGE, "alter fehler", ref="alt1"),
            event(VORPERIODE, "aktueller fehler", ref="vp1"),
            event(IM_FENSTER, "aktueller fehler", ref="ak1"),
        ])
        vorher = self.events.read_bytes()
        r = self.analyze()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.events.read_bytes(), vorher)
        self.assertFalse(self.events.with_name(self.events.name + ".old").exists())
        self.assertFalse(self.events.with_name("events.older.jsonl").exists())
        b = self.bericht()
        self.assertEqual(b["totals"]["events"], 1)
        self.assertEqual(b["signaturen"][0]["trend_vorperiode"], 1)
        self.assertNotIn("rotated_out", b["totals"])

    def test_verworfen_aus_state_nur_als_hinweis(self) -> None:
        jsonl_schreiben(self.events, [event(IM_FENSTER, "boom", ref="r1")])
        self.state.write_text(json.dumps({
            "schema": "fail-guard-ingest/1", "gesehen": {},
            "letzter_lauf": {"ts": IM_FENSTER, "verworfen": 4}}), encoding="utf-8")
        r = self.analyze()
        self.assertEqual(r.returncode, 0, r.stderr)
        b = self.bericht()
        self.assertEqual(b["hinweise"], ["4 Zeile(n) aelter als 60 Tage verworfen."])
        self.assertIn("4 Zeile(n) aelter als 60 Tage verworfen.", self.report_md_text())
        self.assertNotIn("rotated_out", json.dumps(b))

        # --state explizit: andere Datei, Wert 2
        anderer = self.tmp / "woanders.json"
        anderer.write_text(json.dumps({
            "schema": "fail-guard-ingest/1", "gesehen": {},
            "letzter_lauf": {"ts": IM_FENSTER, "verworfen": 2}}), encoding="utf-8")
        r2 = self.analyze("--state", str(anderer))
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(self.bericht()["hinweise"],
                         ["2 Zeile(n) aelter als 60 Tage verworfen."])

        # unlesbarer State = 0 (fail-open), kein Hinweis, kein Abbruch
        self.state.write_text("{kaputt", encoding="utf-8")
        r3 = self.analyze()
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertEqual(self.bericht()["hinweise"], [])

    def test_verworfen_ohne_state_datei_kein_hinweis(self) -> None:
        jsonl_schreiben(self.events, [event(IM_FENSTER, "boom", ref="r1")])
        r = self.analyze()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.bericht()["hinweise"], [])

    def test_trend_null_bei_mehr_als_30_tagen(self) -> None:
        jsonl_schreiben(self.events, [event(VORPERIODE, "boom", ref="r1")])
        r = self.analyze("--tage", "31")
        self.assertEqual(r.returncode, 0, r.stderr)
        b = self.bericht()
        self.assertIsNone(b["signaturen"][0]["trend_vorperiode"])
        self.assertTrue(any("Vorperiode unvollstaendig" in h for h in b["hinweise"]), b["hinweise"])
        self.assertIn("| n/a | n/a |", self.report_md_text())
        # --tage 30 ist vollstaendig -> Zahl, kein Hinweis
        r2 = self.analyze("--tage", "30")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(self.bericht()["signaturen"][0]["trend_vorperiode"], 0)
        self.assertEqual(self.bericht()["hinweise"], [])

    def test_hook_dropped_record_schema_quellen_und_dropped_min_fensterbezogen(self) -> None:
        im_fenster = fgc.hook_dropped_event(4, IM_FENSTER, "sess-1#1")
        alt = fgc.hook_dropped_event(9, AELTER_ALS_60_TAGE, "sess-1#2")
        jsonl_schreiben(self.events, [
            im_fenster,
            alt,
            event(IM_FENSTER, "preflight: auftrag fehlt", ref="r1"),
        ])
        r = self.analyze()
        self.assertEqual(r.returncode, 0, r.stderr)
        b = self.bericht()
        self.assertEqual(b["totals"]["invalid_lines"], 0)   # Sonder-Event besteht Validierung
        self.assertEqual(b["totals"]["events"], 1)          # hook_dropped zaehlt NICHT mit
        self.assertEqual(b["totals"]["dropped_min"], 4)     # nur Events im Fenster (9 faellt raus)
        self.assertEqual(b["quellen"]["hook_dropped"], 1)
        self.assertEqual(b["quellen"]["cron_exec"], 1)
        self.assertGreater(sum(b["quellen"].values()), b["totals"]["events"])
        self.assertTrue(any("Summe quellen > totals.events" in h for h in b["hinweise"]))
        self.assertIn("hook_dropped 1", self.report_md_text())
        self.assertEqual([s["sig"] for s in b["signaturen"]], ["preflight: auftrag fehlt"])

    def test_grenzfall_file_not_found_sofort_modellkandidat(self) -> None:
        jsonl_schreiben(self.events, [
            event(IM_FENSTER, "open failed: file not found", quelle="hook_tool", ref="h1",
                  objekt="task-9", hinweis="error",
                  meta={"tool_name": "read_file", "status": "error"}),
            event(IM_FENSTER, "file not found", quelle="hook_tool", ref="h2",
                  objekt="auftrag-5", hinweis="error", meta={"status": "error"}),
        ])
        self.assertEqual(self.analyze().returncode, 0)
        b = self.bericht()
        nach_sig = {s["sig"]: s for s in b["signaturen"]}
        ohne = nach_sig["open failed: file not found"]
        self.assertEqual(ohne["klasse"], "unclassified")
        self.assertEqual(ohne["anzahl"], 1)
        self.assertTrue(ohne["modellkandidat"])
        mit = nach_sig["file not found"]
        self.assertEqual(mit["klasse"], "contract_error")
        self.assertFalse(mit["modellkandidat"])

    # --- Fenster, Redaktion, Ausgabe ---------------------------------------
    def test_seit_flag_grenzt_fenster_ein(self) -> None:
        jsonl_schreiben(self.events, [
            event("2026-12-20T10:00:00+01:00", "alt", ref="r1"),
            event("2026-12-25T10:00:00+01:00", "neu", ref="r2"),
        ])
        r = self.analyze("--seit", "2026-12-24")
        self.assertEqual(r.returncode, 0, r.stderr)
        b = self.bericht()
        self.assertEqual(b["totals"]["events"], 1)
        self.assertEqual(b["signaturen"][0]["sig"], "neu")

    def test_tage_flag_setzt_fenster(self) -> None:
        jsonl_schreiben(self.events, [
            event("2026-12-22T10:00:00+01:00", "vor drei tagen", ref="r1"),
            event("2026-12-25T10:00:00+01:00", "gestern", ref="r2"),
        ])
        self.assertEqual(self.analyze("--tage", "2").returncode, 0)
        self.assertEqual(self.bericht()["totals"]["events"], 1)

    def test_beleg_texte_werden_redigiert(self) -> None:
        mail = "nutzer" + "@" + "example.org"  # Muster im Test zusammengesetzt
        jsonl_schreiben(self.events, [
            event(IM_FENSTER, "Authorization: Bearer *** geheim", ref="r1"),
            event(IM_FENSTER, f"api_key=[SECRET] und {mail}", ref="r2"),
            event(IM_FENSTER, "jwt aaaaaaaaaa.bbbbbbbbbb.cccccccccc", ref="r3"),
        ])
        self.assertEqual(self.analyze().returncode, 0)
        roh = json.dumps(self.bericht(), ensure_ascii=False)
        md = self.report_md_text()
        for datei in (roh, md):
            for verboten in ("Tok-XYZ", "KEYVALUE", mail,
                             "aaaaaaaaaa.bbbbbbbbbb.cccccccccc"):
                self.assertNotIn(verboten, datei)
        self.assertIn("<REDACTED>", roh)
        self.assertIn("<MAIL>", roh)

    def test_json_flag_auf_stdout(self) -> None:
        jsonl_schreiben(self.events, [event(IM_FENSTER, "boom", ref="r1")])
        r = self.analyze("--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        daten = json.loads(r.stdout)
        self.assertEqual(daten["schema"], "fail-guard-report/1")
        self.assertEqual(daten["totals"]["events"], 1)

    def test_mehrere_quellen_und_top_begrenzung(self) -> None:
        evs = [event(IM_FENSTER, f"fehler art {chr(97 + i)}", quelle="kanban_run", ref=f"k{i}",
                     hinweis="crashed") for i in range(25)]
        evs.append(event(IM_FENSTER, "cron fehler", quelle="cron_exec", ref="c1"))
        jsonl_schreiben(self.events, evs)
        self.assertEqual(self.analyze().returncode, 0)
        b = self.bericht()
        self.assertEqual(b["totals"]["events"], 26)
        self.assertEqual(b["quellen"]["kanban_run"], 25)
        self.assertEqual(b["quellen"]["cron_exec"], 1)
        self.assertEqual(len(b["signaturen"]), 26)
        md = self.report_md_text()
        self.assertIn("Weitere 6 Signatur(en) im JSON-Report.", md)
        self.assertIn("### Beispiel-Events", md)

    def test_turn_cap_outcome_basiert_ergaenzt_vorschlag(self) -> None:
        jsonl_schreiben(self.events, [
            event(IM_FENSTER, "worker wurde beendet", quelle="kanban_run", ref="k1",
                  hinweis="timed_out"),
        ])
        self.assertEqual(self.analyze().returncode, 0)
        b = self.bericht()
        self.assertEqual(b["klassen"], [{"klasse": "turn_cap", "anzahl": 1}])
        vorschlag = b["vorschlaege"][0]["vorschlag"]
        self.assertIn(fga.TURN_CAP_OUTCOME_ZUSATZ.strip(), vorschlag)

    # --- v1.5 §6: Idempotenz, Ein-Lesung, fremde Zeile, Zeitkonvention -----
    def test_redaktion_idempotent(self) -> None:
        """P3a/§6: Redaktion zweimal anwenden -> identisches Ergebnis."""
        mail = "nutzer" + "@" + "example.org"
        roh = ("Authorization: Bearer geheim-token-4711 api_key=KEYVALUE "
               "jwt aaaaaaaaaa.bbbbbbbbbb.cccccccccc mail " + mail)
        einmal = fga.redigiere(roh)
        self.assertEqual(einmal, fga.redigiere(einmal))
        self.assertIn("<REDACTED>", einmal)
        self.assertIn("<MAIL>", einmal)
        for verboten in ("geheim-token-4711", "KEYVALUE", mail,
                         "aaaaaaaaaa.bbbbbbbbbb.cccccccccc"):
            self.assertNotIn(verboten, einmal)
        # bereits maskierter Text bleibt unveraendert
        for maske in ("<REDACTED>", "<MAIL>"):
            self.assertEqual(fga.redigiere(maske), maske)

    def test_redaktion_idempotent_collect_kopie(self) -> None:
        """C3 (i): Redaktions-Idempotenz auch fuer die Kopie in fail_guard_collect."""
        mail = "nutzer" + "@" + "example.org"
        roh = ("Authorization: Bearer *** api_key=[SECRET] "
               "jwt aaaaaaaaaa.bbbbbbbbbb.cccccccccc mail " + mail)
        einmal = fgc.redigiere(roh)
        self.assertEqual(einmal, fgc.redigiere(einmal))
        self.assertIn("<REDACTED>", einmal)
        self.assertIn("<MAIL>", einmal)
        for maske in ("<REDACTED>", "<MAIL>"):
            self.assertEqual(fgc.redigiere(maske), maske)

    def test_redaktion_muster_gleich_collect_und_analyze(self) -> None:
        """C3 (ii): collect- und analyze-Redaktionsmuster sind gleich (Pattern und Flags)."""
        self.assertEqual([p.pattern for p, _ in fgc._REDAKTION],
                         [p.pattern for p, _ in fga._REDAKTION])
        self.assertEqual([p.flags for p, _ in fgc._REDAKTION],
                         [p.flags for p, _ in fga._REDAKTION])
        self.assertEqual([e for _, e in fgc._REDAKTION], [e for _, e in fga._REDAKTION])

    def test_ein_lesung_genau_ein_lade_events_aufruf(self) -> None:
        """P3b/§6: analyze liest events.jsonl genau einmal (lade_events-Aufrufszaehler)."""
        jsonl_schreiben(self.events, [
            event(IM_FENSTER, "preflight: auftrag fehlt", ref="r1"),
            event(VORPERIODE, "preflight: auftrag fehlt", ref="r2"),
            event(IM_FENSTER, "boom", ref="r3"),
        ])
        aufrufe: list[str] = []
        echt = fga.lade_events

        def zaehlend(pfad):
            aufrufe.append(str(pfad))
            return echt(pfad)

        with mock.patch.object(fga, "lade_events", zaehlend):
            rc = fga.main(["--events", str(self.events), "--out-dir", str(self.out),
                           "--bezugsdatum", BEZUG])
        self.assertEqual(rc, 0)
        self.assertEqual(len(aufrufe), 1)
        b = self.bericht()
        self.assertEqual(b["totals"]["events"], 2)
        nach_sig = {s["sig"]: s for s in b["signaturen"]}
        self.assertEqual(nach_sig["preflight: auftrag fehlt"]["trend_vorperiode"], 1)

    def test_fremde_zeile_mit_bearer_redigiert_in_signatur_und_beispiel(self) -> None:
        """B8/§6: fremde Zeile mit Bearer im Roh-Text -> <REDACTED>, Token nirgends im Report."""
        token = "fremd-geheim-0815"
        roh = {
            "v": 1, "event_id": "fremd1", "ts": IM_FENSTER, "quelle": "hook_tool",
            "referenz": "call-7", "objekt": "job-a", "klassen_hinweis": "error",
            "text": f"request failed: Authorization: Bearer {token} (retry)", "meta": {},
        }
        jsonl_schreiben(self.events, [roh])
        r = self.analyze()
        self.assertEqual(r.returncode, 0, r.stderr)
        b = self.bericht()
        eintrag = b["signaturen"][0]
        self.assertIn("<redacted>", eintrag["sig"])
        self.assertIn("<REDACTED>", eintrag["beispiel"]["text"])
        self.assertNotIn(token, eintrag["sig"])
        self.assertNotIn(token, json.dumps(eintrag["beispiel"], ensure_ascii=False))
        self.assertNotIn(token, json.dumps(b, ensure_ascii=False))
        self.assertNotIn(token, self.report_md_text())

    def test_zeitkonvention_offset_desselben_moments_gleich(self) -> None:
        """B7/§6: +01:00/+02:00 desselben Moments -> identischer Fenster-/Grenzvergleich."""
        a = fga._parse_ts("2026-12-25T10:00:00+01:00")
        b = fga._parse_ts("2026-12-25T11:00:00+02:00")
        self.assertEqual(a, b)
        self.assertEqual(a.utcoffset(), b.utcoffset())
        # ts ohne Offset gilt als Maschinenzone (_TZ)
        self.assertEqual(fga._parse_ts("2026-12-25T10:00:00"),
                         datetime(2026, 12, 25, 10, 0, 0, tzinfo=fga._TZ))

        # Fenster-Grenze: derselbe Moment im +01:00- und +02:00-Gewand zaehlt gleich
        for ts_innen, ts_aussen in (
            ("2026-12-20T00:00:00+01:00", "2026-12-19T23:59:59+01:00"),
            ("2026-12-20T01:00:00+02:00", "2026-12-20T00:59:59+02:00"),
        ):
            jsonl_schreiben(self.events, [
                event(ts_innen, "an der grenze", ref="g1"),
                event(ts_aussen, "vor der grenze", ref="g2"),
            ])
            r = self.analyze()
            self.assertEqual(r.returncode, 0, r.stderr)
            bericht = self.bericht()
            self.assertEqual(bericht["totals"]["events"], 1, ts_innen)
            self.assertEqual([s["sig"] for s in bericht["signaturen"]], ["an der grenze"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
