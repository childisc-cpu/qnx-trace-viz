#!/usr/bin/env python3
"""Deterministic generator for samples/sample_trace.txt.

Regenerate the fixture with:
    python3 samples/make_sample.py [OUTPUT]

Emulates `traceprinter -f rt_demo.kev` output (wide mode, so priority and
policy fields are present) for a ~96 ms window of a 2-CPU QNX 8.0 system
running the demo program from demo/rt_demo.c.  All event times below are in
milliseconds relative to the trace start.

Processes / threads (pid, tid, prio, policy):
    pid 1      procnto          idle0 (CPU00), idle1 (CPU01)
    pid 4096   data_server      mostly THRECEIVE; data_server_rx (FIFO 45) bursts
    pid 725013 rt_demo          main, rt_periodic (FIFO 30, 10 ms period),
                                rt_load (RR 20, bursty), inv_low (10),
                                inv_med (20), inv_high (40), rcv_monitor (50)

The inversion trio and rcv_monitor/rt_load are assumed pinned to CPU01; the
rest run on CPU00, so every READY wait below is causally consistent:

  21.0-27.4  inversion scene A: inv_low holds the mutex (THRUNNING),
             inv_high blocks on it (THMUTEX), inv_med preempts inv_low and
             runs ~3 ms (the inversion), inv_low releases, inv_high waits
             in THREADY 1.50 ms behind rcv_monitor (FIFO 50), then runs.
  61.0-67.4  inversion scene B: same pattern, 1.50 ms THREADY wait.
  76.0-78.9  inversion scene C: short variant.
  50.0-51.8  rt_periodic wakes while CPU00 runs data_server_rx (FIFO 45):
             1.81 ms THREADY wait; rt_load likewise waits 1.77 ms behind
             rcv_monitor on CPU01.

The idle threads show a few multi-ms THREADY spans as well; that is what a
busy CPU legitimately looks like in a real trace, and the interesting
scheduling-latency story is in the RT threads' waits above.

Timestamps are strictly increasing hex cycle counts consistent with
TRACE_CYCLES_PER_SEC = 2,648,529,944 (1 ms = 2,648,530 cycles).
"""

import os
import sys

CYCLES_PER_SEC = 2_648_529_944
BASE_CYCLES = 0x128A000000

EVENTS = []


def _cyc(ms):
    return BASE_CYCLES + int(round(ms * CYCLES_PER_SEC / 1000.0))


def _emit(ms, cpu, cls, name, pid=None, tid=None, prio=None, policy=None,
          cont=None, extra=None):
    EVENTS.append((ms, cpu, cls, name, pid, tid, prio, policy, cont, extra))


def thread(ms, cpu, state, pid, tid, prio, policy):
    _emit(ms, cpu, "THREAD", state, pid, tid, prio, policy)


def proc_name(ms, pid, name):
    _emit(ms, "00", "PROC", "PROCCREATE_NAME", pid, None,
          None, None, ["pid:%d" % pid, "name %s" % name])


def thr_name(ms, pid, tid, name):
    _emit(ms, "00", "PROC", "PROCTHREAD_NAME", pid, tid,
          None, None, ["pid:%d" % pid, "tid:%d" % tid, "name %s" % name])


I0 = (1, 1, 0, 1)          # procnto idle, CPU00
I1 = (1, 2, 0, 1)          # procnto idle, CPU01
SRV = (4096, 1, 10, 2)     # data_server
RX = (4096, 2, 45, 1)      # data_server_rx
MAIN = (725013, 1, 10, 2)  # rt_demo main
PER = (725013, 2, 30, 1)   # rt_periodic
LOAD = (725013, 3, 20, 2)  # rt_load
LOW = (725013, 4, 10, 2)   # inv_low
MED = (725013, 5, 20, 2)   # inv_med
HI = (725013, 6, 40, 1)    # inv_high
MON = (725013, 7, 50, 1)   # rcv_monitor


def t(who, ms, cpu, state):
    thread(ms, cpu, state, who[0], who[1], who[2], who[3])


def _names():
    proc_name(0.00010, 1, "procnto-smp")
    proc_name(0.00020, 4096, "system/bin/data_server")
    proc_name(0.00030, 725013, "system/bin/rt_demo")
    named = [(I0, "idle"), (I1, "idle"), (SRV, "data_server"),
             (RX, "data_server_rx"), (MAIN, "main"), (PER, "rt_periodic"),
             (LOAD, "rt_load"), (LOW, "inv_low"), (MED, "inv_med"),
             (HI, "inv_high"), (MON, "rcv_monitor")]
    for i, (who, nm) in enumerate(named):
        thr_name(0.00040 + i * 0.00005, who[0], who[1], nm)


