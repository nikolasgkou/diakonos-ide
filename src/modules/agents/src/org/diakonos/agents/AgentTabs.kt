package org.diakonos.agents

import com.intellij.openapi.actionSystem.AnAction
import com.intellij.openapi.actionSystem.AnActionEvent
import com.intellij.openapi.application.ApplicationManager
import com.intellij.openapi.components.Service
import com.intellij.openapi.components.service
import com.intellij.openapi.fileEditor.*
import com.intellij.openapi.fileEditor.impl.FileEditorManagerImpl
import com.intellij.openapi.fileEditor.impl.EditorsSplitters
import com.intellij.ui.docking.DockManager
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeout
import com.intellij.openapi.application.EDT
import com.intellij.openapi.project.DumbAware
import com.intellij.openapi.project.Project
import com.intellij.openapi.startup.ProjectActivity
import com.intellij.openapi.ui.Messages
import com.intellij.openapi.util.UserDataHolderBase
import com.intellij.openapi.vfs.VirtualFile
import com.intellij.openapi.vfs.VirtualFileManager
import com.intellij.openapi.vfs.VirtualFileSystem
import com.intellij.openapi.vfs.DeprecatedVirtualFileSystem
import com.intellij.openapi.vfs.NonPhysicalFileSystem
import java.nio.file.Path
import java.security.MessageDigest
import java.util.concurrent.ConcurrentHashMap
import com.intellij.testFramework.LightVirtualFile
import com.intellij.terminal.frontend.toolwindow.TerminalToolWindowTabsManager
import com.intellij.terminal.frontend.view.TerminalViewSessionState
import org.diakonos.supervisor.AgentReadyRequests
import org.diakonos.supervisor.AgentSupervisor
import org.diakonos.supervisor.ScopedIdeActivity
import org.diakonos.supervisor.AgentWorktrees
import org.diakonos.supervisor.AgentStates
import org.diakonos.supervisor.AgentPhase
import org.diakonos.supervisor.AgentStateListener
import org.jetbrains.plugins.terminal.startup.TerminalProcessType
import java.beans.PropertyChangeListener
import javax.swing.JComponent
import javax.swing.SwingUtilities
import java.awt.KeyboardFocusManager

internal fun projectKey(project: Project): String =
  MessageDigest.getInstance("SHA-256").digest(project.service<AgentWorktrees>().root.toString().toByteArray())
    .joinToString("") { "%02x".format(it) }.take(16)

internal class AgentFile(val projectId: String, val agent: String, val scope: String? = null) : LightVirtualFile("Diakonos · $agent") {
  override fun getFileSystem(): VirtualFileSystem = VirtualFileManager.getInstance().getFileSystem("diakonos-agent")
  override fun getPath(): String = if (scope == null) "$projectId/$agent" else "$projectId/$scope/$agent"
  override fun getPresentableUrl(): String = name
  init {
    isWritable = false
    putUserData(FileEditorManagerKeys.FORBID_PREVIEW_TAB, true)
    putUserData(FileEditorManagerKeys.FORBID_TAB_SPLIT, true)
    putUserData(FileEditorManagerKeys.REOPEN_WINDOW, false)
    putUserData(FileEditorManagerKeys.WINDOW_DIMENSION_KEY, "diakonos-agent-$projectId-$agent")
  }
}

