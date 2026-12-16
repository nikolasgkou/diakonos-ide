/*
 * diakonos-frame: captures one Wayland output with ext-image-copy-capture-v1 and
 * publishes the latest frame to a shared file. The interface is documented in
 * diakonos-frame.h. Build with build.sh in this directory.
 *
 * Single-threaded: one poll() loop serves the Wayland socket, the control socket and
 * the viewer. Capture is damage-driven (the compositor completes a frame when content
 * changes) and is gated by the viewer's acknowledgements.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/random.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/types.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

#include <wayland-client.h>

#include "diakonos-frame.h"
#include "ext-image-copy-capture-v1-client-protocol.h"
#include "ext-image-capture-source-v1-client-protocol.h"

#define MAX_OUTPUTS 8
#define OUTPUT_NAME_MAX 64
#define OUTQ_BYTES 4096
#define RETRY_NS 50000000ull
#define MAX_FAILURES_BEFORE_FAILED 20
#define SWAY_REPLY_MAX 8192
#define DIR_PATH_MAX 200

enum exit_code {
    EXIT_OK = 0,
    EXIT_SETUP = 1,
    EXIT_PROTOCOL = 2,
    EXIT_COMPOSITOR_LOST = 3,
    EXIT_OUTPUT_LOST = 4,
    EXIT_IO = 5,
};

struct out_slot {
    struct wl_output *wl;
    char name[OUTPUT_NAME_MAX];
    bool named;
};

struct helper {
    /* Wayland objects */
    struct wl_display *display;
    struct wl_registry *registry;
    struct wl_shm *shm;
    struct ext_image_copy_capture_manager_v1 *capture_mgr;
    struct ext_output_image_capture_source_manager_v1 *source_mgr;
    struct out_slot outputs[MAX_OUTPUTS];
    int n_outputs;
    struct out_slot *chosen;
    char want_output[OUTPUT_NAME_MAX];
    struct ext_image_capture_source_v1 *source;
    struct ext_image_copy_capture_session_v1 *session;
    struct ext_image_copy_capture_frame_v1 *frame;

    /* constraints announced by the session; applied on "done" */
    uint32_t ev_w, ev_h;
    bool ev_shm_ok;
    uint32_t ev_fmt; /* the best shm format announced */
    bool swap_rb;    /* the capture buffer is R,G,B,X and is converted on copy */
    bool constraints_ok;
    uint32_t cap_w, cap_h;
    bool session_stopped;
    bool compositor_error; /* size out of range or no XRGB8888 */

    /* private capture buffer (memfd, wl_shm) */
    int cap_fd;
    uint8_t *cap;
    size_t cap_bytes;
    struct wl_buffer *buf;
    uint32_t frame_damage; /* damage events seen for the in-flight frame */
    bool first_after_alloc;

    /* shared frame file */
    int dirfd;
    int frame_fd;
    uint8_t *map;
    struct dkf_header *hdr;
    uint64_t published;
    uint64_t acked;
    uint32_t active;
    uint32_t width, height, generation;
    uint32_t epoch;
    uint32_t state;

    /* control socket and viewer */
    int listen_fd;
    int client_fd;
    bool want;
    char inbuf[DKF_LINE_MAX + 2];
    size_t inlen;
    char outq[OUTQ_BYTES];
    size_t outlen;
    char pend_frame[96];
    size_t pend_frame_len;

    /* timing and failure handling */
    uint64_t retry_ns;
    int failures;
    bool failed;

    char dir[DIR_PATH_MAX];
    char sway_socket[108];
    pid_t parent_pid;
    bool stop;
    int exit_code;
};

static volatile sig_atomic_t g_signal_stop;

static void on_signal(int sig) {
    (void)sig;
    g_signal_stop = 1;
}

static uint64_t now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;
}

static void logf_(const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    fprintf(stderr, "diakonos-frame: ");
    vfprintf(stderr, fmt, ap);
    fputc('\n', stderr);
    va_end(ap);
}

/* ---------- strict parsing ---------- */

static bool parse_u64(const char *s, size_t len, uint64_t max, uint64_t *out) {
    if (len == 0 || len > 20) return false;
    uint64_t v = 0;
    for (size_t i = 0; i < len; i++) {
        if (s[i] < '0' || s[i] > '9') return false;
        uint64_t d = (uint64_t)(s[i] - '0');
        if (v > (UINT64_MAX - d) / 10) return false;
        v = v * 10 + d;
    }
    if (v > max) return false;
    *out = v;
    return true;
}

