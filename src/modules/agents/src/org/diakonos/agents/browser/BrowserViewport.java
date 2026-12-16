package org.diakonos.agents.browser;

import java.awt.Dimension;
import java.awt.Graphics;
import java.awt.Graphics2D;
import java.awt.GraphicsConfiguration;
import java.awt.RenderingHints;
import java.awt.event.ComponentAdapter;
import java.awt.event.ComponentEvent;
import java.awt.event.KeyAdapter;
import java.awt.event.KeyEvent;
import java.awt.event.MouseAdapter;
import java.awt.event.MouseEvent;
import java.awt.image.BufferedImage;
import java.nio.file.Path;
import java.util.function.BooleanSupplier;
import javax.swing.JComponent;
import javax.swing.Timer;

/** Displays a private compositor's frame and translates input to its surface coordinates. */
public class BrowserViewport extends JComponent {
  interface Input {
    void pointer(MouseEvent event, int x, int y);
    void key(KeyEvent event);
    default void text(String text) {}
    /** Releases every key and button this input holds, when the user can no longer see the browser. */
    default void releaseAll() {}
  }

  private static final int RESIZE_MILLIS = 200;

  private final Input input;
  private final Path frames;
  private final BrowserCapture capture;
  private final Timer resizeTimer;
  private BufferedImage frame;

  /**
   * frames is the browser's frame directory, or null for a viewport that only shows frame.png. allowed says whether
   * the browser may be shown here at all (its owner matches this project).
   */
  BrowserViewport(Input input, Path frames, BooleanSupplier allowed) {
    this.input = input;
    this.frames = frames;
    capture = frames == null ? null : new BrowserCapture(frames, allowed, this::setFrame);
    resizeTimer = new Timer(RESIZE_MILLIS, ignored -> requestSize());
    resizeTimer.setRepeats(false);
    addComponentListener(new ComponentAdapter() {
      @Override public void componentResized(ComponentEvent event) { resizeTimer.restart(); }
    });
    setFocusable(true);
    if (input == null) return;
    setFocusTraversalKeysEnabled(false);
    enableInputMethods(true);
    addInputMethodListener(new java.awt.event.InputMethodListener() {
      @Override public void inputMethodTextChanged(java.awt.event.InputMethodEvent event) {
        var text = event.getText();
        if (text == null || event.getCommittedCharacterCount() == 0) return;
        var committed = new StringBuilder();
        char current = text.first();
        for (int i = 0; i < event.getCommittedCharacterCount(); i++, current = text.next()) {
          committed.append(current);
        }
        input.text(committed.toString());
        event.consume();
      }
      @Override public void caretPositionChanged(java.awt.event.InputMethodEvent event) {}
    });
    MouseAdapter mouse = new MouseAdapter() {
      @Override public void mousePressed(MouseEvent event) {
        requestFocusInWindow();
        pointer(event);
      }
      @Override public void mouseReleased(MouseEvent event) { pointer(event); }
      @Override public void mouseMoved(MouseEvent event) { pointer(event); }
      @Override public void mouseDragged(MouseEvent event) { pointer(event); }
      @Override public void mouseWheelMoved(java.awt.event.MouseWheelEvent event) { pointer(event); }
    };
    addMouseListener(mouse);
    addMouseMotionListener(mouse);
    addMouseWheelListener(mouse);
    addKeyListener(new KeyAdapter() {
      // An event the IDE kept and consumed (BrowserShortcuts) is not the page's.
      @Override public void keyPressed(KeyEvent event) { if (!event.isConsumed()) input.key(event); }
      @Override public void keyReleased(KeyEvent event) { if (!event.isConsumed()) input.key(event); }
      @Override public void keyTyped(KeyEvent event) { if (!event.isConsumed()) input.key(event); }
    });
    addFocusListener(new java.awt.event.FocusAdapter() {
      @Override public void focusLost(java.awt.event.FocusEvent event) { input.releaseAll(); }
    });
    addHierarchyListener(event -> {
      if ((event.getChangeFlags() & java.awt.event.HierarchyEvent.SHOWING_CHANGED) != 0 && !isShowing()) {
        input.releaseAll();
      }
    });
  }

  /** True when this viewport sends keys to the browser, so the IDE's own shortcuts must not take them. */
  boolean takesKeys() {
    return input != null;
  }

