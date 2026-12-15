"""Tests for qnx_trace_viz (stdlib unittest).

Run from the project root:
    python3 -m unittest discover -s tests -v
"""

import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import qnx_trace_viz as qtv  # noqa: E402

SAMPLE = os.path.join(ROOT, "samples", "sample_trace.txt")
CLI = os.path.join(ROOT, "qnx_trace_viz.py")

BASE = (
    "TRACE_CYCLES_PER_SEC:: 1000000\n"
    "TRACE_TRACELOGGER_ARGS:: tracelogger -w -s 1 -f /tmp/t.kev\n"
)


def th(ts_hex, state, pid=1, tid=1, cpu="00", prio=None, pol=None):
    """One THREAD event line in traceprinter format (1 cycle = 1 us here)."""
    fields = "pid:%d tid:%d" % (pid, tid)
    if prio is not None:
        fields += " priority:%d" % prio
    if pol is not None:
        fields += " policy:%d" % pol
    return "t:%s CPU:%s THREAD          :%-19s%s" % (ts_hex, cpu, state, fields)


def kercall(ts_hex):
    return ("t:%s CPU:00 KERCALL         :KER_CLOCK_TIME     pid:1 tid:1"
            % ts_hex)


class TestHeaderParsing(unittest.TestCase):

    def test_cycle_header_and_args(self):
        headers, events, skipped = qtv.parse_text(BASE)
        self.assertEqual(headers["TRACE_CYCLES_PER_SEC"], "1000000")
        self.assertEqual(headers["TRACE_TRACELOGGER_ARGS"],
                         "tracelogger -w -s 1 -f /tmp/t.kev")
        self.assertEqual(events, [])
        self.assertEqual(skipped, 0)

    def test_extra_whitespace_and_unknown_headers(self):
        text = ("TRACE_CYCLES_PER_SEC::  2648529944  \n"
                 "TRACE_FOO:: bar\n")
        headers, _, _ = qtv.parse_text(text)
        self.assertEqual(headers["TRACE_CYCLES_PER_SEC"], "2648529944")
        self.assertEqual(headers["TRACE_FOO"], "bar")

    def test_get_cycles(self):
        cps, default = qtv.get_cycles(
            {"TRACE_CYCLES_PER_SEC": "2648529944"})
        self.assertEqual(cps, 2648529944)
        self.assertFalse(default)

    def test_get_cycles_fallback(self):
        with contextlib.redirect_stderr(io.StringIO()):
            for headers in ({}, {"TRACE_CYCLES_PER_SEC": "not-a-number"},
                            {"TRACE_CYCLES_PER_SEC": "0"}):
                cps, default = qtv.get_cycles(headers)
                self.assertEqual(cps, qtv.DEFAULT_CYCLES_PER_SEC)
                self.assertTrue(default)


class TestEventParsing(unittest.TestCase):

    def test_thread_event_with_priority(self):
        _, events, _ = qtv.parse_text(
            BASE + th("0x64", "THRUNNING", pid=7, tid=4, prio=10, pol=2) + "\n")
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertEqual((ev.ts, ev.cpu, ev.cls, ev.name),
                         (100, "00", "THREAD", "THRUNNING"))
        self.assertEqual((ev.pid, ev.tid, ev.priority, ev.policy),
                         (7, 4, 10, 2))

    def test_thread_event_without_priority(self):
        _, events, _ = qtv.parse_text(BASE + th("0x64", "THREADY") + "\n")
        ev = events[0]
        self.assertIsNone(ev.priority)
        self.assertIsNone(ev.policy)

    def test_unknown_state_and_other_classes(self):
        text = (BASE
                + th("0x64", "THWAITPAGE", prio=5, pol=2) + "\n"
                + th("0xc8", "THREADY", prio=5, pol=2) + "\n"
                + kercall("0x12c") + "\n"
                + "t:0x190 CPU:01 INTR            :INTR_INTERRUPT     intr:0x00\n")
        an = qtv.analyze(text, 1.0)
        self.assertEqual(an["events_total"], 4)
        self.assertEqual(an["events_thread"], 2)
        self.assertEqual(an["events_other"], 2)
        self.assertIn("THWAITPAGE", an["states"])  # unknown TH* handled generically
        states = {iv[2] for t in an["threads"] for iv in t["intervals"]}
        self.assertIn("THWAITPAGE", states)

    def test_garbage_and_orphan_lines_counted_as_skipped(self):
        text = (BASE
                + "    orphan continuation\n"
                + "hello world\n"
                + th("0x64", "THRUNNING") + "\n")
        _, events, skipped = qtv.parse_text(text)
        self.assertEqual(len(events), 1)
        self.assertEqual(skipped, 2)

    def test_policy_display(self):
        self.assertEqual(qtv._policy_str(1), "SCHED_FIFO")
        self.assertEqual(qtv._policy_str(2), "SCHED_RR")
        self.assertEqual(qtv._policy_str(7), "7")
        self.assertEqual(qtv._policy_str(None), "-")