/** Stable non-physical URLs let the platform persist its own detached editor layout. */
class AgentFileSystem : DeprecatedVirtualFileSystem(), NonPhysicalFileSystem {
  private val files = ConcurrentHashMap<String, VirtualFile>()
  override fun getProtocol() = "diakonos-agent"
  override fun findFileByPath(path: String): VirtualFile? {
    val key = path.trimStart('/')
    val legacy = Regex("([0-9a-f]{16})/(claude|codex)").matchEntire(key)
    if (legacy != null) return files.computeIfAbsent(key) { AgentFile(legacy.groupValues[1], legacy.groupValues[2]) }
    val scoped = Regex("([0-9a-f]{16})/([0-9a-f-]{36})/(claude|codex)").matchEntire(key) ?: return null
    val scope = runCatching { java.util.UUID.fromString(scoped.groupValues[2]).toString() }.getOrNull()
      ?.takeIf { it == scoped.groupValues[2] } ?: return null
    return files.computeIfAbsent(key) { AgentFile(scoped.groupValues[1], scoped.groupValues[3], scope) }
  }
  override fun refresh(asynchronous: Boolean) {}
  override fun refreshAndFindFileByPath(path: String) = findFileByPath(path)
  override fun isReadOnly() = true
  override fun deleteFile(requestor: Any?, file: VirtualFile): Unit = error("Agent files are non-physical")
  override fun moveFile(requestor: Any?, file: VirtualFile, parent: VirtualFile): Unit = error("Agent files are non-physical")
  override fun renameFile(requestor: Any?, file: VirtualFile, name: String): Unit = error("Agent files are non-physical")
  override fun createChildFile(requestor: Any?, parent: VirtualFile, name: String): VirtualFile = error("Agent files are non-physical")
  override fun createChildDirectory(requestor: Any?, parent: VirtualFile, name: String): VirtualFile = error("Agent files are non-physical")
  override fun copyFile(requestor: Any?, file: VirtualFile, parent: VirtualFile, name: String): VirtualFile = error("Agent files are non-physical")
}

@Service(Service.Level.PROJECT)
class AgentTabs(private val project: Project) {
  init {
    ApplicationManager.getApplication().messageBus.connect(project).subscribe(AgentStateListener.TOPIC, AgentStateListener {
      if (!project.isDisposed) {
        val manager = FileEditorManager.getInstance(project) as FileEditorManagerImpl
        manager.openFiles.filterIsInstance<AgentFile>().forEach { manager.updateFilePresentation(it) }
      }
    })
  }
  private fun file(agent: String, scope: String? = null): VirtualFile {
    val lane = scope ?: project.service<AgentWorktrees>().projectScope
    val path = if (lane == null) "${projectKey(project)}/$agent" else "${projectKey(project)}/$lane/$agent"
    return requireNotNull(VirtualFileManager.getInstance().getFileSystem("diakonos-agent").findFileByPath(path))
  }

  fun open(agent: String, reconnect: Boolean = false, scope: String? = null) {
    if (project.isDisposed) return
    val file = file(agent, scope)
    val manager = FileEditorManager.getInstance(project) as FileEditorManagerImpl
    val replacing = reconnect || manager.getEditorList(file).any { it is AgentEditor && it.terminated }
    if (replacing) {
      manager.closeFile(file, moveFocus = false, closeAllCopies = true)
    }
    manager.openFileInNewWindow(file, reuseOpen = true)
    manager.getAllSplitters().flatMap { it.windows().toList() }.firstOrNull { file in it.fileList }?.setFilePinned(file, true)
  }

  fun focus(agent: String, scope: String? = null) {
    open(agent, scope = scope)
    val manager = FileEditorManager.getInstance(project) as FileEditorManagerImpl
    val component = manager.getEditorList(file(agent, scope)).firstOrNull()?.component ?: return
    val window = SwingUtilities.getWindowAncestor(component) ?: return
    window.toFront()
    component.requestFocusInWindow()
    val title = (window as? java.awt.Frame)?.title ?: return
    ApplicationManager.getApplication().executeOnPooledThread { org.diakonos.supervisor.DiakonosDesktop.focus(title) }
  }

