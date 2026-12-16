package org.diakonos.agents;

import java.util.HashMap;
import java.util.Map;

/** Decides when a finished agent deserves one notification and an unread marker; no platform imports. */
public final class FinishAttention {
  public static final long QUIET_NANOS = 20_000_000_000L;

  private static final class Entry {
    long handled;
    long pending;
    long since;
    boolean unread;
  }

  private final Map<String, Entry> entries = new HashMap<>();
  private final long startEpochNanos;

  /** Finishes recorded before this wall-clock time (replayed after a restart) are never announced. */
  public FinishAttention(long startEpochNanos) { this.startEpochNanos = startEpochNanos; }

  /** Marks unread when an unfocused finish is first seen; returns true exactly once per finish, once it is still done after the quiet period. */
  public synchronized boolean update(String key, boolean done, long sequence, long epochNanos, boolean focused, long nowNanos) {
    Entry entry = entries.computeIfAbsent(key, k -> new Entry());
    if (focused) {
      entry.unread = false;
      entry.pending = 0;
      if (done) entry.handled = Math.max(entry.handled, sequence);
      return false;
    }
    if (!done || sequence <= entry.handled) {
      entry.pending = 0;
      return false;
    }
    if (epochNanos < startEpochNanos) {
      entry.handled = sequence;
      return false;
    }
    if (entry.pending != sequence) {
      entry.pending = sequence;
      entry.since = nowNanos;
      entry.unread = true;
    }
    if (nowNanos - entry.since < QUIET_NANOS) return false;
    entry.handled = sequence;
    entry.pending = 0;
    return true;
  }

  public synchronized boolean unread(String key) {
    Entry entry = entries.get(key);
    return entry != null && entry.unread;
  }
}
