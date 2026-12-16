package org.diakonos.supervisor;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.nio.ByteBuffer;
import java.nio.channels.FileChannel;
import java.nio.channels.FileLock;
import java.nio.file.*;
import java.nio.file.attribute.PosixFilePermissions;
import java.util.*;
import java.util.concurrent.TimeUnit;

/** Durable state transitions, independent of the IDE so crash/replay semantics can be tested directly. */
public final class AgentEventSpool implements AutoCloseable {
  public record Event(String agent, String event, long epochNanos, long sequence, String commit, String summary, String scope) {}
  public record Ready(String agent, String commit, String summary, long epochNanos, long sequence, String conflictMain, String scope) {}
  public record Snapshot(Map<String, State> states, List<Ready> ready, long lastSequence) {}
  public record State(String event, long epochNanos, long doneEpochNanos, long sequence, String scope) {}
  public interface Listener {
    void snapshot(String tab, Snapshot snapshot);
    void applied(String tab, Event event);
  }

  /** Tolerates ordinary clock steps; a future epoch would be clamped to "now" and pass input checks. */
  private static final long MAX_EVENT_SKEW_NANOS = 5_000_000_000L;
  private static final Set<String> CLAUDE_EVENTS = Set.of(
    "UserPromptSubmit", "PreToolUse", "PostToolUse", "PermissionRequest", "Stop", "StopFailure",
    "SessionStart", "SessionEnd", "Notification.permission_prompt", "Notification.idle_prompt",
    "Notification.elicitation_dialog");
  private final Path root;
  private final WatchService watch;
  private final FileChannel lockFile;
  private final FileLock lock;
  private final Map<WatchKey, Path> watched = new HashMap<>();
  private volatile boolean stopping;
  private volatile String applying;

  public static final class ConsumerBusy extends IOException {
    private ConsumerBusy() { super("Another Diakonos process consumes this channel's events"); }
  }

  /** Read only the host-private, atomically replaced checkpoint. */
  public static Snapshot readHostSnapshot(Path root, String tab) throws IOException {
    if (!tab.matches("[0-9a-f]{16}")) throw new IOException("Invalid project key");
    Path managed = root.resolve("checkpoints").resolve(tab);
    // The guest mount contains only pending/. Both checkpoint layouts are host-owned.
    // Once migration starts, wait for the private checkpoint instead of reading stale state.
    Path directory = Files.notExists(managed, LinkOption.NOFOLLOW_LINKS) ? root.resolve(tab) : managed;
    if (!Files.isDirectory(directory, LinkOption.NOFOLLOW_LINKS)) return snapshot(new Properties());
    Path checkpoint = directory.resolve("applied.properties");
    if (!Files.isRegularFile(checkpoint, LinkOption.NOFOLLOW_LINKS)) return snapshot(new Properties());
    Properties values = new Properties();
    try (var input = Files.newInputStream(checkpoint, LinkOption.NOFOLLOW_LINKS)) { values.load(input); }
    return snapshot(values);
  }

  public AgentEventSpool(Path root) throws IOException {
    this.root = root;
    Files.createDirectories(root);
    Files.setPosixFilePermissions(root, PosixFilePermissions.fromString("rwx------"));
    watch = FileSystems.getDefault().newWatchService();
    lockFile = FileChannel.open(root.resolve("consumer.lock"), StandardOpenOption.CREATE, StandardOpenOption.WRITE);
    FileLock acquired;
    try {
      acquired = lockFile.tryLock();
      if (acquired == null) throw new ConsumerBusy();
    }
    catch (IOException | RuntimeException error) {
      lockFile.close();
      watch.close();
      throw error;
    }
    lock = acquired;
    try { register(root); }
    catch (IOException error) { close(); throw error; }
  }

  private void register(Path path) throws IOException {
    if (Files.isDirectory(path, LinkOption.NOFOLLOW_LINKS) && !watched.containsValue(path)) {
      watched.put(path.register(watch, StandardWatchEventKinds.ENTRY_CREATE,
        StandardWatchEventKinds.ENTRY_MODIFY, StandardWatchEventKinds.ENTRY_DELETE), path);
    }
  }

  /** Startup scan also covers records published before their directory's watch was registered. */
  public synchronized void scan(Set<String> openProjects, Listener listener) throws IOException {
    for (var iterator = watched.entrySet().iterator(); iterator.hasNext(); ) {
      var entry = iterator.next();
      if (!entry.getValue().equals(root) &&
          !openProjects.contains(root.relativize(entry.getValue()).getName(0).toString())) {
        entry.getKey().cancel();
        iterator.remove();
      }
    }
    for (String key : openProjects) {
      if (stopping) return;
      if (!key.matches("[0-9a-f]{16}")) throw new IOException("Invalid project key");
      Path project = root.resolve(key);
      if (!Files.isDirectory(project, LinkOption.NOFOLLOW_LINKS)) continue;
      applying = key;
      try { scanProject(project, listener); }
      finally { applying = null; }
    }
  }

