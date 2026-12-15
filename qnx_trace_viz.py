#!/usr/bin/env python3
"""qnx_trace_viz.py — turn QNX traceprinter text output into an interactive HTML timeline.

Expected pipeline:
    # on the QNX 8.0 target:
    tracelogger -w -s 3 -f /tmp/test.kev
    # on the host:
    traceprinter -f test.kev > test.txt
    python3 qnx_trace_viz.py test.txt            # -> test.html

The HTML file is fully self-contained (inline CSS + vanilla JS, no external
resources), so it can be opened anywhere and shared as a single artifact.

Timestamps in the input are CPU cycles; seconds = cycles / TRACE_CYCLES_PER_SEC.
If the TRACE_CYCLES_PER_SEC header is missing or unusable, this tool falls
back to DEFAULT_CYCLES_PER_SEC (1_000_000_000, i.e. an assumed ~1 GHz cycle
counter), prints a warning, and marks the value as assumed in its outputs —
all durations are then only as good as that assumption.

Python 3.7+ standard library only.
"""

import argparse
import colorsys
import html
import json
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

DEFAULT_CYCLES_PER_SEC = 1_000_000_000
THREAD_CLASS = "THREAD"
RUNNING_STATE = "THRUNNING"
READY_STATE = "THREADY"
POLICY_NAMES = {1: "SCHED_FIFO", 2: "SCHED_RR"}

HEADER_RE = re.compile(r"^([A-Z][A-Z0-9_]+)::\s*(.*)$")
EVENT_RE = re.compile(
    r"^t:(0x[0-9A-Fa-f]+)\s+CPU:(\S+)\s+(\S+?)\s*:\s*([A-Za-z0-9_.]+)\s*(.*)$")
FIELD_RE = re.compile(r"\b(pid|tid|priority|policy):(\S+)")
CONT_PID_RE = re.compile(r"^pid:?\s*(\d+)$")
CONT_TID_RE = re.compile(r"^tid:?\s*(\d+)$")
CONT_NAME_RE = re.compile(r"^name(?::\s*|\s+)(.+)$")


def _int(v):
    try:
        return int(v, 10)
    except (ValueError, TypeError):
        try:
            if isinstance(v, str) and v.lower().startswith("0x"):
                return int(v, 16)
        except ValueError:
            pass
    return None


@dataclass
class Event:
    ts: int                 # cycles
    cpu: str
    cls: str                 # THREAD, PROC, KERCALL, INTR, ...
    name: str                # THRUNNING, PROCCREATE_NAME, ...
    pid: Optional[int] = None
    tid: Optional[int] = None
    priority: Optional[int] = None
    policy: Optional[int] = None
    cont: list = field(default_factory=list)  # continuation lines (name events)


def parse_text(text):
    """Parse traceprinter text into (headers, events, skipped_line_count).

    Continuation lines (leading whitespace) attach to the most recent event.
    Lines that match neither a header nor an event are counted as skipped.
    """
    headers = {}
    events = []
    skipped = 0
    pending = None
    for raw in text.splitlines():
        if not raw.strip():
            continue
        if raw[0] in (" ", "\t"):
            if pending is not None:
                pending.cont.append(raw.strip())
            else:
                skipped += 1
            continue
        pending = None
        m = HEADER_RE.match(raw)
        if m:
            headers[m.group(1)] = m.group(2).strip()
            continue
        m = EVENT_RE.match(raw)
        if m:
            ts, cpu, cls, name, rest = m.groups()
            ev = Event(ts=int(ts, 16), cpu=cpu, cls=cls, name=name)
            for k, v in FIELD_RE.findall(rest):
                setattr(ev, k, _int(v))
            events.append(ev)
            pending = ev
            continue
        skipped += 1
    return headers, events, skipped


def extract_names(events):
    """Pull process/thread names out of multi-line *_NAME events.

    Liberal: continuation lines may use `pid:7`, `pid 7`, `name x`,
    `name: x`, `name "x y"` (quotes stripped).  A tid makes it a thread
    name for (pid, tid); without a tid it is a process name for pid.
    """
    proc_names = {}
    thread_names = {}
    for ev in events:
        if not ev.cont:
            continue
        pid, tid, name = ev.pid, ev.tid, None
        for c in ev.cont:
            m = CONT_PID_RE.match(c)
            if m:
                pid = _int(m.group(1))
                continue
            m = CONT_TID_RE.match(c)
            if m:
                tid = _int(m.group(1))
                continue
            m = CONT_NAME_RE.match(c)
            if m:
                v = (m.group(1) or "").strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1].strip()
                name = v
        if not name or pid is None:
            continue
        if tid is not None:
            thread_names[(pid, tid)] = name
        else:
            proc_names[pid] = name
    return proc_names, thread_names


