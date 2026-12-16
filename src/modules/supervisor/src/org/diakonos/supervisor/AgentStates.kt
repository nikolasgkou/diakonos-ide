package org.diakonos.supervisor

import com.intellij.openapi.Disposable
import com.intellij.openapi.application.ApplicationManager
import com.intellij.openapi.components.Service
import com.intellij.openapi.diagnostic.Logger
import com.intellij.util.messages.Topic
import java.nio.file.Path
import java.nio.file.ClosedWatchServiceException
import java.util.concurrent.ConcurrentHashMap

enum class AgentPhase { RUNNING, WORKING, WAITING, DONE, ERROR, EXITED }
data class AgentState(val phase: AgentPhase = AgentPhase.EXITED, val eventNanos: Long = 0,
                      val doneNanos: Long = 0, val inputNanos: Long = 0, val deferral: String = "",
                      val editorFocused: Boolean = false, val waitingNanos: Long = 0,
                      val externalAttachNanos: Long = 0, val externalAttached: Boolean = false,
                      val readyRevision: Long = 0, val eventSequence: Long = 0, val lastHookEvent: String = "", val eventEpochNanos: Long = 0)
fun interface AgentStateListener {
  fun changed()
  companion object { val TOPIC = Topic.create("Diakonos agent state", AgentStateListener::class.java) }
}

/** Application registry shared by every project window; events contain no prompt or transcript. */
@Service(Service.Level.APP)
class AgentStates : Disposable {
  private val openProjects = ConcurrentHashMap<String, Int>()
  private val states = ConcurrentHashMap<String, AgentState>()
  private val scopedStates = ConcurrentHashMap<String, AgentState>()
  private val snapshots = ConcurrentHashMap<String, AgentEventSpool.Snapshot>()
  private val readiness = ConcurrentHashMap<String, List<AgentEventSpool.Ready>>()
  private val senders = ConcurrentHashMap<String, (String) -> Boolean>()
  private val log = Logger.getInstance(AgentStates::class.java)
  private val root = Path.of(System.getenv("DIAKONOS_STATE_HOME")
    ?: Path.of(System.getenv("HOME") ?: System.getProperty("user.home"), ".local", "state", "diakonos").toString(),
    "events", System.getProperty("diakonos.channel", "stable"))
  @Volatile private var spool: AgentEventSpool? = null
  @Volatile private var closed = false

  init {
    ApplicationManager.getApplication().executeOnPooledThread {
      try {
        if (!System.getenv("DIAKONOS_AIR_SCOPE").isNullOrEmpty()) {
          observeHostSnapshots()
          return@executeOnPooledThread
        }
        AgentEventSpool(root).use { store ->
          spool = store
          val listener = object : AgentEventSpool.Listener {
            override fun snapshot(tab: String, value: AgentEventSpool.Snapshot) {
              if (!closed) receiveSnapshot(tab, value)
            }
            override fun applied(tab: String, event: AgentEventSpool.Event) { }
          }
          while (!closed) {
            try { store.scan(openProjects.keys.toSet(), listener) }
            catch (error: Exception) { if (!closed) log.warn("Agent event scan failed; queued records retained", error) }
            if (!closed) store.awaitChange()
          }
        }
      }
      catch (_: AgentEventSpool.ConsumerBusy) { observeHostSnapshots() }
      catch (_: ClosedWatchServiceException) { }
      catch (error: Exception) { if (!closed) log.warn("Agent event consumer stopped", error) }
      finally { spool = null }
    }
  }

  private fun observeHostSnapshots() {
    while (!closed) {
      for (tab in openProjects.keys) {
        runCatching { AgentEventSpool.readHostSnapshot(root, tab) }
          .onSuccess { receiveSnapshot(tab, it) }
      }
      Thread.sleep(500)
    }
  }

  fun watchProject(key: String): AutoCloseable {
    openProjects.merge(key, 1, Int::plus)
    return AutoCloseable { openProjects.computeIfPresent(key) { _, count -> (count - 1).takeIf { it > 0 } } }
  }

  fun eventsSettled(tab: String): Boolean = runCatching { spool?.settled(tab) == true }.getOrDefault(false)

  fun state(tab: String, agent: String, scope: String? = null): AgentState {
    if (scope == null) return states["$tab/$agent"] ?: AgentState()
    return scopedStates["$tab/$agent/$scope"] ?: AgentState()
  }
  /** Keys are "tab/agent" or "tab/agent/scope". */
  fun all(): Map<String, AgentState> = states.toMap() + scopedStates.toMap()
  fun change(tab: String, agent: String, transform: (AgentState) -> AgentState) = change(tab, agent, null, transform)
  fun change(tab: String, agent: String, scope: String?, transform: (AgentState) -> AgentState) {
    var changed = false
    if (scope == null) {
      states.compute("$tab/$agent") { _, old -> transform(old ?: AgentState()).also { changed = it != old } }
    } else {
      val stateKey = "$tab/$agent/$scope"
      scopedStates.compute(stateKey) { _, old -> transform(old ?: AgentState()).also { changed = it != old } }
    }
    if (!changed) return
    ApplicationManager.getApplication().invokeLater {
      if (!closed) ApplicationManager.getApplication().messageBus.syncPublisher(AgentStateListener.TOPIC).changed()
    }
  }
  fun input(tab: String, agent: String, scope: String? = null) = change(tab, agent, scope) { it.copy(inputNanos = System.nanoTime()) }
  fun registerSender(tab: String, agent: String, sender: (String) -> Boolean): AutoCloseable = registerSender(tab, agent, null, sender)
  fun registerSender(tab: String, agent: String, scope: String?, sender: (String) -> Boolean): AutoCloseable {
    val key = stateKey(tab, agent, scope)
    senders[key] = sender
    return AutoCloseable { senders.remove(key, sender) }
  }
  private fun stateKey(tab: String, agent: String, scope: String?): String = "$tab/$agent" + (scope?.let { "/$it" } ?: "")
  fun pendingReady(tab: String, agent: String, scope: String? = null): List<AgentEventSpool.Ready> =
    readiness[tab].orEmpty().filter { it.agent() == agent && it.scope().takeIf(String::isNotEmpty) == scope }

