/*
 * Test client for diakonos-frame. Draws a solid 400x300 xdg toplevel (app_id
 * "diakonos-colour") with known colours. Test-only; not shipped.
 *
 * stdin commands (one per line):
 *   COLOUR RRGGBB   stop animating and paint this colour
 *   ANIM 0|1        1: repaint on every frame callback with a changing colour
 *   QUIT            exit
 * stdout: "READY" once the first buffer is attached.
 *
 * Built by build.sh with DKF_WITH_TEST_CLIENT=1.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <poll.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

#include <wayland-client.h>
#include "xdg-shell-client-protocol.h"

#define W 400
#define H 300
#define NBUF 2

struct buf {
    struct wl_buffer *wl;
    uint32_t *px;
    bool busy;
};

static struct wl_compositor *compositor;
static struct wl_shm *shm;
static struct xdg_wm_base *wm_base;
static struct wl_surface *surface;
static struct xdg_surface *xsurface;
static struct xdg_toplevel *toplevel;
static struct buf bufs[NBUF];
static bool configured;
static bool attached_once;
static bool anim;
static uint32_t colour = 0x00FF0000u;
static uint32_t tick;
static bool quit;

static void buf_release(void *data, struct wl_buffer *b) {
    (void)b;
    ((struct buf *)data)->busy = false;
}

static const struct wl_buffer_listener buf_listener = {.release = buf_release};

static void draw(uint32_t c);

static void frame_done(void *data, struct wl_callback *cb, uint32_t t) {
    (void)data; (void)t;
    wl_callback_destroy(cb);
    if (anim) {
        tick++;
        draw(0);
    }
}

static const struct wl_callback_listener frame_listener = {.done = frame_done};

static void draw(uint32_t c) {
    if (!configured) return;
    struct buf *b = NULL;
    for (int i = 0; i < NBUF; i++) {
        if (!bufs[i].busy) { b = &bufs[i]; break; }
    }
    if (!b) return;
    uint32_t value = c;
    if (anim) {
        uint32_t t = tick;
        value = ((t * 37u) & 0xFFu) << 16 | ((t * 91u) & 0xFFu) << 8 | ((t * 13u) & 0xFFu);
    }
    for (int i = 0; i < W * H; i++) b->px[i] = value;
    wl_surface_attach(surface, b->wl, 0, 0);
    wl_surface_damage_buffer(surface, 0, 0, W, H);
    if (anim) {
        struct wl_callback *cb = wl_surface_frame(surface);
        wl_callback_add_listener(cb, &frame_listener, NULL);
    }
    wl_surface_commit(surface);
    b->busy = true;
    attached_once = true;
    if (!anim) {
        /* nothing else to do: the compositor re-reads the surface on the next commit */
    }
}

static void xdg_ping(void *data, struct xdg_wm_base *wm, uint32_t serial) {
    (void)data;
    xdg_wm_base_pong(wm, serial);
}

static const struct xdg_wm_base_listener wm_listener = {.ping = xdg_ping};

static void xsurface_configure(void *data, struct xdg_surface *xs, uint32_t serial) {
    (void)data;
    xdg_surface_ack_configure(xs, serial);
    if (!configured) {
        configured = true;
        draw(colour);
        if (attached_once) {
            printf("READY\n");
            fflush(stdout);
        }
    }
}

static const struct xdg_surface_listener xsurface_listener = {.configure = xsurface_configure};

static void toplevel_configure(void *d, struct xdg_toplevel *t, int32_t w, int32_t h, struct wl_array *states) {
    (void)d; (void)t; (void)w; (void)h; (void)states;
}

static void toplevel_close(void *d, struct xdg_toplevel *t) {
    (void)d; (void)t;
    quit = true;
}

static void toplevel_bounds(void *d, struct xdg_toplevel *t, int32_t w, int32_t h) {
    (void)d; (void)t; (void)w; (void)h;
}

static void toplevel_caps(void *d, struct xdg_toplevel *t, struct wl_array *caps) {
    (void)d; (void)t; (void)caps;
}

static const struct xdg_toplevel_listener toplevel_listener = {
    .configure = toplevel_configure,
    .close = toplevel_close,
    .configure_bounds = toplevel_bounds,
    .wm_capabilities = toplevel_caps,
};