/* Scale: "1", "1.5", "1.25" -> hundredths in [100, 300]. */
static bool parse_scale_centi(const char *s, size_t len, uint32_t *out) {
    if (len == 0 || len > 4) return false;
    uint64_t whole = 0;
    size_t i = 0;
    while (i < len && s[i] >= '0' && s[i] <= '9') {
        whole = whole * 10 + (uint64_t)(s[i] - '0');
        i++;
        if (whole > 3) return false;
    }
    if (i == 0) return false;
    uint64_t frac = 0;
    size_t fdigits = 0;
    if (i < len) {
        if (s[i] != '.') return false;
        i++;
        while (i < len && s[i] >= '0' && s[i] <= '9') {
            if (fdigits >= 2) return false;
            frac = frac * 10 + (uint64_t)(s[i] - '0');
            fdigits++;
            i++;
        }
        if (fdigits == 0 || i != len) return false;
        if (fdigits == 1) frac *= 10;
    }
    uint64_t centi = whole * 100 + frac;
    if (centi < 100 || centi > 300) return false;
    *out = (uint32_t)centi;
    return true;
}

static bool valid_output_name(const char *s) {
    size_t n = strlen(s);
    if (n == 0 || n >= OUTPUT_NAME_MAX) return false;
    for (size_t i = 0; i < n; i++) {
        char c = s[i];
        bool ok = (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') ||
                  c == '-' || c == '_' || c == '.';
        if (!ok) return false;
    }
    return true;
}

/* ---------- viewer output queue ---------- */

static void queue_line(struct helper *h, const char *line) {
    if (h->client_fd < 0) return;
    size_t n = strlen(line);
    if (h->outlen + n + 1 > OUTQ_BYTES) return; /* bounded: drop, state is in the file */
    memcpy(h->outq + h->outlen, line, n);
    h->outlen += n;
}

static void queue_fmt(struct helper *h, const char *fmt, ...) {
    char line[160];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(line, sizeof line - 1, fmt, ap);
    va_end(ap);
    if (n < 0) return;
    line[sizeof line - 2] = '\0';
    size_t len = strlen(line);
    line[len] = '\n';
    line[len + 1] = '\0';
    queue_line(h, line);
}

static void flush_viewer(struct helper *h) {
    if (h->client_fd < 0) return;
    while (h->outlen > 0) {
        ssize_t w = send(h->client_fd, h->outq, h->outlen, MSG_NOSIGNAL | MSG_DONTWAIT);
        if (w < 0) {
            if (errno == EAGAIN || errno == EWOULDBLOCK) return;
            return; /* peer gone; the read side will notice */
        }
        memmove(h->outq, h->outq + w, h->outlen - (size_t)w);
        h->outlen -= (size_t)w;
    }
    if (h->pend_frame_len > 0) {
        ssize_t w = send(h->client_fd, h->pend_frame, h->pend_frame_len, MSG_NOSIGNAL | MSG_DONTWAIT);
        if (w > 0) {
            if ((size_t)w == h->pend_frame_len) h->pend_frame_len = 0;
            else {
                memmove(h->pend_frame, h->pend_frame + w, h->pend_frame_len - (size_t)w);
                h->pend_frame_len -= (size_t)w;
            }
        }
    }
}

/* ---------- state ---------- */

static void set_state(struct helper *h, uint32_t state) {
    if (h->state == state) return;
    h->state = state;
    __atomic_store_n(&h->hdr->state, state, __ATOMIC_RELEASE);
    static const char *names[] = {"starting", "running", "paused", "failed", "compositor-lost", "output-lost"};
    if (state < sizeof names / sizeof names[0]) queue_fmt(h, "STATE %s", names[state]);
    flush_viewer(h);
}

static void update_state(struct helper *h) {
    if (h->state == DKF_STATE_COMPOSITOR_LOST || h->state == DKF_STATE_OUTPUT_LOST) return;
    if (h->failed) set_state(h, DKF_STATE_FAILED);
    else if (h->want && h->client_fd >= 0) set_state(h, DKF_STATE_RUNNING);
    else set_state(h, DKF_STATE_PAUSED);
}

/* ---------- capture ---------- */

static bool can_capture(const struct helper *h) {
    return h->want && h->client_fd >= 0 && h->session && !h->session_stopped && h->constraints_ok &&
           !h->frame && h->buf && (h->published - h->acked) < DKF_MAX_UNACKED && now_ns() >= h->retry_ns;
}

static void on_frame_ready(void *data, struct ext_image_copy_capture_frame_v1 *frame);
static const struct ext_image_copy_capture_frame_v1_listener frame_listener;

static void start_capture(struct helper *h) {
    if (!can_capture(h)) return;
    struct ext_image_copy_capture_frame_v1 *frame = ext_image_copy_capture_session_v1_create_frame(h->session);
    if (!frame) return;
    ext_image_copy_capture_frame_v1_add_listener(frame, &frame_listener, h);
    h->frame = frame;
    h->frame_damage = 0;
    ext_image_copy_capture_frame_v1_attach_buffer(frame, h->buf);
    ext_image_copy_capture_frame_v1_damage_buffer(frame, 0, 0, (int32_t)h->cap_w, (int32_t)h->cap_h);
    ext_image_copy_capture_frame_v1_capture(frame);
    wl_display_flush(h->display);
}

static void slot_store_frame(struct helper *h, uint32_t w, uint32_t hgt) {
    uint32_t target = 1u - h->active;
    size_t bytes = (size_t)w * 4u * (size_t)hgt;
    uint8_t *slot = h->map + DKF_HEADER_BYTES + (size_t)target * DKF_SLOT_BYTES;
    if (h->swap_rb) {
        const uint32_t *from = (const uint32_t *)(const void *)h->cap;
        uint32_t *to = (uint32_t *)(void *)slot;
        for (size_t i = 0; i < bytes / 4u; i++) {
            uint32_t v = from[i];
            to[i] = (v & 0xff00u) | ((v & 0xffu) << 16) | ((v >> 16) & 0xffu);
        }
    } else {
        memcpy(slot, h->cap, bytes);
    }

    uint64_t n = h->published + 1;
    bool size_changed = (w != h->width || hgt != h->height);
    uint32_t gen = size_changed ? h->generation + 1 : h->generation;

    __atomic_store_n(&h->hdr->seq, 2 * n - 1, __ATOMIC_RELAXED);
    __atomic_thread_fence(__ATOMIC_RELEASE);
    h->hdr->active = target;
    h->hdr->width = w;
    h->hdr->height = hgt;
    h->hdr->stride = w * 4u;
    h->hdr->generation = gen;
    h->hdr->frame_ns = now_ns();
    __atomic_thread_fence(__ATOMIC_RELEASE);
    __atomic_store_n(&h->hdr->seq, 2 * n, __ATOMIC_RELEASE);

    h->active = target;
    h->published = n;
    h->generation = gen;
    h->width = w;
    h->height = hgt;
    if (size_changed) queue_fmt(h, "GEOM %u %u %u", gen, w, hgt);
    int len = snprintf(h->pend_frame, sizeof h->pend_frame, "FRAME %llu %u %u %u\n",
                       (unsigned long long)n, w, hgt, gen);
    if (len > 0 && (size_t)len < sizeof h->pend_frame) h->pend_frame_len = (size_t)len;
}

static void on_frame_ready(void *data, struct ext_image_copy_capture_frame_v1 *frame) {
    struct helper *h = data;
    (void)frame;
    bool changed = h->frame_damage > 0 || h->first_after_alloc;
    h->first_after_alloc = false;
    ext_image_copy_capture_frame_v1_destroy(h->frame);
    h->frame = NULL;
    h->failures = 0;
    h->failed = false;
    if (changed) {
        slot_store_frame(h, h->cap_w, h->cap_h);
        flush_viewer(h);
    }
    update_state(h);
    start_capture(h);
}

static void on_frame_failed(void *data, struct ext_image_copy_capture_frame_v1 *frame, uint32_t reason) {
    struct helper *h = data;
    (void)frame;
    ext_image_copy_capture_frame_v1_destroy(h->frame);
    h->frame = NULL;
    h->failures++;
    logf_("frame failed (reason %u, failures %d)", reason, h->failures);
    if (reason == EXT_IMAGE_COPY_CAPTURE_FRAME_V1_FAILURE_REASON_STOPPED) {
        h->session_stopped = true;
        return;
    }
    h->retry_ns = now_ns() + RETRY_NS;
    if (h->failures >= MAX_FAILURES_BEFORE_FAILED) h->failed = true;
    update_state(h);
}

static void on_frame_damage(void *data, struct ext_image_copy_capture_frame_v1 *frame, int32_t x, int32_t y,
                            int32_t w, int32_t hgt) {
    struct helper *h = data;
    (void)frame; (void)x; (void)y; (void)w; (void)hgt;
    h->frame_damage++;
}

static void on_frame_transform(void *d, struct ext_image_copy_capture_frame_v1 *f, uint32_t t) {
    (void)d; (void)f; (void)t;
}

static void on_frame_presentation(void *d, struct ext_image_copy_capture_frame_v1 *f, uint32_t hi, uint32_t lo,
                                  uint32_t nsec) {
    (void)d; (void)f; (void)hi; (void)lo; (void)nsec;
}

static const struct ext_image_copy_capture_frame_v1_listener frame_listener = {
    .transform = on_frame_transform,
    .damage = on_frame_damage,
    .presentation_time = on_frame_presentation,
    .ready = on_frame_ready,
    .failed = on_frame_failed,
};

static void on_session_buffer_size(void *data, struct ext_image_copy_capture_session_v1 *s, uint32_t w, uint32_t hgt) {
    (void)s;
    struct helper *h = data;
    h->ev_w = w;
    h->ev_h = hgt;
}

static void on_session_shm_format(void *data, struct ext_image_copy_capture_session_v1 *s, uint32_t fmt) {
    (void)s;
    struct helper *h = data;
    static const uint32_t wanted[] = {WL_SHM_FORMAT_XRGB8888, WL_SHM_FORMAT_ARGB8888, WL_SHM_FORMAT_XBGR8888,
                                      WL_SHM_FORMAT_ABGR8888};
    for (size_t i = 0; i < sizeof wanted / sizeof *wanted; i++) {
        if (h->ev_shm_ok && h->ev_fmt == wanted[i]) return; /* an earlier one in the list is preferred */
        if (fmt == wanted[i]) {
            h->ev_shm_ok = true;
            h->ev_fmt = fmt;
            return;
        }
    }
}

static void on_session_dmabuf_device(void *d, struct ext_image_copy_capture_session_v1 *s, struct wl_array *a) {
    (void)d; (void)s; (void)a;
}

static void on_session_dmabuf_format(void *d, struct ext_image_copy_capture_session_v1 *s, uint32_t f, struct wl_array *a) {
    (void)d; (void)s; (void)f; (void)a;
}

static void drop_capture_buffer(struct helper *h) {
    if (h->buf) wl_buffer_destroy(h->buf);
    h->buf = NULL;
    if (h->cap) munmap(h->cap, h->cap_bytes);
    h->cap = NULL;
    if (h->cap_fd >= 0) close(h->cap_fd);
    h->cap_fd = -1;
    h->cap_bytes = 0;
}

static bool alloc_capture_buffer(struct helper *h, uint32_t w, uint32_t hgt) {
    drop_capture_buffer(h);
    size_t bytes = (size_t)w * 4u * (size_t)hgt;
    int fd = memfd_create("diakonos-frame-cap", MFD_CLOEXEC);
    if (fd < 0) return false;
    if (ftruncate(fd, (off_t)bytes) < 0) { close(fd); return false; }
    void *map = mmap(NULL, bytes, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (map == MAP_FAILED) { close(fd); return false; }
    struct wl_shm_pool *pool = wl_shm_create_pool(h->shm, fd, (int32_t)bytes);
    h->buf = wl_shm_pool_create_buffer(pool, 0, (int32_t)w, (int32_t)hgt, (int32_t)(w * 4u), h->ev_fmt);
    h->swap_rb = h->ev_fmt == WL_SHM_FORMAT_XBGR8888 || h->ev_fmt == WL_SHM_FORMAT_ABGR8888;
    wl_shm_pool_destroy(pool);
    h->cap_fd = fd;
    h->cap = map;
    h->cap_bytes = bytes;
    h->cap_w = w;
    h->cap_h = hgt;
    return h->buf != NULL;
}

static void on_session_done(void *data, struct ext_image_copy_capture_session_v1 *s) {
    (void)s;
    struct helper *h = data;
    h->constraints_ok = false;
    if (h->frame) {
        ext_image_copy_capture_frame_v1_destroy(h->frame);
        h->frame = NULL;
    }
    uint32_t w = h->ev_w, hgt = h->ev_h;
    if (!h->ev_shm_ok || w == 0 || hgt == 0 || w > DKF_MAX_WIDTH || hgt > DKF_MAX_HEIGHT) {
        h->compositor_error = true;
        logf_("unusable capture constraints %ux%u shm_ok=%d format=0x%x", w, hgt, (int)h->ev_shm_ok, h->ev_fmt);
        h->failed = true;
        update_state(h);
        return;
    }
    if (!alloc_capture_buffer(h, w, hgt)) {
        logf_("cannot allocate capture buffer %ux%u", w, hgt);
        h->failed = true;
        update_state(h);
        return;
    }
    h->constraints_ok = true;
    h->first_after_alloc = true;
    h->failures = 0;
    h->failed = false;
    update_state(h);
    start_capture(h);
}

static void on_session_stopped(void *data, struct ext_image_copy_capture_session_v1 *s) {
    (void)s;
    struct helper *h = data;
    h->session_stopped = true;
}

static const struct ext_image_copy_capture_session_v1_listener session_listener = {
    .buffer_size = on_session_buffer_size,
    .shm_format = on_session_shm_format,
    .dmabuf_device = on_session_dmabuf_device,
    .dmabuf_format = on_session_dmabuf_format,
    .done = on_session_done,
    .stopped = on_session_stopped,
};

/* ---------- outputs and registry ---------- */

static void on_output_geometry(void *d, struct wl_output *o, int32_t x, int32_t y, int32_t pw, int32_t ph, int32_t sp,
                               const char *make, const char *model, int32_t tr) {
    (void)d; (void)o; (void)x; (void)y; (void)pw; (void)ph; (void)sp; (void)make; (void)model; (void)tr;
}

static void on_output_mode(void *d, struct wl_output *o, uint32_t fl, int32_t w, int32_t hgt, int32_t r) {
    (void)d; (void)o; (void)fl; (void)w; (void)hgt; (void)r;
}

static void on_output_done(void *d, struct wl_output *o) {
    (void)d; (void)o;
}

static void on_output_scale(void *d, struct wl_output *o, int32_t f) {
    (void)d; (void)o; (void)f;
}

static void on_output_name(void *data, struct wl_output *o, const char *name) {
    (void)o;
    struct out_slot *slot = data;
    if (!valid_output_name(name)) return;
    snprintf(slot->name, sizeof slot->name, "%s", name);
    slot->named = true;
}

static void on_output_description(void *d, struct wl_output *o, const char *desc) {
    (void)d; (void)o; (void)desc;
}

static const struct wl_output_listener output_listener = {
    .geometry = on_output_geometry,
    .mode = on_output_mode,
    .done = on_output_done,
    .scale = on_output_scale,
    .name = on_output_name,
    .description = on_output_description,
};

static void on_global(void *data, struct wl_registry *reg, uint32_t name, const char *iface, uint32_t version) {
    struct helper *h = data;
    if (strcmp(iface, wl_shm_interface.name) == 0) {
        h->shm = wl_registry_bind(reg, name, &wl_shm_interface, 1);
    } else if (strcmp(iface, ext_image_copy_capture_manager_v1_interface.name) == 0 && version >= 1) {
        h->capture_mgr = wl_registry_bind(reg, name, &ext_image_copy_capture_manager_v1_interface, 1);
    } else if (strcmp(iface, ext_output_image_capture_source_manager_v1_interface.name) == 0 && version >= 1) {
        h->source_mgr = wl_registry_bind(reg, name, &ext_output_image_capture_source_manager_v1_interface, 1);
    } else if (strcmp(iface, wl_output_interface.name) == 0 && h->n_outputs < MAX_OUTPUTS) {
        uint32_t v = version < 4 ? version : 4;
        struct out_slot *slot = &h->outputs[h->n_outputs++];
        slot->wl = wl_registry_bind(reg, name, &wl_output_interface, v);
        wl_output_add_listener(slot->wl, &output_listener, slot);
    }
}

static void on_global_remove(void *data, struct wl_registry *reg, uint32_t name) {
    (void)data; (void)reg; (void)name;
}

static const struct wl_registry_listener registry_listener = {
    .global = on_global,
    .global_remove = on_global_remove,
};

/* ---------- sway IPC (only used by SIZE) ---------- */

static bool sway_run_command(const char *sock, const char *cmd) {
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) return false;
    struct timeval tv = {.tv_sec = 2, .tv_usec = 0};
    struct sockaddr_un addr = {.sun_family = AF_UNIX};
    snprintf(addr.sun_path, sizeof addr.sun_path, "%s", sock);
    bool ok = false;
    if (connect(fd, (struct sockaddr *)&addr, sizeof addr) == 0) {
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof tv);
        uint32_t len = (uint32_t)strlen(cmd);
        uint32_t type = 0; /* IPC_COMMAND (run_command) */
        unsigned char head[14];
        memcpy(head, "i3-ipc", 6);
        memcpy(head + 6, &len, 4);
        memcpy(head + 10, &type, 4);
        if (send(fd, head, sizeof head, MSG_NOSIGNAL) == (ssize_t)sizeof head &&
            send(fd, cmd, len, MSG_NOSIGNAL) == (ssize_t)len) {
            unsigned char rh[14];
            size_t got = 0;
            while (got < sizeof rh) {
                ssize_t r = recv(fd, rh + got, sizeof rh - got, 0);
                if (r <= 0) break;
                got += (size_t)r;
            }
            uint32_t rlen = 0;
            if (got == sizeof rh && memcmp(rh, "i3-ipc", 6) == 0) {
                memcpy(&rlen, rh + 6, 4);
            }
            if (got == sizeof rh && rlen > 0 && rlen < SWAY_REPLY_MAX) {
                static char reply[SWAY_REPLY_MAX];
                size_t r2 = 0;
                while (r2 < rlen) {
                    ssize_t r = recv(fd, reply + r2, rlen - r2, 0);
                    if (r <= 0) break;
                    r2 += (size_t)r;
                }
                if (r2 == rlen) {
                    reply[rlen] = '\0';
                    ok = strstr(reply, "\"success\":true") != NULL || strstr(reply, "\"success\": true") != NULL;
                }
            }
        }
    }
    close(fd);
    return ok;
}

