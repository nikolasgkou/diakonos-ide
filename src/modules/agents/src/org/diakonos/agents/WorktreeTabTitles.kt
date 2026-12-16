package org.diakonos.agents

import com.intellij.openapi.fileEditor.impl.EditorTabTitleProvider
import com.intellij.openapi.project.Project
import com.intellij.openapi.vfs.VirtualFile
import com.intellij.openapi.application.ApplicationManager
import com.intellij.openapi.components.service
import org.diakonos.supervisor.AgentStates
import java.nio.file.Path

/** Keep worktree files in place and mark which copy the native editor is showing. */
class WorktreeTabTitles : EditorTabTitleProvider {
  override fun getEditorTabTooltipText(project: Project, virtualFile: VirtualFile): String? {
    if (virtualFile !is AgentFile) return null
    val state = ApplicationManager.getApplication().service<AgentStates>().state(virtualFile.projectId, virtualFile.agent, virtualFile.scope)
    return "${virtualFile.agent}: ${state.phase.name.lowercase()} ${state.deferral}".trim()
  }
  override fun getEditorTabTitle(project: Project, file: VirtualFile): String? {
    if (file is AgentFile) {
      val state = ApplicationManager.getApplication().service<AgentStates>().state(file.projectId, file.agent, file.scope)
      return AgentTabPresentation.title(file.agent, state.phase.name.lowercase(), state.deferral)
    }
    val base = project.basePath ?: return null
    if (!file.isInLocalFileSystem) return null
    val parent = Path.of(base).toAbsolutePath().normalize().resolve(".worktrees")
    val path = file.toNioPath().toAbsolutePath().normalize()
    for (agent in listOf("claude", "codex")) {
      if (path.startsWith(parent.resolve(agent))) {
        val name = if (agent == "claude") "Claude" else "Codex"
        return "${file.name} · $name's copy"
      }
    }
    return null
  }
}