class TestNameEvents(unittest.TestCase):

    def test_proc_create_name(self):
        text = (BASE
                + "t:0x64 CPU:00 PROC            :PROCCREATE_NAME    pid:4096\n"
                + "    pid:4096\n"
                + "    name system/bin/data_server\n"
                + th("0xc8", "THRECEIVE", pid=4096, tid=1, prio=10, pol=2) + "\n"
                + kercall("0x190") + "\n")
        an = qtv.analyze(text, 1.0)
        self.assertEqual(an["threads"][0]["label"],
                         "system/bin/data_server (4096:1)")

    def test_thread_name_variants(self):
        text = (BASE
                + "t:0x64 CPU:00 PROC            :PROCTHREAD_NAME    pid:5\n"
                + "    pid:5\n    tid:1\n"
                + "    name \"worker one\"\n"
                + th("0xc8", "THRUNNING", pid=5, tid=1, prio=30, pol=1) + "\n"
                + "t:0x190 CPU:00 PROC            :PROCTHREAD_NAME    pid:5\n"
                + "    pid:5\n    tid:2\n"
                + "    name: srv_alt\n"
                + th("0x1f4", "THREADY", pid=5, tid=2) + "\n"
                + kercall("0x258") + "\n")
        an = qtv.analyze(text, 1.0)
        labels = [t["label"] for t in an["threads"]]
        self.assertIn("worker one (5:1)", labels)
        self.assertIn("srv_alt (5:2)", labels)

    def test_name_before_first_thread_event(self):
        text = (BASE
                + "t:0x64 CPU:00 PROC            :PROCTHREAD_NAME    pid:5\n"
                + "    pid:5\n    tid:1\n"
                + "    name early_name\n"
                + th("0xc8", "THCREATE", pid=5, tid=1) + "\n"
                + th("0x12c", "THRUNNING", pid=5, tid=1) + "\n"
                + kercall("0x190") + "\n")
        an = qtv.analyze(text, 1.0)
        self.assertEqual(an["threads"][0]["label"], "early_name (5:1)")


class TestIntervals(unittest.TestCase):

    def test_basic_interval_building_and_trace_end(self):
        text = (BASE
                + th("0x64", "THRUNNING", prio=10, pol=2) + "\n"
                + th("0xc8", "THREADY", prio=10, pol=2) + "\n"
                + th("0x12c", "THRUNNING", prio=10, pol=2) + "\n"
                + kercall("0x190") + "\n")
        an = qtv.analyze(text, 1.0)
        t0 = an["threads"][0]
        self.assertEqual(t0["intervals"],
                         [[100, 200, "THRUNNING", 10, "00"],
                          [200, 300, "THREADY", 10, "00"],
                          [300, 400, "THRUNNING", 10, "00"]])
        self.assertEqual(t0["switches"], 3)

    def test_duplicate_state_merging(self):
        text = (BASE
                + th("0x64", "THREADY", prio=10) + "\n"
                + th("0x96", "THREADY", prio=12) + "\n"
                + th("0xfa", "THREADY", prio=12) + "\n"
                + th("0x12c", "THRUNNING", prio=12) + "\n"
                + kercall("0x190") + "\n")
        an = qtv.analyze(text, 1.0)
        ivs = an["threads"][0]["intervals"]
        self.assertEqual(len(ivs), 2)
        self.assertEqual(ivs[0][2], "THREADY")
        self.assertEqual(ivs[0][1], 300)        # merged across 100..300
        self.assertEqual(ivs[0][3], 12)         # keeps the latest priority
        self.assertEqual(an["threads"][0]["switches"], 2)

    def test_out_of_order_sorting(self):
        text = (BASE
                + th("0xc8", "THREADY") + "\n"      # written out of order
                + th("0x64", "THRUNNING") + "\n"
                + kercall("0x190") + "\n")
        an = qtv.analyze(text, 1.0)
        ivs = an["threads"][0]["intervals"]
        self.assertEqual([(iv[0], iv[2]) for iv in ivs],
                         [(100, "THRUNNING"), (200, "THREADY")])
        self.assertEqual(ivs[1][1], 400)             # extends to trace end


