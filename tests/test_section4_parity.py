"""Paritaet der DESIGN.md-Paragraph-4-Helfer: Plugin gegen Kernskript.

Die Paragraph-4-Helfer im Plugin (__init__.py) sind eine bewusste Zweitkopie von
scripts/fail_guard_collect.py (DESIGN.md v1.6). Dieser Test verhindert, dass die
Kopien auseinanderdriften; _REDAKTION wird zusaetzlich gegen
scripts/fail_guard_analyze.py geprueft.

Aufruf aus dem Repo-Root:
    python -m unittest tests/test_section4_parity.py -v

In einer install.sh-Kopie des Plugins fehlt der Ordner scripts/; die betroffenen
Tests werden dann per skipTest uebersprungen (setUpClass wirft nie ImportError).
"""

from __future__ import annotations

import importlib
import importlib.util
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
INIT_PY = REPO_ROOT / "__init__.py"
SCRIPTS_DIR = REPO_ROOT / "scripts"
COLLECT_PY = SCRIPTS_DIR / "fail_guard_collect.py"
ANALYZE_PY = SCRIPTS_DIR / "fail_guard_analyze.py"

# Stichproben fuer _redigiere/_saeubern (mind. 5 gefordert).
_TOK = "tok_" + "x" * 12
_MAIL = "kunde" + "@" + "firma" + ".de"
REDAKTION_STICHPROBEN = (
    "Bearer " + _TOK,
    "Authorization: " + "Bearer " + _TOK,
    "jwt aaa.bbb.ccc",
    "jwt aaaabbbbcc.ddddeeeeff.gggghhhhii",
    "api_key" + "=" + "wert" + "geheim" + " " + "secret" + ":" + " anderer_geheim"
    + " " + "token" + "=" + "abcdef123",
    _MAIL + " und zweiter.person" + "@" + "example" + ".org",
    "",
    "x" * 600,
    "zeile1" + chr(10) + "zeile2" + chr(13) + chr(10) + "zeile3" + chr(9) + "mit tab",
)

# Faelle fuer _event_id/event_id (mind. 3 gefordert, inkl. leerem Text und #-Zaehler).
EVENT_ID_FAELLE = (
    ("hook_tool", "sess-1#1", "2026-12-26T10:00:00+01:00", ""),
    ("hook_tool", "sess-1#2", "2026-12-26T10:00:00+01:00", "permission denied"),
    ("hook_dropped", "hook#1", "2026-12-26T10:00:00+01:00", ""),
    ("cron_exec", "17", "", "fehler text"),
)

META_MISCHUNG = {
    "task_id": "t-1",
    "status": "error",
    "exit_code": 137,
    "heartbeat_stale": True,
    "exit_kind": "crashed",
    "worker_pid": 4321,
    "unexpected": "darf nicht durch",
}
META_ERWARTET = {"task_id": "t-1", "status": "error", "exit_code": 137,
                 "heartbeat_stale": True}


def _lade_plugin():
    spec = importlib.util.spec_from_file_location("hermes_fail_guard_parity_plugin", INIT_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _lade_kernskript(test: unittest.TestCase, pfad: Path, modulname: str):
    """Kernskript aus scripts/ importieren; fehlt es, Test ueberspringen."""
    if not pfad.is_file():
        test.skipTest(f"{pfad.name} fehlt (Plugin-Kopie ohne scripts/): {pfad}")
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    try:
        return importlib.import_module(modulname)
    except ImportError as exc:
        test.skipTest(f"{modulname} nicht importierbar: {exc}")


def _redaktion_signatur(modul):
    """(pattern, flags, ersatz) aller Redaktionsmuster in fester Reihenfolge."""
    return [(muster.pattern, muster.flags, ersatz) for muster, ersatz in modul._REDAKTION]


class Section4ParityCollectTest(unittest.TestCase):
    """Plugin-Helfer gegen scripts/fail_guard_collect.py."""

    def setUp(self):
        self.plugin = _lade_plugin()
        self.collect = _lade_kernskript(self, COLLECT_PY, "fail_guard_collect")

    def test_meta_whitelist_gleich_collect(self):
        self.assertIsInstance(self.plugin.META_WHITELIST, tuple)
        self.assertIsInstance(self.collect.META_WHITELIST, tuple)
        self.assertEqual(set(self.plugin.META_WHITELIST), set(self.collect.META_WHITELIST))

    def test_redaktion_muster_flags_ersatz_gleich_collect(self):
        self.assertGreater(len(self.plugin._REDAKTION), 0)
        self.assertEqual(_redaktion_signatur(self.plugin), _redaktion_signatur(self.collect))

    def test_redigiere_verhalten_gleich_collect(self):
        for index, probe in enumerate(REDAKTION_STICHPROBEN):
            with self.subTest(index=index):
                self.assertEqual(self.plugin._redigiere(probe), self.collect.redigiere(probe))

    def test_saeubern_verhalten_gleich_collect(self):
        for index, probe in enumerate(REDAKTION_STICHPROBEN):
            with self.subTest(index=index):
                self.assertEqual(self.plugin._saeubern(probe), self.collect.saeubern(probe))

    def test_event_id_gleich_collect(self):
        for quelle, referenz, ts, text in EVENT_ID_FAELLE:
            with self.subTest(quelle=quelle, referenz=referenz):
                self.assertEqual(self.plugin._event_id(quelle, referenz, ts, text),
                                 self.collect.event_id(quelle, referenz, ts, text))

    def test_meta_gefiltert_gleich_collect(self):
        self.assertEqual(self.plugin._meta_gefiltert(META_MISCHUNG),
                         self.collect.meta_gefiltert(META_MISCHUNG))
        self.assertEqual(self.plugin._meta_gefiltert(META_MISCHUNG), META_ERWARTET)
        self.assertEqual(self.plugin._meta_gefiltert(None), self.collect.meta_gefiltert({}))
        self.assertEqual(self.plugin._meta_gefiltert({}), {})


class Section4ParityAnalyzeTest(unittest.TestCase):
    """Plugin-_REDAKTION gegen scripts/fail_guard_analyze.py."""

    def setUp(self):
        self.plugin = _lade_plugin()
        self.analyze = _lade_kernskript(self, ANALYZE_PY, "fail_guard_analyze")

    def test_redaktion_muster_flags_ersatz_gleich_analyze(self):
        self.assertGreater(len(self.plugin._REDAKTION), 0)
        self.assertEqual(_redaktion_signatur(self.plugin), _redaktion_signatur(self.analyze))

    def test_redigiere_verhalten_gleich_analyze(self):
        for index, probe in enumerate(REDAKTION_STICHPROBEN):
            with self.subTest(index=index):
                self.assertEqual(self.plugin._redigiere(probe), self.analyze.redigiere(probe))


if __name__ == "__main__":
    unittest.main(verbosity=2)
