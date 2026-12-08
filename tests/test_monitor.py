# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the opt-in build-host monitor (bits.monitoring.host)."""
import os
import unittest
from unittest.mock import patch

from bits.monitoring import host as monitor
from bits.monitoring.host import BuildMonitor, default_instance, _q


class InstanceTests(unittest.TestCase):
    def test_appends_runner_id(self):
        with patch.dict(os.environ, {"BITS_RUNNER_ID": "42"}, clear=False):
            self.assertTrue(default_instance().endswith("-42"))

    def test_ci_runner_id_fallback(self):
        env = {k: "" for k in ("BITS_RUNNER_ID",)}
        env["CI_RUNNER_ID"] = "job7"
        with patch.dict(os.environ, env, clear=False):
            self.assertTrue(default_instance().endswith("-job7"))

    def test_no_runner_id_is_bare_host(self):
        clear = {k: "" for k in ("BITS_RUNNER_ID", "CI_RUNNER_ID", "CI_RUNNER_SHORT_TOKEN")}
        with patch.dict(os.environ, clear, clear=False):
            self.assertNotIn("--", default_instance())  # no trailing empty id


class LabelTests(unittest.TestCase):
    def test_escapes_quotes_and_newlines(self):
        self.assertEqual(_q('a"b\nc'), 'a\\"b c')

    def test_label_carries_instance_and_job(self):
        m = BuildMonitor("http://x", instance="host-1")
        self.assertEqual(m._lbl(), 'instance="host-1",job="bits"')
        self.assertIn('mountpoint="/sw"', m._lbl('mountpoint="/sw"'))


class ByteParseTests(unittest.TestCase):
    def test_binary_and_decimal_units(self):
        self.assertEqual(BuildMonitor._bytes("1KiB"), 1024)
        self.assertEqual(BuildMonitor._bytes("2GB"), 2_000_000_000)
        self.assertEqual(BuildMonitor._bytes("1.5MiB"), int(1.5 * 1024 ** 2))
        self.assertEqual(BuildMonitor._bytes("1000"), 1000)

    def test_bad_input_is_none(self):
        self.assertIsNone(BuildMonitor._bytes("N/A"))

    def test_pct(self):
        self.assertEqual(BuildMonitor._pct("12.34%"), "12.3")
        self.assertIsNone(BuildMonitor._pct("--"))


class ActiveLinesTests(unittest.TestCase):
    def test_active_gauges_track_set_active(self):
        m = BuildMonitor("http://x", instance="h")
        m.set_active("ROOT", "x86_64-el9-opt", True)
        m.set_active("Boost", "x86_64-el9-opt", True)
        lines = m._active_lines()
        self.assertIn('bits_build_active_count{instance="h",job="bits"} 2', lines)
        self.assertTrue(any('package="ROOT"' in l and 'arch="x86_64-el9-opt"' in l
                            and l.startswith("bits_build_active{") for l in lines))
        m.set_active("ROOT", "x86_64-el9-opt", False)
        self.assertIn('bits_build_active_count{instance="h",job="bits"} 1', m._active_lines())


class ProgressLinesTests(unittest.TestCase):
    def setUp(self):
        from bits.monitoring import commit_status as progress
        self.progress = progress
        progress._state["ready"] = False          # no commit status: only the counters
        self.addCleanup(progress._state.update, {"ready": None})
        progress.set_total(3)
        self.addCleanup(progress.set_total, 0)

    def test_progress_by_pipeline_and_job(self):
        m = BuildMonitor("http://x", instance="h")
        with patch.dict(os.environ, {"CI_PIPELINE_ID": "16469296", "CI_JOB_ID": "87"}):
            self.progress.tick("ROOT")
            self.progress.tick("Geant4")
            lines = m._progress_lines()
            fast = m._fast_lines()
        lbl = 'instance="h",job="bits",pipeline="16469296",ci_job="87"'
        self.assertEqual(lines, ["bits_build_packages_total{%s} 3" % lbl,
                                 "bits_build_packages_started{%s} 2" % lbl,
                                 'bits_build_package_started{%s,package="Geant4"} 2' % lbl])
        self.assertIn(lines[1], fast)
        self.progress.finish()
        with patch.dict(os.environ, {"CI_PIPELINE_ID": "16469296", "CI_JOB_ID": "87"}):
            lines = m._progress_lines()
        self.assertEqual(lines[1:], ["bits_build_packages_started{%s} 3" % lbl,
                                     'bits_build_package_started{%s,package="Geant4"} 3' % lbl,
                                     "bits_build_packages_ended{%s} 1" % lbl])

    def test_nothing_outside_ci_or_before_the_plan(self):
        m = BuildMonitor("http://x", instance="h")
        with patch.dict(os.environ, {"CI_PIPELINE_ID": ""}):
            self.assertEqual(m._progress_lines(), [])
        self.progress.set_total(0)
        with patch.dict(os.environ, {"CI_PIPELINE_ID": "1"}):
            self.assertEqual(m._progress_lines(), [])