/* ---------- control socket ---------- */

static void drop_viewer(struct helper *h, const char *why) {
    if (h->client_fd >= 0) {
        logf_("viewer disconnected (%s)", why);
        close(h->client_fd);
    }
    h->client_fd = -1;
    h->want = false;
    h->outlen = 0;
    h->pend_frame_len = 0;
    h->inlen = 0;
    update_state(h);
}

static void accept_viewer(struct helper *h) {
    int fd = accept4(h->listen_fd, NULL, NULL, SOCK_CLOEXEC | SOCK_NONBLOCK);
    if (fd < 0) return;
    struct ucred cred;
    socklen_t len = sizeof cred;
    if (getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &cred, &len) < 0 || cred.uid != getuid()) {
        close(fd);
        return;
    }
    if (h->client_fd >= 0) drop_viewer(h, "replaced by a new connection");
    h->client_fd = fd;
    h->want = false;
    h->inlen = 0;
    h->outlen = 0;
    h->pend_frame_len = 0;
    h->acked = h->published; /* a new viewer starts with nothing outstanding */
    queue_fmt(h, "HELLO 1 %u %ld", h->epoch, (long)getpid());
    update_state(h);
}

static void handle_size(struct helper *h, char *args) {
    /* args must be exactly "w h scale", separated by single spaces */
    char *t[3] = {NULL, NULL, NULL};
    char *p = args;
    for (int i = 0; i < 3; i++) {
        t[i] = p;
        char *sp = strchr(p, ' ');
        if (i < 2) {
            if (!sp) break;
            *sp = '\0';
            p = sp + 1;
        } else if (sp) {
            t[i] = NULL; /* extra fields */
        }
    }
    if (!t[0] || !t[1] || !t[2] || t[0][0] == '\0' || t[1][0] == '\0' || t[2][0] == '\0') {
        queue_line(h, "ERR size-usage: SIZE w h scale\n");
        return;
    }
    uint64_t w = 0, hgt = 0;
    uint32_t centi = 0;
    if (!parse_u64(t[0], strlen(t[0]), DKF_MAX_WIDTH, &w) || !parse_u64(t[1], strlen(t[1]), DKF_MAX_HEIGHT, &hgt) ||
        !parse_scale_centi(t[2], strlen(t[2]), &centi)) {
        queue_line(h, "ERR size-invalid\n");
        return;
    }
    if (w < DKF_MIN_SIZE_WIDTH || hgt < DKF_MIN_SIZE_HEIGHT) {
        queue_line(h, "ERR size-too-small\n");
        return;
    }
    if (!h->chosen || !h->chosen->named) {
        queue_line(h, "ERR size-no-output-name\n");
        return;
    }
    if (!h->sway_socket[0]) {
        queue_line(h, "ERR size-no-compositor-control\n");
        return;
    }
    char cmd[256];
    snprintf(cmd, sizeof cmd, "output %s resolution %llux%llu scale %u.%02u", h->chosen->name,
             (unsigned long long)w, (unsigned long long)hgt, centi / 100, centi % 100);
    if (!sway_run_command(h->sway_socket, cmd)) {
        queue_line(h, "ERR size-rejected-by-compositor\n");
        return;
    }
    queue_line(h, "OK SIZE\n");
}

