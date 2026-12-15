# Capture your first kernel trace on QNX 8.0 in QEMU and visualise it

This walkthrough takes you from a bare x86_64 Linux host to an interactive
HTML timeline of a real kernel trace — including a deliberate priority
inversion you can point at in the browser. Budget an afternoon the first
time; after that the loop takes about fifteen minutes.

You need: a Linux host with virtualization support (KVM recommended),
roughly 40 GB of free disk, a web browser, and this repository.

## 0. What you will have at the end

- QEMU running a QNX 8.0 x86_64 system you can SSH into
- `rt_demo` (from `demo/rt_demo.c`) running inside it: a 10 ms periodic
  real-time thread, a bursty load thread, and a low/medium/high
  priority-inversion trio sharing a mutex
- a kernel trace of that demo captured with `tracelogger`, converted with
  `traceprinter`, and rendered by `qnx_trace_viz.py`

## 1. Get the free QNX license (myQNX)

**Command** (no shell yet — this is a web flow):

1. Create an account at qnx.com and sign in to your myQNX portal.
2. Request the free non-commercial license for the QNX Software Development
   Platform 8.0, read the terms, and accept them.
3. Deploy the license: the portal either has a deploy action that binds the
   license to your QNX account, or offers a license file that QNX Software
   Center will import — take whichever path the site presents.

**Expected:** your account shows an active SDP 8.0 non-commercial license.

**Why:** qcc, the SDP downloads, and the host-side trace tools are
license-gated; the free non-commercial license covers everything here.

*Environment-dependent:* portal layouts change; follow the site's current
wording rather than these step names.

## 2. Install QNX Software Center

**Command:**

```
# from your myQNX downloads page, get the Linux installer, then:
chmod +x qnxsoftwarecenter-*-linux-*.run
./qnxsoftwarecenter-*-linux-*.run
```

**Expected:** the Software Center GUI opens and asks you to sign in with
your QNX account; the license from step 1 shows up under it.

**Why:** Software Center is the installer and license keeper for everything
QNX — SDP 8.0 arrives through it.

*Environment-dependent:* the installer's exact filename varies by release.

## 3. Install SDP 8.0

**Command** (inside Software Center): select and install
**QNX Software Development Platform 8.0**.

**Expected:** files appear under `/opt/qnx800` (the default install root).

**Why:** SDP 8.0 provides `qcc` (the cross compiler), `traceprinter` (host
side), and the target-side `tracelogger` binaries that get baked into your
QEMU image.

*Environment-dependent:* pick a different install root if you prefer, but
keep the path straight in the next step.

## 4. Source the SDP environment

**Command:**

```
source /opt/qnx800/qnxsdp-env.sh
qcc --version
```

**Expected:** `qcc` prints an 8.0.x version mentioning `gcc_ntox86_64`.

**Why:** the env script puts the toolchain on `PATH` and sets
`QNX_HOST`/`QNX_TARGET`; without it, neither `qcc` nor `traceprinter` will
be found later.

*Environment-dependent:* source it in every new shell (or add it to your
`~/.bashrc`), and adjust the path if you moved the install.

## 5. Build a QEMU image with mkqnximage

**Command:**

```
git clone https://github.com/qnx/mkqnximage.git
cd mkqnximage
python3 ./mkqnximage.py --help        # your release's exact flag spellings
python3 ./mkqnximage.py --target x86_64 --build-type qemu \
    --ssh-key ~/.ssh/id_rsa.pub images/
```

**Expected:** under the output directory you get a bootable QNX x86_64
image set — an IFS (boot kernel) plus a disk image, usually alongside a
generated QEMU launch script.

**Why:** mkqnximage turns the SDP you installed into a bootable system,
wired for QEMU, with sshd up and *your* public key authorized for root.

*Environment-dependent:* flag names differ between mkqnximage releases —
the three things you want are "x86_64 target", "qemu build", and "embed my
SSH key"; read its `--help`/README and use your release's spelling. If you
have no SSH key yet: `ssh-keygen -t ed25519`.

## 6. Launch QEMU with user networking

**Command** (from the directory holding the images — or just run the launch
script mkqnximage generated, which contains the equivalent):

```
qemu-system-x86_64 -enable-kvm -m 2048 -smp 2 -nographic \
  -kernel images/x86_64/ifs-x86_64.bin \
  -drive format=raw,file=images/x86_64/qnx86-64.img \
  -netdev user,id=net0,hostfwd=tcp::2222-:22 \
  -device e1000,netdev=net0
```

**Expected:** QNX boot messages scroll by and end at a shell prompt inside
this same terminal.

**Why:** user networking needs no root networking setup on the host, and
`hostfwd=tcp::2222-:22` maps host port 2222 to the guest's port 22 so the
next step can SSH in.

*Environment-dependent:* IFS/disk filenames come from step 5's output;
`-enable-kvm` needs `/dev/kvm` (drop it to run much slower); with `-smp 2`
you get two CPUs to look at in the timeline.

## 7. SSH in

**Command** (a new host shell):

```
ssh -p 2222 root@localhost
```

**Expected:** a QNX shell prompt, no password — your key from step 5
authorized it.

**Why:** an SSH session is a comfortable place to run the demo and copy
results, instead of sharing the console with boot noise.

*Environment-dependent:* if this fails, see troubleshooting — sshd may
need a moment, or a manual start on the target console.

## 8. Build the demo and copy it over