class TestReadyWaits(unittest.TestCase):

    TRACE = (BASE
             + th("0x64", "THRUNNING") + "\n"
             + th("0xc8", "THREADY") + "\n"     # 0.2 ms wait (200..400)
             + th("0x190", "THRUNNING") + "\n"
             + th("0x1f4", "THREADY") + "\n"     # 0.5 ms wait (500..1000)
             + th("0x3e8", "THRUNNING") + "\n"
             + kercall("0x7d0") + "\n")

    def test_default_threshold_excludes_sub_ms(self):
        an = qtv.analyze(self.TRACE, 1.0)
        self.assertEqual(an["ready_waits"], [])

    def test_threshold_filter_and_descending_order(self):
        an = qtv.analyze(self.TRACE, 0.1)
        self.assertEqual(len(an["ready_waits"]), 2)
        self.assertAlmostEqual(an["ready_waits"][0]["dur_ms"], 0.5, places=6)
        self.assertAlmostEqual(an["ready_waits"][1]["dur_ms"], 0.2, places=6)

    def test_threshold_is_strict(self):
        an = qtv.analyze(self.TRACE, 0.5)
        self.assertEqual(an["ready_waits"], [])
        an = qtv.analyze(self.TRACE, 0.3)
        self.assertEqual(len(an["ready_waits"]), 1)
        self.assertAlmostEqual(an["ready_waits"][0]["dur_ms"], 0.5, places=6)


class TestCpuBusyMath(unittest.TestCase):
    """Hand-computed trace: duration 300 cycles, CPU00 busy 250, CPU01 busy 100.

    Thread (1:1) on CPU00: RUNNING 100..300 then 350..400  -> 250 cycles
    Thread (2:1) on CPU01: RUNNING 150..250                -> 100 cycles
    KERCALL at 400 sets the trace end.
    """

    def test_hand_computed_cpu_percentages(self):
        text = (BASE
                + th("0x64", "THRUNNING", pid=1, tid=1, cpu="00") + "\n"
                + th("0x96", "THRUNNING", pid=2, tid=1, cpu="01") + "\n"
                + th("0xfa", "THREADY", pid=2, tid=1, cpu="01") + "\n"
                + th("0x12c", "THREADY", pid=1, tid=1, cpu="00") + "\n"
                + th("0x15e", "THRUNNING", pid=1, tid=1, cpu="00") + "\n"
                + kercall("0x190") + "\n")
        an = qtv.analyze(text, 1.0)
        self.assertEqual(an["duration"], 300)
        busy = {c: pct for c, _, pct in an["cpu_busy"]}
        self.assertAlmostEqual(busy["00"], 250.0 / 300.0 * 100.0, places=3)
        self.assertAlmostEqual(busy["01"], 100.0 / 300.0 * 100.0, places=3)
        self.assertAlmostEqual(an["overall_busy_pct"],
                               350.0 / (2 * 300.0) * 100.0, places=3)
        threads = {t["label"]: t for t in an["threads"]}
        self.assertAlmostEqual(threads["(1:1)"]["cpu_pct"],
                               250.0 / 300.0 * 100.0, places=3)
        self.assertAlmostEqual(threads["(2:1)"]["cpu_pct"],
                               100.0 / 300.0 * 100.0, places=3)


