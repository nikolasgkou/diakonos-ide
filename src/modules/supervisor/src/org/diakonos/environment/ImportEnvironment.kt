package org.diakonos.environment

import com.google.gson.JsonParser
import com.intellij.ide.impl.ProjectUtil
import com.intellij.openapi.actionSystem.AnAction
import com.intellij.openapi.actionSystem.AnActionEvent
import com.intellij.openapi.application.PathManager
import com.intellij.openapi.fileChooser.FileChooser
import com.intellij.openapi.fileChooser.FileChooserDescriptorFactory
import com.intellij.openapi.progress.ProgressIndicator
import com.intellij.openapi.progress.Task
import com.intellij.openapi.project.DumbAware
import com.intellij.openapi.ui.Messages
import java.io.File
import java.nio.file.Path

class ImportEnvironment : AnAction(), DumbAware {
  override fun actionPerformed(event: AnActionEvent) {
    val source = FileChooser.chooseFile(
      FileChooserDescriptorFactory.createSingleFolderDescriptor().withTitle("Choose a Git Checkout to Import"),
      event.project, null
    ) ?: return
    val project = event.project
    object : Task.Backgroundable(project, "Importing ${source.name}", false) {
      private lateinit var destination: Path

      override fun run(indicator: ProgressIndicator) {
        val controller = Path.of(PathManager.getHomePath(), "bin", "diakonos-env.py")
        val process = ProcessBuilder("/usr/bin/python3", "-I", controller.toString(), "import", source.path)
          .redirectInput(ProcessBuilder.Redirect.from(File("/dev/null"))).redirectErrorStream(true).start()
        val output = process.inputStream.bufferedReader().readText()
        check(process.waitFor() == 0) { output.trim().takeLast(2000) }
        destination = Path.of(JsonParser.parseString(output).asJsonObject.get("project").asString)
      }

      override fun onSuccess() {
        ProjectUtil.openOrImport(destination, null, true)
      }

      override fun onThrowable(error: Throwable) {
        Messages.showErrorDialog(project, error.message ?: "Could not import project", "Diakonos Import")
      }
    }.queue()
  }
}
