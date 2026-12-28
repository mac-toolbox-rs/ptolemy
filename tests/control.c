/* SPDX-License-Identifier: GPL-2.0-or-later */
/* The control socket: its answers, the events it queues, screenshots, and what a client that goes away leaves. */
#include "control.h"
#include <assert.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>
static struct sockaddr_un address = {.sun_family = AF_UNIX};
static PtShotRequest shot;
static int dial(void) {
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    assert(fd >= 0 && !connect(fd, (struct sockaddr *)&address, sizeof address));
    return fd;
}
static const char *ask(int fd, const char *line) {
    static char b[2 * PT_CONTROL_BYTES + 8];
    size_t n = 0;
    for (size_t at = 0, all = strlen(line); at < all;) {
        ssize_t w = write(fd, line + at, all - at);
        assert(w > 0);
        at += (size_t)w;
    }
    do
        assert(n < sizeof b && read(fd, b + n, 1) == 1);
    while (b[n++] != '\n');
    b[n - 1] = 0;
    return b;
}
static PtControl *c;
static _Atomic int working, serving, is_paused, stopped, waking;
static _Atomic uint64_t ran;
static unsigned percent = 100;
static char inserted[64];
static uint8_t ram[PT_CONTROL_BYTES + 16];
static void wake(void) {
    atomic_fetch_add(&waking, 1);
}
static int job(PtControlJob *j) {
    static int again;
    if (j->cpu)
        return ENODEV;
    if (j->op == PT_CONTROL_STATUS && !again++)
        return EAGAIN; /* asked again at the next check */
    if (j->op <= PT_CONTROL_REGS)
        strcpy(j->text, j->op == PT_CONTROL_REGS ? "{regs}" : "{status}");
    else if (j->address + (uint64_t)j->size > sizeof ram)
        return EFAULT;
    else if (j->op == PT_CONTROL_READ)
        memcpy(j->bytes, ram + j->address, j->size);
    else
        memcpy(ram + j->address, j->bytes, j->size);
    return 0;
}
static void pause_it(int on, uint64_t ns) {
    atomic_store(&is_paused, on);
    atomic_store(&ran, ns);
}
static unsigned speed(unsigned p) {
    return p ? percent = p : percent;
}
static int media(const char *path, int slot) {
    snprintf(inserted, sizeof inserted, "%d %s", slot, path ? path : "nothing");
    return slot ? EPERM : 0;
}
static void quit(void) {
    atomic_store(&stopped, 1);
}
static void *service(void *unused) { /* the CPU's thread */
    while (atomic_load(&serving)) {
        pt_control_service(c);
        usleep(100);
    }
    return unused;
}
static void until(_Atomic int *flag, int value) {
    for (unsigned i = 0; atomic_load(flag) != value; i++) {
        assert(i < 2000);
        usleep(1000);
    }
}
static int busy(void) {
    return atomic_load(&working);
}
static void *cpu(void *directory) { /* takes one request, as firmware.c's irq() */
    char *d;
    while (!(d = atomic_exchange(&shot.want, NULL)))
        usleep(1000);
    assert(!strcmp(d, directory));
    atomic_store(&shot.done, d);
    return NULL;
}
int main(void) {
    char dir[] = "/tmp/pt-control-XXXXXX", line[128];
    PtInputQueue q;
    PtInputEvent e;
    pt_input_init(&q, NULL, NULL);
    PtControlHost host = {&q, &shot, busy, wake, job, pause_it, speed, media, quit};
    assert(mkdtemp(dir));
    snprintf(address.sun_path, sizeof address.sun_path, "%s/c.sock", dir);
    assert(!chmod(dir, 0755) && !pt_control_open(address.sun_path, &host) && errno == EACCES && !chmod(dir, 0700));
    int stale = socket(AF_UNIX, SOCK_STREAM, 0); /* the file of a machine that is gone */
    assert(!bind(stale, (struct sockaddr *)&address, sizeof address));
    close(stale);
    c = pt_control_open(address.sun_path, &host);
    struct stat st;
    assert(c && !stat(address.sun_path, &st) && (st.st_mode & 0777) == 0600);
    assert(!pt_control_open(address.sun_path, &host) && errno == EADDRINUSE); /* one that runs keeps it */
    int fd = dial();
    assert(!strcmp(ask(fd, "hello\n"), "ok ptolemy-control 2"));
    assert(!strcmp(ask(fd, "abs 32767 5 1\n"), "ok") && pt_input_take(&q, &e) && e.type == PT_INPUT_ABSOLUTE &&
           e.x == 32767 && e.y == 5 && e.buttons == 1);
    assert(!strcmp(ask(fd, "key 4 1\n"), "ok") && pt_input_take(&q, &e) && e.type == PT_INPUT_KEY && e.usage == 4 &&
           e.pressed == 1);
    assert(!strcmp(ask(fd, "settle\n"), "ok"));
    atomic_store(&working, 1);
    assert(!strncmp(ask(fd, "settle\n"), "error the machine", 17));
    atomic_store(&working, 2);
    assert(!strcmp(ask(fd, "settle\n"), "error the pointer did not arrive"));
    atomic_store(&working, 0);
    const char *bad[] = {"abs 32768 5 1\n", "abs 1 2\n", "abs -1 2 0\n", "key 3 1\n", "key 4 2\n", "key 4 1 x\n", "shot x\n", "\n"};
    for (unsigned i = 0; i < sizeof bad / sizeof *bad; i++)
        assert(!strncmp(ask(fd, bad[i]), "error", 5) && !pt_input_take(&q, &e));
    pthread_t t;
    snprintf(line, sizeof line, "shot %s\n", dir);
    assert(!pthread_create(&t, NULL, cpu, dir) && !strcmp(ask(fd, line), "ok") && !pthread_join(t, NULL));
    /* what the CPU's thread does, and it at work */
    atomic_store(&serving, 1);
    assert(!pthread_create(&t, NULL, service, NULL));
    assert(!strcmp(ask(fd, "status\n"), "ok {status}") && atomic_load(&waking));
    assert(!strcmp(ask(fd, "regs 0\n"), "ok {regs}") && !strcmp(ask(fd, "regs 1\n"), "error no such CPU"));
    assert(!strcmp(ask(fd, "write v 10 00FFa5\n"), "ok") && ram[16] == 0 && ram[17] == 255 && ram[18] == 0xa5);
    assert(!strcmp(ask(fd, "read p 11 2\n"), "ok ffa5"));
    static char all[2 * PT_CONTROL_BYTES + 32];
    size_t n = (size_t)snprintf(all, sizeof all, "write v 0 ");
    for (unsigned i = 0; i < PT_CONTROL_BYTES; i++)
        n += (size_t)snprintf(all + n, 3, "%02x", i * 7 & 255);
    strcpy(all + n, "\n");
    assert(!strcmp(ask(fd, all), "ok") && ram[PT_CONTROL_BYTES - 1] == ((PT_CONTROL_BYTES - 1) * 7 & 255));
    assert(!strncmp(ask(fd, "read v 0 65536\n"), "ok 00070e", 9) && strlen(ask(fd, "read v 0 65536\n")) == 3 + 2 * PT_CONTROL_BYTES);
    strcpy(all + n, "00\n");
    const char *refused[] = {"read v 0 65537\n", "read v 0 0\n", "read x 0 1\n", "read v 20000 4\n", "read v ffffffff 2\n", "write v 0 0\n",
                             "write v 0 zz\n", "write v 0\n", all, "regs 9\n", "speed 0\n", "speed 101\n", "run 0\n",
                             "media 2 /x\n", "media 0 x\n", "media 1 /x\n"};
    for (unsigned i = 0; i < sizeof refused / sizeof *refused; i++)
        assert(!strncmp(ask(fd, refused[i]), "error", 5));
    assert(!strcmp(ask(fd, "speed 39\n"), "ok") && percent == 39);
    assert(!strcmp(ask(fd, "media 0 /a disk.iso\n"), "ok") && !strcmp(inserted, "0 /a disk.iso"));
    assert(!strcmp(ask(fd, "media 0 -\n"), "ok") && !strcmp(inserted, "0 nothing"));
    assert(!strcmp(ask(fd, "run 20\n"), "ok") && atomic_load(&ran) == 20000000 && !atomic_load(&is_paused));
    int third = dial(); /* a client that paused the machine and goes away leaves it running */
    assert(!strcmp(ask(third, "pause\n"), "ok") && atomic_load(&is_paused));
    close(third);
    until(&is_paused, 0);
    assert(!atomic_load(&stopped));
    int owner = dial();
    assert(!strcmp(ask(owner, "own\n"), "ok"));
    close(owner);
    until(&stopped, 1);
    atomic_store(&serving, 0);
    pthread_join(t, NULL);
    assert(!strcmp(ask(fd, "status\n"), "error the machine does not answer"));
    int other = dial(); /* it sent no input: its leaving releases nothing */
    assert(!strcmp(ask(other, "hello\n"), "ok ptolemy-control 2"));
    close(other);
    assert(!strncmp(ask(fd, line), "error the machine", 17) && !atomic_load(&shot.want) && !pt_input_take(&q, &e));
    close(fd); /* with the button and A down */
    for (unsigned i = 0; !pt_input_take(&q, &e); i++) {
        assert(i < 2000);
        usleep(1000);
    }
    assert(e.type == PT_INPUT_RELEASE);
    pt_control_close(c);
    assert(stat(address.sun_path, &st) && !rmdir(dir));
    puts("PASS control socket: input, screenshots, memory, registers, pause, speed, media, an owner, bad requests, a stale socket and a client that leaves");
}
