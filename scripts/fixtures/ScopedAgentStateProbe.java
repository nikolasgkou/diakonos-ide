import com.intellij.openapi.application.Application;
import com.intellij.openapi.application.ApplicationManager;
import com.intellij.util.messages.MessageBus;
import java.lang.reflect.Proxy;
import java.util.concurrent.CompletableFuture;
import org.diakonos.supervisor.AgentPhase;
import org.diakonos.supervisor.AgentState;
import org.diakonos.supervisor.AgentStateListener;
import org.diakonos.supervisor.AgentStates;

/** Run with the compiled supervisor classes and IntelliJ runtime on the classpath. */
class ScopedAgentStateProbe {
  public static void main(String[] args) throws Exception {
    var loader = ScopedAgentStateProbe.class.getClassLoader();
    var bus = (MessageBus) Proxy.newProxyInstance(loader, new Class<?>[]{MessageBus.class},
        (proxy, method, values) -> (AgentStateListener) () -> {});
    var application = (Application) Proxy.newProxyInstance(loader, new Class<?>[]{Application.class},
        (proxy, method, values) -> switch (method.getName()) {
          case "executeOnPooledThread" -> CompletableFuture.completedFuture(null);
          case "getMessageBus" -> bus;
          case "invokeLater" -> null;
          default -> throw new AssertionError(method.getName());
        });
    var field = ApplicationManager.class.getDeclaredField("ourApplication");
    field.setAccessible(true);
    field.set(null, application);

    var states = new AgentStates();
    var completedAndFocused = new AgentState(AgentPhase.DONE, 12, 12, 7, "",
        true, 0, 9, false, 0, 1, "done", 1);
    states.change("project", "codex", state -> completedAndFocused);
    states.change("project", "codex", "first", state -> {
      if (state.getPhase() != AgentPhase.EXITED || state.getDoneNanos() != 0 ||
          state.getInputNanos() != 0 || state.getEditorFocused()) {
        throw new AssertionError("A fresh lane inherited base agent state");
      }
      return completedAndFocused;
    });
    var first = states.state("project", "codex", "first");
    var second = states.state("project", "codex", "second");
    if (first.getPhase() != AgentPhase.DONE || !first.getEditorFocused() ||
        second.getPhase() != AgentPhase.EXITED || second.getEditorFocused() ||
        second.getDoneNanos() != 0 || second.getInputNanos() != 0) {
      throw new AssertionError("One lane affected another lane");
    }
    System.out.println("Scoped agent state isolation passed");
  }
}