  private void scanProject(Path project, Listener listener) throws IOException {
    register(project);
    Path pending = project.resolve("pending");
    register(pending);
    Path checkpointDir = checkpointDirectory(project);
    Properties checkpoint = load(checkpointDir.resolve("applied.properties"));
    long last = number(checkpoint.getProperty("lastSequence", "0"));
    Map<String, State> states = states(checkpoint);
    String tab = project.getFileName().toString();
    listener.snapshot(tab, snapshot(checkpoint));
    if (!Files.isDirectory(pending, LinkOption.NOFOLLOW_LINKS)) return;
    // A guest can replace entries in pending. Claim records outside its mount before
    // checking their type or opening them. A crash leaves the claim available for replay.
    boolean managed = Files.exists(project.resolve("guest-producer"));
    Path claims = project.resolve("claimed");
    if (managed) Files.createDirectories(claims);
    SortedSet<String> records = new TreeSet<>();
    for (Path directory : managed ? List.of(pending, claims) : List.of(pending)) {
      try (var paths = Files.list(directory)) {
        paths.map(p -> p.getFileName().toString()).filter(n -> n.matches("[0-9]{20}\\.event")).forEach(records::add);
      }
    }
    for (String name : records) {
      if (stopping) return;
      Path record = pending.resolve(name);
      if (managed) {
        Path claim = claims.resolve(name);
        if (!Files.exists(claim, LinkOption.NOFOLLOW_LINKS)) {
          try { Files.move(record, claim, StandardCopyOption.ATOMIC_MOVE); }
          catch (NoSuchFileException disappeared) { continue; }
        }
        record = claim;
      }
      if (!Files.isRegularFile(record, LinkOption.NOFOLLOW_LINKS)) {
        if (managed) Files.move(record, Files.createTempDirectory(project, "invalid-event-").resolve(name));
        continue;
      }
      Event event;
      try {
        event = read(record);
        if (managed && event.epochNanos() > System.currentTimeMillis() * 1_000_000L + MAX_EVENT_SKEW_NANOS)
          throw new IOException("Agent event time is in the future: " + name);
      }
      catch (IOException invalid) {
        if (!managed) throw invalid;
        Files.move(record, Files.createTempDirectory(project, "invalid-event-").resolve(name));
        System.getLogger(AgentEventSpool.class.getName()).log(System.Logger.Level.WARNING,
          "Invalid managed agent record retained for inspection: " + name, invalid);
        continue;
      }
      if (event.sequence() <= last) {
        Files.deleteIfExists(record); // Crash after checkpoint/publication but before cleanup.
        continue;
      }
      if (event.event().equals("READY")) {
        String prefix = "ready." + event.sequence() + ".";
        checkpoint.setProperty(prefix + "agent", event.agent());
        checkpoint.setProperty(prefix + "commit", event.commit());
        checkpoint.setProperty(prefix + "summary", event.summary());
        checkpoint.setProperty(prefix + "scope", event.scope());
        checkpoint.setProperty(prefix + "epochNanos", Long.toString(event.epochNanos()));
      }
      else {
        String key = stateKey(event.agent(), event.scope());
        State old = states.get(key);
        long done = event.event().equals("Stop") || event.event().equals("notify")
          ? event.epochNanos() : old == null ? 0 : old.doneEpochNanos();
        states.put(key, new State(event.event(), event.epochNanos(), done, event.sequence(), event.scope()));
        for (var entry : states.entrySet()) {
          State state = entry.getValue();
          String prefix = statePropertyPrefix(entry.getKey());
          checkpoint.setProperty(prefix + "event", state.event());
          checkpoint.setProperty(prefix + "epochNanos", Long.toString(state.epochNanos()));
          checkpoint.setProperty(prefix + "doneEpochNanos", Long.toString(state.doneEpochNanos()));
          checkpoint.setProperty(prefix + "sequence", Long.toString(state.sequence()));
        }
      }
      checkpoint.setProperty("lastSequence", Long.toString(event.sequence()));
      // State and sequence are one atomic durable commit. Restore this snapshot after a crash;
      // never replay a transition merely because cleanup had not happened yet.
      persist(checkpointDir, checkpoint);
      last = event.sequence();
      listener.snapshot(tab, snapshot(checkpoint));
      listener.applied(tab, event);
      Files.delete(record);
    }
  }

