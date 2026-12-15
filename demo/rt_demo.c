/*
 * rt_demo.c — small real-time demo for QNX 8.0 kernel tracing.
 *
 * Build (QNX target or SDP cross environment):
 *     qcc -Vgcc_ntox86_64 -o rt_demo rt_demo.c -lpthread
 * Build (host Linux, syntax and behaviour check):
 *     gcc -Wall -Wextra -O2 -o rt_demo rt_demo.c -lpthread
 * Run:
 *     ./rt_demo [seconds]        (default 5, range 1..60)
 * Capture a kernel trace on the QNX target:
 *     tracelogger -w -s 8 -f /tmp/rt_demo.kev &
 *     ./rt_demo 5
 *     # ... wait for tracelogger to finish writing /tmp/rt_demo.kev
 * Copy out and visualise on the host:
 *     scp target:/tmp/rt_demo.kev .
 *     traceprinter -f rt_demo.kev > rt_demo.txt
 *     python3 qnx_trace_viz.py rt_demo.txt -o rt_demo.html
 *
 * Threads:
 *   rt_periodic  SCHED_FIFO 30 — 10 ms period via clock_nanosleep
 *                (TIMER_ABSTIME) with a 1 ms busy workload; reports
 *                period error (min/avg/max) at exit.
 *   rt_load      SCHED_RR 20 — bursty CPU load (2.5 ms busy / 7.5 ms sleep).
 *   inv_low      SCHED_FIFO 10 — holds the shared mutex during each scene.
 *   inv_med      SCHED_FIFO 20 — preempts inv_low while inv_high is
 *                blocked on the mutex (the priority inversion).
 *   inv_high     SCHED_FIFO 40 — blocks on the mutex held by inv_low;
 *                reports blocked time (avg/max) at exit.
 *
 * SCHED_FIFO/RR need root (or CAP_SYS_NICE on Linux); without it every
 * thread prints a warning and keeps running as SCHED_OTHER — the mutex
 * blocking is still visible, the preemption-driven inversion is weaker.
 */

#if !defined(__QNXNTO__) && defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE 1
#endif

#include <errno.h>
#include <pthread.h>
#include <sched.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define PRIO_PERIODIC     30
#define PRIO_LOAD         20
#define PRIO_LOW          10
#define PRIO_MED          20
#define PRIO_HIGH         40

#define PERIOD_MS         10.0
#define PERIODIC_WORK_MS   1.0
#define LOAD_BURST_MS      2.5
#define LOAD_SLEEP_MS      7.5
#define INV_LOW_WORK_MS    2.5   /* wall-clock: stretched by inv_med's burst */
#define INV_MED_WORK_MS    5.0
#define INV_HIGH_WORK_MS   0.5
#define SCENE_PAUSE_MS    20.0
#define SCENE_MARGIN_S     0.05  /* stop starting new scenes near the deadline */

static double g_deadline;
static volatile double g_sink;

/*
 * The inversion mutex: deliberately PTHREAD_PRIO_NONE (the default
 * protocol), so no priority inheritance happens and the inversion is
 * visible in a kernel trace: while inv_high (FIFO 40) is blocked on the
 * mutex in THMUTEX, inv_med (FIFO 20) preempts inv_low (FIFO 10) and
 * keeps the CPU, so inv_low cannot finish its critical section and
 * inv_high stays blocked for as long as inv_med keeps running.
 *
 * With PTHREAD_PRIO_INHERIT the kernel would temporarily boost inv_low
 * to priority 40 for as long as it holds the mutex: inv_low would then
 * preempt inv_med, release quickly, and the trace would show a short
 * THMUTEX block instead of a multi-millisecond one.  To try that, init
 * the mutex with:
 *     pthread_mutexattr_t a;
 *     pthread_mutexattr_init(&a);
 *     pthread_mutexattr_setprotocol(&a, PTHREAD_PRIO_INHERIT);
 *     pthread_mutex_init(&g_inv_mu, &a);
 */
static pthread_mutex_t g_inv_mu = PTHREAD_MUTEX_INITIALIZER;

static pthread_mutex_t g_seq_mu = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t g_seq_cv;
static int g_low_hold;       /* inv_low holds the mutex */
static int g_high_blocked;    /* inv_high is about to block on the mutex */

static struct {
    pthread_mutex_t mu;
    pthread_cond_t cv;
    int n, gen, total;
} g_gate;

