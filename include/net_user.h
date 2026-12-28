/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef PT_NET_USER_H
#define PT_NET_USER_H
#include "net.h"
typedef struct PtUserNet PtUserNet;
/* Experimental rootless IPv4 NAT: ARP, DHCP, UDP, ICMP echo and TCP (no IP fragments or TCP window scaling; connections
 * to the guest only through pt_user_net_forward). Explicit --network-user.
 * One CPU producer/consumer; worker sockets never touch guest memory. */
PtUserNet *pt_user_net_open(PtEvent *, _Atomic uint32_t *kick, uint8_t mac[6], int *error);
PtNetIo pt_user_net_io(PtUserNet *);
void pt_user_net_web(PtUserNet *, uint16_t port); /* new port-80 connections go to 127.0.0.1:port (0: off) */
/* Connections to 127.0.0.1:host reach the guest's port, from the gateway's address. Only this Mac's own programs can
 * connect. Returns 0 or an errno (EADDRINUSE: another program has the port). */
int pt_user_net_forward(PtUserNet *, uint16_t host, uint16_t guest);
void pt_user_net_close(PtUserNet *);
#endif
