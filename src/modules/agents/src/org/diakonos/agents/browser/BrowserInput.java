package org.diakonos.agents.browser;

import java.awt.Toolkit;
import java.awt.datatransfer.DataFlavor;
import java.awt.datatransfer.StringSelection;
import java.awt.datatransfer.UnsupportedFlavorException;
import java.awt.event.KeyEvent;
import java.awt.event.MouseEvent;
import java.awt.event.MouseWheelEvent;
import java.io.IOException;
import java.net.StandardProtocolFamily;
import java.net.UnixDomainSocketAddress;
import java.nio.ByteBuffer;
import java.nio.channels.SocketChannel;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.text.Normalizer;
import java.util.ArrayDeque;
import java.util.Arrays;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.ScheduledFuture;
import java.util.concurrent.TimeUnit;
import java.util.UUID;
import java.util.function.Consumer;
import java.util.function.Supplier;

/**
 * Sends keyboard and pointer input to the private browser's input helper over one Unix socket.
 *
 * <p>Messages go out in the order they were made, one at a time, and each waits for its reply. A move is
 * replaced only while it is the newest queued message. Events arrive on the event dispatch thread; only the
 * writer thread touches the socket.
 */
final class BrowserInput implements BrowserViewport.Input, AutoCloseable {
  private static final System.Logger LOG = System.getLogger(BrowserInput.class.getName());
  private static final int REPLY_SECONDS = 5;
  private static final int MAX_WHEEL = 12;
  private static final int MAX_TEXT = 16_384;
  private static final int MAX_COPY = 1 << 20;  // bytes of copied text that reach the desktop clipboard
  private static final int COPY_MILLIS = 600;   // how long to wait for the page to take the clipboard after a copy key
  private static final String RELEASE_ALL = "{\"src\": \"user\", \"op\": \"release_all\"}";
  // Greek letters in the order of the Latin keys they share on the Greek layout, then the Greek question mark.
  private static final String GREEK = "ςερτυθιοπασδ"
    + "φγηξκλζχψωβνμ;";
  private static final String LATIN = "wertyuiopasdfghjklzxcvbnmq";

  private static final class Item {
    final boolean move;
    final Runnable task;
    String line;

    Item(String line, boolean move, Runnable task) {
      this.line = line;
      this.move = move;
      this.task = task;
    }
  }

  private final Supplier<String> display;
  private final Supplier<Path> socket;
  private final Consumer<String> copyOut;
  private final Object lock = new Object();
  private final ArrayDeque<Item> queue = new ArrayDeque<>();  // guarded by lock
  private boolean closed;                                     // guarded by lock
  // Keys this client pressed and has not released, by key code (-1 when there is none). Event thread only,
  // except disconnect, which clears it because the helper has released them.
  private final Map<Integer, String> pressed = new ConcurrentHashMap<>();
  private final ScheduledExecutorService watchdog =
    Executors.newSingleThreadScheduledExecutor(task -> daemon("browser-input-watchdog", task));
  private final Thread writer = daemon("browser-input", this::run);
  private final ByteBuffer inbound = ByteBuffer.allocate(4096).limit(0);  // writer thread
  private SocketChannel channel;                                          // writer thread
  private Process selection;                                              // writer thread
  private boolean warned;                                                 // writer thread
  private byte[] copyMarker;                                              // writer thread
  private byte[] copyPrevious;                                            // writer thread

  BrowserInput(Supplier<String> display, Supplier<Path> socket) {
    this(display, socket, BrowserInput::setDesktopClipboard);
  }

  /** copyOut receives text the page copied after a copy key; it is called on the writer thread. */
  BrowserInput(Supplier<String> display, Supplier<Path> socket, Consumer<String> copyOut) {
    this.display = display;
    this.socket = socket;
    this.copyOut = copyOut;
    writer.start();
  }

  private static Thread daemon(String name, Runnable task) {
    Thread thread = new Thread(task, name);
    thread.setDaemon(true);
    return thread;
  }