**Command** (host shell, SDP environment sourced, from this repo's root):

```
qcc -Vgcc_ntox86_64 -o rt_demo demo/rt_demo.c -lpthread
scp -P 2222 rt_demo root@localhost:/tmp/
```

**Expected:** `qcc` builds `rt_demo` silently (warnings mean something is
off — there should be none); `scp` copies it; on the target,
`ls -l /tmp/rt_demo` shows the binary.

**Why:** `qcc -Vgcc_ntox86_64` cross-compiles for QNX x86_64; the demo is
scheduled specifically to produce an instructive trace.

## 9. Capture a trace around the demo

**Command** (target shell A — starts the capture):

```
tracelogger -w -s 5 -f /tmp/rt_demo.kev
```

**Command** (target shell B, right after A — runs the demo):

```
/tmp/rt_demo 5
```

**Expected:** rt_demo prints its banner, runs ~5 s, prints its jitter and
inversion summary; tracelogger reports it has finished and stops.

**Why:** `-w` (wide mode) records thread priority/policy, `-s 5` bounds the
capture to five seconds, `-f` picks the output file — the capture must be
running *before* the demo starts so the interesting part lands inside the
window.

*Environment-dependent:* with only one shell you can background it:
`tracelogger -w -s 5 -f /tmp/rt_demo.kev & /tmp/rt_demo 5`.

## 10. Copy the trace out and convert to text

**Command** (host shell):

```
scp -P 2222 root@localhost:/tmp/rt_demo.kev .
source /opt/qnx800/qnxsdp-env.sh      # if this shell hasn't sourced it yet
traceprinter -f rt_demo.kev > rt_demo.txt
wc -l rt_demo.txt
```

**Expected:** `rt_demo.txt` has hundreds to a few thousand lines, starting
with `TRACE_CYCLES_PER_SEC::` and friends.

**Why:** traceprinter (an SDP host tool) converts the binary `.kev` into
the text format that `qnx_trace_viz.py` parses.

## 11. Render and open it

**Command** (host shell, from this repo's root; Python 3, no deps):

```
python3 qnx_trace_viz.py rt_demo.txt --summary
```

**Expected:** writes `rt_demo.html` (default output: input with `.html`)
and prints threads, duration, CPU busy %, and the top long-READY waits.

**Why:** stdlib-only converter — nothing to install; the HTML is one
self-contained file with all CSS/JS/data inline.

Then open it: `xdg-open rt_demo.html` (or drag the file into a browser).

## 12. Read the timeline

Work through the story in this order:

1. **Find the priority inversion.** Locate the `inv_high` lane (gutter
   shows its name and `prio 40/40 · SCHED_FIFO`) and note the long red
   `THMUTEX` bars. Now look at the `inv_med` lane directly across the same
   time window: it is green (`THRUNNING`) while the highest-priority
   thread of the trio is stuck — medium-priority work is hogging the CPU
   while `inv_low` (prio 10) can't finish releasing the mutex. Hover the
   red bar for its exact duration; that is your inversion window.
2. **See the handoff.** At the end of each `THMUTEX` bar, `inv_low`
   releases: `inv_high` flips to amber (`THREADY`) briefly, then green
   (`THRUNNING`) — the wakeup and preemption you'd expect at FIFO 40.
3. **Check the metronome.** The `rt_periodic` lane shows a tidy
   sleep/run stripe every 10 ms. Its "ready" column in the per-thread
   table — and any entries in the "Long READY waits" table — is the
   scheduling latency it suffered. Click a table row to zoom straight to
   that interval and see who was running instead.
4. **Read the stats bar.** cycles/sec (from the trace header), event
   counts, and per-CPU busy % — `rt_load` keeps one CPU visibly busier
   than the other.
5. **Play.** Wheel zooms at the cursor, drag pans, "fit / reset" returns
   to the full trace; every bar has a tooltip.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Lanes and tables show `prio -` everywhere | the capture ran without `-w` | re-capture with `tracelogger -w ...` (wide mode adds priority/policy) |
| `rt_demo.txt` nearly empty, tool says "no THREAD events found" | demo didn't run inside the capture window, or the wrong file was converted | start tracelogger *first*, then the demo; check you converted the `.kev` you actually captured |
| "No space left on /tmp", tracelogger dies mid-run | `/tmp` in the QEMU image is a small RAM-backed filesystem | capture fewer seconds (`-s 2`), or `-f` to a larger filesystem |
| `ssh: connection refused` / reset | VM not booted, sshd not up, or wrong port | wait for the boot to reach a shell; try running `sshd` on the target console; confirm `hostfwd=tcp::2222-:22` |
| `traceprinter: command not found` | SDP environment not sourced in that shell | `source /opt/qnx800/qnxsdp-env.sh` |
| tracelogger refuses to start | a previous instance is still running | let it finish, or kill it / reboot the VM |
| Timings look too clean or too noisy | QEMU | expected: a virtual TSC under a loaded host is indicative only — trust the structure (who blocks whom, waits relative to the 10 ms period), not absolute microseconds |

## Next steps

- Flip the inversion mutex to `PTHREAD_PRIO_INHERIT` — the init snippet is
  in a comment in `demo/rt_demo.c` — rebuild, recapture, and watch the
  `THMUTEX` bars collapse.
- Trace something of your own: run it inside a `tracelogger -w -s N` window
  and pass the text through the tool.
- Lower the sensitivity with `--ready-threshold-ms 0.1` to surface
  sub-millisecond scheduling latency.
- For numbers you can quote, repeat the workflow on real hardware — QEMU is
  for learning the workflow.

## AI-use disclosure

Built with AI coding agents under the entrant's direction. Production model
record: OpenCode + river/GLM-5.3.
