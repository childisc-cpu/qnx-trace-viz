# Build record

- **Date:** 2026-12-13
- **Tool:** OpenCode (interactive CLI coding agent)
- **Model:** river/GLM-5.3
- **AI-use disclosure:** Built with AI coding agents under the entrant's
  direction. Production model record: OpenCode + river/GLM-5.3.

## What was built

All files written from scratch, in one session, inside the project directory:

- `qnx_trace_viz.py` — host CLI (stdlib only): parses traceprinter text
  (TRACE_* headers; THREAD events with/without `-w` priority/policy;
  multi-line PROCCREATE_NAME/PROCTHREAD_NAME name events; other classes
  counted and ignored), builds per-(pid,tid) state intervals (out-of-order
  events sorted, duplicate consecutive states merged, last interval ends at
  trace end), computes per-thread stats, per-CPU busy %, long-READY waits;
  renders one self-contained interactive HTML report (inline CSS/vanilla JS,
  canvas timeline, zoom/pan/tooltip, header stats, legend, clickable
  READY-wait table, per-thread table, untrusted-string escaping incl.
  `\u003c`-escaped JSON payload); `--summary`, `--ready-threshold-ms`,
  `--title`, `-o`; clear errors + nonzero exit on empty/no-thread input;
  documented 1 GHz fallback with warning when cycles/sec is missing.
- `samples/make_sample.py` — deterministic generator for the fixture
  (synthetic ~96 ms, 2-CPU, 11-thread trace; three priority-inversion
  scenes; long READY waits over 1 ms; strictly increasing hex timestamps;
  causally consistent per-CPU schedule, verified overlap-free).
- `samples/sample_trace.txt` — generated fixture (295 lines, within the
  200–600 spec).
- `samples/sample_trace.html` — demo artifact rendered from the fixture.
- `tests/test_qnx_trace_viz.py` — 40 stdlib unittests across 10 classes.
- `demo/rt_demo.c` — QNX real-time demo: periodic SCHED_FIFO-30 thread
  (10 ms TIMER_ABSTIME period, jitter stats), bursty SCHED_RR-20 load
  thread, priority-inversion trio (10/20/40) on a PTHREAD_PRIO_NONE mutex
  with a PTHREAD_PRIO_INHERIT comment, guarded `pthread_setname_np` wrapper,
  bounded runtime with argv override, clean join + summary, graceful
  degradation without RT privileges.
- `README.md`, `LICENSE` (MIT), `docs/codelab.md` (added in the same
  session), and this file.

## Verification

- `python3 -m unittest discover -s tests -v` → **40 tests, all OK**
  (~0.7 s). Coverage: header parsing, event parsing with/without priority,
  name events (incl. before first THREAD event), interval building/merging/
  sorting, READY-wait detection (strict threshold, descending order),
  hand-computed per-CPU busy %, HTML content (names/legend/lane payload,
  zero `http://`/`https://`), hostile-name escaping, CLI end-to-end on the
  sample, nonzero exit on empty/missing input, fixture invariants, generator
  determinism. The hostile-name test caught and fixed a real quote-stripping
  bug in name extraction during the process.
- `python3 qnx_trace_viz.py samples/sample_trace.txt -o
  samples/sample_trace.html --summary` → OK; 31,339-byte output; `grep`
  confirms 0 `http://` and 0 `https://` references; both embedded
  `<script>` blocks pass `node --check`.
- `gcc -Wall -Wextra -O2 -o /tmp/rt_demo demo/rt_demo.c -lpthread` →
  compiles with **zero warnings**; `/tmp/rt_demo 2` (unprivileged container,
  no CAP_SYS_NICE → fallback path exercised) completed in 2.0 s: 199 periods
  (wake error min 57 / avg 76 / max 152 µs), 198 load bursts, 77 inversion
  scenes (inv_high blocked avg 2.61 / max 5.67 ms), clean shutdown and
  summary; argv bounds validated (exit 2 on 0 / 61).

## Known unfinished / pending

- **Real-trace validation pending**: no QNX SDP/QEMU environment was
  available in this build session; the parser targets the format
  specification in BRIEF.md plus a self-consistent synthetic fixture. First
  captures on a real QNX 8.0 target may reveal format quirks.
- **`qcc -Vgcc_ntox86_64` build of `demo/rt_demo.c` pending** (needs SDP
  8.0); host `gcc` verification passed. End-to-end
  tracelogger → traceprinter → qnx_trace_viz.py on a live target not yet
  exercised here.

## Process note

Initial full-task runs produced no files, so the build proceeded in recorded
steps in the same session (sample generator → parser/analyzer/CLI → HTML
renderer → tests → demo program → docs), with each step's commands, output,
and fixes verified before moving on.
