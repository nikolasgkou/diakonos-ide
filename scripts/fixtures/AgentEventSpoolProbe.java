import org.diakonos.supervisor.AgentEventSpool;
import java.nio.file.Path;
import java.util.*;

/** Exercises the production store without starting an IDE or model session. */
public class AgentEventSpoolProbe {
  public static void main(String[] args) throws Exception {
    String mode = args[0];
    if (mode.equals("snapshot")) {
      var value = AgentEventSpool.readHostSnapshot(Path.of(args[1]), args[2]);
      System.out.println("LAST\t" + value.lastSequence());
      for (var state : value.states().entrySet()) {
        System.out.println("STATE\t" + state.getKey() + "\t" + state.getValue().event());
      }
      return;
    }
    List<Long> applied = new ArrayList<>();
    Map<String, AgentEventSpool.Snapshot> snapshots = new TreeMap<>();
    try (var store = new AgentEventSpool(Path.of(args[1]))) {
      var listener = new AgentEventSpool.Listener() {
        public void snapshot(String tab, AgentEventSpool.Snapshot value) { snapshots.put(tab, value); }
        public void applied(String tab, AgentEventSpool.Event event) {
          try { if (store.settled(tab)) throw new AssertionError("Integration exposed incomplete replay"); }
          catch (java.io.IOException error) { throw new RuntimeException(error); }
          applied.add(event.sequence());
          if (mode.equals("crash")) throw new IllegalStateException("Simulated crash after durable apply, before deletion");
        }
      };
      System.out.println("WATCHING");
      System.out.flush();
      Set<String> projects = Set.of(mode.equals("project") ? args[2] : "0123456789abcdef");
      try {
        if (mode.equals("watch")) {
          long deadline = System.nanoTime() + 20_000_000_000L;
          int count = Integer.parseInt(args[2]);
          while (applied.size() < count && System.nanoTime() < deadline) {
            store.scan(projects, listener);
            if (applied.size() < count) store.awaitChange();
          }
          if (applied.size() != count) throw new AssertionError("Missing burst events: " + applied.size());
        } else store.scan(projects, listener);
      } catch (IllegalStateException error) {
        if (!mode.equals("crash")) throw error;
        System.out.println("CRASHED_AFTER_APPLY");
      }
      if (mode.equals("ack")) snapshots.put(args[2], store.acknowledge(args[2], Set.of(Long.parseLong(args[3]))));
      for (long sequence : applied) System.out.println("APPLIED\t" + sequence);
      for (var entry : snapshots.entrySet()) {
        System.out.println("LAST\t" + entry.getValue().lastSequence());
        for (var state : entry.getValue().states().entrySet()) {
          System.out.println("STATE\t" + state.getKey() + "\t" + state.getValue().event() + "\t" + state.getValue().sequence());
        }
        for (var ready : entry.getValue().ready()) {
          System.out.println("READY\t" + ready.agent() + "\t" + ready.commit() + "\t" + ready.sequence() + "\t" + ready.summary() + "\t" + ready.scope());
        }
      }
    }
  }
}
