/* SPDX-License-Identifier: GPL-2.0-or-later */
/* A pulse on a CPU's soft reset line (PEND_RESET): it ends a nap whatever MSR.EE says, goes to 0x100 in real mode with
 * the old state in SRR0/SRR1, is acknowledged once, and leaves a masked interrupt pending. */
#include "../epicycle/ppc.h"
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>

int sys_call(CPU *c) {
    (void)c;
    abort();
}
static uint32_t lines;
static int naps, acks;
static uint32_t irq(CPU *c, uint32_t ack) {
    (void)c;
    if (ack & PEND_RESET)
        acks++;
    lines &= ~ack;
    return lines;
}
static void nap(CPU *c) { /* the line is pulsed during the third look */
    if (++naps == 3)
        lines |= PEND_RESET;
    assert(naps < 4 && !c->halted);
}
static void check(uint32_t ee, uint32_t also) {
    static CPU c;
    c = (CPU){.sys = 2, .pc = 0x39fae0, .msr = MSR_POW | MSR_ME | MSR_DR | ee, .env_irq = irq, .env_idle = nap};
    c.spr[287] = 0x80010201;  /* a 7455 */
    c.spr[1008] = 0x00400000; /* HID0: nap */
    lines = also;
    naps = acks = 0;
    ppc_irq(&c);
    assert(naps == 3 && acks == 1 && lines == also);
    assert(c.pc == 0x100 && c.msr == MSR_ME && c.spr[26] == 0x39fae0 && (c.spr[27] & (MSR_DR | MSR_EE)) == (MSR_DR | ee));
    assert(c.pend_masked == !!also);
}
int main(void) {
    check(0, 0);
    check(MSR_EE, 0);
    check(0, PEND_DEC);
    puts("PASS soft reset: ends a nap, 0x100, acknowledged once, a masked decrementer stays");
    return 0;
}
