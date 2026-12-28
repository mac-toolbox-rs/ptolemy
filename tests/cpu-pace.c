/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Exact time model: the share, time taken by other programs, long stalls and live changes. */
#include "cpu_pace.h"
#include <assert.h>
#include <stdio.h>
static uint64_t cpu;
static uint64_t used(void) {
    return cpu;
}
/* Runs the model for ns; a run gets only `got` percent of the core it asks for. Returns the CPU time in 1/100 %. */
static unsigned share(PtCpuPace *p, unsigned v, uint64_t *now, uint64_t ns, unsigned got) {
    uint64_t from = *now, cpu0 = cpu;
    while (*now < from + ns) {
        uint64_t resume = pt_cpu_pace(p, v, *now, used);
        if (resume) {
            assert(resume > *now && resume - *now <= 4100000);
            *now = resume;
        } else {
            assert(p->deadline > *now && !pt_cpu_pace(p, v, p->deadline - 1, used));
            cpu += (p->deadline - *now) * got / 100;
            *now = p->deadline;
        }
    }
    return (unsigned)((cpu - cpu0) * 10000 / (*now - from));
}
int main(void) {
    PtCpuPace p = {0};
    uint64_t now = 10000000000ull;
    for (unsigned v = 1; v < 100; v++) {
        unsigned s = share(&p, v, &now, 2000000000, 100);
        assert(s + 10 >= v * 100 && s <= v * 100 + 10);
        if (v <= 45) { /* others take half of the core whenever it runs: still its whole share */
            p = (PtCpuPace){0};
            s = share(&p, v, &now, 4000000000, 50);
            assert(s + 60 >= v * 100 && s <= v * 100 + 10);
        }
    }
    /* a stall of a second is made up for by 20 ms at most */
    p = (PtCpuPace){0};
    assert(!pt_cpu_pace(&p, 40, now, used));
    now += 1000000000;
    assert(!pt_cpu_pace(&p, 40, now, used) && p.deadline - now < 36000000);
    assert(!pt_cpu_pace(&p, 100, now, used) && !p.resume && !p.deadline);
    puts("PASS 1..99%, a shared core, a long stall and live reset");
}
