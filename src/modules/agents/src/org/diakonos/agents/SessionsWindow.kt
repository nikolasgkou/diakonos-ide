package org.diakonos.agents

import com.intellij.openapi.application.ApplicationManager
import com.intellij.openapi.components.service
import com.intellij.openapi.components.Service
import com.intellij.openapi.Disposable
import com.intellij.openapi.util.Disposer
import com.intellij.openapi.project.DumbAware
import com.intellij.openapi.project.Project
import com.intellij.openapi.project.ProjectManager
import com.intellij.openapi.wm.*
import com.intellij.ui.content.ContentFactory
import com.intellij.util.Consumer
import org.diakonos.supervisor.*
import java.awt.BorderLayout
import java.awt.GridLayout
import java.awt.event.MouseAdapter
import java.awt.event.MouseEvent
import javax.swing.*
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicBoolean
import java.nio.file.Path
import java.security.MessageDigest

private sealed interface SessionEntry { val project: Project }
private data class SessionRow(override val project: Project, val agent: String, val state: AgentState, val scope: String?) : SessionEntry {
  private val label: String = run {
    val name = safeName(project.service<SessionCard>().state.name.ifBlank { project.name })
    val reason = state.deferral.takeIf { it.isNotBlank() }?.let { " · $it" } ?: ""
    val unread = if (!state.editorFocused && ApplicationManager.getApplication().service<SessionsAttention>()
        .unread(project, agent, scope)) "● " else ""
    "$unread$name · $agent · ${state.phase.name.lowercase()}$reason"
  }

  override fun toString(): String = label
}
private data class DispatchRow(override val project: Project, val issue: String, val state: String,
                               val scope: String?, val phases: List<String>, val stale: Boolean) : SessionEntry {
  private val label: String = run {
    val name = safeName(project.service<SessionCard>().state.name.ifBlank { project.name })
    val agents = phases.takeIf { it.isNotEmpty() }?.joinToString(" · ")?.let { " · $it" } ?: ""
    "$name · $issue · $state$agents" + if (stale) " · refresh unavailable" else ""
  }

  override fun toString(): String = label
}

private data class QueueUnavailableRow(override val project: Project) : SessionEntry {
  private val label: String = run {
    val name = safeName(project.service<SessionCard>().state.name.ifBlank { project.name })
    "$name · queue unavailable"
  }

  override fun toString(): String = label
}

private fun rows(): List<SessionRow> {
  val states = ApplicationManager.getApplication().service<AgentStates>()
  return ProjectManager.getInstance().openProjects.filter { !it.isDisposed && it.basePath != null }.flatMap { project ->
    val scope = project.service<AgentWorktrees>().projectScope
    listOf("claude", "codex").map { SessionRow(project, it, states.state(projectKey(project), it, scope), scope) }
  }.sortedBy { if (it.state.phase == AgentPhase.WAITING) 0 else 1 }
}

private fun dispatchDatabase(project: Project): Path? = runCatching {
  val root = Path.of(project.basePath ?: throw IllegalStateException("Project has no base path")).toRealPath()
  val key = MessageDigest.getInstance("SHA-256").digest(root.toString().toByteArray(Charsets.UTF_8))
    .joinToString("") { "%02x".format(it) }.take(16)
  val stateHome = System.getenv("XDG_STATE_HOME")?.takeIf { it.isNotBlank() }?.let { Path.of(it) }
    ?: Path.of(System.getProperty("user.home"), ".local", "state")
  stateHome.resolve("diakonos/product-runs").resolve(key).resolve("dispatch.sqlite")
}.getOrNull()

