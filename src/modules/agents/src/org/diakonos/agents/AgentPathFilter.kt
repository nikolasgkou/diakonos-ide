package org.diakonos.agents

import com.intellij.execution.filters.ConsoleFilterProviderEx
import com.intellij.execution.filters.Filter
import com.intellij.execution.filters.HyperlinkInfo
import com.intellij.openapi.application.ApplicationManager
import com.intellij.openapi.fileEditor.OpenFileDescriptor
import com.intellij.openapi.project.DumbAware
import com.intellij.openapi.project.Project
import com.intellij.openapi.util.registry.Registry
import com.intellij.openapi.vfs.LocalFileSystem
import com.intellij.psi.search.GlobalSearchScope
import org.jetbrains.plugins.terminal.hyperlinks.filter.TerminalFilterScope
import java.nio.file.Files
import java.nio.file.Path

/** Native generic links use cached VFS children; excluded worktrees are intentionally not preloaded. */
class AgentPathFilterProvider : ConsoleFilterProviderEx {
  override fun getDefaultFilters(project: Project): Array<Filter> = emptyArray()
  override fun getDefaultFilters(project: Project, scope: GlobalSearchScope): Array<Filter> =
    if (scope is TerminalFilterScope && scope.filterContext != null) arrayOf(AgentPathFilter(project, scope)) else emptyArray()
}

private class AgentPathFilter(private val project: Project, private val scope: TerminalFilterScope) : Filter, DumbAware {
  private val root by lazy { Path.of(requireNotNull(project.basePath)).toRealPath().resolve(".worktrees") }
  private val pattern = Regex("""(?<![\p{L}\p{N}_./])((?:/?[\p{L}\p{N}_@+.-]+)(?:/[\p{L}\p{N}_@+.-]+)*)(?::([0-9]+))?(?::([0-9]+))?""")

  override fun applyFilter(line: String, entireLength: Int): Filter.Result? {
    val app = ApplicationManager.getApplication()
    if (app.isDispatchThread || project.isDisposed || !Registry.`is`("terminal.generic.hyperlinks", true)) return null
    val directory = scope.filterContext?.currentWorkingDirectory ?: return null
    if (!directory.isInLocalFileSystem) return null
    val cwd = directory.toNioPath().toAbsolutePath().normalize()
    val worktree = listOf("claude", "codex").map { root.resolve(it) }.firstOrNull { cwd.startsWith(it) } ?: return null
    val items = mutableListOf<Filter.ResultItem>()
    for (match in pattern.findAll(line)) {
      val token = match.groupValues[1]
      if ('.' !in token && '/' !in token && token !in listOf("Makefile", "Dockerfile", "README", "LICENSE")) continue
      val path = runCatching { cwd.resolve(token).normalize() }.getOrNull() ?: continue
      if (!path.startsWith(worktree)) continue
      // Only a candidate stat, on Terminal's background filter thread. No recursive VFS load or indexing.
      if (LocalFileSystem.getInstance().findFileByPathIfCached(path.toString()) != null || !Files.isRegularFile(path)) continue
      val row = (match.groupValues[2].toIntOrNull() ?: 1).coerceAtLeast(1) - 1
      val column = (match.groupValues[3].toIntOrNull() ?: 1).coerceAtLeast(1) - 1
      val link = HyperlinkInfo {
        app.executeOnPooledThread {
          if (!project.isDisposed) {
            val file = LocalFileSystem.getInstance().refreshAndFindFileByNioFile(path)
            app.invokeLater { if (file != null && !project.isDisposed) OpenFileDescriptor(project, file, row, column).navigate(true) }
          }
        }
      }
      val offset = entireLength - line.length
      items.add(Filter.ResultItem(offset + match.range.first, offset + match.range.last + 1, link).also { it.isInvisibleLink = true })
    }
    return if (items.isEmpty()) null else Filter.Result(items)
  }
}