  fun perform(action: String, agent: String, scope: String? = null, issue: String? = null) {
    val lane = scope ?: project.service<AgentWorktrees>().projectScope
    ApplicationManager.getApplication().executeOnPooledThread {
      try {
        if (action == "ready") {
          project.service<AgentReadyRequests>().request(agent, lane)
          return@executeOnPooledThread
        }
        val states = ApplicationManager.getApplication().service<AgentStates>()
        // A restored tab can finish its failed attach before Terminal installs its
        // termination callback. Explicitly starting an exited unit must reconnect it.
        val stateKey = projectKey(project)
        val reconnect = action == "start" && states.state(stateKey, agent, lane).phase == AgentPhase.EXITED
        val output = project.service<AgentSupervisor>().command(action, agent, lane, issue)
        if (action == "stop" || states.state(stateKey, agent, lane).phase == AgentPhase.EXITED) {
          states.phase(stateKey, agent, if (action == "start") AgentPhase.RUNNING else AgentPhase.EXITED, lane)
        }
        ApplicationManager.getApplication().invokeLater {
          if (!project.isDisposed) {
            if (action == "start") {
              if ("air-app-server" !in output) open(agent, reconnect, lane)
            }
            else (FileEditorManager.getInstance(project) as FileEditorManagerImpl)
              .closeFile(file(agent, lane), moveFocus = false, closeAllCopies = true)
          }
        }
      }
      catch (error: Exception) {
        ApplicationManager.getApplication().invokeLater {
          if (!project.isDisposed) Messages.showErrorDialog(project, error.message ?: "Agent operation failed", "Diakonos agents")
        }
      }
    }
  }
}

class AgentEditorProvider : FileEditorProvider, DumbAware {
  override fun accept(project: Project, file: VirtualFile) = file is AgentFile && file.projectId == projectKey(project)
  override fun createEditor(project: Project, file: VirtualFile): FileEditor = AgentEditor(project, file as AgentFile)
  override fun getEditorTypeId() = "diakonos-agent"
  override fun getPolicy() = FileEditorPolicy.HIDE_DEFAULT_EDITOR
}

private class AgentEditor(project: Project, private val file: AgentFile) : UserDataHolderBase(), FileEditor {
  private val states = ApplicationManager.getApplication().service<AgentStates>()
  private val manager = TerminalToolWindowTabsManager.getInstance(project)
  private val activityScope = file.scope?.also { ScopedIdeActivity.publish(file.projectId, file.agent, it) }
  private val tab = manager.createTabBuilder()
    .workingDirectory(project.service<AgentSupervisor>().workingDirectory(file.agent, file.scope))
    .shellCommand(project.service<AgentSupervisor>().attachCommand(file.agent, file.scope))
    .processType(TerminalProcessType.NON_SHELL)
    .tabName(file.name)
    .requestFocus(false)
    .shouldAddToToolWindow(false)
    .closeOnProcessTermination(false)
    .createTab()

  val terminated: Boolean get() = tab.view.sessionState.value == TerminalViewSessionState.Terminated
  private val focusListener = PropertyChangeListener {
    val owner = KeyboardFocusManager.getCurrentKeyboardFocusManager().permanentFocusOwner
    val focused = owner != null && SwingUtilities.isDescendingFrom(owner, tab.view.component) &&
      KeyboardFocusManager.getCurrentKeyboardFocusManager().focusedWindow == SwingUtilities.getWindowAncestor(tab.view.component)
    states.change(file.projectId, file.agent, file.scope) { it.copy(editorFocused = focused) }
    activityScope?.let { ScopedIdeActivity.publish(file.projectId, file.agent, it, focused = focused) }
  }
  private val sender = states.registerSender(file.projectId, file.agent, file.scope) { text ->
    tab.view.createSendTextBuilder().requireBracketedPasteMode().shouldExecute().trySend(text)
  }

  init {
    project.service<AgentTabs>() // Restored native editors also need the state subscription.
    putUserData(FileEditorManagerKeys.SINGLETON_EDITOR_IN_WINDOW, true)
    tab.view.addInputInterceptor(this) {
      states.input(file.projectId, file.agent, file.scope)
      // Publish before forwarding the input. If publication fails, do not send it.
      val scope = activityScope
      scope != null && runCatching {
        ScopedIdeActivity.publish(file.projectId, file.agent, scope, focused = true, input = true)
      }.isFailure
    }
    KeyboardFocusManager.getCurrentKeyboardFocusManager().addPropertyChangeListener("permanentFocusOwner", focusListener)
    KeyboardFocusManager.getCurrentKeyboardFocusManager().addPropertyChangeListener("focusedWindow", focusListener)
  }