  @Override public void pointer(MouseEvent event, int x, int y) {
    if (event instanceof MouseWheelEvent wheel) {
      int rotation = wheel.getWheelRotation();
      if (rotation == 0) return;
      move(x, y);
      enqueue("{\"src\": \"user\", \"op\": \"wheel\", \"n\": " + (rotation < 0 ? 4 : 5)
              + ", \"count\": " + Math.min(MAX_WHEEL, Math.abs(rotation)) + "}", false);
      return;
    }
    switch (event.getID()) {
      case MouseEvent.MOUSE_MOVED, MouseEvent.MOUSE_DRAGGED -> move(x, y);
      case MouseEvent.MOUSE_PRESSED, MouseEvent.MOUSE_RELEASED -> {
        int button = x11Button(event.getButton());
        if (button != 0) {
          boolean down = event.getID() == MouseEvent.MOUSE_PRESSED;
          enqueue("{\"src\": \"user\", \"op\": \"button\", \"n\": " + button + ", \"down\": " + down
                  + ", \"x\": " + x + ", \"y\": " + y + "}", false);
        }
      }
      default -> { }
    }
  }

  private void move(int x, int y) {
    enqueue("{\"src\": \"user\", \"op\": \"move\", \"x\": " + x + ", \"y\": " + y + "}", true);
  }

  @Override public void key(KeyEvent event) {
    boolean shortcut = event.isControlDown() || event.isAltDown() || event.isMetaDown();
    switch (event.getID()) {
      case KeyEvent.KEY_TYPED -> {
        // ASCII arrives as KEY_PRESSED; only composed or non-ASCII text is typed here.
        char c = event.getKeyChar();
        if (!shortcut && c >= 0x80 && c != KeyEvent.CHAR_UNDEFINED && !Character.isISOControl(c)) {
          text(String.valueOf(c));
        }
      }
      case KeyEvent.KEY_PRESSED -> pressKey(event, shortcut);
      case KeyEvent.KEY_RELEASED -> {
        String sym = pressed.remove(trackingKey(event.getKeyCode()));
        if (sym != null) enqueue(keyLine(sym, false), false);
      }
      default -> { }
    }
  }

  private void pressKey(KeyEvent event, boolean shortcut) {
    int code = event.getKeyCode();
    char c = event.getKeyChar();
    if (reserved(code, c, event.isControlDown(), event.isShiftDown())) return;
    if (event.isControlDown() && !event.isAltDown() && "v".equals(keysym(code, c, true))) {
      paste();
      return;
    }
    String sym = keysym(code, c, shortcut);
    if (sym == null || pressed.containsKey(trackingKey(code))) return;  // text, or a repeat while held
    pressed.put(trackingKey(code), sym);
    boolean copy = copyKey(code, c, event.isControlDown(), event.isAltDown(), event.isMetaDown(), event.isShiftDown());
    if (copy) enqueueTask(this::armCopy);
    enqueue(keyLine(sym, true), false);
    if (copy) enqueueTask(this::collectCopy);
  }

  /** Ctrl+C, Ctrl+X and Ctrl+Insert: the keys after which the page may have copied text. */
  static boolean copyKey(int keyCode, char keyChar, boolean ctrl, boolean alt, boolean meta, boolean shift) {
    if (!ctrl || alt || meta || shift) return false;
    String sym = keysym(keyCode, keyChar, true);
    return "c".equals(sym) || "x".equals(sym) || "Insert".equals(sym);
  }

  /** Keys the browser never receives: F12 (DevTools) and Ctrl+Shift+I, J and C (inspector shortcuts). */
  static boolean reserved(int keyCode, char keyChar, boolean ctrl, boolean shift) {
    if (keyCode == KeyEvent.VK_F12) return true;
    if (!ctrl || !shift) return false;
    String sym = keysym(keyCode, keyChar, true);
    return "i".equals(sym) || "j".equals(sym) || "c".equals(sym);
  }

