package org.diakonos.supervisor

import com.intellij.openapi.project.Project
import com.intellij.openapi.startup.ProjectActivity
import org.diakonos.environment.ProjectEnvironment
import git4idea.repo.GitRepositoryManager
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext
import com.intellij.openapi.components.service
import java.nio.file.Files
import java.nio.file.Path
import java.util.UUID

/** Excluded content is outside the normal VFS refresh walk. Keep native Changes live. */
class RefreshAgentWorktrees : ProjectActivity {
  override suspend fun execute(project: Project) {
    val root = project.basePath?.let(Path::of) ?: return
    val worktrees = project.service<AgentWorktrees>()
    val mappedScopes = mutableSetOf<String>()
    var nextDiscovery = 0L
    val signals = project.service<AgentRepositorySignals>()
    var waitingFor = withContext(Dispatchers.IO) {
      if (project.service<ProjectEnvironment>().enrolled()) worktrees.mapRegistered() else emptySet()
    }
    while (!project.isDisposed) {
      delay(250)
      withContext(Dispatchers.IO) {
        val now = System.nanoTime()
        if (now >= nextDiscovery) {
          nextDiscovery = now + 2_000_000_000L
          val directory = root.resolve(".worktrees/issues")
          if (Files.isDirectory(directory) && project.service<ProjectEnvironment>().enrolled()) {
            val scopes = Files.list(directory).use { entries ->
              entries.map { it.fileName.toString() }.filter { candidate ->
                runCatching { UUID.fromString(candidate).toString() == candidate }.getOrDefault(false)
              }.toList().toSet()
            }
            mappedScopes.retainAll(scopes)
            for (scope in scopes - mappedScopes) {
              val discovered = worktrees.mapRegistered(scope)
              if (discovered.isNotEmpty()) {
                waitingFor = waitingFor + discovered
                if (discovered.any { it.fileName.toString() == "codex" } &&
                    discovered.any { it.fileName.toString() == "claude" }) mappedScopes.add(scope)
              }
            }
          }
        }
        if (waitingFor.isNotEmpty()) {
          val mapped = GitRepositoryManager.getInstance(project).repositories.map { it.root.toNioPath() }.toSet()
          if (mapped.containsAll(waitingFor)) {
            signals.signalAll()
            waitingFor = emptySet()
          }
        }
        signals.refresh()
      }
    }
  }
}
