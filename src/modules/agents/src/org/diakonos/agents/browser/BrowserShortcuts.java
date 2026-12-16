package org.diakonos.agents.browser;

import java.awt.event.InputEvent;
import java.awt.event.KeyEvent;

/**
 * Which keys the IDE keeps while the browser tab has focus. Every other key goes to the page: the IDE's key
 * dispatcher is told to skip it (see KeyboardAwareFocusOwner), so Ctrl+T, Ctrl+W, Ctrl+F, Ctrl+L, Ctrl+Tab, F5 and
 * Escape reach the browser. Double Shift is a separate dispatcher in the platform and is not affected.
 */
final class BrowserShortcuts {
  private static final int MODIFIERS = InputEvent.CTRL_DOWN_MASK | InputEvent.ALT_DOWN_MASK
    | InputEvent.SHIFT_DOWN_MASK | InputEvent.META_DOWN_MASK | InputEvent.ALT_GRAPH_DOWN_MASK;

  private BrowserShortcuts() {}

  /** True for Ctrl+Shift+A (Find Action), Alt+0 to Alt+9 (tool windows) and Ctrl+F4 (close tab). */
  static boolean ideKeeps(int keyCode, char keyChar, int modifiersEx) {
    int modifiers = modifiersEx & MODIFIERS;
    if (modifiers == InputEvent.ALT_DOWN_MASK) return keyCode >= KeyEvent.VK_0 && keyCode <= KeyEvent.VK_9;
    if (modifiers == InputEvent.CTRL_DOWN_MASK) return keyCode == KeyEvent.VK_F4;
    if (modifiers == (InputEvent.CTRL_DOWN_MASK | InputEvent.SHIFT_DOWN_MASK)) {
      return "a".equals(BrowserInput.keysym(keyCode, keyChar, true));
    }
    return false;
  }
}