  /**
   * The X keysym for a key press, or null for text (sent by paste) and for keys with no equivalent here.
   * A shortcut is named by its key code; when the layout reports none (Greek), the typed letter is used.
   * Lock keys are left out: the characters that arrive here already have them applied.
   */
  static String keysym(int keyCode, char keyChar, boolean shortcut) {
    String named = named(keyCode);
    if (named != null) return named;
    if (shortcut) {
      if (keyCode >= KeyEvent.VK_A && keyCode <= KeyEvent.VK_Z) return String.valueOf((char)('a' + keyCode - KeyEvent.VK_A));
      if (keyCode >= KeyEvent.VK_0 && keyCode <= KeyEvent.VK_9) return String.valueOf((char)('0' + keyCode - KeyEvent.VK_0));
      String punctuation = switch (keyCode) {
        case KeyEvent.VK_SPACE -> "space";
        case KeyEvent.VK_MINUS -> "minus";
        case KeyEvent.VK_EQUALS -> "equal";
        case KeyEvent.VK_COMMA -> "comma";
        case KeyEvent.VK_PERIOD -> "period";
        case KeyEvent.VK_SLASH -> "slash";
        case KeyEvent.VK_SEMICOLON -> "semicolon";
        case KeyEvent.VK_QUOTE -> "apostrophe";
        case KeyEvent.VK_OPEN_BRACKET -> "bracketleft";
        case KeyEvent.VK_CLOSE_BRACKET -> "bracketright";
        case KeyEvent.VK_BACK_SLASH -> "backslash";
        case KeyEvent.VK_BACK_QUOTE -> "grave";
        default -> null;
      };
      if (punctuation != null) return punctuation;
      if (keyChar >= 1 && keyChar <= 26) return String.valueOf((char)('a' + keyChar - 1));  // a control character
      String latin = greekToLatin(keyChar);
      if (latin != null) return latin;
    }
    return keyChar >= 0x20 && keyChar < 0x7f ? String.valueOf(keyChar) : null;
  }

  private static String named(int keyCode) {
    if (keyCode >= KeyEvent.VK_NUMPAD0 && keyCode <= KeyEvent.VK_NUMPAD9) return String.valueOf(keyCode - KeyEvent.VK_NUMPAD0);
    if (keyCode >= KeyEvent.VK_F1 && keyCode <= KeyEvent.VK_F11) return "F" + (keyCode - KeyEvent.VK_F1 + 1);
    if (keyCode >= KeyEvent.VK_F13 && keyCode <= KeyEvent.VK_F24) return "F" + (keyCode - KeyEvent.VK_F13 + 13);
    return switch (keyCode) {
      case KeyEvent.VK_ENTER -> "Return";
      case KeyEvent.VK_BACK_SPACE -> "BackSpace";
      case KeyEvent.VK_TAB -> "Tab";
      case KeyEvent.VK_ESCAPE -> "Escape";
      case KeyEvent.VK_DELETE -> "Delete";
      case KeyEvent.VK_INSERT -> "Insert";
      case KeyEvent.VK_HOME -> "Home";
      case KeyEvent.VK_END -> "End";
      case KeyEvent.VK_PAGE_UP -> "Prior";
      case KeyEvent.VK_PAGE_DOWN -> "Next";
      case KeyEvent.VK_LEFT -> "Left";
      case KeyEvent.VK_UP -> "Up";
      case KeyEvent.VK_RIGHT -> "Right";
      case KeyEvent.VK_DOWN -> "Down";
      case KeyEvent.VK_CONTEXT_MENU -> "Menu";
      case KeyEvent.VK_PAUSE -> "Pause";
      case KeyEvent.VK_PRINTSCREEN -> "Print";
      case KeyEvent.VK_SHIFT -> "Shift_L";
      case KeyEvent.VK_CONTROL -> "Control_L";
      case KeyEvent.VK_ALT -> "Alt_L";
      case KeyEvent.VK_MULTIPLY -> "KP_Multiply";
      case KeyEvent.VK_ADD -> "KP_Add";
      case KeyEvent.VK_SUBTRACT -> "KP_Subtract";
      case KeyEvent.VK_DIVIDE -> "KP_Divide";
      default -> null;
    };
  }

  /** The Latin key that a Greek letter sits on in the Greek layout, or null. */
  static String greekToLatin(char c) {
    int index = GREEK.indexOf(Character.toLowerCase(c));
    return index < 0 ? null : String.valueOf(LATIN.charAt(index));
  }