class PushTests(unittest.TestCase):
    def test_empty_lines_never_posts(self):
        m = BuildMonitor("http://x", instance="h")
        with patch("urllib.request.urlopen") as uo:
            m._push([])
            uo.assert_not_called()

    def test_push_posts_prometheus_body(self):
        m = BuildMonitor("http://vm:8428", instance="h")
        seen = {}

        class _Resp:
            def close(self): pass

        def _fake_urlopen(req, timeout=None):
            seen["url"] = req.full_url
            seen["body"] = req.data
            return _Resp()

        with patch("urllib.request.urlopen", _fake_urlopen):
            m._push(['node_load1{instance="h",job="bits"} 1.5'])
        self.assertEqual(seen["url"], "http://vm:8428/api/v1/import/prometheus")
        self.assertIn(b"node_load1", seen["body"])

    def test_the_first_push_that_works_is_said_once(self):
        m = BuildMonitor("http://vm:8428", instance="h")
        with patch("bits.monitoring.metrics.push_prometheus", return_value=204), \
             self.assertLogs("bits", "INFO") as said:
            m._push(["x 1"])
            m._push(["x 1"])
        self.assertEqual([r.getMessage() for r in said.records],
                         ["[monitor] first push OK (HTTP 204) -> http://vm:8428 as instance=h"])

    def test_push_swallows_errors(self):
        m = BuildMonitor("http://vm:8428", instance="h")
        with patch("urllib.request.urlopen", side_effect=OSError("down")):
            m._push(["x 1"])  # must not raise

    def test_repeated_failures_are_logged_rate_limited(self):
        m = BuildMonitor("http://vm:8428", instance="h")
        with patch("urllib.request.urlopen", side_effect=OSError("down")), \
             patch("bits.monitoring.host._now", side_effect=[0.0, 1.0, 700.0, 700.0]), \
             self.assertLogs("bits", "WARNING") as warned:
            m._push(["x 1"])   # first failure: logged
            m._push(["x 1"])   # 1 s later: suppressed
            m._push(["x 1"])   # 700 s later: logged again
        self.assertEqual([r.getMessage() for r in warned.records],
                         ["[monitor] first push FAILED -> http://vm:8428: down",
                          "[monitor] push still failing -> http://vm:8428: down"])


class StartSiteTests(unittest.TestCase):
    def test_monitor_not_gated_on_builders(self):
        # The monitor must start for sequential builds too: its start used to sit
        # inside `if args.builders > 1`, so plain builds never pushed anything.
        import ast, inspect
        from bits.build import run as build
        # bits_build calls start_host_monitor, which calls start_monitor: neither under builders.
        for function, called in ((build.bits_build, "start_host_monitor"),
                                 (build.start_host_monitor, "start_monitor")):
            tree = ast.parse(inspect.getsource(function))
            def calls_start(node):
                return any(isinstance(n, ast.Call)
                           and called in (getattr(n.func, "attr", ""), getattr(n.func, "id", ""))
                           for n in ast.walk(node))
            gated = [n for n in ast.walk(tree) if isinstance(n, ast.If)
                     and any("builders" in (getattr(x, "attr", None), getattr(x, "id", None))
                             for x in ast.walk(n.test))   # no ast.unparse: Python 3.8
                     and calls_start(n)]
            self.assertTrue(calls_start(tree), called)
            self.assertEqual(gated, [], called)


class ModuleApiTests(unittest.TestCase):
    def test_start_without_url_is_noop(self):
        self.assertIsNone(monitor.start_monitor(url=""))

    def test_note_build_without_monitor_is_safe(self):
        monitor.stop_monitor()          # ensure singleton cleared
        monitor.note_build("X", "arch", True)  # must not raise


class FastLoopTests(unittest.TestCase):
    def test_host_push_not_blocked_by_slow_du(self):
        """The regression: du(sw) runs on the slow thread, so the fast host push
        must still fire promptly even when du takes far longer than a tick.
        _host_lines is stubbed so the test does not depend on /proc (macOS CI)."""
        import time
        m = BuildMonitor("http://x", instance="h", interval=0.05,
                         disk_interval=0.05, sw_dir="/tmp")
        pushed = []
        m._push = lambda lines: pushed.append(list(lines))
        m._host_lines = lambda: ['node_load1{instance="h",job="bits"} 1.0']
        m._container_lines = lambda: []
        m._du = lambda path: (time.sleep(2.0), 999)[1]   # du is very slow
        m.start()
        time.sleep(0.4)                                   # << du's 2s
        m.stop(timeout=1.0)
        joined = "\n".join("\n".join(p) for p in pushed)
        self.assertIn("node_load1", joined)               # fast push still flowed

    def test_fast_lines_has_no_du(self):
        m = BuildMonitor("http://x", instance="h", sw_dir="/tmp")
        m._du = lambda path: self.fail("du must not run on the fast path")
        # bits_build_active_count is emitted on every platform (no /proc needed).
        self.assertIn("bits_build_active_count", "\n".join(m._fast_lines()))


if __name__ == "__main__":
    unittest.main()