def get_cycles(headers):
    """Return (cycles_per_sec, is_default) with the documented fallback."""
    raw = headers.get("TRACE_CYCLES_PER_SEC")
    if raw is not None:
        v = _int(raw)
        if v and v > 0:
            return v, False
    sys.stderr.write(
        "qnx_trace_viz: warning: no usable TRACE_CYCLES_PER_SEC header; "
        "assuming %d cycles/sec (timescales will be wrong)\n"
        % DEFAULT_CYCLES_PER_SEC)
    return DEFAULT_CYCLES_PER_SEC, True


def build_intervals(evs, trace_end):
    """State intervals for one thread, in event order.

    Each event starts a state lasting until the thread's next event (or
    trace_end).  Consecutive duplicate states are merged; the merged
    interval keeps the most recent priority/cpu.
    """
    ivs = []
    for i, e in enumerate(evs):
        end = evs[i + 1].ts if i + 1 < len(evs) else trace_end
        if end < e.ts:
            end = e.ts
        if ivs and ivs[-1][2] == e.name:
            ivs[-1][1] = end
            if e.priority is not None:
                ivs[-1][3] = e.priority
            if e.cpu is not None:
                ivs[-1][4] = e.cpu
        else:
            ivs.append([e.ts, end, e.name, e.priority, e.cpu])
    return ivs


def analyze(text, ready_threshold_ms):
    """Parse and analyze a trace.  Returns an analysis dict, or None if the
    input contains no thread events (caller reports the error)."""
    headers, events, skipped = parse_text(text)
    if not events:
        return None
    tevs = [e for e in events
            if e.cls == THREAD_CLASS and e.pid is not None and e.tid is not None]
    if not tevs:
        return None

    cps, cps_default = get_cycles(headers)
    start = min(e.ts for e in events)
    end = max(e.ts for e in events)
    duration = max(1, end - start)

    groups = {}
    for e in tevs:
        groups.setdefault((e.pid, e.tid), []).append(e)
    proc_names, thread_names = extract_names(events)

    threads = []
    cpu_busy = defaultdict(int)
    for key in sorted(groups):
        pid, tid = key
        evs = sorted(groups[key], key=lambda e: e.ts)
        for i, e in enumerate(evs):
            if e.name == RUNNING_STATE and e.cpu is not None:
                nxt = evs[i + 1].ts if i + 1 < len(evs) else end
                if nxt > e.ts:
                    cpu_busy[e.cpu] += nxt - e.ts
        ivs = build_intervals(evs, end)
        run_c = sum(iv[1] - iv[0] for iv in ivs if iv[2] == RUNNING_STATE)
        ready_c = sum(iv[1] - iv[0] for iv in ivs if iv[2] == READY_STATE)
        total_c = sum(iv[1] - iv[0] for iv in ivs)
        prios = [e.priority for e in evs if e.priority is not None]
        policies = [e.policy for e in evs if e.policy is not None]

        tname = thread_names.get(key)
        pname = proc_names.get(pid)
        nm = tname if tname is not None else (pname if pname is not None else "")
        label = ("%s " % nm if nm else "") + "(%d:%d)" % (pid, tid)
        if prios:
            sub = "prio %d/%d" % (max(prios), prios[-1])
        else:
            sub = "prio -"
        if policies:
            pol = policies[-1]
            sub += " \xc2\xb7 " + POLICY_NAMES.get(pol, str(pol))
        else:
            sub += " \xc2\xb7 -"

        threads.append({
            "pid": pid, "tid": tid,
            "proc_name": pname, "thread_name": tname,
            "label": label, "sub": sub,
            "prio_max": max(prios) if prios else None,
            "prio_last": prios[-1] if prios else None,
            "policy": policies[-1] if policies else None,
            "run_c": run_c, "ready_c": ready_c, "blocked_c": total_c - run_c - ready_c,
            "cpu_pct": run_c / duration * 100.0,
            "switches": len(ivs),
            "intervals": ivs,
        })

    waits = []
    for ti, th in enumerate(threads):
        for iv in th["intervals"]:
            if iv[2] == READY_STATE:
                dur_ms = (iv[1] - iv[0]) / cps * 1000.0
                if dur_ms > ready_threshold_ms:
                    waits.append({
                        "ti": ti, "start": iv[0], "end": iv[1],
                        "start_ms": (iv[0] - start) / cps * 1000.0,
                        "dur_ms": dur_ms, "prio": iv[3], "cpu": iv[4],
                    })
    waits.sort(key=lambda w: w["end"] - w["start"], reverse=True)

    cpus = sorted({e.cpu for e in events if e.cpu})
    cpu_busy_list = [(c, cpu_busy.get(c, 0),
                      cpu_busy.get(c, 0) / duration * 100.0) for c in cpus]
    if cpu_busy_list:
        overall = (sum(cy for _, cy, _ in cpu_busy_list)
                   / (len(cpu_busy_list) * duration) * 100.0)
    else:
        overall = 0.0

    states = {iv[2] for th in threads for iv in th["intervals"]}
    state_order = ([s for s in (RUNNING_STATE, READY_STATE) if s in states]
                   + sorted(states - {RUNNING_STATE, READY_STATE}))

    return {
        "cps": cps,
        "cycles_default": cps_default,
        "tracelogger_args": headers.get("TRACE_TRACELOGGER_ARGS"),
        "skipped_lines": skipped,
        "start": start, "end": end, "duration": duration,
        "events_total": len(events),
        "events_thread": len(tevs),
        "events_other": len(events) - len(tevs),
        "threads": threads,
        "cpu_busy": cpu_busy_list,
        "overall_busy_pct": overall,
        "ready_waits": waits,
        "ready_threshold_ms": ready_threshold_ms,
        "states": state_order,
    }