def _initial_dump():
    for i, who in enumerate((I0, I1, SRV, RX, MAIN, PER, LOAD, LOW, MED, HI, MON)):
        t(who, 0.0020 + i * 0.0001, "00", "THCREATE")
    t(I0, 0.010, "00", "THRUNNING")
    t(I1, 0.011, "01", "THRUNNING")
    t(SRV, 0.012, "00", "THRECEIVE")
    t(RX, 0.013, "00", "THNANOSLEEP")
    t(MAIN, 0.014, "00", "THRUNNING")
    t(PER, 0.015, "00", "THNANOSLEEP")
    t(LOAD, 0.016, "01", "THNANOSLEEP")
    t(LOW, 0.017, "01", "THNANOSLEEP")
    t(MED, 0.018, "01", "THNANOSLEEP")
    t(HI, 0.019, "01", "THNANOSLEEP")
    t(MON, 0.020, "00", "THNANOSLEEP")


def _main_thread():
    t(MAIN, 0.500, "00", "THJOIN")
    t(MAIN, 95.600, "00", "THREADY")
    t(MAIN, 95.610, "00", "THRUNNING")
    t(MAIN, 96.000, "00", "THDEAD")


def _server():
    for base in (6.0, 18.0, 33.0, 42.0, 66.0, 78.0):
        t(SRV, base, "00", "THRUNNING")
        t(SRV, base + 0.35, "00", "THREPLY")
        t(SRV, base + 0.50, "00", "THRECEIVE")
    t(SRV, 54.00, "00", "THRUNNING")
    t(SRV, 54.35, "00", "THSEM")
    t(SRV, 54.50, "00", "THREPLY")
    t(SRV, 54.60, "00", "THRECEIVE")


def _rx():
    for base, dur in ((12.0, 2.0), (50.0, 1.8), (74.0, 2.0)):
        t(RX, base, "00", "THREADY")
        t(RX, base + 0.01, "00", "THRUNNING")
        t(RX, base + dur, "00", "THNANOSLEEP")


def _periodic():
    for base in (10.0, 20.0, 30.0, 40.0, 60.0, 70.0, 80.0, 90.0):
        t(PER, base, "00", "THREADY")
        t(PER, base + 0.02, "00", "THRUNNING")
        t(PER, base + 0.32, "00", "THNANOSLEEP")
    t(PER, 50.00, "00", "THREADY")     # waits behind data_server_rx (FIFO 45)
    t(PER, 51.81, "00", "THRUNNING")
    t(PER, 52.11, "00", "THNANOSLEEP")


def _monitor():
    t(MON, 25.50, "01", "THREADY")     # scene A support burst
    t(MON, 25.52, "01", "THRUNNING")
    t(MON, 27.00, "01", "THNANOSLEEP")
    t(MON, 50.00, "01", "THREADY")     # mid burst delaying CPU01 wakeups
    t(MON, 50.01, "01", "THRUNNING")
    t(MON, 51.80, "01", "THNANOSLEEP")
    t(MON, 65.50, "01", "THREADY")     # scene B support burst
    t(MON, 65.52, "01", "THRUNNING")
    t(MON, 67.00, "01", "THNANOSLEEP")


def _load():
    for base in (3.0, 13.0, 55.5, 68.5, 72.5, 85.0, 93.0):
        t(LOAD, base, "01", "THREADY")
        t(LOAD, base + 0.01, "01", "THRUNNING")
        t(LOAD, base + 2.51, "01", "THNANOSLEEP")
    t(LOAD, 50.05, "01", "THREADY")     # waits behind rcv_monitor (FIFO 50)
    t(LOAD, 51.82, "01", "THRUNNING")
    t(LOAD, 54.32, "01", "THNANOSLEEP")


def _med_own_burst():
    t(MED, 37.00, "01", "THREADY")
    t(MED, 37.01, "01", "THRUNNING")
    t(MED, 38.50, "01", "THNANOSLEEP")