  fun pendingReadyAgents(tab: String): Set<String> = readiness[tab].orEmpty().map { it.agent() }.toSet()

  fun completeReady(tab: String, sequences: Set<Long>) {
    val value = requireNotNull(spool) { "Agent event consumer is unavailable; READY retained" }.acknowledge(tab, sequences)
    receiveSnapshot(tab, value)
  }

  fun conflict(tab: String, sequence: Long, mainCommit: String) {
    val value = requireNotNull(spool) { "Agent event consumer is unavailable; READY retained" }.conflict(tab, sequence, mainCommit)
    receiveSnapshot(tab, value)
  }

  private fun receiveSnapshot(tab: String, value: AgentEventSpool.Snapshot) {
    snapshots.compute(tab) { _, old ->
      if (old != null && old.lastSequence() > value.lastSequence()) old else {
        value.states().forEach { (agent, state) -> receive(tab, agent, state) }
        val before = readiness.put(tab, value.ready())
        if (before != value.ready()) {
          val oldLanes = before.orEmpty().groupBy { it.agent() to it.scope() }
          val newLanes = value.ready().groupBy { it.agent() to it.scope() }
          for ((agent, scope) in oldLanes.keys + newLanes.keys) {
            if (oldLanes[agent to scope] != newLanes[agent to scope]) {
              change(tab, agent, scope.takeIf(String::isNotEmpty)) { it.copy(readyRevision = it.readyRevision + 1) }
            }
          }
        }
        value
      }
    }
  }

  fun send(tab: String, agent: String, text: String, ready: AgentEventSpool.Ready): Boolean {
    var sent = false
    ApplicationManager.getApplication().invokeAndWait {
      val scope = ready.scope().takeIf(String::isNotEmpty)
      val state = state(tab, agent, scope)
      val authorized = monotonic(ready.epochNanos())
      if (eventsSettled(tab) && state.phase == AgentPhase.DONE && state.inputNanos <= authorized &&
          state.externalAttachNanos <= authorized && !state.externalAttached && !state.editorFocused) {
        sent = senders[stateKey(tab, agent, scope)]?.invoke(text) == true
        if (sent) phase(tab, agent, AgentPhase.WORKING, scope)
      }
    }
    return sent
  }

  fun monotonic(epoch: Long): Long = if (epoch == 0L) 0L else
    (System.nanoTime() - (System.currentTimeMillis() * 1_000_000L - epoch).coerceAtLeast(0)).coerceAtLeast(1)

  fun phase(tab: String, agent: String, phase: AgentPhase, scope: String? = null) = change(tab, agent, scope) {
    val now = System.nanoTime()
    it.copy(phase = phase, eventNanos = now, doneNanos = if (phase == AgentPhase.DONE) now else it.doneNanos,
            waitingNanos = if (phase == AgentPhase.WAITING && it.phase != AgentPhase.WAITING) now else it.waitingNanos)
  }
  private fun receive(tab: String, agentKey: String, value: AgentEventSpool.State) {
    val scope = value.scope().takeIf(String::isNotEmpty)
    val agent = agentKey.substringBefore('@')
    val phase = if (agent == "codex") {
      if (value.event() == "notify") AgentPhase.DONE else return
    } else when (value.event()) {
      "UserPromptSubmit", "PreToolUse", "PostToolUse" -> AgentPhase.WORKING
      "PermissionRequest", "Notification.permission_prompt", "Notification.idle_prompt",
      "Notification.elicitation_dialog" -> AgentPhase.WAITING
      "Stop" -> AgentPhase.DONE
      "StopFailure" -> AgentPhase.ERROR
      "SessionStart" -> AgentPhase.RUNNING
      "SessionEnd" -> AgentPhase.EXITED
      else -> return
    }
    val sequenceKey = if (scope == null) "$tab/$agent" else "$tab/$agent/$scope"
    val lastSequence = if (scope == null) states[sequenceKey]?.eventSequence ?: 0
      else scopedStates[sequenceKey]?.eventSequence ?: 0
    if (value.sequence() <= lastSequence) return
    change(tab, agent, scope) { old -> old.copy(
      phase = phase, eventNanos = monotonic(value.epochNanos()), doneNanos = monotonic(value.doneEpochNanos()),
      waitingNanos = if (phase == AgentPhase.WAITING && old.phase != phase) monotonic(value.epochNanos()) else old.waitingNanos,
      eventSequence = value.sequence(), lastHookEvent = value.event(), eventEpochNanos = value.epochNanos())
    }
  }
  override fun dispose() {
    closed = true
    spool?.requestStop()
  }
}
