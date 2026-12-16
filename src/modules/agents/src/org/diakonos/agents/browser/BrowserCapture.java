package org.diakonos.agents.browser;

import java.awt.image.BufferedImage;
import java.awt.image.DataBufferInt;
import java.io.IOException;
import java.lang.invoke.MethodHandles;
import java.lang.invoke.VarHandle;
import java.net.StandardProtocolFamily;
import java.net.UnixDomainSocketAddress;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.IntBuffer;
import java.nio.MappedByteBuffer;
import java.nio.channels.FileChannel;
import java.nio.channels.SocketChannel;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.nio.file.StandardOpenOption;
import java.util.ArrayDeque;
import java.util.HashMap;
import java.util.Map;
import java.util.concurrent.ConcurrentLinkedQueue;
import java.util.concurrent.Executors;
import java.util.concurrent.RejectedExecutionException;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicReference;
import java.util.function.BooleanSupplier;
import java.util.function.Consumer;
import javax.swing.SwingUtilities;

/**
 * Reads the frames diakonos-frame publishes for one private browser (interface in diakonos-frame.h).
 *
 * <p>One daemon thread follows the control socket and copies frames with the seqlock procedure from the header.
 * Copies go into a small pool of images that lives as long as the session; a copy is acknowledged only after it is
 * complete. Frames reach the sink on the event thread. The control socket is written from a second daemon thread,
 * so no socket write runs on the event thread. The helper accepts one viewer at a time, so a viewer connects only
 * while its editor is showing.
 */
final class BrowserCapture implements AutoCloseable {
  /** Directory under the browser's runtime directory that holds frame.shm and ctl.sock. */
  static final String DIRECTORY = "frame";
  static final int MIN_WIDTH = 800;
  static final int MIN_HEIGHT = 600;
  static final int MAX_WIDTH = 3840;
  static final int MAX_HEIGHT = 2160;

  private static final int MAGIC = 0x52464B44;
  private static final int VERSION = 1;
  private static final int FORMAT = 0x34325258;
  private static final int HEADER = 64;
  private static final int SLOT = MAX_WIDTH * MAX_HEIGHT * 4;
  private static final int FILE = HEADER + 2 * SLOT;
  private static final int SEQ = 8;
  private static final int ACTIVE = 16;
  private static final int WIDTH = 20;
  private static final int HEIGHT = 24;
  private static final int STRIDE = 28;
  private static final int FORMAT_AT = 32;
  private static final int MAX_LINE = 127;
  private static final int MAX_ATTEMPTS = 64;
  private static final long RETRY_MILLIS = 500;
  private static final VarHandle LONGS = MethodHandles.byteBufferViewVarHandle(long[].class, ByteOrder.LITTLE_ENDIAN);
  private static final VarHandle INTS = MethodHandles.byteBufferViewVarHandle(int[].class, ByteOrder.LITTLE_ENDIAN);
  // Visible editors per session directory. A viewer asks for a resize only when it is the only one.
  private static final Map<Path, Integer> SHOWING = new HashMap<>();

  static synchronized int showing(Path directory) {
    return SHOWING.getOrDefault(directory, 0);
  }

  private static synchronized void count(Path directory, int delta) {
    int total = SHOWING.getOrDefault(directory, 0) + delta;
    if (total == 0) SHOWING.remove(directory);
    else SHOWING.put(directory, total);
  }

  private final Path directory;
  private final BooleanSupplier allowed;
  private final Consumer<BufferedImage> sink;
  private final Object lock = new Object();
  private final ScheduledExecutorService control =
    Executors.newSingleThreadScheduledExecutor(task -> daemon("browser-frame-control", task));
  private final Thread reader = daemon("browser-frame", this::run);
  private final ConcurrentLinkedQueue<BufferedImage> returned = new ConcurrentLinkedQueue<>();
  private final AtomicReference<BufferedImage> pending = new AtomicReference<>();  // newest image not yet shown
  private boolean wanted;                  // guarded by lock: the editor is showing
  private boolean closed;                  // guarded by lock
  private volatile SocketChannel channel;  // the connection while one is open
  private volatile boolean effective;      // WANT 1 is in force: the viewer is showing and allowed
  private volatile long copiedFrame = -1; // frame number in the last copy, for tests of the ACK order
  private boolean sentWant;                // control thread only
  private String size;                     // control thread only: the last size asked for, repeated on a new connection
  // Reader thread only.
  private MappedByteBuffer mapping;
  private IntBuffer[] slots;
  private final ArrayDeque<BufferedImage> free = new ArrayDeque<>();
  private BufferedImage lastImage;
  private long copiedSeq = -1;
  private long shownSeq = -1;