static void handle_line(struct helper *h, char *line, size_t len) {
    if (len == 0) return;
    if (strcmp(line, "WANT 0") == 0 || strcmp(line, "WANT 1") == 0) {
        h->want = (line[5] == '1');
        update_state(h);
        if (h->want) start_capture(h);
        return;
    }
    if (strncmp(line, "ACK ", 4) == 0) {
        uint64_t n = 0;
        if (!parse_u64(line + 4, len - 4, UINT64_MAX, &n)) { queue_line(h, "ERR ack-invalid\n"); return; }
        if (n > h->published) { queue_line(h, "ERR ack-ahead\n"); return; }
        if (n > h->acked) h->acked = n;
        start_capture(h);
        return;
    }
    if (strncmp(line, "SIZE ", 5) == 0) {
        handle_size(h, line + 5);
        return;
    }
    if (strcmp(line, "QUIT") == 0) {
        h->stop = true;
        h->exit_code = EXIT_OK;
        return;
    }
    queue_line(h, "ERR unknown-command\n");
}

static void read_viewer(struct helper *h) {
    ssize_t r = recv(h->client_fd, h->inbuf + h->inlen, sizeof h->inbuf - 1 - h->inlen, MSG_DONTWAIT);
    if (r == 0 || (r < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR)) {
        drop_viewer(h, "closed");
        return;
    }
    if (r < 0) return;
    h->inlen += (size_t)r;
    size_t start = 0;
    for (size_t i = 0; i < h->inlen; i++) {
        if (h->inbuf[i] != '\n') continue;
        h->inbuf[i] = '\0';
        handle_line(h, h->inbuf + start, i - start);
        if (h->stop) return;
        if (h->client_fd < 0) return;
        start = i + 1;
    }
    if (start > 0) {
        memmove(h->inbuf, h->inbuf + start, h->inlen - start);
        h->inlen -= start;
    }
    if (h->inlen >= DKF_LINE_MAX) {
        queue_line(h, "ERR line-too-long\n");
        flush_viewer(h);
        drop_viewer(h, "line too long");
    }
    flush_viewer(h);
}

