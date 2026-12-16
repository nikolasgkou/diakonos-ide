package org.diakonos.agents

import com.intellij.openapi.application.PathManager
import com.intellij.openapi.components.service
import com.intellij.openapi.project.Project
import org.diakonos.environment.ProjectEnvironment
import org.diakonos.supervisor.AgentSupervisor
import org.jetbrains.plugins.terminal.startup.MutableShellExecOptions
import org.jetbrains.plugins.terminal.startup.ShellExecCommandImpl
import org.jetbrains.plugins.terminal.startup.ShellExecOptionsCustomizer
import java.nio.file.Path
import com.intellij.openapi.actionSystem.ActionUpdateThread
import com.intellij.openapi.actionSystem.AnAction
import com.intellij.openapi.actionSystem.AnActionEvent
import com.intellij.openapi.project.DumbAware
import com.intellij.terminal.frontend.toolwindow.TerminalToolWindowTabsManager
import org.jetbrains.plugins.terminal.startup.TerminalProcessType

/** Project terminals use the environment's login shell. Agent tabs already have an attach transport. */
class ManagedTerminal : ShellExecOptionsCustomizer {
  override fun customizeExecOptions(project: Project, shellExecOptions: MutableShellExecOptions) {
    if (!project.service<ProjectEnvironment>().enrolled()) return
    val command = shellExecOptions.execCommand.command
    if (listOf("claude", "codex").any { command == signInCommand(project, it) }) return
    val supervisor = project.service<AgentSupervisor>()
    if (command == supervisor.attachCommand("claude") || command == supervisor.attachCommand("codex")) return

    val controller = Path.of(PathManager.getHomePath(), "bin", "diakonos-env.py").toString()
    // The IDE may have injected a host-only shell init script. Start the base image's own shell.
    val route = listOf("/usr/bin/python3", "-I", controller, "exec", supervisor.projectPath,
                       "--cwd", shellExecOptions.workingDirectory.toString(), "--", "/bin/bash", "-il")
    shellExecOptions.setExecCommand(ShellExecCommandImpl(route))
  }
}

private fun signInProject(project: Project): Path {
  val path = Path.of(requireNotNull(project.basePath)).toAbsolutePath().normalize()
  return if (path.parent?.fileName?.toString() == ".worktrees" && path.fileName.toString() in listOf("claude", "codex"))
    path.parent.parent else path
}

private fun signInCommand(project: Project, provider: String): List<String> =
  listOf("/usr/bin/python3", "-I", Path.of(PathManager.getHomePath(), "bin", "diakonos-env.py").toString(),
         "login", signInProject(project).toString(), provider)

abstract class SubscriptionSignIn(private val provider: String) : AnAction(), DumbAware {
  override fun getActionUpdateThread() = ActionUpdateThread.BGT

  override fun update(event: AnActionEvent) {
    val path = event.project?.takeIf { it.basePath != null }?.let { signInProject(it) }
    val accountHome = System.getenv("HOME") ?: System.getProperty("user.home")
    val catalog = Path.of(accountHome, ".local/share/diakonos/projects")
    event.presentation.isEnabled = path != null && path.parent?.parent == catalog
  }

  override fun actionPerformed(event: AnActionEvent) {
    val project = event.project ?: return
    TerminalToolWindowTabsManager.getInstance(project).createTabBuilder()
      .workingDirectory(signInProject(project).toString())
      .shellCommand(signInCommand(project, provider))
      .processType(TerminalProcessType.NON_SHELL)
      .tabName("Sign in to " + provider.replaceFirstChar { it.uppercase() })
      .requestFocus(true)
      .closeOnProcessTermination(false)
      .createTab()
  }
}

class SignInClaude : SubscriptionSignIn("claude")
class SignInCodex : SubscriptionSignIn("codex")