struct jitter_stats {
    long long min_ns, max_ns, sum_ns;
    unsigned long n;
};

struct inv_stats {
    unsigned long count;
    long long max_ns, sum_ns;
};

static struct inv_stats g_inv;  /* written only by inv_high, read after join */

/* Thread naming: QNX and glibc both provide the two-argument form
 * int pthread_setname_np(pthread_t, const char *).  Other hosts have a
 * different form (macOS: one-argument) or none at all, so the wrapper
 * degrades to a no-op there.  Names show up in kernel traces on QNX
 * (PROCTHREAD_NAME events) and in host debuggers. */
#if defined(__QNXNTO__) || (defined(__linux__) && defined(__GLIBC__))
#define RTDEMO_HAVE_SETNAME 1
#endif

static void set_name(const char *name) {
#ifdef RTDEMO_HAVE_SETNAME
    pthread_setname_np(pthread_self(), name);
#else
    (void)name;
#endif
}

static double now_sec(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}

static long long ts_ns(const struct timespec *ts) {
    return (long long)ts->tv_sec * 1000000000LL + ts->tv_nsec;
}

static void abstime_in(struct timespec *t, double when_sec) {
    long long ns = (long long)(when_sec * 1e9);
    t->tv_sec = (time_t)(ns / 1000000000LL);
    t->tv_nsec = (long)(ns % 1000000000LL);
}

static void rel_sleep(double ms) {
    struct timespec rel;
    double s = ms / 1000.0;
    rel.tv_sec = (time_t)s;
    rel.tv_nsec = (long)((s - (double)rel.tv_sec) * 1e9);
    clock_nanosleep(CLOCK_MONOTONIC, 0, &rel, NULL);
}

static void busy_until(double until) {
    while (now_sec() < until) {
        g_sink += 1.0;
    }
}

static void try_set_sched(const char *who, int policy, int prio) {
    struct sched_param sp;
    int rc;
    memset(&sp, 0, sizeof sp);
    sp.sched_priority = prio;
    rc = pthread_setschedparam(pthread_self(), policy, &sp);
    if (rc != 0) {
        fprintf(stderr,
                "%s: warning: %s %d unavailable (%s); running "
                "as inherited scheduling, demo degrades\n",
                who, policy == SCHED_FIFO ? "SCHED_FIFO" : "SCHED_RR",
                prio, strerror(rc));
    }
}

static void cond_init_monotonic(pthread_cond_t *cv) {
    pthread_condattr_t attr;
    pthread_condattr_init(&attr);
    pthread_condattr_setclock(&attr, CLOCK_MONOTONIC);
    pthread_cond_init(cv, &attr);
    pthread_condattr_destroy(&attr);
}

/* Barrier for the inversion trio: releases when all `total' threads
 * arrive, deadline-bounded so a missing thread can never wedge the run.
 * The generation counter lets threads wait for the *next* release. */
static void gate_wait(void) {
    struct timespec t;
    double dl = now_sec() + 0.5;
    if (dl > g_deadline) {
        dl = g_deadline;
    }
    abstime_in(&t, dl);
    pthread_mutex_lock(&g_gate.mu);
    {
        int mygen = g_gate.gen;
        if (++g_gate.n >= g_gate.total) {
            g_gate.n = 0;
            g_gate.gen++;
            pthread_cond_broadcast(&g_gate.cv);
        } else {
            while (g_gate.gen == mygen) {
                if (now_sec() >= dl) {
                    break;
                }
                pthread_cond_timedwait(&g_gate.cv, &g_gate.mu, &t);
            }
        }
    }
    pthread_mutex_unlock(&g_gate.mu);
}

static void seq_set(int *var, int v) {
    pthread_mutex_lock(&g_seq_mu);
    *var = v;
    pthread_cond_broadcast(&g_seq_cv);
    pthread_mutex_unlock(&g_seq_mu);
}

static int seq_wait(int *var, int v, double max_s) {
    struct timespec t;
    double dl = now_sec() + max_s;
    int got;
    if (dl > g_deadline) {
        dl = g_deadline;
    }
    pthread_mutex_lock(&g_seq_mu);
    while (*var != v) {
        if (now_sec() >= dl) {
            break;
        }
        abstime_in(&t, dl);
        pthread_cond_timedwait(&g_seq_cv, &g_seq_mu, &t);
    }
    got = (*var == v);
    pthread_mutex_unlock(&g_seq_mu);
    return got;
}

