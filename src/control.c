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
    LINE = 1024
};
typedef struct {
    int fd;
    unsigned n, held; /* held: it sent input since its last release */
    char line[LINE];
} Client;
struct PtControl {
    PtInputQueue *input;
    PtShotRequest *shot;
    int (*busy)(void);
    pthread_t thread;
    _Atomic int stop;
    int listener, wake[2];
    char path[sizeof(((struct sockaddr_un *)0)->sun_path)];
    Client client[CLIENTS];
};
static void release(PtControl *c, Client *k) {
    if (k->held)
        pt_input_send(c->input, &(PtInputEvent){.type = PT_INPUT_RELEASE});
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
    if (!atomic_compare_exchange_strong(&c->shot->want, &none, d)) {
        free(d);
        return "error another screenshot is being taken";
    }
    for (unsigned i = 0; i < 300 && !atomic_load(&c->stop); i++) {
        if (atomic_load(&c->shot->done) == d) {
            atomic_store(&c->shot->done, NULL);
            free(d);
            return "ok";
        }
        usleep(10000);
    }
    none = d;
    if (atomic_compare_exchange_strong(&c->shot->want, &none, NULL))
        free(d); /* else the CPU has it and may still write there */
    return "error the machine does not answer (paused?)";
}
/* The CPU takes an event from the queue a moment before it says that it is busy with it: idle counts the third time. */
static const char *settle(PtControl *c) {
    for (unsigned i = 0, idle = 0; i < 1500 && !atomic_load(&c->stop); i++) {
        idle = c->busy() || atomic_load(&c->input->read) != atomic_load(&c->input->written) ? 0 : idle + 1;
        if (idle == 3)
            return "ok";
        usleep(1000);
    }
    return "error the machine does not take the input";
}
static const char *request(PtControl *c, Client *k, char *line) {
    unsigned a, b, d;
    char extra;
    PtInputEvent e;
    if (!strcmp(line, "hello"))
        return "ok ptolemy-control 1";
    if (!strcmp(line, "release")) {
        k->held = 1;
        release(c, k);
        return "ok";
    }
    if (!strcmp(line, "settle"))
        return settle(c);
    if (!strncmp(line, "shot ", 5))
        return screen(c, line + 5);
    if (sscanf(line, "abs %5u %5u %1u %c", &a, &b, &d, &extra) == 3 && a <= 32767 && b <= 32767 && d <= 7)
        e = (PtInputEvent){.type = PT_INPUT_ABSOLUTE, .x = (int32_t)a, .y = (int32_t)b, .buttons = d};
    else if (sscanf(line, "key %3u %1u %c", &a, &b, &extra) == 2 && a >= 4 && a <= 231 && b <= 1)
        e = (PtInputEvent){.type = PT_INPUT_KEY, .usage = a, .pressed = b};
    else
        return "error unknown request";
    k->held = 1;
    pt_input_send(c->input, &e);
    return "ok";
}
static void leave(PtControl *c, Client *k) {
    release(c, k);
    close(k->fd);
    k->fd = -1;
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
        char answer[128];
        int n = snprintf(answer, sizeof answer, "%s\n", request(c, k, k->line));
        unsigned used = (unsigned)(end + 1 - k->line);
        k->n -= used;
        memmove(k->line, end + 1, k->n);
        if (write(k->fd, answer, (size_t)n) != n)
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
                k->n = k->held = 0;
            }
        }
    }
    return NULL;
}
PtControl *pt_control_open(const char *path, PtInputQueue *input, PtShotRequest *shot, int (*busy)(void)) {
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
    c->input = input;
    c->shot = shot;
    c->busy = busy;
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
