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
    static char b[256];
    size_t n = 0;
    assert(write(fd, line, strlen(line)) == (ssize_t)strlen(line));
    do
        assert(n < sizeof b && read(fd, b + n, 1) == 1);
    while (b[n++] != '\n');
    b[n - 1] = 0;
    return b;
}
static _Atomic int working;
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
    assert(mkdtemp(dir));
    snprintf(address.sun_path, sizeof address.sun_path, "%s/c.sock", dir);
    assert(!chmod(dir, 0755) && !pt_control_open(address.sun_path, &q, &shot, busy) && errno == EACCES && !chmod(dir, 0700));
    int stale = socket(AF_UNIX, SOCK_STREAM, 0); /* the file of a machine that is gone */
    assert(!bind(stale, (struct sockaddr *)&address, sizeof address));
    close(stale);
    PtControl *c = pt_control_open(address.sun_path, &q, &shot, busy);
    struct stat st;
    assert(c && !stat(address.sun_path, &st) && (st.st_mode & 0777) == 0600);
    assert(!pt_control_open(address.sun_path, &q, &shot, busy) && errno == EADDRINUSE); /* one that runs keeps it */
    int fd = dial();
    assert(!strcmp(ask(fd, "hello\n"), "ok ptolemy-control 1"));
    assert(!strcmp(ask(fd, "abs 32767 5 1\n"), "ok") && pt_input_take(&q, &e) && e.type == PT_INPUT_ABSOLUTE &&
           e.x == 32767 && e.y == 5 && e.buttons == 1);
    assert(!strcmp(ask(fd, "key 4 1\n"), "ok") && pt_input_take(&q, &e) && e.type == PT_INPUT_KEY && e.usage == 4 &&
           e.pressed == 1);
    assert(!strcmp(ask(fd, "settle\n"), "ok"));
    atomic_store(&working, 1);
    assert(!strncmp(ask(fd, "settle\n"), "error the machine", 17));
    atomic_store(&working, 0);
    const char *bad[] = {"abs 32768 5 1\n", "abs 1 2\n", "abs -1 2 0\n", "key 3 1\n", "key 4 2\n", "key 4 1 x\n", "shot x\n", "\n"};
    for (unsigned i = 0; i < sizeof bad / sizeof *bad; i++)
        assert(!strncmp(ask(fd, bad[i]), "error", 5) && !pt_input_take(&q, &e));
    pthread_t t;
    snprintf(line, sizeof line, "shot %s\n", dir);
    assert(!pthread_create(&t, NULL, cpu, dir) && !strcmp(ask(fd, line), "ok") && !pthread_join(t, NULL));
    int other = dial(); /* it sent no input: its leaving releases nothing */
    assert(!strcmp(ask(other, "hello\n"), "ok ptolemy-control 1"));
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
    puts("PASS control socket: input, screenshots, bad requests, a stale socket and a client that leaves");
}
