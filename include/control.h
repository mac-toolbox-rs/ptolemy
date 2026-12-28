/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef PT_CONTROL_H
#define PT_CONTROL_H
#include "input.h"
#include "stand_window.h"
/* The machine's screen, pointer and keyboard for a program of the same user (tools/mcp.py), over a Unix socket in a
 * private directory (PT_CONTROL=PATH). Text, one request a line, one answer a line, "ok" or "error REASON":
 *   hello                     ok ptolemy-control 1
 *   abs X Y BUTTONS           the pointer, 0..32767 across the screen; buttons: 1 is the Mac's
 *   key USAGE DOWN            a key of the USB keyboard page
 *   settle                    waits, at most 2 s, until the guest has read the input and the pointer is there
 *   release                   no key and no button is down; also what a client that goes away leaves behind
 *   shot DIRECTORY            the screen as DIRECTORY/shot-0000.ppm */
typedef struct PtControl PtControl;
PtControl *pt_control_open(const char *path, PtInputQueue *, PtShotRequest *, int (*busy)(void));
void pt_control_close(PtControl *);
#endif