  /** X button number for an AWT button. AWT has no names for 4 and 5, the back and forward buttons (X 8, 9). */
  static int x11Button(int awtButton) {
    return switch (awtButton) {
      case MouseEvent.BUTTON1 -> 1;
      case MouseEvent.BUTTON2 -> 2;
      case MouseEvent.BUTTON3 -> 3;
      case 4 -> 8;
      case 5 -> 9;
      default -> 0;
    };
  }

  /** Keys without a key code (-1) share one slot: at most one such key is tracked at a time. */
  static int trackingKey(int keyCode) {
    return keyCode == KeyEvent.VK_UNDEFINED ? -1 : keyCode;
  }

  private static String keyLine(String sym, boolean down) {
    String escaped = sym.replace("\\", "\\\\").replace("\"", "\\\"");
    return "{\"src\": \"user\", \"op\": \"key\", \"sym\": \"" + escaped + "\", \"down\": " + down + "}";
  }

  private void paste() {
    try {
      Object selection = Toolkit.getDefaultToolkit().getSystemClipboard().getData(DataFlavor.stringFlavor);
      if (selection instanceof String value) pasteText(value);
    }
    catch (IOException | UnsupportedFlavorException | IllegalStateException ignored) {
      // The desktop clipboard currently has no available text.
    }
  }

  /** Text the private keyboard has (ASCII and Greek) is sent as key presses; the rest goes through the clipboard. */
  @Override public void text(String text) {
    if (text.isEmpty() || text.length() > MAX_TEXT || text.indexOf(0) >= 0) return;
    if (text.chars().allMatch(c -> c >= 0x20 && c < 0x7f)) {
      for (char c : text.toCharArray()) {
        String sym = String.valueOf(c);
        enqueue(keyLine(sym, true), false);
        enqueue(keyLine(sym, false), false);
      }
    }
    else if (text.length() == 1) {
      enqueueTask(() -> {
        if (exchange(keyLine(text, true))) exchange(keyLine(text, false));
        else pasteOnWriter(text, false);
      });
    }
    else pasteText(text);
  }

  private void pasteText(String text) {
    if (text.isEmpty() || text.length() > MAX_TEXT || text.indexOf(0) >= 0) return;
    boolean controlHeld = pressed.containsValue("Control_L");
    enqueueTask(() -> pasteOnWriter(text, controlHeld));
  }

  /** Writer thread only: publish the text on the private clipboard, then send Ctrl+V through the helper. */
  private void pasteOnWriter(String text, boolean controlHeld) {
    String target = display.get();
    if (target == null || !target.matches(":[0-9]+")) return;
    byte[] data = Normalizer.normalize(text, Normalizer.Form.NFC).getBytes(StandardCharsets.UTF_8);
    copyMarker = null;  // the paste's own text must not be taken for a copy
    try {
      if (!publish(target, data)) {
        LOG.log(System.Logger.Level.WARNING, "Browser paste skipped: the private clipboard was not set");
        return;
      }
      if (controlHeld || exchange(keyLine("Control_L", true))) exchange(keyLine("v", true));
      // Always release what may be held; on a fresh connection this is only an error reply.
      exchange(keyLine("v", false));
      if (!controlHeld) exchange(keyLine("Control_L", false));
    }
    catch (IOException ignored) {
      // The private display may have closed.
    }
    catch (InterruptedException interrupted) {
      Thread.currentThread().interrupt();
    }
  }

  /** Writer thread only: make the private clipboard offer data. */
  private boolean publish(String target, byte[] data) throws IOException, InterruptedException {
    closeSelection();
    selection = command(target, "/usr/bin/xsel", "--clipboard", "--input", "--nodetach")
      .redirectOutput(ProcessBuilder.Redirect.DISCARD).start();
    try (var out = selection.getOutputStream()) {
      out.write(data);
    }
    return ownsClipboard(target, data);
  }

