package org.diakonos.environment

import com.google.gson.JsonObject
import com.intellij.openapi.actionSystem.ActionUpdateThread
import com.intellij.openapi.actionSystem.AnAction
import com.intellij.openapi.actionSystem.AnActionEvent
import com.intellij.openapi.components.service
import com.intellij.openapi.progress.ProgressIndicator
import com.intellij.openapi.progress.Task
import com.intellij.openapi.project.DumbAware
import com.intellij.openapi.ui.DialogWrapper
import com.intellij.openapi.ui.Messages
import com.intellij.ui.components.JBScrollPane
import javax.swing.Action
import javax.swing.JTextArea

class EnvironmentDetails : AnAction(), DumbAware {
  override fun getActionUpdateThread() = ActionUpdateThread.BGT

  override fun update(event: AnActionEvent) {
    event.presentation.isEnabled = event.project?.service<ProjectEnvironment>()?.enrolled() == true
  }

  override fun actionPerformed(event: AnActionEvent) {
    val project = event.project ?: return
    object : Task.Backgroundable(project, "Reading environment details", false) {
      private lateinit var details: String

      override fun run(indicator: ProgressIndicator) {
        details = formatDetails(project.service<ProjectEnvironment>().details())
      }

      override fun onSuccess() {
        if (project.isDisposed) return
        object : DialogWrapper(project) {
          init {
            title = "Environment Details"
            setOKButtonText("Close")
            init()
          }

          override fun createActions(): Array<Action> = arrayOf(okAction)

          override fun createCenterPanel() = JBScrollPane(JTextArea(details, 22, 80).apply {
            isEditable = false
            lineWrap = true
            wrapStyleWord = true
            caretPosition = 0
          })
        }.show()
      }

      override fun onThrowable(error: Throwable) {
        if (!project.isDisposed) Messages.showErrorDialog(project, error.message ?: "Could not read environment details", "Environment Details")
      }
    }.queue()
  }
}

private fun formatDetails(data: JsonObject): String = buildString {
  fun field(key: String) = data[key]?.takeUnless { it.isJsonNull }?.asString
  appendLine("State: ${field("state")}")
  appendLine("Project: ${field("project")}")
  field("configured_image")?.let { appendLine("Configured image: $it") }
  field("base")?.let { appendLine("Active base fingerprint: $it") }
  field("previous_base")?.let { appendLine("Previous base fingerprint: $it") }
  field("base_update_held")?.let { appendLine("Held update: $it") }
  val selection = data["selection"]?.takeUnless { it.isJsonNull }?.asJsonObject
  if (selection == null) {
    appendLine()
    append("No instruction revision selected.")
  }
  else {
    appendLine("Profile: ${selection["profile"].asString}")
    appendLine("Instruction revision: ${selection["revision"].asString}")
    appendLine()
    appendLine("Instruction sources in application order")
    selection["sources"].asJsonArray.forEach { appendLine(it.asString) }
    appendLine()
    selection["mcp"]?.asJsonObject?.let { mcp ->
      appendLine("MCP settings sources in application order")
      mcp["sources"].asJsonArray.forEach { appendLine(it.asString) }
      val enabled = mcp["servers"].asJsonObject.entrySet().map { it.key }.sorted()
      appendLine("Enabled MCP entries: ${enabled.joinToString().ifEmpty { "None" }}")
      val disabled = mcp["disabled"].asJsonArray.map { it.asString }
      if (disabled.isNotEmpty()) appendLine("Disabled MCP entries: ${disabled.joinToString()}")
      appendLine()
    }
    appendLine("Effective instructions")
    append(selection["instructions"].asString)
  }
}
