package org.diakonos.environment

import com.google.gson.JsonObject
import com.google.gson.JsonParser
import com.intellij.notification.Notification
import com.intellij.notification.NotificationType
import com.intellij.openapi.actionSystem.ActionUpdateThread
import com.intellij.openapi.actionSystem.AnAction
import com.intellij.openapi.actionSystem.AnActionEvent
import com.intellij.openapi.application.PathManager
import com.intellij.openapi.components.Service
import com.intellij.openapi.components.service
import com.intellij.openapi.diagnostic.Logger
import com.intellij.openapi.progress.ProgressIndicator
import com.intellij.openapi.progress.Task
import com.intellij.openapi.project.DumbAware
import com.intellij.openapi.project.Project
import com.intellij.openapi.startup.ProjectActivity
import com.intellij.openapi.ui.Messages
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.diakonos.supervisor.AgentSupervisor
import java.nio.file.Files
import java.nio.file.Path
import java.security.MessageDigest
import java.util.concurrent.CompletableFuture
import java.util.concurrent.TimeUnit

/**
 * One managed environment per project, driven by bin/diakonos-env.py.
 * Open starts the environment only; agents need an explicit Start. Closing a window does nothing,
 * so the environment and its agents keep running. Stop Project is the only stop path.
 */
@Service(Service.Level.PROJECT)
class ProjectEnvironment(private val project: Project) {
  private val controller: String get() = Path.of(PathManager.getHomePath(), "bin", "diakonos-env.py").toString()

  /** Mirrors diakonos-env.py: only enrolled projects ever reach Incus. */
  fun enrolled(): Boolean {
    val base = project.basePath ?: return false
    val real = runCatching { Path.of(base).toRealPath().toString() }.getOrNull() ?: return false
    val key = MessageDigest.getInstance("SHA-256").digest(real.toByteArray(Charsets.UTF_8))
      .joinToString("") { "%02x".format(it) }.take(16)
    return Files.isRegularFile(Path.of(System.getenv("HOME") ?: System.getProperty("user.home"), ".local/state/diakonos/environments", "$key.json"))
  }

  /** Returns the environment state: unmanaged, missing, stopped, running, ... */
  fun run(action: String): String {
    require(action in listOf("create", "ensure", "start", "stop", "status", "update", "rollback"))
    if (action == "ensure") return openingState
    return invokeController(action).get("state").asString
  }

  // Git version checks and startup activities can race on first open. Both wait
  // for the same opening start; later Git commands respect an explicit Stop.
  private val openingState: String by lazy {
    val state = invokeController("ensure").get("state").asString
    check(state == "running") { "Managed environment could not start ($state)" }
    state
  }

  // Resolve once per project window. Installation validates the enrollment before writing
  // the executable outside the repository. Failed initialization can be retried.
  private val gitAdapter: String by lazy {
    run("ensure")
    invokeController("git-adapter").get("adapter").asString
  }

  fun managedGitAdapter(): String? = if (enrolled()) gitAdapter else null

  fun details(): JsonObject = invokeController("details")

  private fun invokeController(action: String): JsonObject {
    val path = requireNotNull(project.basePath) { "Open a project directory first" }
    val process = ProcessBuilder("/usr/bin/python3", controller, action, path)
      .apply {
        if (action == "git-adapter") {
          environment()["DIAKONOS_JAVA_TMP"] = System.getProperty("java.io.tmpdir")
          environment()["DIAKONOS_IDE_TMP"] = PathManager.getTempPath()
        }
      }
      .redirectInput(ProcessBuilder.Redirect.from(java.io.File("/dev/null"))).start()
    val stdout = CompletableFuture.supplyAsync { process.inputStream.bufferedReader().readText() }
    val stderr = CompletableFuture.supplyAsync { process.errorStream.bufferedReader().readText() }
    // The controller bounds each Incus call to 60s and cleans up its own children; this is the backstop.
    if (!process.waitFor(300, TimeUnit.SECONDS)) {
      process.descendants().forEach { it.destroyForcibly() }
      process.destroyForcibly()
      error("Environment $action timed out")
    }
    check(process.exitValue() == 0) { stderr.get().ifBlank { stdout.get() }.trim().take(1000) }
    return JsonParser.parseString(stdout.get()).asJsonObject
  }
}