static void registry_global(void *d, struct wl_registry *reg, uint32_t name, const char *iface, uint32_t version) {
    (void)d;
    if (strcmp(iface, "wl_compositor") == 0) compositor = wl_registry_bind(reg, name, &wl_compositor_interface, version < 4 ? version : 4);
    else if (strcmp(iface, "wl_shm") == 0) shm = wl_registry_bind(reg, name, &wl_shm_interface, 1);
    else if (strcmp(iface, "xdg_wm_base") == 0) wm_base = wl_registry_bind(reg, name, &xdg_wm_base_interface, 1);
}

static const struct wl_registry_listener registry_listener = {.global = registry_global, .global_remove = NULL};

static bool make_buffers(void) {
    size_t bytes = (size_t)W * H * 4 * NBUF;
    int fd = memfd_create("dkf-colour", MFD_CLOEXEC);
    if (fd < 0 || ftruncate(fd, (off_t)bytes) < 0) return false;
    uint8_t *map = mmap(NULL, bytes, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (map == MAP_FAILED) return false;
    struct wl_shm_pool *pool = wl_shm_create_pool(shm, fd, (int32_t)bytes);
    for (int i = 0; i < NBUF; i++) {
        bufs[i].px = (uint32_t *)(map + (size_t)i * W * H * 4);
        bufs[i].wl = wl_shm_pool_create_buffer(pool, (int32_t)((size_t)i * W * H * 4), W, H, W * 4, WL_SHM_FORMAT_XRGB8888);
        wl_buffer_add_listener(bufs[i].wl, &buf_listener, &bufs[i]);
    }
    wl_shm_pool_destroy(pool);
    close(fd);
    return true;
}

static void handle_line(char *line) {
    if (strncmp(line, "COLOUR ", 7) == 0 && strlen(line) == 13) {
        colour = (uint32_t)strtoul(line + 7, NULL, 16) & 0xFFFFFFu;
        anim = false;
        draw(colour);
    } else if (strcmp(line, "ANIM 1") == 0) {
        anim = true;
        draw(colour);
    } else if (strcmp(line, "ANIM 0") == 0) {
        anim = false;
        draw(colour);
    } else if (strcmp(line, "QUIT") == 0) {
        quit = true;
    }
}

int main(void) {
    struct wl_display *display = wl_display_connect(NULL);
    if (!display) {
        fprintf(stderr, "colour-client: no display\n");
        return 1;
    }
    struct wl_registry *reg = wl_display_get_registry(display);
    wl_registry_add_listener(reg, &registry_listener, NULL);
    wl_display_roundtrip(display);
    if (!compositor || !shm || !wm_base) {
        fprintf(stderr, "colour-client: missing globals\n");
        return 1;
    }
    xdg_wm_base_add_listener(wm_base, &wm_listener, NULL);
    if (!make_buffers()) return 1;
    surface = wl_compositor_create_surface(compositor);
    xsurface = xdg_wm_base_get_xdg_surface(wm_base, surface);
    xdg_surface_add_listener(xsurface, &xsurface_listener, NULL);
    toplevel = xdg_surface_get_toplevel(xsurface);
    xdg_toplevel_add_listener(toplevel, &toplevel_listener, NULL);
    xdg_toplevel_set_app_id(toplevel, "diakonos-colour");
    xdg_toplevel_set_title(toplevel, "diakonos colour test");
    wl_surface_commit(surface);

    char line[128];
    size_t len = 0;
    while (!quit) {
        if (wl_display_flush(display) < 0 && errno != EAGAIN) break;
        if (wl_display_prepare_read(display) != 0) {
            wl_display_dispatch_pending(display);
            continue;
        }
        struct pollfd fds[2] = {{wl_display_get_fd(display), POLLIN, 0}, {0, POLLIN, 0}};
        int pr = poll(fds, 2, 100);
        if (pr < 0) {
            wl_display_cancel_read(display);
            if (errno == EINTR) continue;
            break;
        }
        if (fds[0].revents & POLLIN) wl_display_read_events(display);
        else wl_display_cancel_read(display);
        if (wl_display_dispatch_pending(display) < 0) break;
        if (fds[1].revents & (POLLIN | POLLHUP)) {
            ssize_t r = read(0, line + len, sizeof line - 1 - len);
            if (r <= 0) quit = true;
            else {
                len += (size_t)r;
                size_t start = 0;
                for (size_t i = 0; i < len; i++) {
                    if (line[i] != '\n') continue;
                    line[i] = '\0';
                    handle_line(line + start);
                    start = i + 1;
                }
                memmove(line, line + start, len - start);
                len -= start;
            }
        }
    }
    wl_display_flush(display);
    wl_display_disconnect(display);
    return 0;
}