def _ms(cycles, cps):
    return "%.3f" % (cycles / cps * 1000.0)


def _policy_str(p):
    if p is None:
        return "-"
    return POLICY_NAMES.get(p, str(p))


def summary_text(an, input_name):
    cps = an["cps"]
    P = []
    P.append("trace: %s" % input_name)
    P.append("duration: %s ms" % _ms(an["duration"], cps))
    P.append("events: %d total (thread %d, other %d, skipped %d)"
             % (an["events_total"], an["events_thread"], an["events_other"],
                an["skipped_lines"]))
    P.append("threads: %d" % len(an["threads"]))
    note = " [default assumed]" if an["cycles_default"] else ""
    P.append("cycles/sec: %d%s" % (cps, note))
    if an["tracelogger_args"]:
        P.append("tracelogger args: %s" % an["tracelogger_args"])
    busy = "  ".join("CPU%s %.1f%%" % (c, pct) for c, _, pct in an["cpu_busy"])
    P.append("cpu busy: %s  overall %.1f%%" % (busy, an["overall_busy_pct"]))

    P.append("")
    waits = an["ready_waits"]
    P.append("long READY waits > %.3f ms: %d%s"
             % (an["ready_threshold_ms"], len(waits),
                " (top 10 shown)" if len(waits) > 10 else ""))
    if waits:
        P.append("  #   thread                       start(ms)    dur(ms)  prio  cpu")
        for i, w in enumerate(waits[:10]):
            th = an["threads"][w["ti"]]
            P.append("  %-3d %-28s %10.3f %10.3f  %4s  %s"
                     % (i + 1, th["label"], w["start_ms"], w["dur_ms"],
                        "-" if w["prio"] is None else w["prio"],
                        ("CPU" + w["cpu"]) if w["cpu"] else "-"))

    P.append("")
    P.append("per-thread totals:")
    P.append("  thread                       prio        run(ms)   ready(ms)"
             "  blocked(ms)   cpu%  switches")
    for th in an["threads"]:
        if th["prio_last"] is not None:
            pr = "%d/%d" % (th["prio_max"], th["prio_last"])
        else:
            pr = "-"
        P.append("  %-28s %-11s %10.3f %10.3f %11.3f %6.1f  %8d"
                 % (th["label"], pr,
                    th["run_c"] / cps * 1000.0,
                    th["ready_c"] / cps * 1000.0,
                    th["blocked_c"] / cps * 1000.0,
                    th["cpu_pct"], th["switches"]))
    return "\n".join(P)