  /**
   * Writer thread only. Before a copy key, the private clipboard is taken with a random marker. Only text that
   * replaces the marker after the key was copied by the page after the key; a copy with nothing selected leaves the
   * marker, and then the desktop clipboard is not touched and the earlier private text is offered again.
   */
  private void armCopy() {
    copyMarker = null;
    String target = display.get();
    if (target == null || !target.matches(":[0-9]+")) return;
    try {
      copyPrevious = readClipboard(target);
      byte[] marker = UUID.randomUUID().toString().getBytes(StandardCharsets.UTF_8);
      if (publish(target, marker)) copyMarker = marker;
    }
    catch (IOException ignored) {
      // The private display may have closed.
    }
    catch (InterruptedException interrupted) {
      Thread.currentThread().interrupt();
    }
  }

  private void collectCopy() {
    byte[] marker = copyMarker;
    byte[] previous = copyPrevious;
    copyPrevious = null;
    if (marker == null) return;
    collectCopy(marker, previous, System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(COPY_MILLIS));
  }

  /**
   * One look at the clipboard on the writer thread. While nothing changed, the next look is queued behind the key
   * lines that arrived meanwhile, so waiting never holds back the user's typing.
   */
  private void collectCopy(byte[] marker, byte[] previous, long deadline) {
    String target = display.get();
    if (marker != copyMarker || target == null || !target.matches(":[0-9]+")) return;  // a newer copy or a paste took over
    try {
      byte[] now = readClipboard(target);
      if (now != null && now.length > 0 && !Arrays.equals(now, marker)) {
        copyMarker = null;
        closeSelection();
        copyOut.accept(new String(now, StandardCharsets.UTF_8));
      }
      else if (System.nanoTime() < deadline) {
        watchdog.schedule(() -> enqueueTask(() -> collectCopy(marker, previous, deadline)), 25, TimeUnit.MILLISECONDS);
      }
      else {
        copyMarker = null;
        // Anything else there (an image, or text over the limit) was copied by the page: leave it.
        if (Arrays.equals(now, marker)) {
          if (previous != null && previous.length > 0) publish(target, previous);
          else closeSelection();
        }
      }
    }
    catch (IOException ignored) {
      // The private display may have closed.
    }
    catch (InterruptedException interrupted) {
      Thread.currentThread().interrupt();
    }
  }

  /** The private clipboard's text, or null when there is none, it is over MAX_COPY bytes, or xsel failed or was slow. */
  private byte[] readClipboard(String target) throws IOException, InterruptedException {
    Process read = command(target, "/usr/bin/xsel", "--clipboard", "--output").redirectErrorStream(false)
      .redirectError(ProcessBuilder.Redirect.DISCARD).start();
    ScheduledFuture<?> kill = watchdog.schedule(read::destroyForcibly, 300, TimeUnit.MILLISECONDS);
    try {
      byte[] data = read.getInputStream().readNBytes(MAX_COPY + 1);
      if (data.length > MAX_COPY || !read.waitFor(100, TimeUnit.MILLISECONDS) || read.exitValue() != 0) return null;
      return data;
    }
    finally {
      kill.cancel(false);
      read.destroyForcibly();
    }
  }

  private static void setDesktopClipboard(String text) {
    try {
      Toolkit.getDefaultToolkit().getSystemClipboard().setContents(new StringSelection(text), null);
    }
    catch (IllegalStateException | java.awt.HeadlessException ignored) {
      // The desktop clipboard is not available right now.
    }
  }

  /** Writer thread only. xsel keeps offering the text until the next paste, so Chromium can read it when it likes. */
  private void closeSelection() {
    if (selection != null && selection.isAlive()) selection.destroyForcibly();
    selection = null;
  }

  private boolean ownsClipboard(String target, byte[] expected) throws IOException, InterruptedException {
    long deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(300);
    do {
      Process read = command(target, "/usr/bin/xsel", "--clipboard", "--output").start();
      try {
        if (read.waitFor(100, TimeUnit.MILLISECONDS)
            && Arrays.equals(read.getInputStream().readAllBytes(), expected)) {
          return true;
        }
      }
      finally {
        if (read.isAlive()) read.destroyForcibly();
      }
      Thread.sleep(20);
    } while (System.nanoTime() < deadline);
    return false;
  }