  @Override public void removeNotify() {
    if (input != null) input.releaseAll();
    super.removeNotify();
  }

  /** Called on the Swing event dispatch thread. The replaced image goes back to the capture pool. */
  void setFrame(BufferedImage frame) {
    BufferedImage previous = this.frame;
    this.frame = frame;
    if (capture != null && previous != null && previous != frame) capture.recycle(previous);
    repaint();
  }

  /** Shows the frames while this editor is selected; hidden viewers stop capture. */
  void setWanted(boolean wanted) {
    if (capture == null) return;
    capture.setWanted(wanted);
    if (wanted) resizeTimer.restart();
  }

  void close() {
    resizeTimer.stop();
    if (capture != null) capture.close();
  }

  /** Asks for this viewport's size in physical pixels, when it is the only viewer of the session. */
  private void requestSize() {
    if (capture == null || getWidth() == 0 || getHeight() == 0 || BrowserCapture.showing(frames) != 1) return;
    GraphicsConfiguration configuration = getGraphicsConfiguration();
    double scale = configuration == null ? 1 : Math.max(1, Math.min(3, configuration.getDefaultTransform().getScaleX()));
    long width = Math.round(getWidth() * scale);
    long height = Math.round(getHeight() * scale);
    capture.resize((int)Math.max(BrowserCapture.MIN_WIDTH, Math.min(BrowserCapture.MAX_WIDTH, width)),
                   (int)Math.max(BrowserCapture.MIN_HEIGHT, Math.min(BrowserCapture.MAX_HEIGHT, height)),
                   "1.00");  // X11 input and the frame must share one pixel grid, so the compositor never scales
  }

  private Dimension displayedSize() {
    if (frame == null || getWidth() == 0 || getHeight() == 0) return new Dimension();
    double scale = Math.min((double)getWidth() / frame.getWidth(), (double)getHeight() / frame.getHeight());
    return new Dimension(Math.max(1, (int)(frame.getWidth() * scale)),
                         Math.max(1, (int)(frame.getHeight() * scale)));
  }

  /**
   * The frame pixel under the component point (x, y), or null when the point is off the frame and clamp is false.
   * The frame is drawn centred and scaled to fit, as in paintComponent. clamp keeps releases and drags on the frame.
   */
  static int[] framePoint(int width, int height, int frameWidth, int frameHeight, int x, int y, boolean clamp) {
    if (width <= 0 || height <= 0 || frameWidth <= 0 || frameHeight <= 0) return null;
    double scale = Math.min((double)width / frameWidth, (double)height / frameHeight);
    int shownWidth = Math.max(1, (int)(frameWidth * scale));
    int shownHeight = Math.max(1, (int)(frameHeight * scale));
    int px = x - (width - shownWidth) / 2;
    int py = y - (height - shownHeight) / 2;
    boolean outside = px < 0 || py < 0 || px >= shownWidth || py >= shownHeight;
    if (outside && !clamp) return null;
    px = Math.max(0, Math.min(shownWidth - 1, px));
    py = Math.max(0, Math.min(shownHeight - 1, py));
    return new int[]{(int)((long)px * frameWidth / shownWidth), (int)((long)py * frameHeight / shownHeight)};
  }

  private void pointer(MouseEvent event) {
    if (frame == null) return;
    boolean clamp = event.getID() == MouseEvent.MOUSE_RELEASED || event.getID() == MouseEvent.MOUSE_DRAGGED;
    int[] point = framePoint(getWidth(), getHeight(), frame.getWidth(), frame.getHeight(),
                             event.getX(), event.getY(), clamp);
    if (point != null) input.pointer(event, point[0], point[1]);
  }

  @Override protected void paintComponent(Graphics graphics) {
    super.paintComponent(graphics);
    if (frame == null) return;
    Dimension size = displayedSize();
    Graphics2D g = (Graphics2D)graphics.create();
    try {
      g.setRenderingHint(RenderingHints.KEY_INTERPOLATION, RenderingHints.VALUE_INTERPOLATION_BILINEAR);
      g.drawImage(frame, (getWidth() - size.width) / 2, (getHeight() - size.height) / 2,
                  size.width, size.height, null);
    }
    finally {
      g.dispose();
    }
  }
}