class TestHtmlOutput(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        with open(SAMPLE) as f:
            cls.an = qtv.analyze(f.read(), 1.0)
        cls.html_out = qtv.render_html(cls.an, "Sample Trace")

    def test_contains_names_lanes_legend(self):
        out = self.html_out
        self.assertIn("<canvas", out)
        self.assertIn('id="legend"', out)
        self.assertIn("rt_periodic (725013:2)", out)
        self.assertIn("inv_high (725013:6)", out)
        self.assertIn("THRUNNING", out)
        self.assertIn("THREADY", out)
        self.assertIn('style="background:#2fa84f"', out)  # RUNNING swatch colour
        self.assertIn('Long READY waits longer than 1.000 ms', out)

    def test_lane_data_payload(self):
        m = re.search(r"window\.TRACE = (\{.*\});</script>", self.html_out)
        self.assertIsNotNone(m)
        payload = json.loads(m.group(1))
        self.assertEqual(len(payload["threads"]), len(self.an["threads"]))
        self.assertEqual(payload["startCycles"], self.an["start"])
        self.assertEqual(payload["cyclesPerSec"], self.an["cps"])
        per = [t for t in payload["threads"]
               if t["label"].startswith("rt_periodic")]
        self.assertEqual(len(per), 1)
        self.assertGreater(len(per[0]["intervals"]), 10)
        self.assertTrue(all(len(iv) == 5 for iv in per[0]["intervals"]))

    def test_no_external_urls_or_leftover_markers(self):
        out = self.html_out
        self.assertNotIn("http://", out)
        self.assertNotIn("https://", out)
        self.assertNotIn("@@", out)


class TestHostileNameEscaping(unittest.TestCase):

    NAME = "</script><script>alert(1)</script>&\"'"

    @classmethod
    def setUpClass(cls):
        text = (BASE
                + "t:0x64 CPU:00 PROC            :PROCTHREAD_NAME    pid:1\n"
                + "    pid:1\n    tid:1\n"
                + "    name " + cls.NAME + "\n"
                + th("0xc8", "THRUNNING") + "\n"
                + kercall("0x190") + "\n")
        cls.an = qtv.analyze(text, 1.0)
        cls.html_out = qtv.render_html(cls.an, "Hostile")

    def test_name_preserved_in_analysis(self):
        self.assertEqual(self.an["threads"][0]["label"],
                         self.NAME + " (1:1)")

    def test_no_raw_script_breakout_in_html(self):
        out = self.html_out
        self.assertEqual(out.count("<script"), 2)      # only the template's own tags
        self.assertEqual(out.count("</script>"), 2)
        self.assertNotIn("<script>alert", out)
        self.assertNotIn("<!--", out)

    def test_json_payload_escapes_angle_bracket(self):
        m = re.search(r"window\.TRACE = (\{.*\});</script>", self.html_out)
        self.assertIsNotNone(m)
        self.assertIn(r"\u003c", m.group(1))
        self.assertNotIn("<", m.group(1))
        payload = json.loads(m.group(1))
        self.assertEqual(payload["threads"][0]["label"],
                         self.NAME + " (1:1)")

    def test_static_tables_html_escaped(self):
        out = self.html_out
        self.assertIn("&lt;/script&gt;", out)          # label cell, escaped
        self.assertIn("&amp;", out)                    # the bare & in the name


class TestCLI(unittest.TestCase):

    def run_cli(self, *args):
        return subprocess.run([sys.executable, CLI] + list(args),
                               capture_output=True, text=True)

    def test_end_to_end_on_sample(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "out.html")
            r = self.run_cli(SAMPLE, "-o", out)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(os.path.exists(out))
            self.assertGreater(os.path.getsize(out), 10000)
            with open(out, encoding="utf-8") as f:
                content = f.read()
            self.assertIn("<canvas", content)
            self.assertIn("rt_periodic", content)
            self.assertNotIn("http://", content)
            self.assertNotIn("https://", content)

    def test_default_output_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            inp = os.path.join(tmp, "in.txt")
            shutil.copyfile(SAMPLE, inp)
            r = self.run_cli(inp)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(os.path.exists(os.path.join(tmp, "in.html")))

    def test_summary_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "o.html")
            r = self.run_cli(SAMPLE, "-o", out, "--summary")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("cpu busy:", r.stdout)
            self.assertIn("long READY waits > 1.000 ms", r.stdout)
            self.assertIn("rt_periodic", r.stdout)

    def test_ready_threshold_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "o.html")
            r = self.run_cli(SAMPLE, "-o", out, "--summary",
                             "--ready-threshold-ms", "1000")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("long READY waits > 1000.000 ms: 0", r.stdout)

    def test_title_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "o.html")
            r = self.run_cli(SAMPLE, "-o", out, "--title", "My Report")
            self.assertEqual(r.returncode, 0, r.stderr)
            with open(out, encoding="utf-8") as f:
                self.assertIn("<title>My Report</title>", f.read())

    def test_error_on_no_thread_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            inp = os.path.join(tmp, "header_only.txt")
            with open(inp, "w") as f:
                f.write("TRACE_CYCLES_PER_SEC:: 1000000\n")
            r = self.run_cli(inp, "-o", os.path.join(tmp, "x.html"))
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("thread", r.stderr.lower())

    def test_error_on_zero_byte_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            inp = os.path.join(tmp, "zero.txt")
            open(inp, "w").close()
            r = self.run_cli(inp, "-o", os.path.join(tmp, "x.html"))
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("thread", r.stderr.lower())

    def test_error_on_missing_input(self):
        r = self.run_cli(os.path.join("no", "such", "file.txt"))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("cannot read", r.stderr.lower())