class SessionsWindow : ToolWindowFactory, DumbAware {
  override fun createToolWindowContent(project: Project, toolWindow: ToolWindow) {
    val card = project.service<SessionCard>()
    val name = JTextField(card.state.name)
    val goal = JTextArea(card.state.goal, 3, 24).apply { lineWrap = true; wrapStyleWord = true }
    val completion = JTextField(card.state.completion)
    val fields = JPanel(GridLayout(0, 2, 6, 6)).apply {
      add(JLabel("Session name")); add(name)
      add(JLabel("Goal")); add(JScrollPane(goal))
      add(JLabel("Completion")); add(completion)
    }
    val save = JButton("Save session card").apply {
      addActionListener {
        card.state.name = name.text
        card.state.goal = goal.text
        card.state.completion = completion.text
        ApplicationManager.getApplication().messageBus.syncPublisher(AgentStateListener.TOPIC).changed()
      }
    }
    val model = DefaultListModel<SessionEntry>()
    val sessions = JList(model)
    val snapshots = mutableMapOf<Project, List<DispatchQueueReader.Job>>()
    val stale = mutableSetOf<Project>()
    val queueRefreshInFlight = AtomicBoolean()
    fun render() {
      if (!toolWindow.isVisible) return
      val states = ApplicationManager.getApplication().service<AgentStates>()
      val attention = ApplicationManager.getApplication().service<SessionsAttention>()
      val dispatch = snapshots.flatMap { (openProject, jobs) ->
        if (openProject.isDisposed) emptyList() else jobs.map { job ->
          val phases = if (job.scope() == null) emptyList() else listOf("claude", "codex").mapNotNull { agent ->
            val state = states.state(projectKey(openProject), agent, job.scope())
            if (state.eventNanos == 0L && state.eventSequence == 0L && state.deferral.isBlank()) null
            else (if (!state.editorFocused && attention.unread(openProject, agent, job.scope())) "● " else "") +
              "$agent ${state.phase.name.lowercase()}" +
              state.deferral.takeIf { it.isNotBlank() }?.let { " ($it)" }.orEmpty()
          }
          DispatchRow(openProject, job.issue(), job.state(), job.scope(), phases, openProject in stale)
        }
      }
      val unavailable = stale.filter { !it.isDisposed && snapshots[it].isNullOrEmpty() }
        .map(::QueueUnavailableRow)
      val next = rows() + dispatch + unavailable
      val current = model.elements().toList()
      if (current.map { it.project to it.toString() } == next.map { it.project to it.toString() }) return
      val selected = sessions.selectedValue
      model.clear()
      next.forEach { model.addElement(it) }
      val restored = next.firstOrNull { candidate ->
        when {
          selected is SessionRow && candidate is SessionRow ->
            candidate.project == selected.project && candidate.agent == selected.agent && candidate.scope == selected.scope
          selected is DispatchRow && candidate is DispatchRow ->
            candidate.project == selected.project && candidate.issue == selected.issue
          else -> false
        }
      }
      if (restored != null) sessions.setSelectedValue(restored, true)
    }
    fun refreshQueue() {
      if (!toolWindow.isVisible || !queueRefreshInFlight.compareAndSet(false, true)) return
      val projects = ProjectManager.getInstance().openProjects.filter { !it.isDisposed && it.basePath != null }
      ApplicationManager.getApplication().executeOnPooledThread {
        val updated = projects.associateWith { openProject ->
          dispatchDatabase(openProject)?.let { DispatchQueueReader.read(it) }
        }
        ApplicationManager.getApplication().invokeLater {
          queueRefreshInFlight.set(false)
          if (Disposer.isDisposed(toolWindow.disposable)) return@invokeLater
          snapshots.keys.retainAll(projects)
          stale.retainAll(projects)
          for ((openProject, jobs) in updated) {
            if (jobs == null) stale.add(openProject)
            else {
              snapshots[openProject] = jobs
              stale.remove(openProject)
            }
          }
          render()
        }
      }
    }
    sessions.addMouseListener(object : MouseAdapter() {
      override fun mouseClicked(event: MouseEvent) {
        if (event.clickCount == 2) (sessions.selectedValue as? SessionRow)?.let {
          if (!it.project.isDisposed && it.state.phase != AgentPhase.EXITED) {
            WindowManager.getInstance().getFrame(it.project)?.toFront()
            it.project.service<AgentTabs>().open(it.agent, scope = it.scope)
          }
        }
      }
    })
    ApplicationManager.getApplication().messageBus.connect(toolWindow.disposable)
      .subscribe(AgentStateListener.TOPIC, AgentStateListener { render() })
    val timer = Timer(5000) { refreshQueue() }.apply { initialDelay = 0; start() }
    Disposer.register(toolWindow.disposable, Disposable { timer.stop() })
    val panel = JPanel(BorderLayout(6, 6)).apply {
      add(JPanel(BorderLayout()).apply { add(fields); add(save, BorderLayout.SOUTH) }, BorderLayout.NORTH)
      add(JScrollPane(sessions), BorderLayout.CENTER)
    }
    render()
    toolWindow.contentManager.addContent(ContentFactory.getInstance().createContent(panel, "", false))
  }
}

class SessionsStatusFactory : StatusBarWidgetFactory {
  override fun getId() = "DiakonosSessions"
  override fun getDisplayName() = "Diakonos sessions"
  override fun createWidget(project: Project): StatusBarWidget = SessionsStatus(project)
}
private class SessionsStatus(private val project: Project) : StatusBarWidget, StatusBarWidget.TextPresentation {
  override fun ID() = "DiakonosSessions"
  override fun getPresentation(): StatusBarWidget.WidgetPresentation = this
  override fun getText(): String {
    val waiting = rows().filter { it.state.phase == AgentPhase.WAITING }
    return if (waiting.isEmpty()) "Sessions" else "${waiting.size} waiting · ${waiting.first().project.name}"
  }
  override fun getAlignment() = 0.5f
  override fun getTooltipText() = rows().filter { it.state.phase == AgentPhase.WAITING }.joinToString("; ").ifBlank { "Diakonos sessions" }
  override fun getClickConsumer(): Consumer<MouseEvent> = Consumer {
    ToolWindowManager.getInstance(project).getToolWindow("Sessions")?.activate(null)
  }
  override fun install(statusBar: StatusBar) {
    ApplicationManager.getApplication().messageBus.connect(this)
      .subscribe(AgentStateListener.TOPIC, AgentStateListener { statusBar.updateWidget(ID()) })
  }
}