  /** The sink receives every complete frame on the event thread; the image stays valid until it is recycled. */
  BrowserCapture(Path directory, BooleanSupplier allowed, Consumer<BufferedImage> sink) {
    this.directory = directory;
    this.allowed = allowed;
    this.sink = sink;
    control.scheduleWithFixedDelay(this::syncWant, 1, 1, TimeUnit.SECONDS);  // re-checks ownership
    reader.start();
  }

  private static Thread daemon(String name, Runnable task) {
    Thread thread = new Thread(task, name);
    thread.setDaemon(true);
    return thread;
  }

  /** Called on the event thread when the editor is shown or hidden. */
  void setWanted(boolean want) {
    synchronized (lock) {
      if (closed || wanted == want) return;
      wanted = want;
      lock.notifyAll();
    }
    count(directory, want ? 1 : -1);
    submit(this::syncWant);
  }

  /** Sends SIZE on the control thread. The helper answers with GEOM once the compositor has resized. */
  void resize(int width, int height, String scale) {
    submit(() -> {
      size = "SIZE " + width + " " + height + " " + scale;
      sendSize();
    });
  }

  private void sendSize() {
    SocketChannel link = channel;
    if (link == null || size == null || showing(directory) != 1) return;
    try {
      send(link, size);
    }
    catch (IOException ignored) {
      // the reader sees the same failure and reconnects
    }
  }

  /** Gives a replaced image back. Called on the event thread once the image is no longer shown. */
  void recycle(BufferedImage image) {
    if (image.getType() == BufferedImage.TYPE_INT_RGB) returned.add(image);
  }

  long copiedFrame() {
    return copiedFrame;
  }

  private void submit(Runnable task) {
    try {
      control.execute(task);
    }
    catch (RejectedExecutionException ignored) {
      // closed
    }
  }

  private boolean isClosed() {
    synchronized (lock) {
      return closed;
    }
  }

  private void syncWant() {
    boolean want;
    synchronized (lock) {
      want = wanted && !closed;
    }
    want = want && allowed.getAsBoolean();
    effective = want;
    SocketChannel link = channel;
    if (link != null && want != sentWant) {
      try {
        send(link, want ? "WANT 1" : "WANT 0");
        sentWant = want;
      }
      catch (IOException ignored) {
        // the reader sees the same failure and reconnects
      }
    }
  }

  private synchronized void send(SocketChannel link, String line) throws IOException {
    ByteBuffer out = ByteBuffer.wrap((line + "\n").getBytes(StandardCharsets.US_ASCII));
    while (out.hasRemaining()) link.write(out);
  }

  private void run() {
    while (true) {
      try {
        synchronized (lock) {
          while (!closed && !wanted) lock.wait();
          if (closed) return;
        }
        connectAndRead();
      }
      catch (InterruptedException interrupted) {
        Thread.currentThread().interrupt();
        return;
      }
      catch (IOException | RuntimeException failure) {
        // A dropped helper, a replaced connection or a bad header: connect again below.
      }
      if (isClosed()) return;
      try {
        Thread.sleep(RETRY_MILLIS);
      }
      catch (InterruptedException interrupted) {
        Thread.currentThread().interrupt();
        return;
      }
    }
  }

  private void connectAndRead() throws IOException {
    SocketChannel link = SocketChannel.open(StandardProtocolFamily.UNIX);
    try {
      link.connect(UnixDomainSocketAddress.of(directory.resolve("ctl.sock")));
      submit(() -> {  // on the control thread, so no WANT is sent twice for one connection
        channel = link;
        sentWant = false;  // a new connection starts with WANT 0
        syncWant();
        if (effective) sendSize();
      });
      readLines(link);
    }
    finally {
      channel = null;
      effective = false;
      link.close();
    }
  }

  private void readLines(SocketChannel link) throws IOException {
    ByteBuffer in = ByteBuffer.allocate(256);
    StringBuilder line = new StringBuilder();
    while (true) {
      in.clear();
      if (link.read(in) < 0) return;
      in.flip();
      while (in.hasRemaining()) {
        byte b = in.get();
        if (b != '\n') {
          if (line.length() >= MAX_LINE) throw new IOException("control line too long");
          line.append((char)b);
          continue;
        }
        handle(link, line.toString());
        line.setLength(0);
      }
    }
  }

  private void handle(SocketChannel link, String line) throws IOException {
    if (line.startsWith("HELLO ")) {
      map();
    }
    else if (line.startsWith("FRAME ")) {
      String[] parts = line.split(" ");
      long number = Long.parseLong(parts[1]);
      if (number < 0) throw new IOException("negative frame number");
      frame(link, number);
    }
  }