static void *rt_periodic_fn(void *arg) {
    struct jitter_stats *js = arg;
    const long long period_ns = (long long)(PERIOD_MS * 1e6);
    struct timespec next, now;
    long long err;

    set_name("rt_periodic");
    try_set_sched("rt_periodic", SCHED_FIFO, PRIO_PERIODIC);
    js->min_ns = js->max_ns = js->sum_ns = 0;
    js->n = 0;
    clock_gettime(CLOCK_MONOTONIC, &next);
    for (;;) {
        next.tv_nsec += period_ns;
        if (next.tv_nsec >= 1000000000L) {
            next.tv_nsec -= 1000000000L;
            next.tv_sec++;
        }
        while (clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &next, NULL)
               == EINTR) {
            /* absolute deadline: retrying is harmless */
        }
        clock_gettime(CLOCK_MONOTONIC, &now);
        if (ts_ns(&now) >= (long long)(g_deadline * 1e9)) {
            break;
        }
        err = ts_ns(&now) - ts_ns(&next);
        if (js->n == 0 || err < js->min_ns) {
            js->min_ns = err;
        }
        if (err > js->max_ns) {
            js->max_ns = err;
        }
        js->sum_ns += err;
        js->n++;
        busy_until(now_sec() + PERIODIC_WORK_MS / 1000.0);
    }
    return NULL;
}

static void *rt_load_fn(void *arg) {
    unsigned long *iters = arg;
    set_name("rt_load");
    try_set_sched("rt_load", SCHED_RR, PRIO_LOAD);
    *iters = 0;
    while (now_sec() < g_deadline) {
        busy_until(now_sec() + LOAD_BURST_MS / 1000.0);
        (*iters)++;
        rel_sleep(LOAD_SLEEP_MS);
    }
    return NULL;
}

/*
 * One inversion scene, choreographed through seq flags:
 *   inv_low : lock the mutex, flag low_hold, wait (bounded) until
 *             inv_high is about to block, then busy-work for
 *             INV_LOW_WORK_MS of wall clock — which stretches while
 *             inv_med preempts it — and release.
 *   inv_med : wait until low_hold && high_blocked, then hog the CPU
 *             for INV_MED_WORK_MS; inv_low (10) cannot run, so the
 *             mutex stays held and inv_high (40) stays blocked.
 *   inv_high: wait until low_hold, flag high_blocked, lock the mutex
 *             (blocks — this is the measured inversion), busy briefly,
 *             unlock.
 * All waits are deadline-bounded; a missed handshake just shortens the
 * scene instead of hanging it.
 */
static void *inv_low_fn(void *arg) {
    (void)arg;
    set_name("inv_low");
    try_set_sched("inv_low", SCHED_FIFO, PRIO_LOW);
    while (now_sec() < g_deadline - SCENE_MARGIN_S) {
        seq_set(&g_low_hold, 0);
        seq_set(&g_high_blocked, 0);
        gate_wait();
        if (now_sec() >= g_deadline - SCENE_MARGIN_S) {
            break;
        }
        pthread_mutex_lock(&g_inv_mu);
        seq_set(&g_low_hold, 1);
        seq_wait(&g_high_blocked, 1, 0.002);
        busy_until(now_sec() + INV_LOW_WORK_MS / 1000.0);
        pthread_mutex_unlock(&g_inv_mu);
        seq_set(&g_low_hold, 0);
        gate_wait();
        rel_sleep(SCENE_PAUSE_MS);
    }
    return NULL;
}

static void *inv_med_fn(void *arg) {
    (void)arg;
    set_name("inv_med");
    try_set_sched("inv_med", SCHED_FIFO, PRIO_MED);
    while (now_sec() < g_deadline - SCENE_MARGIN_S) {
        seq_set(&g_low_hold, 0);
        seq_set(&g_high_blocked, 0);
        gate_wait();
        if (now_sec() >= g_deadline - SCENE_MARGIN_S) {
            break;
        }
        seq_wait(&g_low_hold, 1, 0.010);
        seq_wait(&g_high_blocked, 1, 0.010);
        busy_until(now_sec() + INV_MED_WORK_MS / 1000.0);
        gate_wait();
        rel_sleep(SCENE_PAUSE_MS);
    }
    return NULL;
}

