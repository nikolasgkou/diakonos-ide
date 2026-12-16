"""Frame capture of BrowserCapture and BrowserViewport, from production Java against a fake diakonos-frame.

The probe compiles the real classes with javac. The fake helper writes frame.shm in the order diakonos-frame.h
gives (inactive slot, odd seq, header, even seq) and speaks the control socket. Everything runs in temp
directories; the probe runs in its own JVM and is killed by the test runner when it ends.
"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SOURCES = [ROOT / 'src/modules/agents/src/org/diakonos/agents/browser/BrowserCapture.java',
           ROOT / 'src/modules/agents/src/org/diakonos/agents/browser/BrowserViewport.java']

PROBE = r'''
package org.diakonos.agents.browser;

import java.awt.image.BufferedImage;
import java.awt.image.DataBufferInt;
import java.io.BufferedReader;
import java.io.IOException;
import java.lang.invoke.VarHandle;
import java.net.StandardProtocolFamily;
import java.net.UnixDomainSocketAddress;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.IntBuffer;
import java.nio.MappedByteBuffer;
import java.nio.channels.Channels;
import java.nio.channels.FileChannel;
import java.nio.channels.ServerSocketChannel;
import java.nio.channels.SocketChannel;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardOpenOption;
import java.util.concurrent.BlockingQueue;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.function.BooleanSupplier;
import java.util.function.Consumer;

public final class BrowserCaptureProbe {
  private static final int SLOT = 3840 * 2160 * 4;
  private static final int HEADER = 64;
  private static final int FILE = HEADER + 2 * SLOT;
  private static Path root;
  private static int failures;

  /** A fake diakonos-frame: publishes frames into frame.shm and speaks the control socket. */
  static final class Helper implements AutoCloseable {
    final Path dir;
    final ServerSocketChannel server;
    final BlockingQueue<String> lines = new LinkedBlockingQueue<>();
    final AtomicInteger connections = new AtomicInteger();
    volatile SocketChannel link;
    volatile int epoch;
    MappedByteBuffer map;
    long seq;
    int active = 1;
    int pendingSlot;
    int pendingWidth;
    int pendingHeight;
    int pendingGeneration;

    Helper(Path dir, int epoch) throws IOException {
      this.dir = dir;
      server = ServerSocketChannel.open(StandardProtocolFamily.UNIX);
      server.bind(UnixDomainSocketAddress.of(dir.resolve("ctl.sock")));
      create(epoch);
      Thread acceptor = new Thread(this::accept, "fake-helper");
      acceptor.setDaemon(true);
      acceptor.start();
    }

    /** A new frame file, as a restarted helper makes one. Frame numbers count from 1 again. */
    void create(int newEpoch) throws IOException {
      epoch = newEpoch;
      Files.deleteIfExists(dir.resolve("frame.shm"));
      try (FileChannel file = FileChannel.open(dir.resolve("frame.shm"), StandardOpenOption.CREATE_NEW,
                                               StandardOpenOption.READ, StandardOpenOption.WRITE)) {
        map = file.map(FileChannel.MapMode.READ_WRITE, 0, FILE);
      }
      map.order(ByteOrder.LITTLE_ENDIAN);
      map.putInt(0, 0x52464B44);
      map.putInt(4, 1);
      map.putInt(32, 0x34325258);
      map.putInt(40, newEpoch);
      map.putInt(44, 1);
      map.putInt(56, SLOT);
      map.putInt(60, HEADER);
      map.putLong(8, 0);
      seq = 0;
      active = 1;
    }

    /** First half of a publish: pixels into the inactive slot, then the header under an odd seq. */
    void begin(int width, int height, int pixel, int generation) {
      int slot = 1 - active;
      IntBuffer pixels = map.slice(HEADER + slot * SLOT, SLOT).order(ByteOrder.LITTLE_ENDIAN).asIntBuffer();
      for (int i = 0; i < width * height; i++) pixels.put(i, pixel);
      map.putLong(8, 2 * (seq / 2 + 1) - 1);
      VarHandle.releaseFence();
      map.putInt(16, slot);
      map.putInt(20, width);
      map.putInt(24, height);
      map.putInt(28, width * 4);
      map.putInt(32, 0x34325258);
      map.putInt(36, generation);
      VarHandle.releaseFence();
      pendingSlot = slot;
      pendingWidth = width;
      pendingHeight = height;
      pendingGeneration = generation;
    }

    /** Second half of a publish: the seq becomes even and the frame is announced. Returns its frame number. */
    long finish() throws IOException {
      long n = seq / 2 + 1;
      VarHandle.releaseFence();
      map.putLong(8, 2 * n);
      seq = 2 * n;
      active = pendingSlot;
      send("FRAME " + n + " " + pendingWidth + " " + pendingHeight + " " + pendingGeneration);
      return n;
    }

    long publish(int width, int height, int pixel, int generation) throws IOException {
      begin(width, height, pixel, generation);
      return finish();
    }

    void send(String line) throws IOException {
      SocketChannel current = link;
      if (current != null) current.write(ByteBuffer.wrap((line + "\n").getBytes(StandardCharsets.US_ASCII)));
    }

    void drop() throws IOException {
      SocketChannel current = link;
      if (current != null) current.close();
    }

    /** The next line with this prefix; other lines are discarded. Null on timeout. */
    String take(String prefix, long millis) throws InterruptedException {
      long deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(millis);
      while (true) {
        long left = deadline - System.nanoTime();
        if (left <= 0) return null;
        String line = lines.poll(left, TimeUnit.NANOSECONDS);
        if (line == null) return null;
        if (line.startsWith(prefix)) return line;
      }
    }

    private void accept() {
      while (true) {
        try {
          SocketChannel client = server.accept();
          connections.incrementAndGet();
          client.write(ByteBuffer.wrap(("HELLO 1 " + epoch + " 1\n").getBytes(StandardCharsets.US_ASCII)));
          link = client;
          try (BufferedReader reader = new BufferedReader(Channels.newReader(client, StandardCharsets.US_ASCII))) {
            String line;
            while ((line = reader.readLine()) != null) lines.add(line);
          }
          catch (IOException dropped) {
            // the viewer went away or the connection was dropped
          }
          link = null;
          client.close();
        }
        catch (IOException closed) {
          return;  // the server socket is closed
        }
      }
    }

    @Override public void close() throws IOException {
      server.close();
      drop();
    }
  }

  /** Records each shown frame as {width, height, first pixel, 1 if every pixel is equal}. Recycles the image. */
  static final class Sink implements Consumer<BufferedImage> {
    final BlockingQueue<int[]> shown = new LinkedBlockingQueue<>();
    volatile BrowserCapture capture;

    @Override public void accept(BufferedImage image) {
      int[] data = ((DataBufferInt)image.getRaster().getDataBuffer()).getData();
      boolean uniform = true;
      for (int value : data) {
        if (value != data[0]) {
          uniform = false;
          break;
        }
      }
      shown.add(new int[]{image.getWidth(), image.getHeight(), data[0], uniform ? 1 : 0});
      if (capture != null) capture.recycle(image);
    }
  }

  interface Scenario {
    void run() throws Exception;
  }

  static void check(String name, boolean ok, String detail) {
    if (!ok) failures++;
    System.out.println((ok ? "ok " : "fail ") + name + (ok ? "" : " " + detail));
  }

  static void run(String name, Scenario scenario) {
    try {
      scenario.run();
    }
    catch (Exception | Error error) {
      failures++;
      System.out.println("fail " + name + " " + error);
    }
  }

  static boolean waitUntil(BooleanSupplier condition, long millis) throws InterruptedException {
    long deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(millis);
    while (!condition.getAsBoolean()) {
      if (System.nanoTime() >= deadline) return false;
      Thread.sleep(10);
    }
    return true;
  }

  static Path directory(String name) throws IOException {
    return Files.createDirectories(root.resolve(name));
  }

  static BrowserCapture capture(Path dir, Sink sink) {
    BrowserCapture capture = new BrowserCapture(dir, () -> true, sink);
    sink.capture = capture;
    return capture;
  }

  static boolean is(int[] item, int width, int height, int pixel) {
    return item != null && item[0] == width && item[1] == height && item[2] == pixel && item[3] == 1;
  }

  static String show(int[] item) {
    return item == null ? "nothing shown" : "shown " + item[0] + "x" + item[1] + " " + Integer.toHexString(item[2])
      + " uniform=" + item[3];
  }

  static void wantFollowsShowing() throws Exception {
    Path dir = directory("want");
    try (Helper helper = new Helper(dir, 11)) {
      Sink sink = new Sink();
      BrowserCapture capture = capture(dir, sink);
      try {
        Thread.sleep(300);
        check("no_connection_while_hidden", helper.connections.get() == 0, "connections=" + helper.connections.get());
        capture.setWanted(true);
        check("want_1_on_show", "WANT 1".equals(helper.take("WANT ", 3000)), "no WANT 1");
        capture.setWanted(false);
        check("want_0_on_hide", "WANT 0".equals(helper.take("WANT ", 3000)), "no WANT 0");
      }
      finally {
        capture.close();
      }
    }
  }

  static void frameThenAck() throws Exception {
    Path dir = directory("ack");
    try (Helper helper = new Helper(dir, 7)) {
      Sink sink = new Sink();
      BrowserCapture capture = capture(dir, sink);
      try {
        capture.setWanted(true);
        check("want_on_connect", "WANT 1".equals(helper.take("WANT ", 3000)), "no WANT 1");
        helper.publish(4, 3, 0x112233, 1);
        int[] item = sink.shown.poll(3, TimeUnit.SECONDS);
        check("frame_delivered", is(item, 4, 3, 0x112233), show(item));
        String ack = helper.take("ACK ", 3000);
        check("acked_after_copy", "ACK 1".equals(ack) && capture.copiedFrame() >= 1,
              "ack=" + ack + " copied=" + capture.copiedFrame());
      }
      finally {
        capture.close();
      }
    }
  }

  static void oddSequence() throws Exception {
    Path dir = directory("odd");
    try (Helper helper = new Helper(dir, 12)) {
      Sink sink = new Sink();
      BrowserCapture capture = capture(dir, sink);
      try {
        capture.setWanted(true);
        helper.take("WANT 1", 3000);
        helper.begin(4, 3, 0xABCDEF, 2);
        helper.send("FRAME 1 4 3 2");  // announced while the header is still changing
        int[] early = sink.shown.poll(400, TimeUnit.MILLISECONDS);
        check("odd_seq_not_delivered_or_acked", early == null && helper.take("ACK ", 300) == null, show(early));
        helper.finish();
        int[] item = sink.shown.poll(3, TimeUnit.SECONDS);
        check("odd_seq_delivered_when_complete", is(item, 4, 3, 0xABCDEF), show(item));
        check("odd_seq_acked_after_copy", "ACK 1".equals(helper.take("ACK ", 3000)), "no ACK 1");
      }
      finally {
        capture.close();
      }
    }
  }

  static void badHeader() throws Exception {
    Path dir = directory("bad");
    try (Helper helper = new Helper(dir, 13)) {
      Sink sink = new Sink();
      BrowserCapture capture = capture(dir, sink);
      try {
        capture.setWanted(true);
        helper.take("WANT 1", 3000);
        helper.publish(0, 3, 0x1, 1);  // width 0 is out of range
        check("reconnects_after_bad_header", waitUntil(() -> helper.connections.get() >= 2, 4000),
              "connections=" + helper.connections.get());
        check("bad_frame_not_delivered", sink.shown.poll(300, TimeUnit.MILLISECONDS) == null, "a frame was shown");
        check("wanted_again_after_reconnect", "WANT 1".equals(helper.take("WANT ", 3000)), "no WANT 1");
        helper.publish(2, 2, 0x445566, 2);
        int[] item = sink.shown.poll(3, TimeUnit.SECONDS);
        check("frame_after_reconnect", is(item, 2, 2, 0x445566), show(item));
      }
      finally {
        capture.close();
      }
    }
  }

  static void helperRestart() throws Exception {
    Path dir = directory("restart");
    try (Helper helper = new Helper(dir, 21)) {
      Sink sink = new Sink();
      BrowserCapture capture = capture(dir, sink);
      try {
        capture.setWanted(true);
        helper.take("WANT 1", 3000);
        helper.publish(2, 2, 0x111111, 1);
        int[] first = sink.shown.poll(3, TimeUnit.SECONDS);
        check("first_helper_frame_shown", is(first, 2, 2, 0x111111), show(first));
        helper.take("ACK ", 3000);
        helper.drop();
        helper.create(22);
        check("reconnects_after_restart", waitUntil(() -> helper.connections.get() >= 2, 4000),
              "connections=" + helper.connections.get());
        check("wanted_after_restart", "WANT 1".equals(helper.take("WANT ", 3000)), "no WANT 1");
        helper.publish(5, 2, 0x222222, 1);  // the same seq as the last frame of the old helper
        int[] second = sink.shown.poll(3, TimeUnit.SECONDS);
        check("new_helper_frame_shown", is(second, 5, 2, 0x222222), show(second));
      }
      finally {
        capture.close();
      }
    }
  }

  static long acknowledged(Helper helper, BrowserCapture capture) throws InterruptedException {
    String ack = helper.take("ACK ", 5000);
    if (ack == null) throw new IllegalStateException("no ACK");
    long n = Long.parseLong(ack.substring(4));
    if (capture.copiedFrame() < n) throw new IllegalStateException("ACK " + n + " before its copy");
    return n;
  }

  static void stress() throws Exception {
    Path dir = directory("stress");
    try (Helper helper = new Helper(dir, 31)) {
      Sink sink = new Sink();
      BrowserCapture capture = capture(dir, sink);
      try {
        capture.setWanted(true);
        helper.take("WANT 1", 3000);
        int[][] sizes = {{4, 3}, {7, 5}, {2, 9}, {1, 1}, {640, 480}, {33, 17}};
        long published = 0;
        long acked = 0;
        int last = 0;
        int lastWidth = 0;
        int lastHeight = 0;
        for (int i = 0; i < 300; i++) {
          while (published - acked >= 2) acked = acknowledged(helper, capture);
          int[] size = sizes[i % sizes.length];
          last = (size[0] << 20) | (size[1] << 8) | (i & 0xFF);
          lastWidth = size[0];
          lastHeight = size[1];
          published = helper.publish(size[0], size[1], last, i + 1);
        }
        while (acked < published) acked = acknowledged(helper, capture);
        check("stress_acks_after_copy", acked == published, "acked=" + acked + " published=" + published);
        int delivered = 0;
        int bad = 0;
        int[] final_ = null;
        int[] item;
        while ((item = sink.shown.poll(1, TimeUnit.SECONDS)) != null) {
          delivered++;
          final_ = item;
          int value = item[2];
          if (item[3] != 1 || (value >> 20) != item[0] || ((value >> 8) & 0x1FF) != item[1]) bad++;
        }
        check("stress_frames_consistent", bad == 0 && delivered >= 50, "bad=" + bad + " delivered=" + delivered);
        check("stress_last_frame_shown", is(final_, lastWidth, lastHeight, last), show(final_));
      }
      finally {
        capture.close();
      }
    }
  }

  static void resizeOnce() throws Exception {
    Path dir = directory("resize");
    try (Helper helper = new Helper(dir, 41)) {
      BrowserViewport viewport = new BrowserViewport(null, dir, () -> true);
      try {
        viewport.setSize(1000, 700);
        viewport.setWanted(true);
        check("resize_sent_once_at_viewer_size", "SIZE 1000 700 1.00".equals(helper.take("SIZE ", 2000)),
              "no SIZE 1000 700 1.00");
        check("resize_not_repeated", helper.take("SIZE ", 600) == null, "a second SIZE arrived");
      }
      finally {
        viewport.close();
      }
    }
  }

  static void framePoints() {
    int[] centre = BrowserViewport.framePoint(800, 600, 1600, 1000, 400, 300, false);
    check("frame_point_centre", centre != null && centre[0] == 800 && centre[1] == 500,
          centre == null ? "null" : centre[0] + "," + centre[1]);
    check("frame_point_outside", BrowserViewport.framePoint(800, 600, 1600, 1000, 400, 20, false) == null,
          "inside the letterbox");
    int[] clamped = BrowserViewport.framePoint(800, 600, 1600, 1000, 400, 20, true);
    check("frame_point_clamped", clamped != null && clamped[0] == 800 && clamped[1] == 0,
          clamped == null ? "null" : clamped[0] + "," + clamped[1]);
    int[] scaled = BrowserViewport.framePoint(800, 600, 1000, 1000, 400, 300, false);
    check("frame_point_scaled_after_resize", scaled != null && scaled[0] == 500 && scaled[1] == 500,
          scaled == null ? "null" : scaled[0] + "," + scaled[1]);
    check("frame_point_empty", BrowserViewport.framePoint(0, 600, 1600, 1000, 1, 1, true) == null
          && BrowserViewport.framePoint(800, 600, 0, 0, 1, 1, true) == null, "expected null");
  }

  public static void main(String[] args) throws Exception {
    root = Path.of(args[0]);
    run("frame_point", BrowserCaptureProbe::framePoints);
    run("want", BrowserCaptureProbe::wantFollowsShowing);
    run("ack", BrowserCaptureProbe::frameThenAck);
    run("odd", BrowserCaptureProbe::oddSequence);
    run("bad_header", BrowserCaptureProbe::badHeader);
    run("restart", BrowserCaptureProbe::helperRestart);
    run("stress", BrowserCaptureProbe::stress);
    run("resize", BrowserCaptureProbe::resizeOnce);
    System.out.println(failures == 0 ? "done" : "failed " + failures);
    System.exit(failures == 0 ? 0 : 1);
  }
}
'''


class BrowserCaptureTest(unittest.TestCase):
    """Runs the probe once; each named check is its own test so a failure names what broke."""

    EXPECTED = ['want_1_on_show', 'want_0_on_hide', 'no_connection_while_hidden', 'want_on_connect',
                'frame_delivered', 'acked_after_copy', 'odd_seq_not_delivered_or_acked',
                'odd_seq_delivered_when_complete', 'odd_seq_acked_after_copy', 'reconnects_after_bad_header',
                'bad_frame_not_delivered', 'wanted_again_after_reconnect', 'frame_after_reconnect',
                'first_helper_frame_shown', 'reconnects_after_restart', 'wanted_after_restart',
                'new_helper_frame_shown', 'stress_acks_after_copy', 'stress_frames_consistent',
                'stress_last_frame_shown', 'resize_sent_once_at_viewer_size', 'resize_not_repeated',
                'frame_point_centre', 'frame_point_outside', 'frame_point_clamped',
                'frame_point_scaled_after_resize', 'frame_point_empty']

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.classes = Path(cls.temp.name) / 'classes'
        cls.classes.mkdir()
        probe_dir = Path(cls.temp.name) / 'src/org/diakonos/agents/browser'
        probe_dir.mkdir(parents=True)
        (probe_dir / 'BrowserCaptureProbe.java').write_text(PROBE)
        subprocess.run(['javac', '-d', str(cls.classes), *map(str, SOURCES),
                        str(probe_dir / 'BrowserCaptureProbe.java')], check=True, capture_output=True)
        cls.output = None

    @classmethod
    def probe(cls):
        if cls.output is None:
            work = Path(cls.temp.name) / 'work'
            shutil.rmtree(work, ignore_errors=True)
            work.mkdir()
            result = subprocess.run(['java', '-cp', str(cls.classes), 'org.diakonos.agents.browser.BrowserCaptureProbe',
                                     str(work)], capture_output=True, text=True, timeout=300)
            cls.output = result.stdout + result.stderr
            cls.returncode = result.returncode
        return cls.output

    def check(self, name):
        output = self.probe()
        lines = output.splitlines()
        self.assertIn('ok ' + name, lines, output)

    def test_probe_completes(self):
        output = self.probe()
        self.assertEqual(self.returncode, 0, output)
        self.assertIn('done', output.splitlines(), output)
        self.assertNotIn('fail', [line.split(' ')[0] for line in output.splitlines()], output)

    def test_wanted_follows_showing(self):
        for name in ('no_connection_while_hidden', 'want_1_on_show', 'want_0_on_hide'):
            with self.subTest(name=name):
                self.check(name)

    def test_frame_is_copied_then_acknowledged(self):
        for name in ('want_on_connect', 'frame_delivered', 'acked_after_copy'):
            with self.subTest(name=name):
                self.check(name)

    def test_odd_sequence_waits_for_the_complete_frame(self):
        for name in ('odd_seq_not_delivered_or_acked', 'odd_seq_delivered_when_complete', 'odd_seq_acked_after_copy'):
            with self.subTest(name=name):
                self.check(name)

    def test_bad_header_drops_the_connection_and_reconnects(self):
        for name in ('reconnects_after_bad_header', 'bad_frame_not_delivered', 'wanted_again_after_reconnect',
                     'frame_after_reconnect'):
            with self.subTest(name=name):
                self.check(name)

    def test_helper_restart_reconnects_and_remaps(self):
        for name in ('first_helper_frame_shown', 'reconnects_after_restart', 'wanted_after_restart',
                     'new_helper_frame_shown'):
            with self.subTest(name=name):
                self.check(name)

    def test_writes_never_tear_under_flow_control(self):
        for name in ('stress_acks_after_copy', 'stress_frames_consistent', 'stress_last_frame_shown'):
            with self.subTest(name=name):
                self.check(name)

    def test_resize_is_sent_once_at_the_viewer_size(self):
        for name in ('resize_sent_once_at_viewer_size', 'resize_not_repeated'):
            with self.subTest(name=name):
                self.check(name)

    def test_pointer_maps_to_frame_pixels_through_resizes(self):
        for name in ('frame_point_centre', 'frame_point_outside', 'frame_point_clamped',
                     'frame_point_scaled_after_resize', 'frame_point_empty'):
            with self.subTest(name=name):
                self.check(name)


if __name__ == '__main__':
    unittest.main()
