package org.diakonos.environment

import com.google.gson.JsonObject
import com.google.gson.JsonParser
import com.intellij.ide.impl.ProjectUtil
import com.intellij.openapi.actionSystem.ActionUpdateThread
import com.intellij.openapi.actionSystem.AnAction
import com.intellij.openapi.actionSystem.AnActionEvent
import com.intellij.openapi.application.PathManager
import com.intellij.openapi.components.service
import com.intellij.openapi.fileEditor.FileDocumentManager
import com.intellij.openapi.progress.ProgressIndicator
import com.intellij.openapi.progress.Task
import com.intellij.openapi.project.DumbAware
import com.intellij.openapi.project.Project
import com.intellij.openapi.ui.Messages
import com.intellij.openapi.ui.popup.JBPopupFactory
import java.io.File
import java.nio.file.Files
import java.nio.file.LinkOption.NOFOLLOW_LINKS
import java.nio.file.Path
import java.time.ZoneId
import java.time.format.DateTimeFormatter

private fun snapshotCommand(action: String, argument: String): JsonObject {
  val controller = Path.of(PathManager.getHomePath(), "bin", "diakonos-env.py")
  val process = ProcessBuilder("/usr/bin/python3", "-I", controller.toString(), action, argument)
    .redirectInput(ProcessBuilder.Redirect.from(File("/dev/null"))).redirectErrorStream(true).start()
  val output = process.inputStream.bufferedReader().use { it.readText() }
  check(process.waitFor() == 0) { output.trim().takeLast(2000) }
  return JsonParser.parseString(output).asJsonObject
}

class SnapshotEnvironment : ManagedEnvironmentAction("Taking local snapshot") {
  override fun confirm(project: Project): Boolean {
    val root = Path.of(project.basePath ?: return false)
    val documents = FileDocumentManager.getInstance()
    if (documents.unsavedDocuments.any { document ->
        documents.getFile(document)?.let { it.isInLocalFileSystem && it.toNioPath().startsWith(root) } == true
      }) {
      Messages.showWarningDialog(project, "Save the project files before taking a local snapshot.", "Local Snapshot")
      return false
    }
    return true
  }

  override fun perform(project: Project): String {
    val result = snapshotCommand("snapshot", requireNotNull(project.basePath))
    return "snapshot saved locally (${result.get("snapshot").asString})"
  }
}

private data class LocalSnapshot(val id: String, val name: String, val modified: java.time.Instant) {
  override fun toString(): String {
    val format = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm").withZone(ZoneId.systemDefault())
    return "$name   ${format.format(modified)}   ${id.take(12)}"
  }
}

private fun localSnapshots(): List<LocalSnapshot> {
  val catalog = Path.of(System.getenv("HOME") ?: System.getProperty("user.home"), ".local/share/diakonos/snapshots")
  if (!Files.isDirectory(catalog, NOFOLLOW_LINKS)) return emptyList()
  val ids = Regex("[0-9a-f]{32}")
  return Files.newDirectoryStream(catalog).use { entries ->
    entries.filter { Files.isDirectory(it, NOFOLLOW_LINKS) && ids.matches(it.fileName.toString()) }
      .map { entry ->
        val payload = if (Files.isRegularFile(entry.resolve("settings.json"), NOFOLLOW_LINKS)) entry.resolve("project") else entry
        val volumeName = if (Files.isDirectory(payload, NOFOLLOW_LINKS)) {
          Files.newDirectoryStream(payload).use { volumes -> volumes.singleOrNull()?.fileName?.toString() }
        } else null
        LocalSnapshot(entry.fileName.toString(), volumeName ?: "Unknown project", Files.getLastModifiedTime(entry).toInstant())
      }.sortedByDescending { it.modified }
  }
}

class RestoreEnvironment : AnAction(), DumbAware {
  override fun getActionUpdateThread() = ActionUpdateThread.BGT

  override fun update(event: AnActionEvent) {
    event.presentation.isEnabled = event.project?.service<ProjectEnvironment>()?.enrolled() == true
  }

  override fun actionPerformed(event: AnActionEvent) {
    val project = event.project ?: return
    object : Task.Backgroundable(project, "Finding local snapshots", false) {
      private lateinit var snapshots: List<LocalSnapshot>

      override fun run(indicator: ProgressIndicator) { snapshots = localSnapshots() }

      override fun onSuccess() {
        if (snapshots.isEmpty()) {
          Messages.showInfoMessage(project, "There are no local snapshots to restore.", "Restore Local Snapshot")
          return
        }
        JBPopupFactory.getInstance().createPopupChooserBuilder(snapshots)
          .setTitle("Restore Snapshot as a Separate Project")
          .setItemChosenCallback { restore(project, it.id) }
          .createPopup().showCenteredInCurrentWindow(project)
      }

      override fun onThrowable(error: Throwable) {
        Messages.showErrorDialog(project, error.message ?: "Could not list local snapshots", "Restore Local Snapshot")
      }
    }.queue()
  }

  private fun restore(project: Project, id: String) {
    object : Task.Backgroundable(project, "Restoring local snapshot", false) {
      private lateinit var destination: Path

      override fun run(indicator: ProgressIndicator) {
        destination = Path.of(snapshotCommand("restore", id).get("project").asString)
      }

      override fun onSuccess() { ProjectUtil.openOrImport(destination, null, true) }

      override fun onThrowable(error: Throwable) {
        Messages.showErrorDialog(project, error.message ?: "Could not restore snapshot", "Restore Local Snapshot")
      }
    }.queue()
  }
}