def _inversion(t0, hi_off, med_off, med_end, rel_off, hi_ready, hi_run):
    t(LOW, t0, "01", "THREADY")
    t(LOW, t0 + 0.01, "01", "THRUNNING")                 # takes the mutex
    t(HI, t0 + hi_off, "01", "THREADY")
    t(HI, t0 + hi_off + 0.01, "01", "THRUNNING")         # preempts inv_low
    t(HI, t0 + hi_off + 0.20, "01", "THMUTEX")           # blocks on the mutex
    t(LOW, t0 + hi_off + 0.009, "01", "THREADY")         # preempted by inv_high
    t(LOW, t0 + hi_off + 0.21, "01", "THRUNNING")
    t(MED, t0 + med_off, "01", "THREADY")
    t(MED, t0 + med_off + 0.01, "01", "THRUNNING")       # preempts inv_low
    t(LOW, t0 + med_off + 0.009, "01", "THREADY")        # ...the inversion
    t(MED, t0 + med_end, "01", "THNANOSLEEP")
    t(LOW, t0 + med_end + 0.01, "01", "THRUNNING")
    t(LOW, t0 + rel_off, "01", "THNANOSLEEP")            # releases the mutex
    t(HI, t0 + hi_ready, "01", "THREADY")                # woken by release
    t(HI, t0 + hi_run, "01", "THRUNNING")
    t(HI, t0 + hi_run + 0.40, "01", "THNANOSLEEP")


def _idle0():
    t(I0, 0.010, "00", "THRUNNING")
    for wake, run in ((0.013, 0.500), (5.999, 6.60), (10.0, 10.33), (12.0, 14.05),
                      (17.999, 18.60), (20.0, 20.33), (30.0, 30.33), (32.999, 33.61),
                      (40.0, 40.33), (41.999, 42.70), (50.0, 52.20), (53.999, 54.60),
                      (60.0, 60.33), (65.999, 66.60), (70.0, 70.33), (74.0, 76.10),
                      (77.999, 78.70), (80.0, 80.33), (90.0, 90.33), (95.609, 96.01)):
        t(I0, wake, "00", "THREADY")
        t(I0, run, "00", "THRUNNING")


def _idle1():
    t(I1, 0.011, "01", "THRUNNING")
    for wake, run in ((3.0, 5.51), (13.0, 15.51), (21.009, 27.50), (37.0, 38.60),
                      (50.0, 54.40), (55.5, 58.10), (61.0, 67.50), (68.5, 71.10),
                      (72.5, 75.10), (76.0, 79.00), (85.0, 87.60), (93.0, 95.60)):
        t(I1, wake, "01", "THREADY")
        t(I1, run, "01", "THRUNNING")


def _other_events():
    _emit(6.10, "00", "KERCALL", "KER_MSG_READV", 4096, 1)
    _emit(12.50, "01", "INTR", "INTR_INTERRUPT", extra="intr:0x00")
    _emit(30.05, "00", "KERCALL", "KER_CLOCK_TIME", 725013, 2)
    _emit(42.00, "01", "INTR", "INTR_INTERRUPT", extra="intr:0x01")
    _emit(54.10, "00", "KERCALL", "KER_SYNC_SEMWAIT", 4096, 1)
    _emit(72.00, "00", "INTR", "INTR_TIMER", extra="intr:0x00")


def build_text():
    del EVENTS[:]
    _names()
    _initial_dump()
    _main_thread()
    _server()
    _rx()
    _periodic()
    _monitor()
    _load()
    _med_own_burst()
    _idle0()
    _idle1()
    _inversion(21.0, 0.5, 1.0, 4.0, 4.5, 4.51, 6.01)   # scene A
    _inversion(61.0, 0.5, 1.0, 4.0, 4.5, 4.51, 6.01)   # scene B
    _inversion(76.0, 0.4, 1.0, 2.0, 2.5, 2.51, 2.52)   # scene C
    _other_events()

    lines = [
        "TRACE_CYCLES_PER_SEC:: %d" % CYCLES_PER_SEC,
        "TRACE_TRACELOGGER_ARGS:: tracelogger -w -s 3 -f /tmp/rt_demo.kev",
    ]
    last = None
    for ev in sorted(EVENTS, key=lambda e: e[0]):
        ms, cpu, cls, name, pid, tid, prio, policy, cont, extra = ev
        ts = _cyc(ms)
        if last is not None and ts <= last:
            ts = last + 1
        last = ts
        fields = []
        if pid is not None:
            fields.append("pid:%d" % pid)
        if tid is not None:
            fields.append("tid:%d" % tid)
        if prio is not None:
            fields.append("priority:%d" % prio)
        if policy is not None:
            fields.append("policy:%d" % policy)
        if extra:
            fields.append(extra)
        lines.append("t:0x%x CPU:%s %-16s:%-19s%s"
                    % (ts, cpu, cls, name, " ".join(fields)))
        for c in cont or []:
            lines.append("    " + c)
    return "\n".join(lines) + "\n"


def main(argv):
    if len(argv) > 1:
        out = argv[1]
    else:
        out = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "sample_trace.txt")
    text = build_text()
    with open(out, "w") as f:
        f.write(text)
    print("wrote %s (%d lines)" % (out, text.count("\n")))


if __name__ == "__main__":
    main(sys.argv)
