/*
 * diakonos-frame interface, protocol version 1.
 *
 * diakonos-frame is one long-lived process per browser session. It captures one
 * Wayland output with ext-image-copy-capture-v1 and publishes the latest complete
 * frame to a shared file. The IDE reads the file directly (no native code), and
 * uses a line-based control socket for notifications, acknowledgements and commands.
 *
 * Runtime directory: <dir>, given with --dir. It must be owned by the current user,
 * mode 0700, and must already exist. The helper holds an flock on it, so only one
 * helper runs per directory. Files the helper creates:
 *
 *   <dir>/frame.shm   mode 0600, 64-byte header followed by two slots (see below)
 *   <dir>/ctl.sock    mode 0600, SOCK_STREAM unix socket, one viewer at a time
 *
 * Both files are removed when the helper exits. The helper refuses any control peer
 * whose uid differs from its own (SO_PEERCRED).
 *
 * ---- Shared frame file ------------------------------------------------------
 *
 * All integers are little-endian (the helper refuses to build on big-endian hosts).
 *
 *   offset  size  name          meaning
 *        0     4  magic         0x52464B44, bytes "DKFR"
 *        4     4  version       1
 *        8     8  seq           seqlock counter: 2n while frame n is stable, odd while
 *                               the header is being changed. seq 0 means no frame yet.
 *       16     4  active        slot index (0 or 1) that holds the latest frame
 *       20     4  width         pixels
 *       24     4  height        pixels
 *       28     4  stride        bytes per row = width * 4 (rows are tightly packed)
 *       32     4  format        0x34325258, DRM XR24 (XRGB8888)
 *       36     4  generation    increments whenever width or height changes
 *       40     4  epoch         random per helper start; a change means a new helper
 *       44     4  state         DKF_STATE_* (not covered by seq; read it on its own)
 *       48     8  frame_ns      CLOCK_MONOTONIC nanoseconds when frame n was published
 *       56     4  slot_bytes    33177600 (DKF_SLOT_BYTES)
 *       60     4  header_bytes  64 (DKF_HEADER_BYTES)
 *
 * Slot i starts at offset 64 + i * 33177600. Only the active slot is stable; the
 * helper writes only the other slot. Maximum frame: 3840 x 2160.
 *
 * Pixel format, exactly: each pixel is 4 bytes. As a little-endian 32-bit integer
 * the value is 0x00RRGGBB, so the bytes in memory are B, G, R, X, where X (byte 3) is
 * padding and must be ignored. Pixel (x, y) is at slot + y * stride + 4 * x. Row 0 is
 * the top row; rows are NOT inverted. In Java, BufferedImage.TYPE_INT_RGB matches this
 * when the bytes are read as little-endian ints (ByteOrder.LITTLE_ENDIAN).
 *
 * Reader procedure (seqlock with double buffering):
 *   1. s1 = seq (acquire). If s1 is 0 there is no frame. If s1 is odd, retry.
 *   2. Read active, width, height, stride, generation, and the state word.
 *   3. Copy rows of the active slot: height rows of width * 4 bytes.
 *   4. Acquire fence, then s2 = seq. If s2 != s1, the copy may be torn: retry.
 *   5. n = s1 / 2 is the frame number. Send "ACK n" on the control socket once the
 *      copy is used. A reader that never acks stops the helper after two frames.
 *
 * Writer procedure (the helper, for reference):
 *   copy the new frame into the inactive slot; seq = 2n-1; release fence; write
 *   active, width, height, stride, generation, frame_ns; release fence; seq = 2n.
 *
 * ---- Control socket ----------------------------------------------------------
 *
 * Lines are ASCII and end with '\n'. A line longer than 127 bytes closes the connection.
 *
 * Viewer -> helper:
 *   WANT 0 | WANT 1      pause or resume capture. Capture needs WANT 1 and a connected
 *                        viewer. A new connection starts with WANT 0.
 *   ACK n                cumulative: frame n and all earlier frames are consumed.
 *                        n must be <= the last FRAME sent; otherwise ERR.
 *   SIZE w h scale       resize the output to w x h physical pixels with output scale
 *                        `scale` (decimal, 1.00 to 3.00, at most two decimals). The
 *                        size must be 800..3840 by 600..2160. The helper asks sway
 *                        with its IPC socket (SWAYSOCK). The new size is announced
 *                        with GEOM once the compositor delivers it.
 *   QUIT                 exit cleanly (status 0).
 *
 * Helper -> viewer:
 *   HELLO 1 <epoch> <pid>          sent on every connection
 *   STATE <name>                   running | paused | failed | compositor-lost |
 *                                  output-lost. Sent when the state changes.
 *   FRAME <n> <w> <h> <gen>        frame n is published in the slot named by `active`.
 *                                  Notifications are coalesced: only the latest is kept.
 *   GEOM <gen> <w> <h>             the published size changed.
 *   OK <command>                   a command was accepted (SIZE means sway accepted it).
 *   ERR <reason>                   a command was rejected. The connection stays open.
 *
 * Flow control: at most DKF_MAX_UNACKED frames may be published and unacknowledged.
 * A slow viewer therefore limits capture; there is no queue. Frames are published only
 * when the compositor reports damage, or for the first frame after a size change.
 *
 * Exit codes: 0 QUIT or SIGTERM; 1 usage or setup error; 2 compositor missing
 * requested output or protocol; 3 compositor lost; 4 output lost; 5 I/O error.
 */
#ifndef DIAKONOS_FRAME_H
#define DIAKONOS_FRAME_H

#include <stdint.h>

#define DKF_MAGIC 0x52464B44u
#define DKF_VERSION 1u
#define DKF_FORMAT_XRGB8888 0x34325258u
#define DKF_MAX_WIDTH 3840u
#define DKF_MAX_HEIGHT 2160u
#define DKF_MIN_SIZE_WIDTH 800u
#define DKF_MIN_SIZE_HEIGHT 600u
#define DKF_HEADER_BYTES 64u
#define DKF_SLOT_BYTES (DKF_MAX_WIDTH * DKF_MAX_HEIGHT * 4u)
#define DKF_FILE_BYTES (DKF_HEADER_BYTES + 2u * DKF_SLOT_BYTES)
#define DKF_MAX_UNACKED 2u
#define DKF_LINE_MAX 127u

enum dkf_state {
    DKF_STATE_STARTING = 0,
    DKF_STATE_RUNNING = 1,
    DKF_STATE_PAUSED = 2,
    DKF_STATE_FAILED = 3,
    DKF_STATE_COMPOSITOR_LOST = 4,
    DKF_STATE_OUTPUT_LOST = 5,
};

struct dkf_header {
    uint32_t magic;
    uint32_t version;
    uint64_t seq; /* accessed atomically: see the procedures above */
    uint32_t active;
    uint32_t width;
    uint32_t height;
    uint32_t stride;
    uint32_t format;
    uint32_t generation;
    uint32_t epoch;
    uint32_t state;
    uint64_t frame_ns;
    uint32_t slot_bytes;
    uint32_t header_bytes;
};

_Static_assert(sizeof(struct dkf_header) == DKF_HEADER_BYTES, "header layout");
_Static_assert(__builtin_offsetof(struct dkf_header, seq) == 8, "seq offset");
_Static_assert(__builtin_offsetof(struct dkf_header, state) == 44, "state offset");
_Static_assert(__builtin_offsetof(struct dkf_header, frame_ns) == 48, "frame_ns offset");
_Static_assert(DKF_SLOT_BYTES == 33177600u, "slot size");

#endif
