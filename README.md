# qnx-trace-viz

Turn QNX kernel-trace text into an interactive timeline you can open anywhere.

`qnx_trace_viz.py` converts the text output of QNX's `traceprinter` (fed by
`tracelogger` on QNX 8.0) into a **single self-contained HTML file**: one lane
per thread, colour-coded state intervals, zoom/pan, hover tooltips, per-CPU
busy percentages, per-thread stats, and a long-READY-waits table that flags
likely scheduling latency. It is Python 3 **standard library only** — no
install, no dependencies, no server, and the output HTML pulls nothing from
the network, so it can be opened and shared anywhere as one artifact.

## Quick start (sample)

```
python3 qnx_trace_viz.py samples/sample_trace.txt --summary
# writes samples/sample_trace.html (default output: INPUT with .html suffix)
```

Open `samples/sample_trace.html` in any browser: scroll-wheel to zoom, drag
to pan, hover any interval for details, click a row in the "Long READY waits"
table to jump straight to it. The sample is a deterministic synthetic ~96 ms,
2-CPU trace containing a priority-inversion scene; regenerate it any time
with `python3 samples/make_sample.py`.

## Real workflow

1. On the QNX 8.0 target (QEMU or real hardware):
   `tracelogger -w -s 3 -f /tmp/test.kev`
   (`-w` = wide mode, adds priority/policy to thread events.)
2. Copy the binary trace out: `scp target:/tmp/test.kev .`
3. Convert to text on the host (`traceprinter` ships with the QNX SDP):
   `traceprinter -f test.kev > test.txt`
4. Visualise: `python3 qnx_trace_viz.py test.txt` (writes `test.html`)
5. Open `test.html` — everything (CSS, JS, data) is inside that one file.

A from-zero QEMU walkthrough (myQNX license → SDP 8.0 → mkqnximage → QEMU →
SSH → capture → visualise) is in [docs/codelab.md](docs/codelab.md).

## Demo program (`demo/rt_demo.c`)

Produces exactly the kind of trace the visualiser is for: a 10 ms periodic
FIFO-30 thread that reports period jitter, a bursty SCHED_RR-20 load thread,
and a priority-inversion trio — low (10) holds a `PTHREAD_PRIO_NONE` mutex,
high (40) blocks on it, medium (20) preempts low meanwhile. The source
comment explains how `PTHREAD_PRIO_INHERIT` would erase the inversion from
the trace.

```
# build (QNX SDP on the host)
qcc -Vgcc_ntox86_64 -o rt_demo demo/rt_demo.c -lpthread
scp -P 2222 rt_demo root@localhost:/tmp/

# on the target, one shell:
tracelogger -w -s 8 -f /tmp/rt_demo.kev
# another shell:
/tmp/rt_demo 5

# back on the host
scp -P 2222 root@localhost:/tmp/rt_demo.kev .
traceprinter -f rt_demo.kev > rt_demo.txt
python3 qnx_trace_viz.py rt_demo.txt
```

The same file also builds and runs on a plain Linux host
(`gcc -Wall -Wextra -O2 -o /tmp/rt_demo demo/rt_demo.c -lpthread`): without
root/CAP_SYS_NICE it prints a warning per thread and keeps running — the
mutex blocking is still visible, the preemption-driven inversion is weaker.
Runtime is bounded (default 5 s, `argv[1]` accepts 1..60 s), all threads are
joined, and the exit summary prints the jitter and inversion stats.

## Features

- One lane per thread, labelled name (when known) + pid:tid + priority/policy
- Colour-coded state intervals with a legend; RUNNING / READY / blocked
  states distinct; unknown `TH*` states handled generically with stable colours
- Time axis in ms relative to trace start; zoom (wheel + buttons), pan
  (drag), fit/reset
- Hover tooltip: thread, state, start/end, duration, priority, CPU
- Header stats: duration, event counts, thread count, cycles/sec,
  tracelogger args, per-CPU busy % and overall
- "Long READY waits" table (threshold via `--ready-threshold-ms`, default
  1 ms), sorted descending; clicking a row zooms to and highlights that
  interval
- Per-thread table: running/ready/blocked ms, CPU %, switches, prio max/last,
  policy
- `--summary` prints a text summary (threads, duration, CPU busy %, top
  READY waits) to stdout
- Robustness: missing cycles/sec falls back to a documented default with a
  warning; out-of-order timestamps are sorted; duplicate consecutive states
  are merged; non-THREAD event classes are counted, not crashed on; empty or
  thread-less input exits with a clear error; trace-derived strings are
  escaped in the HTML and in the embedded JSON

## Input format notes

Input is `traceprinter -f FILE.kev` text (QNX 8.0; `tracelogger -w`
recommended):

- Headers like `TRACE_CYCLES_PER_SEC:: 2648529944` — timestamps are CPU
  cycles; seconds = cycles / cycles-per-sec — and
  `TRACE_TRACELOGGER_ARGS:: tracelogger -w -s 3 -f /tmp/test.kev`
- Thread events, e.g.
  `t:0x128a4c0787 CPU:01 THREAD          :THSEM              pid:725013 tid:4 priority:10 policy:2`
  Without `-w`, `priority`/`policy` are absent — parsing still works; lanes
  show `prio -`.
- Known states: THRUNNING, THREADY, THSEM, THRECEIVE, THCREATE, THINTR,
  THMUTEX, THCONDVAR, THJOIN, THWAITTHREAD, THNANOSLEEP, THSIGWAITINFO,
  THSIGSUSPEND, THREPLY, THSEND, THSTACK, THDEAD; other `TH*` states are
  treated generically.
- Policy: 1 = SCHED_FIFO, 2 = SCHED_RR, others shown numerically.
- Thread/process names come from multi-line
  `PROC :PROCCREATE_NAME` / `PROC :PROCTHREAD_NAME` events (indented `pid:` /
  `tid:` / `name` continuation lines); `name x`, `name: x` and quoted
  values are all accepted, and names may appear before a thread's first
  THREAD event.
- Other event classes (KERCALL, INTR, ...) are counted in the stats but
  otherwise ignored.

## Limitations

- Timing captured under QEMU is indicative only: a virtual TSC under a
  loaded host is not a real-time reference. Treat absolute numbers
  sceptically; the relative structure (who blocks whom, how long relative
  to the period) is the useful part.
- Wide mode is recommended: without `tracelogger -w` there are no
  priority/policy fields, so lane labels and the per-thread table lose that
  information.
- Thread names are best-effort: they appear only if the trace window
  happened to include the name events, so threads created long before
  tracing may stay unnamed.
- Per-CPU busy % assumes RUNNING spans on one CPU never overlap (true on
  real hardware; a hand-edited trace could exceed 100%).
- A trace with no `TRACE_CYCLES_PER_SEC` header renders against the
  documented 1 GHz default — durations will be wrong unless that happens
  to be the real rate.

## Tests

```
python3 -m unittest discover -s tests -v    # 40 tests, stdlib unittest
```

## AI-use disclosure

Built with AI coding agents under the entrant's direction.
Production model record: OpenCode + river/GLM-5.3.

## License

MIT — see [LICENSE](LICENSE).
