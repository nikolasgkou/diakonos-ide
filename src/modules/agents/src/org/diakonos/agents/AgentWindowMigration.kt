package org.diakonos.agents

import com.intellij.openapi.components.*
import com.intellij.openapi.fileEditor.impl.FileEditorManagerImpl
import com.intellij.openapi.project.Project
import com.intellij.openapi.util.WindowStateService
import java.awt.event.WindowEvent
import javax.swing.SwingUtilities

@Service(Service.Level.PROJECT)
@State(name = "DiakonosAgentWindowMigration", storages = [Storage(StoragePathMacros.PRODUCT_WORKSPACE_FILE)])
class AgentWindowMigration : PersistentStateComponent<AgentWindowMigration.Data> {
  class Data { var migrated: Boolean = false }
  private var data = Data()
  override fun getState(): Data = data
  override fun loadState(state: Data) { data = state }

  /** Called on EDT after native restoration. Never close a non-agent file or window. */
  fun migrate(project: Project, manager: FileEditorManagerImpl) {
    if (data.migrated) return
    val key = projectKey(project)
    val windows = manager.getAllSplitters().filter { it.isFloating }.flatMap { splitters -> splitters.windows().map { splitters to it }.toList() }
    for ((splitters, window) in windows) {
      val files = window.fileList.toList()
      val agents = files.filterIsInstance<AgentFile>().filter { it.projectId == key }
      if (agents.isEmpty()) continue
      // The terminal editor may still be mounting. Its native splitters are already in the dock frame.
      val frame = checkNotNull(SwingUtilities.getWindowAncestor(splitters)) { "Legacy agent dock has no frame yet" }
      for (file in agents) {
        WindowStateService.getInstance(project).putBounds("diakonos-agent-${file.projectId}-${file.agent}", frame.bounds)
      }
      for (file in agents) manager.closeFile(file, window)
      // A legacy dock may retain an empty tool-window pane. Close only a frame whose files were all ours.
      if (files.all { it is AgentFile && it.projectId == key } && frame.isDisplayable) {
        frame.dispatchEvent(WindowEvent(frame, WindowEvent.WINDOW_CLOSING))
      }
    }
    data.migrated = true
  }
}