  private void map() throws IOException {
    mapping = null;
    try (FileChannel file = FileChannel.open(directory.resolve("frame.shm"), StandardOpenOption.READ)) {
      if (file.size() < FILE) throw new IOException("frame file is too small");
      MappedByteBuffer map = file.map(FileChannel.MapMode.READ_ONLY, 0, FILE);
      map.order(ByteOrder.LITTLE_ENDIAN);
      if (map.getInt(0) != MAGIC || map.getInt(4) != VERSION || map.getInt(56) != SLOT || map.getInt(60) != HEADER) {
        throw new IOException("frame file has another layout");
      }
      slots = new IntBuffer[]{
        map.slice(HEADER, SLOT).order(ByteOrder.LITTLE_ENDIAN).asIntBuffer(),
        map.slice(HEADER + SLOT, SLOT).order(ByteOrder.LITTLE_ENDIAN).asIntBuffer()};
      mapping = map;
      copiedSeq = -1;  // a new helper counts from 1 again, so an old seq must not match its frames
      shownSeq = -1;
    }
  }

  private void frame(SocketChannel link, long number) throws IOException {
    if (mapping == null) throw new IOException("frame notification before the frame file");
    if (effective) {
      long seq = latest();
      if (seq < 0) return;  // the helper is already publishing another frame: its notification retries
      if (seq != shownSeq) {
        shownSeq = seq;
        // While the event thread is busy only the newest image waits for it, so a frozen IDE does not collect frames.
        BufferedImage skipped = pending.getAndSet(lastImage);
        if (skipped != null) recycle(skipped);
        else SwingUtilities.invokeLater(this::show);
      }
    }
    // Frames that arrive while the viewer is not showing are acknowledged without a copy, so capture keeps flowing.
    send(link, "ACK " + number);
  }

  private void show() {
    BufferedImage image = pending.getAndSet(null);
    if (image != null && !isClosed()) sink.accept(image);
  }

  /**
   * Copies the newest complete frame into an image of its own, unless lastImage already holds it.
   * Returns its seqlock value (2n), or -1 when no complete frame could be read.
   */
  private long latest() throws IOException {
    BufferedImage target = null;
    try {
      for (int attempt = 0; attempt < MAX_ATTEMPTS; attempt++) {
        long before = (long)LONGS.getAcquire(mapping, SEQ);
        if (before == 0) return -1;
        if ((before & 1) != 0) {
          Thread.onSpinWait();
          continue;
        }
        if (before == copiedSeq) return before;
        int active = (int)INTS.getOpaque(mapping, ACTIVE);
        int width = (int)INTS.getOpaque(mapping, WIDTH);
        int height = (int)INTS.getOpaque(mapping, HEIGHT);
        int stride = (int)INTS.getOpaque(mapping, STRIDE);
        int format = (int)INTS.getOpaque(mapping, FORMAT_AT);
        VarHandle.acquireFence();
        if ((long)LONGS.getOpaque(mapping, SEQ) != before) continue;
        if (!sane(active, width, height, stride, format)) throw new IOException("frame header is out of range");
        if (target == null || target.getWidth() != width || target.getHeight() != height) {
          release(target);
          target = acquire(width, height);
        }
        int[] pixels = ((DataBufferInt)target.getRaster().getDataBuffer()).getData();
        slots[active].get(0, pixels, 0, width * height);
        VarHandle.acquireFence();
        if ((long)LONGS.getOpaque(mapping, SEQ) != before) continue;
        lastImage = target;
        target = null;
        copiedSeq = before;
        copiedFrame = before / 2;
        return before;
      }
      return -1;
    }
    finally {
      release(target);
    }
  }

  private static boolean sane(int active, int width, int height, int stride, int format) {
    return (active == 0 || active == 1) && width >= 1 && width <= MAX_WIDTH && height >= 1 && height <= MAX_HEIGHT
      && stride == width * 4 && format == FORMAT;
  }

  private BufferedImage acquire(int width, int height) {
    BufferedImage image;
    while ((image = returned.poll()) != null) release(image);
    free.removeIf(old -> old.getWidth() != width || old.getHeight() != height);
    image = free.poll();
    return image != null ? image : new BufferedImage(width, height, BufferedImage.TYPE_INT_RGB);
  }

  private void release(BufferedImage image) {
    if (image != null && image.getType() == BufferedImage.TYPE_INT_RGB) free.push(image);
  }

  @Override public void close() {
    boolean was;
    synchronized (lock) {
      if (closed) return;
      closed = true;
      was = wanted;
      wanted = false;
      lock.notifyAll();
    }
    if (was) count(directory, -1);
    control.shutdownNow();
    SocketChannel link = channel;
    if (link != null) {
      try {
        link.close();
      }
      catch (IOException ignored) {
        // closing
      }
    }
  }
}