/** Opening a project starts its existing environment; unmanaged projects are unaffected. */
class OpenEnvironment : ProjectActivity {
  override suspend fun execute(project: Project) {
    if (project.basePath == null || !project.service<ProjectEnvironment>().enrolled()) return
    try {
      withContext(Dispatchers.IO) { project.service<ProjectEnvironment>().run("ensure") }
    }
    catch (error: Exception) {
      if (error is kotlinx.coroutines.CancellationException) throw error
      Logger.getInstance(OpenEnvironment::class.java).warn("Environment start failed", error)
      notify(project, "Environment did not start: ${error.message}", NotificationType.ERROR)
    }
  }
}

private fun notify(project: Project, text: String, type: NotificationType = NotificationType.INFORMATION) =
  Notification("Diakonos environment", "Diakonos environment", text, type).notify(project)

abstract class EnvironmentAction(private val title: String) : AnAction(), DumbAware {
  override fun getActionUpdateThread() = ActionUpdateThread.BGT
  override fun update(event: AnActionEvent) { event.presentation.isEnabled = event.project?.basePath != null }
  abstract fun perform(project: Project): String
  override fun actionPerformed(event: AnActionEvent) {
    val project = event.project ?: return
    if (!confirm(project)) return
    object : Task.Backgroundable(project, title, false) {
      override fun run(indicator: ProgressIndicator) {
        try { notify(project, "Environment ${perform(project)}") }
        catch (error: Exception) { notify(project, error.message ?: "$title failed", NotificationType.ERROR) }
      }
    }.queue()
  }
  open fun confirm(project: Project) = true
}

class CreateEnvironment : EnvironmentAction("Creating environment") {
  override fun perform(project: Project): String {
    project.service<ProjectEnvironment>().run("create")
    return project.service<ProjectEnvironment>().run("start")
  }
}

abstract class ManagedEnvironmentAction(title: String) : EnvironmentAction(title) {
  override fun update(event: AnActionEvent) {
    event.presentation.isEnabled = event.project?.service<ProjectEnvironment>()?.enrolled() == true
  }
}

class StartEnvironment : ManagedEnvironmentAction("Starting environment") {
  override fun perform(project: Project) = project.service<ProjectEnvironment>().run("start")
}

class UpdateEnvironmentBase : ManagedEnvironmentAction("Updating environment base") {
  override fun perform(project: Project): String {
    project.service<ProjectEnvironment>().run("update")
    return "base updated"
  }
}

class RollbackEnvironmentBase : ManagedEnvironmentAction("Restoring previous environment base") {
  override fun perform(project: Project): String {
    project.service<ProjectEnvironment>().run("rollback")
    return "previous base restored"
  }
}

class StopProject : ManagedEnvironmentAction("Stopping project") {
  override fun confirm(project: Project) = Messages.showOkCancelDialog(
    project, "Running agents, terminals and builds in this project's environment stop. Files are kept; " +
             "process memory and agent conversations in progress are not saved.",
    "Stop Project", "Stop", Messages.getCancelButton(), Messages.getWarningIcon()) == Messages.OK
  override fun perform(project: Project): String {
    // Validate enrollment and instance ownership before touching any agent.
    val state = project.service<ProjectEnvironment>().run("status")
    check(state != "unmanaged" && state != "missing") { "This project has no managed environment ($state)" }
    val agents = project.service<AgentSupervisor>()
    for (agent in agents.command("list").filter { it in listOf("claude", "codex") }) agents.command("stop", agent)
    return project.service<ProjectEnvironment>().run("stop")
  }
}