_FIXED_STATE_COLORS = {
    "THRUNNING": "#2fa84f",
    "THREADY": "#f2a93b",
    "THMUTEX": "#d64550",
    "THSEM": "#4a7fb5",
    "THRECEIVE": "#8a5fb0",
    "THREPLY": "#b07cc0",
    "THSEND": "#5f74c8",
    "THCONDVAR": "#2aa6a0",
    "THJOIN": "#b0813e",
    "THWAITTHREAD": "#6f5fae",
    "THNANOSLEEP": "#8fae4a",
    "THSIGWAITINFO": "#a84a7e",
    "THSIGSUSPEND": "#94862c",
    "THINTR": "#c07a3a",
    "THCREATE": "#7f8a99",
    "THSTACK": "#8d99a8",
    "THDEAD": "#566070",
}


def state_color(state):
    """Deterministic colour for a thread state (unknown TH* states get a
    stable hashed hue, so unrelated traces render identically)."""
    color = _FIXED_STATE_COLORS.get(state)
    if color:
        return color
    h = 0
    for ch in state:
        h = (h * 31 + ord(ch)) & 0xFFFF
    r, g, b = colorsys.hls_to_rgb((h % 360) / 360.0, 0.52, 0.46)
    return "#%02x%02x%02x" % (round(r * 255), round(g * 255), round(b * 255))


def _stats_html(an):
    def kv(k, v):
        return '<span class="k">%s</span><span class="v">%s</span>' % (k, v)
    seq = [
        kv("duration:", "%s ms" % _ms(an["duration"], an["cps"])),
        kv("events:", "%d (thread %d, other %d, skipped %d)"
           % (an["events_total"], an["events_thread"], an["events_other"],
              an["skipped_lines"])),
        kv("threads:", "%d" % len(an["threads"])),
        kv("cycles/sec:", "%d%s" % (an["cps"],
           " [default assumed]" if an["cycles_default"] else "")),
        kv("tracelogger:", html.escape(an["tracelogger_args"] or "-")),
    ]
    if an["cpu_busy"]:
        busy = "  ".join("CPU%s %.1f%%" % (html.escape(c), pct)
                         for c, _, pct in an["cpu_busy"])
        busy += " &middot; overall %.1f%%" % an["overall_busy_pct"]
    else:
        busy = "-"
    seq.append(kv("cpu busy:", busy))
    return "".join(seq)


def _legend_html(an):
    return "".join(
        '<span class="it"><span class="sw" style="background:%s"></span>%s</span>'
        % (state_color(st), html.escape(st)) for st in an["states"])


def _ready_rows_html(an):
    waits = an["ready_waits"]
    if not waits:
        return ('<tr><td colspan="6" class="none">'
                "no READY intervals above threshold</td></tr>")
    rows = []
    for i, w in enumerate(waits[:500]):
        th = an["threads"][w["ti"]]
        rows.append(
            '<tr data-ti="%d" data-s="%d" data-e="%d">'
            "<td>%d</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>"
            % (w["ti"], w["start"], w["end"], i + 1,
               html.escape(th["label"]),
               "%.3f" % w["start_ms"],
               "%.3f" % w["dur_ms"],
               "-" if w["prio"] is None else "%d" % w["prio"],
               ("CPU" + html.escape(w["cpu"])) if w["cpu"] else "-"))
    return "".join(rows)


def _thread_rows_html(an):
    rows = []
    for th in an["threads"]:
        if th["prio_max"] is None:
            prio = "-"
        else:
            prio = "%d/%d" % (th["prio_max"], th["prio_last"])
        rows.append(
            "<tr><td>%s</td><td>%d:%d</td><td>%s</td><td>%s</td>"
            "<td>%s</td><td>%s</td><td>%s</td><td>%.1f</td><td>%d</td></tr>"
            % (html.escape(th["label"]), th["pid"], th["tid"], prio,
               html.escape(_policy_str(th["policy"])),
               _ms(th["run_c"], an["cps"]),
               _ms(th["ready_c"], an["cps"]),
               _ms(th["blocked_c"], an["cps"]),
               th["cpu_pct"], th["switches"]))
    return "".join(rows)