private val SAFE_AGENT = Regex("claude|codex")
private val SAFE_SCOPE = Regex("[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
private fun safeName(name: String): String = name.filter { it.isLetterOrDigit() || it in " ._-" }.take(40).ifBlank { "Diakonos" }

@Service(Service.Level.APP)
class SessionsAttention : Disposable {
  private val finishes = FinishAttention(System.currentTimeMillis() * 1_000_000L)
  private val previous = mutableMapOf<String, Long>()
  private val notified = mutableMapOf<String, Long>()
  private val processes = ConcurrentHashMap.newKeySet<Process>()
  private val ticker = com.intellij.util.concurrency.AppExecutorUtil.getAppScheduledExecutorService()
    .scheduleWithFixedDelay({ runCatching { checkFinishes() } }, 5, 5, java.util.concurrent.TimeUnit.SECONDS)

  fun unread(project: Project, agent: String, scope: String? = null): Boolean =
    finishes.unread(stateKey(project, agent, scope))

  private fun stateKey(project: Project, agent: String, scope: String?) =
    "${projectKey(project)}/$agent" + (scope?.let { "/$it" } ?: "")

  private fun notify(title: String, body: String, project: Project, agent: String, scope: String?) {
    ApplicationManager.getApplication().executeOnPooledThread {
      runCatching {
        val process = ProcessBuilder("notify-send", "--app-name=Diakonos", "--action=focus=Open",
          "--wait", "--expire-time=30000", "--", title, body).start()
        processes.add(process)
        try {
          val action = process.inputStream.bufferedReader().readLine()
          if (action == "focus") ApplicationManager.getApplication().invokeLater {
            if (!project.isDisposed) project.service<AgentTabs>().focus(agent, scope)
          }
        } finally { processes.remove(process); process.destroy() }
      }.onFailure { com.intellij.openapi.diagnostic.Logger.getInstance(SessionsAttention::class.java)
        .warn("Desktop notification failed", it) }
    }
  }

  // Runs on the timer and on state events; reads only in-memory state.
  private fun checkFinishes() {
    val projects = ProjectManager.getInstance().openProjects.filter { !it.isDisposed && it.basePath != null }
      .associateBy { projectKey(it) }
    var announced = false
    for ((key, state) in ApplicationManager.getApplication().service<AgentStates>().all()) {
      val parts = key.split('/')
      val agent = parts.getOrNull(1) ?: continue
      val scope = parts.getOrNull(2)
      val project = projects[parts[0]] ?: continue
      if (parts.size > 3 || !SAFE_AGENT.matches(agent) || (scope != null && !SAFE_SCOPE.matches(scope))) continue
      val fire = finishes.update(key, state.phase == AgentPhase.DONE, state.eventSequence, state.eventEpochNanos,
        state.editorFocused, System.nanoTime())
      if (!fire) continue
      announced = true
      val name = safeName(project.service<SessionCard>().state.name.ifBlank { project.name })
      notify(name, if (scope == null) "$agent has finished" else "$agent has finished an issue lane", project, agent, scope)
    }
    if (announced) ApplicationManager.getApplication().invokeLater {
      ApplicationManager.getApplication().messageBus.syncPublisher(AgentStateListener.TOPIC).changed()
    }
  }

  init {
    ApplicationManager.getApplication().messageBus.connect(this).subscribe(AgentStateListener.TOPIC, AgentStateListener {
      ApplicationManager.getApplication().executeOnPooledThread { runCatching { checkFinishes() } }
      for (row in rows()) {
        val key = stateKey(row.project, row.agent, row.scope)
        val before = previous.put(key, row.state.waitingNanos)
        if (row.state.phase != AgentPhase.WAITING || before == row.state.waitingNanos || row.state.editorFocused) continue
        val now = System.nanoTime()
        if (now - (notified[key] ?: 0L) < 30_000_000_000L) continue
        notified[key] = now
        val name = safeName(row.project.service<SessionCard>().state.name.ifBlank { row.project.name })
        notify(name, "${row.agent} is waiting for you", row.project, row.agent, row.scope)
      }
    })
  }
  override fun dispose() { ticker.cancel(false); processes.forEach { it.destroy() } }
}