  override fun getComponent(): JComponent = tab.view.component
  override fun getPreferredFocusedComponent(): JComponent = tab.view.preferredFocusableComponent
  override fun getName(): String = file.name
  override fun getFile(): VirtualFile = file
  override fun setState(state: FileEditorState) {}
  override fun isModified() = false
  override fun isValid() = true
  override fun addPropertyChangeListener(listener: PropertyChangeListener) {}
  override fun removePropertyChangeListener(listener: PropertyChangeListener) {}
  // Closing only kills dtach's attacher; systemd owns the persistent master/TUI.
  override fun dispose() {
    sender.close()
    KeyboardFocusManager.getCurrentKeyboardFocusManager().removePropertyChangeListener("permanentFocusOwner", focusListener)
    KeyboardFocusManager.getCurrentKeyboardFocusManager().removePropertyChangeListener("focusedWindow", focusListener)
    states.change(file.projectId, file.agent, file.scope) { it.copy(editorFocused = false) }
    manager.closeTab(tab)
    activityScope?.let { ScopedIdeActivity.publish(file.projectId, file.agent, it, focused = false) }
  }
}

class ReattachAgents : ProjectActivity {
  override suspend fun execute(project: Project) {
    ApplicationManager.getApplication().service<AgentStates>()
    ApplicationManager.getApplication().service<SessionsAttention>()
    try {
      val manager = FileEditorManager.getInstance(project) as FileEditorManagerImpl
      manager.waitInitialization()
      val migration = project.service<AgentWindowMigration>()
      val running = withContext(Dispatchers.IO) { project.service<AgentSupervisor>().command("list") }
      if (running.isEmpty() && migration.state.migrated) return
      withTimeout(30_000) {
        // Project activities can precede native detached-window restoration. Register its
        // idempotent factory only once the main editor has been installed in the frame.
        while (!withContext(Dispatchers.EDT) {
          manager.getAllSplitters().isNotEmpty() && manager.mainSplitters.isShowing
        }) delay(25)
        withContext(Dispatchers.EDT) { manager.initDockableContentFactory() }
        // Native containers initially have no windows while their saved files resolve.
        // Wait for actual completion, rather than racing them with a second agent tab.
        while (withContext(Dispatchers.EDT) {
          DockManager.getInstance(project).containers.any {
            val splitters = it.containerComponent as? EditorsSplitters
            splitters != null && !it.isEmpty &&
              (splitters.windows().none() || splitters.windows().any { window -> window.fileList.isEmpty() })
          }
        }) delay(25)
        withContext(Dispatchers.EDT) {
          if (!project.isDisposed) migration.migrate(project, manager)
        }
        val live = withContext(Dispatchers.IO) { project.service<AgentSupervisor>().command("list") }
        withContext(Dispatchers.EDT) {
          if (!project.isDisposed) live.filter { it in listOf("claude", "codex") }
            .forEach { project.service<AgentTabs>().open(it) }
        }
      }
    }
    catch (error: CancellationException) {
      throw error
    }
    catch (error: Exception) {
      com.intellij.openapi.diagnostic.Logger.getInstance(ReattachAgents::class.java).warn("Agent discovery failed", error)
    }
  }
}

abstract class AgentAction(private val action: String, private val agent: String) : AnAction(), DumbAware {
  override fun actionPerformed(event: AnActionEvent) {
    event.project?.service<AgentTabs>()?.perform(action, agent)
  }
}
class StartClaude : AgentAction("start", "claude")
class StartCodex : AgentAction("start", "codex")
class StopClaude : AgentAction("stop", "claude")
class StopCodex : AgentAction("stop", "codex")

class IntegrateClaudeNow : AgentAction("ready", "claude")
class IntegrateCodexNow : AgentAction("ready", "codex")
