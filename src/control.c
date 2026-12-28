/* SPDX-License-Identifier: GPL-2.0-or-later */
#include "control.h"
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>
enum {
    CLIENTS = 4,
    LINE = 2 * PT_CONTROL_BYTES + 1024
};
typedef struct {
    int fd;
    unsigned n, held, paused, owner; /* owner: the machine is this client's (own); held: it sent input since its last release; paused: it stopped the machine */
    char line[LINE];
} Client;
struct PtControl {
    PtControlHost host;
    PtControlJob job;
    _Atomic int state; /* of job: 0 free, 1 waiting for the CPU, 2 the CPU has it, 3 done */
    int result;
    char answer[2 * PT_CONTROL_BYTES + 8];
    pthread_t thread;
    _Atomic int stop;
    int listener, wake[2];
    char path[sizeof(((struct sockaddr_un *)0)->sun_path)];
    Client client[CLIENTS];
};
static void release(PtControl *c, Client *k) {
    if (k->held)
        pt_input_send(c->host.input, &(PtInputEvent){.type = PT_INPUT_RELEASE});
    k->held = 0;
}
/* As the window's screenshot: the CPU thread writes the frame and gives the pointer back. */
static const char *screen(PtControl *c, const char *directory) {
    struct stat st;
    if (directory[0] != '/' || stat(directory, &st) || !S_ISDIR(st.st_mode))
        return "error not a directory";
    char *d = strdup(directory), *none = NULL;
    if (!d)
        return "error no memory";
    if (!atomic_compare_exchange_strong(&c->host.shot->want, &none, d)) {
        free(d);
        return "error another screenshot is being taken";
    }
    for (unsigned i = 0; i < 300 && !atomic_load(&c->stop); i++) {
        if (atomic_load(&c->host.shot->done) == d) {
            atomic_store(&c->host.shot->done, NULL);
            free(d);
            return "ok";
        }
        usleep(10000);
    }
    none = d;
    if (atomic_compare_exchange_strong(&c->host.shot->want, &none, NULL))
        free(d); /* else the CPU has it and may still write there */
    return "error the machine does not answer (paused?)";
}
/* The CPU takes an event from the queue a moment before it says that it is busy with it: idle counts the third time. */
static const char *settle(PtControl *c) {
    int busy = 0;
    for (unsigned i = 0, idle = 0; i < 1500 && !atomic_load(&c->stop); i++) {
        busy = c->host.busy();
        idle = busy == 1 || atomic_load(&c->host.input->read) != atomic_load(&c->host.input->written) ? 0 : idle + 1;
        if (idle == 3)
            return busy ? "error the pointer did not arrive" : "ok";
        usleep(1000);
    }
    return "error the machine does not take the input";
}
void pt_control_service(PtControl *c) {
    int waiting = 1;
    if (!c || atomic_load_explicit(&c->state, memory_order_relaxed) != 1 ||
        !atomic_compare_exchange_strong(&c->state, &waiting, 2))
        return;
    c->result = c->host.job(&c->job);
    atomic_store(&c->state, c->result == EAGAIN ? 1 : 3);
}
/* c->job, done by the CPU's thread: its errno. */
static int job(PtControl *c) {
    atomic_store(&c->state, 1);
    for (unsigned i = 0; i < 3000 && !atomic_load(&c->stop); i++) {
        if (!(i % 10))
            c->host.wake();
        if (atomic_load(&c->state) == 3) {
            atomic_store(&c->state, 0);
            return c->result;
        }
        usleep(i < 100 ? 100 : 1000);
    }
    for (int waiting = 1; !atomic_compare_exchange_strong(&c->state, &waiting, 0); waiting = 1) {
        if (waiting == 3 || waiting == 0) { /* just now */
            atomic_store(&c->state, 0);
            return c->result;
        }
        usleep(1000);
    }
    return ETIMEDOUT;
}
static const char *failed(PtControl *c, int e) {
    snprintf(c->answer, sizeof c->answer, "error %s",
             e == EFAULT      ? "no memory is there"
             : e == ETIMEDOUT ? "the machine does not answer"
             : e == ENODEV    ? "no such CPU"
             : e == EPERM     ? "the guest has locked its CD"
                              : strerror(e));
    return c->answer;
}
static int nibble(char x) {
    return x >= '0' && x <= '9' ? x - '0' : x >= 'a' && x <= 'f' ? x - 'a' + 10 : x >= 'A' && x <= 'F' ? x - 'A' + 10 : -1;
}
static const char *memory(PtControl *c, const char *line) {
    PtControlJob *j = &c->job;
    char space, extra;
    int at = 0, e;
    j->size = j->cpu = 0;
    if (sscanf(line, "read %c %8x %6u %c", &space, &j->address, &j->size, &extra) == 3)
        j->op = PT_CONTROL_READ;
    else if (sscanf(line, "write %c %8x %n", &space, &j->address, &at) == 2 && at) {
        j->op = PT_CONTROL_WRITE;
        for (const char *p = line + at; *p; p += 2) {
            int high = nibble(p[0]), low = high < 0 ? -1 : nibble(p[1]);
            if (low < 0 || j->size == PT_CONTROL_BYTES)
                return "error bytes are pairs of hex digits, at most 65536";
            j->bytes[j->size++] = (uint8_t)(high << 4 | low);
        }
    } else
        return "error unknown request";
    if ((space != 'v' && space != 'p') || !j->size || j->size > PT_CONTROL_BYTES || j->address + (uint64_t)j->size > 1ull << 32)
        return "error v or p, an address, and 1 to 65536 bytes";
    j->physical = space == 'p';
    if ((e = job(c)))
        return failed(c, e);
    memcpy(c->answer, "ok ", 4);
    if (j->op == PT_CONTROL_READ)
        for (uint32_t i = 0; i < j->size; i++)
            snprintf(c->answer + 3 + 2 * i, 3, "%02x", j->bytes[i]);
    else
        c->answer[2] = 0;
    return c->answer;
}
static const char *request(PtControl *c, Client *k, char *line) {
    unsigned a, b, d;
    int at = 0, err;
    char extra;
    PtInputEvent e;
    if (!strcmp(line, "hello"))
        return "ok ptolemy-control 2";
    if (!strcmp(line, "release")) {
        k->held = 1;
        release(c, k);
        return "ok";
    }
    if (!strcmp(line, "settle"))
        return settle(c);
    if (!strncmp(line, "read ", 5) || !strncmp(line, "write ", 6))
        return memory(c, line);
    if (!strcmp(line, "status") || sscanf(line, "regs %1u %c", &a, &extra) == 1) {
        c->job.op = line[0] == 's' ? PT_CONTROL_STATUS : PT_CONTROL_REGS;
        c->job.cpu = line[0] == 's' ? 0 : a;
        if ((err = job(c)))
            return failed(c, err);
        snprintf(c->answer, sizeof c->answer, "ok %s", c->job.text);
        return c->answer;
    }
    if (!strcmp(line, "pause") || !strcmp(line, "resume")) {
        k->paused = line[0] == 'p';
        c->host.pause((int)k->paused, 0);
        return "ok";
    }
    if (sscanf(line, "run %9u %c", &a, &extra) == 1 && a) {
        k->paused = 1;
        c->host.pause(0, a * 1000000ull);
        return "ok";
    }
    if (sscanf(line, "speed %3u %c", &a, &extra) == 1 && a >= 1 && a <= 100) {
        c->host.speed(a);
        return "ok";
    }
    if (sscanf(line, "media %1u %n", &a, &at) == 1 && at && a <= 1 && (line[at] == '/' || !strcmp(line + at, "-")))
        return (err = c->host.media(line[at] == '/' ? line + at : NULL, (int)a)) ? failed(c, err) : "ok";
    if (!strcmp(line, "own")) {
        k->owner = 1;
        return "ok";
    }
    if (!strcmp(line, "quit")) {
        c->host.quit();
        return "ok";
    }
    if (!strncmp(line, "shot ", 5))
        return screen(c, line + 5);
    if (sscanf(line, "abs %5u %5u %1u %c", &a, &b, &d, &extra) == 3 && a <= 32767 && b <= 32767 && d <= 7)
        e = (PtInputEvent){.type = PT_INPUT_ABSOLUTE, .x = (int32_t)a, .y = (int32_t)b, .buttons = d};
    else if (sscanf(line, "key %3u %1u %c", &a, &b, &extra) == 2 && a >= 4 && a <= 231 && b <= 1)
        e = (PtInputEvent){.type = PT_INPUT_KEY, .usage = a, .pressed = b};
    else
        return "error unknown request";
    k->held = 1;
    pt_input_send(c->host.input, &e);
    return "ok";
}
static void leave(PtControl *c, Client *k) {
    release(c, k);
    if (k->paused)
        c->host.pause(0, 0);
    k->paused = 0;
    if (k->owner)
        c->host.quit();
    k->owner = 0;
    close(k->fd);
    k->fd = -1;
}
static int say(PtControl *c, int fd, const char *text) {
    size_t n = strlen(text), at = 0;
    while (at <= n) {
        ssize_t w = at < n ? write(fd, text + at, n - at) : write(fd, "\n", 1);
        if (w > 0)
            at += (size_t)w;
        else if (errno != EINTR && errno != EAGAIN)
            return 0;
        else if (poll(&(struct pollfd){fd, POLLOUT, 0}, 1, 2000) <= 0 || atomic_load(&c->stop))
            return 0; /* it asks and does not read */
    }
    return 1;
}
static void hear(PtControl *c, Client *k) {
    ssize_t r = read(k->fd, k->line + k->n, LINE - k->n);
    if (r <= 0) {
        if (!r || (errno != EAGAIN && errno != EINTR))
            leave(c, k);
        return;
    }
    k->n += (unsigned)r;
    for (char *end; k->fd >= 0 && (end = memchr(k->line, '\n', k->n));) {
        *end = 0;
        const char *answer = request(c, k, k->line);
        unsigned used = (unsigned)(end + 1 - k->line);
        k->n -= used;
        memmove(k->line, end + 1, k->n);
        if (!say(c, k->fd, answer))
            leave(c, k);
    }
    if (k->fd >= 0 && k->n == LINE)
        leave(c, k); /* no request is that long */
}
static void *serve(void *opaque) {
    PtControl *c = opaque;
    while (!atomic_load(&c->stop)) {
        struct pollfd p[2 + CLIENTS] = {{c->wake[0], POLLIN, 0}, {c->listener, POLLIN, 0}};
        for (unsigned i = 0; i < CLIENTS; i++)
            p[2 + i] = (struct pollfd){c->client[i].fd, POLLIN, 0};
        if (poll(p, 2 + CLIENTS, -1) < 0 && errno != EINTR)
            break;
        for (unsigned i = 0; i < CLIENTS; i++)
            if (c->client[i].fd >= 0 && p[2 + i].revents)
                hear(c, &c->client[i]);
        if (p[1].revents & POLLIN) {
            int fd = accept(c->listener, NULL, NULL), one = 1;
            Client *k = NULL;
            for (unsigned i = 0; i < CLIENTS && !k; i++)
                if (c->client[i].fd < 0)
                    k = &c->client[i];
            if (fd >= 0 && (!k || fcntl(fd, F_SETFD, FD_CLOEXEC) || fcntl(fd, F_SETFL, O_NONBLOCK) ||
                            setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof one)))
                close(fd);
            else if (fd >= 0) {
                k->fd = fd;
                k->n = k->held = k->paused = k->owner = 0;
            }
        }
    }
    return NULL;
}
PtControl *pt_control_open(const char *path, const PtControlHost *host) {
    struct sockaddr_un address = {.sun_family = AF_UNIX};
    struct stat st;
    if (path[0] != '/' || strlen(path) >= sizeof address.sun_path) {
        errno = EINVAL;
        return NULL;
    }
    strcpy(address.sun_path, path);
    char *last = strrchr(address.sun_path, '/');
    *last = 0;
    if (lstat(address.sun_path, &st) || !S_ISDIR(st.st_mode) || st.st_uid != getuid() || (st.st_mode & 077)) {
        errno = EACCES; /* who can reach the socket has the machine: only this user */
        return NULL;
    }
    *last = '/';
    PtControl *c = calloc(1, sizeof *c);
    if (!c)
        return NULL;
    c->host = *host;
    c->wake[0] = c->wake[1] = -1;
    for (unsigned i = 0; i < CLIENTS; i++)
        c->client[i].fd = -1;
    strcpy(c->path, path);
    int bound = 0;
    if ((c->listener = socket(AF_UNIX, SOCK_STREAM, 0)) < 0 || pipe(c->wake))
        goto fail;
    for (int i = 0; i < 2; i++)
        fcntl(c->wake[i], F_SETFD, FD_CLOEXEC);
    fcntl(c->listener, F_SETFD, FD_CLOEXEC);
    /* A machine that restarted or was killed left its socket's file: nobody answers there. */
    int probe = socket(AF_UNIX, SOCK_STREAM, 0);
    if (probe >= 0) {
        if (!lstat(path, &st) && S_ISSOCK(st.st_mode) && connect(probe, (struct sockaddr *)&address, sizeof address) &&
            errno == ECONNREFUSED)
            unlink(path);
        close(probe);
    }
    if (bind(c->listener, (struct sockaddr *)&address, sizeof address))
        goto fail;
    bound = 1;
    if (chmod(path, 0600) || listen(c->listener, CLIENTS))
        goto fail;
    if ((errno = pthread_create(&c->thread, NULL, serve, c)))
        goto fail;
    return c;
fail: {
    int e = errno;
    if (bound)
        unlink(path);
    if (c->listener >= 0)
        close(c->listener);
    for (int i = 0; i < 2; i++)
        if (c->wake[i] >= 0)
            close(c->wake[i]);
    free(c);
    errno = e;
    return NULL;
}
}
void pt_control_close(PtControl *c) {
    if (!c)
        return;
    atomic_store(&c->stop, 1);
    (void)!write(c->wake[1], "", 1);
    pthread_join(c->thread, NULL);
    for (unsigned i = 0; i < CLIENTS; i++)
        if (c->client[i].fd >= 0)
            leave(c, &c->client[i]);
    close(c->listener);
    close(c->wake[0]);
    close(c->wake[1]);
    unlink(c->path);
    free(c);
}