  public boolean settled(String tab) throws IOException {
    if (stopping || tab.equals(applying)) return false;
    for (String directory : List.of("pending", "claimed")) {
      Path path = root.resolve(tab).resolve(directory);
      if (!Files.isDirectory(path, LinkOption.NOFOLLOW_LINKS)) continue;
      try (var paths = Files.list(path)) {
        if (paths.anyMatch(p -> p.getFileName().toString().matches("[0-9]{20}\\.event"))) return false;
      }
    }
    return true;
  }

  // Only the channel's locked consumer may migrate a checkpoint. Enrollment requests
  // migration by creating the private directory and waits for applied.properties
  // before mounting the producer directory into a guest.
  private Path checkpointDirectory(Path project) throws IOException {
    Path managed = root.resolve("checkpoints").resolve(project.getFileName());
    if (!Files.isDirectory(managed, LinkOption.NOFOLLOW_LINKS)) return project;
    Path destination = managed.resolve("applied.properties");
    if (Files.isRegularFile(destination, LinkOption.NOFOLLOW_LINKS)) return managed;
    if (Files.exists(destination, LinkOption.NOFOLLOW_LINKS))
      throw new IOException("Invalid private checkpoint: " + destination);
    Path legacy = project.resolve("applied.properties");
    if (Files.isRegularFile(legacy, LinkOption.NOFOLLOW_LINKS)) {
      Files.move(legacy, destination, StandardCopyOption.ATOMIC_MOVE);
      for (Path parent : List.of(managed, project)) {
        try (var directory = FileChannel.open(parent, StandardOpenOption.READ)) { directory.force(true); }
      }
    }
    else if (Files.exists(legacy, LinkOption.NOFOLLOW_LINKS)) {
      throw new IOException("Invalid legacy checkpoint: " + legacy);
    }
    else persist(managed, new Properties());
    return managed;
  }

  private static Properties load(Path file) throws IOException {
    Properties values = new Properties();
    if (Files.exists(file)) try (var input = Files.newInputStream(file)) { values.load(input); }
    return values;
  }

  private static long number(String value) throws IOException {
    try {
      long result = Long.parseLong(value);
      if (result < 0) throw new NumberFormatException();
      return result;
    }
    catch (NumberFormatException error) { throw new IOException("Invalid event sequence/timestamp", error); }
  }

  private static String stateKey(String agent, String scope) {
    return agent + (scope.isEmpty() ? "" : "@" + scope);
  }

  private static String statePropertyPrefix(String key) {
    int separator = key.indexOf('@');
    return separator < 0 ? key + "." : key.substring(0, separator) + "." + key.substring(separator + 1) + ".";
  }

  private static Map<String, State> states(Properties values) throws IOException {
    Map<String, State> states = new HashMap<>();
    for (String key : values.stringPropertyNames()) {
      if (!key.endsWith(".event")) continue;
      String[] parts = key.substring(0, key.length() - ".event".length()).split("\\.", -1);
      if (parts.length < 1 || parts.length > 2 || !Set.of("claude", "codex").contains(parts[0]) ||
          parts.length == 2 && !validScope(parts[1])) continue;
      String agent = parts[0];
      String scope = parts.length == 2 ? parts[1] : "";
      String prefix = key.substring(0, key.length() - "event".length());
      String stateKey = stateKey(agent, scope);
      states.put(stateKey, new State(values.getProperty(key), number(values.getProperty(prefix + "epochNanos")),
        number(values.getProperty(prefix + "doneEpochNanos")), number(values.getProperty(prefix + "sequence")), scope));
    }
    return states;
  }

  private static boolean validScope(String scope) {
    return scope.matches("[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}");
  }

  private static Snapshot snapshot(Properties values) throws IOException {
    List<Ready> ready = new ArrayList<>();
    for (String key : values.stringPropertyNames()) {
      if (!key.matches("ready\\.[0-9]+\\.agent")) continue;
      String prefix = key.substring(0, key.length() - "agent".length());
      long sequence = number(prefix.substring("ready.".length(), prefix.length() - 1));
      ready.add(new Ready(values.getProperty(key), values.getProperty(prefix + "commit"),
        values.getProperty(prefix + "summary"), number(values.getProperty(prefix + "epochNanos")),
        sequence, values.getProperty(prefix + "conflictMain", ""), values.getProperty(prefix + "scope", "")));
    }
    ready.sort(Comparator.comparingLong(Ready::sequence));
    return new Snapshot(Map.copyOf(states(values)), List.copyOf(ready), number(values.getProperty("lastSequence", "0")));
  }

  public synchronized Snapshot acknowledge(String tab, Set<Long> sequences) throws IOException {
    return updateReady(tab, sequences, 0, "");
  }

  public synchronized Snapshot conflict(String tab, long sequence, String mainCommit) throws IOException {
    return updateReady(tab, Set.of(), sequence, mainCommit);
  }