static void *inv_high_fn(void *arg) {
    (void)arg;
    set_name("inv_high");
    try_set_sched("inv_high", SCHED_FIFO, PRIO_HIGH);
    while (now_sec() < g_deadline - SCENE_MARGIN_S) {
        double t0;
        long long block_ns;
        seq_set(&g_low_hold, 0);
        seq_set(&g_high_blocked, 0);
        gate_wait();
        if (now_sec() >= g_deadline - SCENE_MARGIN_S) {
            break;
        }
        seq_wait(&g_low_hold, 1, 0.010);
        seq_set(&g_high_blocked, 1);
        t0 = now_sec();
        pthread_mutex_lock(&g_inv_mu);  /* blocks here: the inversion */
        block_ns = (long long)((now_sec() - t0) * 1e9);
        g_inv.count++;
        g_inv.sum_ns += block_ns;
        if (block_ns > g_inv.max_ns) {
            g_inv.max_ns = block_ns;
        }
        busy_until(now_sec() + INV_HIGH_WORK_MS / 1000.0);
        pthread_mutex_unlock(&g_inv_mu);
        gate_wait();
        rel_sleep(SCENE_PAUSE_MS);
    }
    return NULL;
}

static void spawn(pthread_t *t, void *(*fn)(void *), void *arg,
                 const char *what) {
    int rc = pthread_create(t, NULL, fn, arg);
    if (rc != 0) {
        fprintf(stderr, "rt_demo: cannot create %s thread: %s\n",
                what, strerror(rc));
        exit(1);
    }
}

int main(int argc, char **argv) {
    long runtime_s = 5;
    double t0;
    unsigned long load_iters = 0;
    struct jitter_stats jit;
    pthread_t t_per, t_load, t_low, t_med, t_high;

    if (argc > 1) {
        char *end = NULL;
        long v = strtol(argv[1], &end, 10);
        if (end == argv[1] || *end != '\0' || v < 1 || v > 60) {
            fprintf(stderr, "usage: %s [seconds 1..60]\n", argv[0]);
            return 2;
        }
        runtime_s = v;
    }

    set_name("rt_demo_main");
    cond_init_monotonic(&g_seq_cv);
    cond_init_monotonic(&g_gate.cv);
    pthread_mutex_init(&g_gate.mu, NULL);
    g_gate.total = 3;

    memset(&jit, 0, sizeof jit);
    memset(&g_inv, 0, sizeof g_inv);
    t0 = now_sec();
    g_deadline = t0 + (double)runtime_s;

    printf("rt_demo: running %ld s (rt_periodic FIFO %d, rt_load RR %d, "
           "inversion trio low/med/high FIFO %d/%d/%d on a "
           "PTHREAD_PRIO_NONE mutex)\n",
           runtime_s, PRIO_PERIODIC, PRIO_LOAD,
           PRIO_LOW, PRIO_MED, PRIO_HIGH);

    spawn(&t_per, rt_periodic_fn, &jit, "rt_periodic");
    spawn(&t_load, rt_load_fn, &load_iters, "rt_load");
    spawn(&t_low, inv_low_fn, NULL, "inv_low");
    spawn(&t_med, inv_med_fn, NULL, "inv_med");
    spawn(&t_high, inv_high_fn, NULL, "inv_high");

    pthread_join(t_per, NULL);
    pthread_join(t_load, NULL);
    pthread_join(t_low, NULL);
    pthread_join(t_med, NULL);
    pthread_join(t_high, NULL);

    printf("rt_demo: done in %.1f s\n", now_sec() - t0);
    if (jit.n > 0) {
        printf("rt_periodic: %lu periods, wake error (us): min %lld avg %lld "
               "max %lld\n",
               jit.n, jit.min_ns / 1000,
               jit.sum_ns / (long long)jit.n / 1000, jit.max_ns / 1000);
    } else {
        printf("rt_periodic: no completed periods\n");
    }
    printf("rt_load: %lu bursts\n", load_iters);
    if (g_inv.count > 0) {
        printf("inversion: %lu scenes, inv_high blocked ms: avg %.2f max %.2f "
               "(PTHREAD_PRIO_NONE; see comment for PTHREAD_PRIO_INHERIT)\n",
               g_inv.count,
               (double)g_inv.sum_ns / (double)g_inv.count / 1e6,
               (double)g_inv.max_ns / 1e6);
    } else {
        printf("inversion: no complete scenes (scheduling restrictions?)\n");
    }
    return 0;
}
