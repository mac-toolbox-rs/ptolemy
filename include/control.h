/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef PT_CONTROL_H
#define PT_CONTROL_H
#include "input.h"
#include "stand_window.h"
/* The machine for programs of the same user (python/ptolemy), over a Unix socket in a private directory (PT_CONTROL=PATH).
 * Text, one request a line, one answer a line, "ok ..." or "error REASON". Numbers are decimal, addresses and bytes hex:
 *   hello                     ok ptolemy-control 2
 *   abs X Y BUTTONS           the pointer, 0..32767 across the screen; buttons: 1 is the Mac's
 *   key USAGE DOWN            a key of the USB keyboard page
 *   settle                    waits, at most 2 s, until the guest has read the input and the pointer is there
 *   release                   no key and no button is down; also what a client that goes away leaves behind
 *   shot DIRECTORY            the screen as DIRECTORY/shot-0000.ppm
 *   status                    ok {JSON}: the machine's time, its CPUs, memory and speed, and whether it is paused
 *   pause | resume            also what a client that paused and goes away does
 *   run MS                    resumes and pauses after so much of the machine's time; status tells when
 *   speed PERCENT             the CPUs' share, 1..100
 *   media SLOT PATH | media SLOT -   inserts or ejects: 0 the CD, 1 a USB disk
 *   regs CPU                  ok {JSON}
 *   read v|p ADDRESS SIZE     ok BYTES; v: as the running code sees memory, p: physical RAM
 *   write v|p ADDRESS BYTES   at most 65536 a request, as for read
 *   own                       the machine stops when this client goes away, however it does: for tests
 *   quit                      the machine stops at once, as when its power goes */
typedef struct PtControl PtControl;
enum {
    PT_CONTROL_STATUS,
    PT_CONTROL_REGS,
    PT_CONTROL_READ,
    PT_CONTROL_WRITE,
    PT_CONTROL_BYTES = 65536
};
/* Something that only the CPU's thread can do, between two instructions and with the other CPU stopped. */
typedef struct {
    unsigned op, cpu, physical;
    uint32_t address, size;
    uint8_t bytes[PT_CONTROL_BYTES];
    char text[4096];
} PtControlJob;
typedef struct {
    PtInputQueue *input;
    PtShotRequest *shot;
    int (*busy)(void); /* 1: input that the guest has not read; 2: the pointer did not get where it was sent */
    void (*wake)(void); /* the CPU's thread calls pt_control_service soon */
    int (*job)(PtControlJob *); /* on the CPU's thread: 0, an errno, or EAGAIN: again at the next check */
    void (*pause)(int on, uint64_t run_ns); /* off with run_ns: on again after so much of the machine's time */
    unsigned (*speed)(unsigned percent);
    int (*media)(const char *path, int slot);
    void (*quit)(void);
} PtControlHost;
PtControl *pt_control_open(const char *path, const PtControlHost *);
void pt_control_service(PtControl *); /* the CPU's thread, often: cheap without a job */
void pt_control_close(PtControl *);
#endif