/* ---------- setup ---------- */

static bool check_runtime_dir(const char *dir, int *fd_out) {
    int fd = open(dir, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) return false;
    struct stat st;
    if (fstat(fd, &st) < 0 || !S_ISDIR(st.st_mode) || st.st_uid != getuid() || (st.st_mode & 0777) != 0700) {
        close(fd);
        return false;
    }
    if (flock(fd, LOCK_EX | LOCK_NB) < 0) {
        close(fd);
        return false;
    }
    *fd_out = fd;
    return true;
}

static bool create_frame_file(struct helper *h) {
    unlinkat(h->dirfd, "frame.shm", 0);
    int fd = openat(h->dirfd, "frame.shm", O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) return false;
    if (ftruncate(fd, (off_t)DKF_FILE_BYTES) < 0) { close(fd); return false; }
    uint8_t *map = mmap(NULL, DKF_FILE_BYTES, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (map == MAP_FAILED) { close(fd); return false; }
    h->frame_fd = fd;
    h->map = map;
    h->hdr = (struct dkf_header *)map;
    memset(map, 0, DKF_HEADER_BYTES);
    h->hdr->magic = DKF_MAGIC;
    h->hdr->version = DKF_VERSION;
    h->hdr->format = DKF_FORMAT_XRGB8888;
    h->hdr->epoch = h->epoch;
    h->hdr->slot_bytes = DKF_SLOT_BYTES;
    h->hdr->header_bytes = DKF_HEADER_BYTES;
    h->hdr->state = DKF_STATE_STARTING;
    return true;
}

static bool create_listen_socket(struct helper *h) {
    struct sockaddr_un addr = {.sun_family = AF_UNIX};
    int n = snprintf(addr.sun_path, sizeof addr.sun_path, "%s/ctl.sock", h->dir);
    if (n < 0 || (size_t)n >= sizeof addr.sun_path) return false;
    unlinkat(h->dirfd, "ctl.sock", 0);
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
    if (fd < 0) return false;
    if (bind(fd, (struct sockaddr *)&addr, sizeof addr) < 0 || listen(fd, 1) < 0) {
        close(fd);
        return false;
    }
    if (fchmodat(h->dirfd, "ctl.sock", 0600, 0) < 0) {
        close(fd);
        return false;
    }
    h->listen_fd = fd;
    return true;
}

static void cleanup(struct helper *h) {
    if (h->client_fd >= 0) close(h->client_fd);
    if (h->listen_fd >= 0) close(h->listen_fd);
    if (h->dirfd >= 0) {
        if (h->frame_fd >= 0) unlinkat(h->dirfd, "frame.shm", 0);
        unlinkat(h->dirfd, "ctl.sock", 0);
    }
    if (h->map) munmap(h->map, DKF_FILE_BYTES);
    h->map = NULL;
    if (h->frame_fd >= 0) close(h->frame_fd);
    h->frame_fd = -1;
    drop_capture_buffer(h);
    if (h->display) wl_display_disconnect(h->display);
    h->display = NULL;
    if (h->dirfd >= 0) close(h->dirfd);
    h->dirfd = -1;
}

static void compositor_lost(struct helper *h, const char *why) {
    logf_("compositor lost: %s", why);
    h->state = DKF_STATE_COMPOSITOR_LOST;
    __atomic_store_n(&h->hdr->state, DKF_STATE_COMPOSITOR_LOST, __ATOMIC_RELEASE);
    queue_line(h, "STATE compositor-lost\n");
    flush_viewer(h);
    h->exit_code = EXIT_COMPOSITOR_LOST;
    h->stop = true;
}

static void run_loop(struct helper *h) {
    while (!h->stop) {
        if (g_signal_stop) {
            h->exit_code = EXIT_OK;
            break;
        }
        if (getppid() != h->parent_pid) {
            logf_("supervisor exited; stopping");
            h->exit_code = EXIT_OK;
            break;
        }
        while (wl_display_prepare_read(h->display) != 0) {
            if (wl_display_dispatch_pending(h->display) < 0) {
                compositor_lost(h, "dispatch");
                return;
            }
        }
        int flush_rc = wl_display_flush(h->display);
        if (flush_rc < 0 && errno != EAGAIN) {
            wl_display_cancel_read(h->display);
            compositor_lost(h, "flush");
            return;
        }
        struct pollfd pfd[3];
        pfd[0] = (struct pollfd){.fd = wl_display_get_fd(h->display),
                                 .events = POLLIN | (flush_rc < 0 ? POLLOUT : 0)};
        pfd[1] = (struct pollfd){.fd = h->listen_fd, .events = POLLIN};
        bool viewer_out = h->outlen > 0 || h->pend_frame_len > 0;
        pfd[2] = (struct pollfd){.fd = h->client_fd, .events = POLLIN | (viewer_out ? POLLOUT : 0)};

        int timeout = -1;
        if (h->retry_ns) {
            uint64_t now = now_ns();
            timeout = now >= h->retry_ns ? 0 : (int)((h->retry_ns - now) / 1000000ull) + 1;
        }
        int pr = poll(pfd, 3, timeout);
        if (pr < 0) {
            wl_display_cancel_read(h->display);
            if (errno == EINTR) continue;
            logf_("poll: %s", strerror(errno));
            h->exit_code = EXIT_IO;
            break;
        }
        if (pfd[0].revents & POLLIN) {
            if (wl_display_read_events(h->display) < 0) {
                compositor_lost(h, "read");
                return;
            }
        } else {
            wl_display_cancel_read(h->display);
        }
        if (pfd[0].revents & (POLLERR | POLLHUP)) {
            compositor_lost(h, "hangup");
            return;
        }
        if (wl_display_dispatch_pending(h->display) < 0) {
            compositor_lost(h, "dispatch");
            return;
        }
        if (pfd[1].revents & POLLIN) accept_viewer(h);
        if (h->client_fd >= 0 && (pfd[2].revents & (POLLIN | POLLHUP | POLLERR))) read_viewer(h);
        if (h->stop) break;
        if (h->client_fd >= 0 && (h->outlen > 0 || h->pend_frame_len > 0)) flush_viewer(h);
        if (h->retry_ns && now_ns() >= h->retry_ns) {
            h->retry_ns = 0;
            start_capture(h);
        }
    }
}

static const char *usage =
    "usage: diakonos-frame --dir ABSOLUTE_RUNTIME_DIR [--output NAME]\n"
    "  The directory must exist, be owned by the current user, and be mode 0700.\n"
    "  SWAYSOCK must be set for SIZE commands. WAYLAND_DISPLAY selects the compositor.\n";

int main(int argc, char **argv) {
    struct helper h = {.dirfd = -1, .frame_fd = -1, .cap_fd = -1, .listen_fd = -1, .client_fd = -1,
                       .exit_code = EXIT_OK};
    const char *dir = NULL;
    const char *output = NULL;
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--dir") == 0 && i + 1 < argc) dir = argv[++i];
        else if (strcmp(argv[i], "--output") == 0 && i + 1 < argc) output = argv[++i];
        else { fputs(usage, stderr); return EXIT_SETUP; }
    }
    if (!dir || dir[0] != '/' || strlen(dir) >= DIR_PATH_MAX - 16) {
        fputs(usage, stderr);
        return EXIT_SETUP;
    }
    snprintf(h.dir, sizeof h.dir, "%s", dir);
    if (output && !valid_output_name(output)) {
        logf_("invalid output name");
        return EXIT_SETUP;
    }
    if (output) snprintf(h.want_output, sizeof h.want_output, "%s", output);

    umask(0077);
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_signal;
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);
    signal(SIGPIPE, SIG_IGN);
    prctl(PR_SET_PDEATHSIG, SIGTERM);
    h.parent_pid = getppid();

    const char *sway = getenv("SWAYSOCK");
    if (sway && sway[0] == '/' && strlen(sway) < sizeof h.sway_socket) snprintf(h.sway_socket, sizeof h.sway_socket, "%s", sway);

    if (!check_runtime_dir(dir, &h.dirfd)) {
        logf_("runtime directory must exist, be owned by this user, mode 0700, and not already locked");
        return EXIT_SETUP;
    }
    if (getrandom(&h.epoch, sizeof h.epoch, 0) != (ssize_t)sizeof h.epoch) h.epoch = (uint32_t)now_ns();

    if (!create_frame_file(&h)) {
        logf_("cannot create frame file: %s", strerror(errno));
        cleanup(&h);
        return EXIT_SETUP;
    }
    if (!create_listen_socket(&h)) {
        logf_("cannot create control socket: %s", strerror(errno));
        cleanup(&h);
        return EXIT_SETUP;
    }

    h.display = wl_display_connect(NULL);
    if (!h.display) {
        logf_("cannot connect to the Wayland compositor (WAYLAND_DISPLAY)");
        cleanup(&h);
        return EXIT_PROTOCOL;
    }
    h.registry = wl_display_get_registry(h.display);
    wl_registry_add_listener(h.registry, &registry_listener, &h);
    if (wl_display_roundtrip(h.display) < 0 || wl_display_roundtrip(h.display) < 0) {
        logf_("roundtrip failed");
        cleanup(&h);
        return EXIT_PROTOCOL;
    }
    if (!h.shm || !h.capture_mgr || !h.source_mgr) {
        logf_("compositor lacks wl_shm, ext_image_copy_capture_manager_v1 or ext_output_image_capture_source_manager_v1");
        cleanup(&h);
        return EXIT_PROTOCOL;
    }
    for (int i = 0; i < h.n_outputs; i++) {
        struct out_slot *s = &h.outputs[i];
        if (!h.chosen && (!output || (s->named && strcmp(s->name, output) == 0))) h.chosen = s;
    }
    if (!h.chosen) {
        logf_("output %s not found", output ? output : "(first)");
        cleanup(&h);
        return EXIT_PROTOCOL;
    }
    h.source = ext_output_image_capture_source_manager_v1_create_source(h.source_mgr, h.chosen->wl);
    h.session = ext_image_copy_capture_manager_v1_create_session(h.capture_mgr, h.source, 0);
    ext_image_copy_capture_session_v1_add_listener(h.session, &session_listener, &h);
    if (wl_display_roundtrip(h.display) < 0) {
        logf_("roundtrip failed");
        cleanup(&h);
        return EXIT_PROTOCOL;
    }
    if (h.compositor_error) {
        cleanup(&h);
        return EXIT_PROTOCOL;
    }
    update_state(&h);
    logf_("ready: output %s, %ux%u, epoch %u", h.chosen->named ? h.chosen->name : "?", h.cap_w, h.cap_h, h.epoch);

    run_loop(&h);
    if (h.exit_code == EXIT_OK) {
        queue_line(&h, "STATE stopped\n");
        flush_viewer(&h);
    }
    cleanup(&h);
    return h.exit_code;
}