class TestSampleFixture(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        with open(SAMPLE) as f:
            cls.text = f.read()
        cls.lines = cls.text.splitlines()
        cls.an = qtv.analyze(cls.text, 1.0)

    def test_line_count_in_spec_range(self):
        self.assertGreaterEqual(len(self.lines), 200)
        self.assertLessEqual(len(self.lines), 600)

    def test_threads_and_names_resolved(self):
        self.assertEqual(len(self.an["threads"]), 11)
        labels = [t["label"] for t in self.an["threads"]]
        for want in ("rt_periodic (725013:2)", "rt_load (725013:3)",
                     "inv_low (725013:4)", "inv_med (725013:5)",
                     "inv_high (725013:6)", "rcv_monitor (725013:7)",
                     "data_server (4096:1)"):
            self.assertIn(want, labels)

    def test_monotonic_timestamps_in_file_order(self):
        _, events, _ = qtv.parse_text(self.text)
        last = None
        for ev in events:
            self.assertTrue(last is None or ev.ts > last,
                            "timestamp not strictly increasing in file order")
            last = ev.ts

    def test_has_long_ready_waits_over_default_threshold(self):
        self.assertGreaterEqual(len(self.an["ready_waits"]), 1)
        for w in self.an["ready_waits"]:
            self.assertGreater(w["dur_ms"], 1.0)
        durs = [w["end"] - w["start"] for w in self.an["ready_waits"]]
        self.assertEqual(durs, sorted(durs, reverse=True))

    def test_priority_inversion_scene_present(self):
        threads = {t["label"]: t for t in self.an["threads"]}
        hi = threads["inv_high (725013:6)"]
        cps = self.an["cps"]
        mutex_ms = sum(iv[1] - iv[0]
                       for iv in hi["intervals"] if iv[2] == "THMUTEX") \
            / cps * 1000.0
        self.assertGreater(mutex_ms, 4.0)     # blocked behind inv_low twice
        self.assertGreaterEqual(hi["ready_c"] / cps * 1000.0, 3.0)
        med = threads["inv_med (725013:5)"]
        self.assertGreaterEqual(med["run_c"] / cps * 1000.0, 8.0)
        self.assertLessEqual(
            threads["inv_low (725013:4)"]["prio_last"], 10)


class TestGeneratorDeterministic(unittest.TestCase):

    def test_build_text_is_deterministic_and_matches_fixture(self):
        spec = importlib.util.spec_from_file_location(
            "make_sample", os.path.join(ROOT, "samples", "make_sample.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        a = mod.build_text()
        b = mod.build_text()
        self.assertEqual(a, b)
        with open(SAMPLE) as f:
            self.assertEqual(a, f.read())


if __name__ == "__main__":
    unittest.main()
