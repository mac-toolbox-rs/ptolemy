/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef PT_CPU_PACE_H
#define PT_CPU_PACE_H
#include <stdint.h>

/* The guest CPU's share of a host core: `percent` of the uptime (manual pauses excluded) is due to it, and what it got is
 * the CPU time of its thread. Never scale TB, DEC or device clocks. Time that other programs of the host took is not
 * charged and is made up for afterwards, up to 20 ms of it: a long stall must not cause a long burst. Each vCPU owns one
 * instance under the engine lock; {0} starts afresh. */
typedef struct {
    uint64_t since, used0;     /* where both counts began */
    uint64_t deadline, resume; /* running until, or resting until */
    unsigned percent;
} PtCpuPace;

/* Return an uptime to wait until, or zero to execute until p->deadline. The normal cycle is 4 ms. used() is the thread's
 * CPU time; it is asked only at the ends of a run or a rest. */
static inline uint64_t pt_cpu_pace(PtCpuPace *p, unsigned percent, uint64_t now, uint64_t (*used)(void)) {
    if (percent != p->percent)
        *p = (PtCpuPace){.percent = percent};
    if (!percent || percent >= 100)
        return 0;
    if (p->deadline && now < p->deadline)
        return 0;
    if (now < p->resume)
        return p->resume;
    uint64_t cpu = used();
    if (!p->since)
        p->since = now, p->used0 = cpu;
    /* how far it is ahead of its share, and how far a run of the normal cycle brings it */
    int64_t ahead = (int64_t)(cpu - p->used0) - (int64_t)((now - p->since) / 100 * percent);
    int64_t top = 400ll * percent * (100 - percent);
    if (ahead < -20000000) {
        p->used0 -= (uint64_t)(-20000000 - ahead);
        ahead = -20000000;
    }
    p->deadline = p->resume = 0;
    if (ahead >= top - 20000)
        return p->resume = now + (uint64_t)ahead * 100 / percent;
    p->deadline = now + (uint64_t)(top - ahead) * 100 / (100 - percent);
    return 0;
}
#endif