  private static ProcessBuilder command(String target, String... args) {
    var builder = new ProcessBuilder(args).redirectErrorStream(true);
    builder.environment().put("DISPLAY", target);
    return builder;
  }

  @Override public void releaseAll() {
    pressed.clear();
    enqueue(RELEASE_ALL, false);
  }

  private void enqueue(String line, boolean move) {
    synchronized (lock) {
      if (closed) return;
      Item tail = queue.peekLast();
      if (move && tail != null && tail.move) {
        tail.line = line;  // only the newest pending move is kept
        return;
      }
      queue.addLast(new Item(line, move, null));
      lock.notifyAll();
    }
  }

  private void enqueueTask(Runnable task) {
    synchronized (lock) {
      if (closed) return;
      queue.addLast(new Item(null, false, task));
      lock.notifyAll();
    }
  }

  private void run() {
    try {
      while (true) {
        Item item;
        synchronized (lock) {
          while (queue.isEmpty() && !closed) lock.wait();
          item = queue.pollFirst();
        }
        if (item == null) return;  // closed and drained
        try {
          if (item.task != null) item.task.run();
          else exchange(item.line);
        }
        catch (RuntimeException failure) {
          LOG.log(System.Logger.Level.WARNING, "Browser input message failed", failure);
        }
      }
    }
    catch (InterruptedException interrupted) {
      Thread.currentThread().interrupt();
    }
    finally {
      closeSelection();
      closeQuietly(channel);
      channel = null;
      watchdog.shutdownNow();
    }
  }

  /** Sends one message and waits for its reply. Writer thread only. Returns false if it was refused or lost. */
  private boolean exchange(String message) {
    try {
      SocketChannel link = connect();
      ScheduledFuture<?> timeout = watchdog.schedule(() -> closeQuietly(link), REPLY_SECONDS, TimeUnit.SECONDS);
      try {
        write(link, message + "\n");
        boolean ok = readLine(link).contains("\"ok\": true");
        if (!ok) LOG.log(System.Logger.Level.DEBUG, "Browser input refused a message");
        return ok;
      }
      finally {
        timeout.cancel(false);
      }
    }
    catch (IOException failure) {
      disconnect(failure);
      return false;
    }
  }

  private SocketChannel connect() throws IOException {
    if (channel != null && !channel.isOpen()) channel = null;
    if (channel == null) {
      Path path = socket.get();
      if (path == null) throw new IOException("no input socket for this browser");
      SocketChannel link = SocketChannel.open(StandardProtocolFamily.UNIX);
      try {
        link.connect(UnixDomainSocketAddress.of(path));
      }
      catch (IOException failure) {
        closeQuietly(link);
        throw failure;
      }
      channel = link;
      warned = false;
    }
    return channel;
  }

  private void disconnect(IOException failure) {
    closeQuietly(channel);
    channel = null;
    inbound.limit(0);
    pressed.clear();  // the helper released everything this connection held
    if (!warned) {
      warned = true;
      LOG.log(System.Logger.Level.WARNING, "Browser input is unavailable; retrying on the next input: "
              + failure.getMessage());
    }
  }

  private static void write(SocketChannel link, String text) throws IOException {
    ByteBuffer out = ByteBuffer.wrap(text.getBytes(StandardCharsets.UTF_8));
    while (out.hasRemaining()) link.write(out);
  }

  private String readLine(SocketChannel link) throws IOException {
    StringBuilder line = new StringBuilder();
    while (true) {
      if (!inbound.hasRemaining()) {
        inbound.clear();
        if (link.read(inbound) < 0) throw new IOException("the input helper closed the connection");
        inbound.flip();
      }
      byte b = inbound.get();
      if (b == '\n') return line.toString();
      line.append((char)(b & 0xff));
    }
  }

  private static void closeQuietly(SocketChannel link) {
    if (link == null) return;
    try {
      link.close();
    }
    catch (IOException ignored) {
      // Already closed.
    }
  }

  @Override public void close() {
    releaseAll();
    synchronized (lock) {
      closed = true;
      lock.notifyAll();
    }
  }
}