  private Snapshot updateReady(String tab, Set<Long> completed, long conflict, String mainCommit) throws IOException {
    if (stopping) throw new IOException("Agent spool is closing; READY retained");
    Path project = root.resolve(tab);
    applying = tab;
    try {
      Path checkpointDir = checkpointDirectory(project);
      Properties values = load(checkpointDir.resolve("applied.properties"));
      boolean changed = values.keySet().removeIf(key -> completed.stream()
        .anyMatch(sequence -> key.toString().startsWith("ready." + sequence + ".")));
      String key = "ready." + conflict + ".conflictMain";
      if (conflict != 0 && values.containsKey("ready." + conflict + ".agent")
        && !mainCommit.equals(values.getProperty(key))) {
        values.setProperty(key, mainCommit);
        changed = true;
      }
      if (changed) persist(checkpointDir, values);
      return snapshot(values);
    }
    finally { applying = null; }
  }

  public static boolean validSummary(String value) {
    return value != null && !value.isBlank() && value.getBytes(java.nio.charset.StandardCharsets.UTF_8).length <= 1024
      && value.chars().noneMatch(Character::isISOControl);
  }

  private static Event read(Path record) throws IOException {
    byte[] bytes;
    try (var stream = Files.newInputStream(record, LinkOption.NOFOLLOW_LINKS)) { bytes = stream.readNBytes(4097); }
    if (bytes.length > 4096) throw new IOException("Oversized agent event: " + record.getFileName());
    String[] fields = new String(bytes, java.nio.charset.StandardCharsets.UTF_8).stripTrailing().split("\t", -1);
    if (fields.length < 4) throw new IOException("Invalid agent event: " + record.getFileName());
    boolean ready = fields[1].equals("READY");
    boolean valid = ready ? (fields.length == 6 || fields.length == 7) && Set.of("claude", "codex").contains(fields[0])
      && fields[4].matches("[0-9a-f]{40}|[0-9a-f]{64}") && validSummary(fields[5])
      && (fields.length == 6 || fields[6].isEmpty() || validScope(fields[6]))
      : (fields.length == 4 || fields.length == 5) && (fields[0].equals("claude") && CLAUDE_EVENTS.contains(fields[1])
        || fields[0].equals("codex") && fields[1].equals("notify")) &&
        (fields.length == 4 || fields[4].isEmpty() || validScope(fields[4]));
    if (!valid) throw new IOException("Unknown agent event: " + record.getFileName());
    Event event = new Event(fields[0], fields[1], number(fields[2]), number(fields[3]),
      ready ? fields[4] : "", ready ? fields[5] : "", ready ? fields.length == 7 ? fields[6] : "" : fields.length == 5 ? fields[4] : "");
    if (event.sequence() == 0 || event.epochNanos() == 0
      || !record.getFileName().toString().equals(String.format(Locale.ROOT, "%020d.event", event.sequence()))) {
      throw new IOException("Event name/sequence mismatch: " + record.getFileName());
    }
    return event;
  }

  private static void persist(Path project, Properties values) throws IOException {
    ByteArrayOutputStream buffer = new ByteArrayOutputStream();
    values.store(buffer, "Diakonos applied agent state; no prompt or transcript");
    Path temp = Files.createTempFile(project, ".applied-", ".tmp");
    try {
      Files.setPosixFilePermissions(temp, PosixFilePermissions.fromString("rw-------"));
      try (var file = FileChannel.open(temp, StandardOpenOption.WRITE)) {
        ByteBuffer bytes = ByteBuffer.wrap(buffer.toByteArray());
        while (bytes.hasRemaining()) file.write(bytes);
        file.force(true);
      }
      Files.move(temp, project.resolve("applied.properties"), StandardCopyOption.ATOMIC_MOVE,
        StandardCopyOption.REPLACE_EXISTING);
      try (var directory = FileChannel.open(project, StandardOpenOption.READ)) { directory.force(true); }
    }
    finally { Files.deleteIfExists(temp); }
  }

  /** Bounded scan fallback protects against watch overflow/missed events, without touching Git. */
  public void awaitChange() throws InterruptedException {
    WatchKey key = watch.poll(1, TimeUnit.SECONDS);
    while (key != null) {
      key.pollEvents();
      if (!key.reset()) watched.remove(key);
      key = watch.poll();
    }
  }

  public void requestStop() throws IOException {
    stopping = true;
    watch.close(); // Keep the consumer lock until the scanning thread has finished.
  }

  @Override public void close() throws IOException {
    stopping = true;
    try { watch.close(); }
    finally { try { lock.release(); } finally { lockFile.close(); } }
  }
}