_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>@@TITLE@@</title>
<style>
:root { --bg:#0e131b; --panel:#151b26; --line:#232b3a; --fg:#d7deea; --dim:#8b95ab; --acc:#ffd66a; }
* { box-sizing: border-box; }
body { margin:0; padding:18px; background:var(--bg); color:var(--fg); font:14px/1.45 system-ui, sans-serif; }
h1 { font-size:19px; margin:0 0 10px; }
h2 { font-size:15px; margin:22px 0 8px; color:#aeb9d0; }
#stats { background:var(--panel); border:1px solid var(--line); border-radius:8px; padding:10px 14px; margin-bottom:12px; max-width:1100px; }
#stats .k { color:var(--dim); margin-right:6px; }
#stats .v { font-family:ui-monospace,Menlo,Consolas,monospace; font-size:12.5px; margin-right:18px; }
#toolbar { display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin:12px 0 6px; }
#toolbar button { background:#1c2433; color:var(--fg); border:1px solid var(--line); border-radius:6px; padding:4px 12px; cursor:pointer; font:12.5px ui-monospace,Menlo,Consolas,monospace; }
#toolbar button:hover { background:#243049; }
#hint { color:var(--dim); font:12px ui-monospace,Menlo,Consolas,monospace; }
#pos { color:var(--acc); font:12px ui-monospace,Menlo,Consolas,monospace; margin-left:4px; }
#scrollwrap { overflow-y:auto; max-height:70vh; border:1px solid var(--line); border-radius:8px; background:var(--panel); }
#tl { display:block; cursor:crosshair; }
#tip { display:none; position:fixed; z-index:10; background:#1a2230; border:1px solid #3a4661; color:var(--fg); font:11.5px/1.55 ui-monospace,Menlo,Consolas,monospace; padding:8px 10px; border-radius:6px; white-space:pre; pointer-events:none; max-width:360px; }
#legend { display:flex; flex-wrap:wrap; gap:6px 16px; background:var(--panel); border:1px solid var(--line); border-radius:8px; padding:10px 12px; max-width:1100px; }
#legend .it { display:flex; align-items:center; gap:6px; font:12px ui-monospace,Menlo,Consolas,monospace; }
#legend .sw { width:13px; height:13px; border-radius:3px; }
table { border-collapse:collapse; font:12.5px ui-monospace,Menlo,Consolas,monospace; max-width:1100px; width:100%; }
th, td { text-align:left; padding:4px 10px; border-bottom:1px solid var(--line); white-space:nowrap; }
th { color:var(--dim); font-weight:normal; }
tr[data-s]:hover { background:#1c2433; cursor:pointer; }
tr.sel { background:#2a3448; }
td.none { color:var(--dim); }
.foot { color:var(--dim); font:12px ui-monospace,Menlo,Consolas,monospace; margin-top:26px; }
</style>
</head>
<body>
<h1>@@TITLE@@</h1>
<div id="stats">@@STATS@@</div>
<div id="toolbar">
<button id="zin">zoom in</button>
<button id="zout">zoom out</button>
<button id="fit">fit / reset</button>
<span id="hint">times in ms relative to trace start &middot; wheel: zoom &middot; drag: pan &middot; hover: details &middot; click a READY row: jump to it</span>
<span id="pos"></span>
</div>
<div id="scrollwrap"><canvas id="tl"></canvas></div>
<div id="tip"></div>
<h2>Legend</h2>
<div id="legend">@@LEGEND@@</div>
<h2>Long READY waits longer than @@THRESHOLD@@ ms (@@WAITCOUNT@@)</h2>
<table id="ready">
<thead><tr><th>#</th><th>thread</th><th>start (ms)</th><th>duration (ms)</th><th>prio</th><th>cpu</th></tr></thead>
<tbody>@@READYROWS@@</tbody>
</table>
<h2>Threads</h2>
<table id="threads">
<thead><tr><th>thread</th><th>pid:tid</th><th>prio max/last</th><th>policy</th><th>running (ms)</th><th>ready (ms)</th><th>blocked (ms)</th><th>cpu %</th><th>switches</th></tr></thead>
<tbody>@@THREADROWS@@</tbody>
</table>
<div class="foot">Generated by qnx_trace_viz.py &middot; single self-contained HTML file &middot; no external resources.</div>
<script>window.TRACE = @@PAYLOAD@@;</script>
<script>
(function () {
'use strict';
var T = window.TRACE;
var cv = document.getElementById('tl');
var wrap = document.getElementById('scrollwrap');
var tip = document.getElementById('tip');
var pos = document.getElementById('pos');
var ctx = cv.getContext('2d');
var GUT = 220, LANE = 28, AXIS = 30;
var view = { s: T.startCycles, e: T.endCycles };
var hl = null;
var W = 0, H = 0, dpr = 1;
var drag = null;

function msOf(c) { return (c - T.startCycles) * 1000 / T.cyclesPerSec; }
function fmt(n) { return (Math.round(n * 1000) / 1000).toFixed(3); }
function durC() { return Math.max(1, view.e - view.s); }
function minSpan() { return Math.max(1, (T.endCycles - T.startCycles) / 1000000); }
function plotW() { return Math.max(1, W - GUT); }
function xOf(c) { return GUT + (c - view.s) * plotW() / durC(); }
function cOf(x) { return view.s + (x - GUT) * durC() / plotW(); }

function resize() {
    dpr = window.devicePixelRatio || 1;
    W = wrap.clientWidth;
    H = AXIS + T.threads.length * LANE;
    cv.width = Math.max(1, Math.floor(W * dpr));
    cv.height = Math.max(1, Math.floor(H * dpr));
    cv.style.width = W + 'px';
    cv.style.height = H + 'px';
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
}

function niceStep(span) {
    var raw = span / 10;
    var p = Math.pow(10, Math.floor(Math.log(raw) / Math.LN10));
    var m = [1, 2, 5, 10];
    for (var i = 0; i < m.length; i++) {
        if (m[i] * p >= raw) { return m[i] * p; }
    }
    return 10 * p;
}

function clip(s, maxw) {
    if (!s) { return ''; }
    if (ctx.measureText(s).width <= maxw) { return s; }
    var out = s + '..';
    while (s.length > 1 && ctx.measureText(out).width > maxw) {
        s = s.slice(0, -1);
        out = s + '..';
    }
    return out;
}

function draw() {
    ctx.clearRect(0, 0, W, H);
    ctx.fillStyle = '#0e131b';
    ctx.fillRect(0, 0, W, H);
    ctx.font = '11px monospace';
    var spanMs = msOf(view.e) - msOf(view.s);
    if (spanMs <= 0) { spanMs = 1; }
    var step = niceStep(spanMs);
    var dec = step < 0.01 ? 3 : (step < 0.1 ? 2 : (step < 1 ? 1 : 0));
    var tm = Math.ceil(msOf(view.s) / step) * step;
    ctx.fillStyle = '#8b95ab';
    ctx.fillText('t (ms)', 6, 18);
    for (; tm <= msOf(view.e) + 1e-9; tm += step) {
        var c = T.startCycles + tm * T.cyclesPerSec / 1000;
        var x = Math.round(xOf(c)) + 0.5;
        if (x < GUT) { continue; }
        ctx.strokeStyle = '#232b3a';
        ctx.beginPath();
        ctx.moveTo(x, 0);
        ctx.lineTo(x, H);
        ctx.stroke();
        ctx.fillStyle = '#8b95ab';
        ctx.fillText(tm.toFixed(dec), x + 3, 18);
    }
    for (var i = 0; i < T.threads.length; i++) {
        var th = T.threads[i], y = AXIS + i * LANE;
        if (i % 2) {
            ctx.fillStyle = 'rgba(255,255,255,0.02)';
            ctx.fillRect(GUT, y, W - GUT, LANE);
        }
        ctx.fillStyle = '#c9d3e6';
        ctx.fillText(clip(th.label, GUT - 12), 6, y + 12);
        ctx.font = '9px monospace';
        ctx.fillStyle = '#6f7c95';
        ctx.fillText(clip(th.sub, GUT - 12), 6, y + 24);
        ctx.font = '11px monospace';
        var ivs = th.intervals;
        for (var k = 0; k < ivs.length; k++) {
            var iv = ivs[k];
            if (iv[1] < view.s || iv[0] > view.e) { continue; }
            var x1 = xOf(iv[0]), x2 = xOf(iv[1]);
            if (x2 - x1 < 0.4) { x2 = x1 + 0.4; }
            ctx.fillStyle = T.stateColors[iv[2]] || '#6b7280';
            ctx.fillRect(x1, y + 4, x2 - x1, LANE - 9);
        }
    }
    if (hl) {
        var hy = AXIS + hl.ti * LANE;
        var hx1 = xOf(hl.s), hx2 = xOf(hl.e);
        if (hx2 - hx1 < 3) { hx1 -= 1.5; hx2 += 1.5; }
        ctx.fillStyle = 'rgba(255,214,102,0.07)';
        ctx.fillRect(hx1, AXIS, hx2 - hx1, H - AXIS);
        ctx.strokeStyle = '#ffd66a';
        ctx.lineWidth = 1.5;
        ctx.strokeRect(hx1 - 1, hy + 2, hx2 - hx1 + 2, LANE - 4);
        ctx.lineWidth = 1;
    }
}

function applyView(ns, ne) {
    var ms2 = minSpan();
    if (ne - ns < ms2) {
        var mid = (ns + ne) / 2;
        ns = mid - ms2 / 2;
        ne = mid + ms2 / 2;
    }
    if (ns < T.startCycles) { ne += T.startCycles - ns; ns = T.startCycles; }
    if (ne > T.endCycles) { ns -= ne - T.endCycles; ne = T.endCycles; }
    if (ns < T.startCycles) { ns = T.startCycles; }
    view.s = ns;
    view.e = Math.max(Math.min(ne, T.endCycles), ns);
    draw();
}

function zoomAt(c, f) {
    applyView(c - (c - view.s) * f, c + (view.e - c) * f);
}

document.getElementById('zin').onclick = function () {
    zoomAt((view.s + view.e) / 2, 0.8);
};
document.getElementById('zout').onclick = function () {
    zoomAt((view.s + view.e) / 2, 1.25);
};
document.getElementById('fit').onclick = function () {
    view.s = T.startCycles;
    view.e = T.endCycles;
    hl = null;
    clearSel();
    draw();
};

cv.addEventListener('wheel', function (e) {
    e.preventDefault();
    var r = cv.getBoundingClientRect();
    zoomAt(cOf(e.clientX - r.left), e.deltaY > 0 ? 1.25 : 0.8);
}, { passive: false });

cv.addEventListener('pointerdown', function (e) {
    if (e.button !== 0) { return; }
    drag = { x: e.clientX, s: view.s, e: view.e };
    cv.setPointerCapture(e.pointerId);
});

function hit(px, py) {
    var ti = Math.floor((py - AXIS) / LANE);
    if (ti < 0 || ti >= T.threads.length || px < GUT) { return null; }
    var t = cOf(px);
    var ivs = T.threads[ti].intervals;
    var best = null, bd = Infinity;
    for (var k = 0; k < ivs.length; k++) {
        var iv = ivs[k];
        if (t >= iv[0] && t < iv[1]) { best = iv; bd = 0; break; }
        var d = Math.min(Math.abs(t - iv[0]), Math.abs(t - iv[1]));
        if (d < bd) { bd = d; best = iv; }
    }
    if (!best) { return null; }
    if (bd > 0 && bd * plotW() / durC() > 5) { return null; }
    return { ti: ti, iv: best };
}

function showTip(e, h) {
    var iv = h.iv, th = T.threads[h.ti];
    var lines = [
        th.label,
        'state     ' + iv[2],
        'start     ' + fmt(msOf(iv[0])) + ' ms',
        'end       ' + fmt(msOf(iv[1])) + ' ms',
        'duration  ' + fmt(msOf(iv[1]) - msOf(iv[0])) + ' ms',
        'priority  ' + (iv[3] == null ? '-' : iv[3]),
        'cpu       ' + (iv[4] == null ? '-' : 'CPU' + iv[4])
    ];
    tip.textContent = lines.join('\n');
    tip.style.display = 'block';
    var tw = tip.offsetWidth, th2 = tip.offsetHeight;
    var x = e.clientX + 16, y = e.clientY + 14;
    if (x + tw > window.innerWidth - 8) { x = e.clientX - tw - 14; }
    if (y + th2 > window.innerHeight - 8) { y = e.clientY - th2 - 12; }
    if (x < 8) { x = 8; }
    if (y < 8) { y = 8; }
    tip.style.left = x + 'px';
    tip.style.top = y + 'px';
}

function hideTip() { tip.style.display = 'none'; }

cv.addEventListener('pointermove', function (e) {
    var r = cv.getBoundingClientRect();
    var px = e.clientX - r.left, py = e.clientY - r.top;
    if (drag) {
        var dc = (drag.e - drag.s) / plotW() * (drag.x - e.clientX);
        applyView(drag.s + dc, drag.e + dc);
        hideTip();
        return;
    }
    pos.textContent = 't = ' + fmt(msOf(cOf(px))) + ' ms';
    var h = hit(px, py);
    if (h) { showTip(e, h); } else { hideTip(); }
});
cv.addEventListener('pointerup', function () { drag = null; });
cv.addEventListener('pointercancel', function () { drag = null; });
cv.addEventListener('pointerleave', function () { hideTip(); });

var rows = Array.prototype.slice.call(
    document.querySelectorAll('#ready tbody tr[data-s]'));

function clearSel() {
    for (var i = 0; i < rows.length; i++) { rows[i].className = ''; }
}

for (var ri = 0; ri < rows.length; ri++) {
    rows[ri].addEventListener('click', (function (row) {
        return function () {
            clearSel();
            row.className = 'sel';
            var ti = parseInt(row.getAttribute('data-ti'), 10);
            var s = parseInt(row.getAttribute('data-s'), 10);
            var ee = parseInt(row.getAttribute('data-e'), 10);
            var pad = Math.max((ee - s) * 4,
                               (T.endCycles - T.startCycles) / 200);
            hl = { ti: ti, s: s, e: ee };
            applyView(s - pad, ee + pad);
            wrap.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        };
    })(rows[ri]));
}

window.addEventListener('resize', function () { resize(); draw(); });
resize();
draw();
})();
</script>
</body>
</html>
"""


def render_html(an, title):
    """Full interactive report: static escaped stats/tables + canvas timeline
    driven by an embedded JSON payload (self-contained, no external URLs)."""
    state_colors = {st: state_color(st) for st in an["states"]}
    payload = {
        "title": title,
        "cyclesPerSec": an["cps"],
        "cyclesIsDefault": an["cycles_default"],
        "traceloggerArgs": an["tracelogger_args"],
        "startCycles": an["start"],
        "endCycles": an["end"],
        "readyThresholdMs": an["ready_threshold_ms"],
        "stateColors": state_colors,
        "threads": [
            {"label": th["label"], "sub": th["sub"],
             "intervals": th["intervals"]}
            for th in an["threads"]
        ],
    }
    pjson = json.dumps(payload).replace("<", "\\u003c")
    page = _HTML_TEMPLATE
    for marker, value in (
            ("@@TITLE@@", html.escape(title)),
            ("@@STATS@@", _stats_html(an)),
            ("@@LEGEND@@", _legend_html(an)),
            ("@@THRESHOLD@@", "%.3f" % an["ready_threshold_ms"]),
            ("@@WAITCOUNT@@", "%d" % len(an["ready_waits"])),
            ("@@READYROWS@@", _ready_rows_html(an)),
            ("@@THREADROWS@@", _thread_rows_html(an)),
            ("@@PAYLOAD@@", pjson)):
        page = page.replace(marker, value)
    return page


def die(msg, code=1):
    sys.stderr.write("qnx_trace_viz: error: %s\n" % msg)
    sys.exit(code)


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="qnx_trace_viz.py",
        description="Turn QNX traceprinter text output into a "
                    "self-contained interactive HTML timeline.")
    ap.add_argument("input", help="traceprinter text output file")
    ap.add_argument("-o", "--output", metavar="OUTPUT.html",
                    help="output HTML path (default: INPUT with .html suffix)")
    ap.add_argument("--ready-threshold-ms", type=float, default=1.0, metavar="N",
                    help="threshold in ms for the long-READY-waits table "
                         "(default: 1.0)")
    ap.add_argument("--title", metavar="T",
                    help="HTML title (default: input file name)")
    ap.add_argument("--summary", action="store_true",
                    help="print a text summary to stdout")
    args = ap.parse_args(argv)

    if args.ready_threshold_ms < 0:
        die("ready threshold must be >= 0")

    try:
        with open(args.input, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError as e:
        die("cannot read %s: %s" % (args.input, e))

    an = analyze(text, args.ready_threshold_ms)
    if an is None:
        die("no THREAD events found in input — expected traceprinter text "
            "(produced by: traceprinter -f FILE.kev > FILE.txt)")

    title = args.title or os.path.basename(args.input)
    out = args.output or os.path.splitext(args.input)[0] + ".html"
    try:
        with open(out, "w", encoding="utf-8") as f:
            f.write(render_html(an, title))
    except OSError as e:
        die("cannot write %s: %s" % (out, e))

    print("wrote %s (%d threads, %d events)"
          % (out, len(an["threads"]), an["events_total"]))
    if args.summary:
        print()
        print(summary_text(an, os.path.basename(args.input)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
