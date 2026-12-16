package org.diakonos.supervisor

import com.intellij.openapi.application.PathManager
import com.intellij.openapi.components.Service
import com.intellij.openapi.components.service
import com.intellij.openapi.project.Project
import java.nio.file.Path
import java.nio.file.Files
import java.util.concurrent.TimeUnit

@Service(Service.Level.PROJECT)
class AgentSupervisor(private val project: Project) {
  val channel: String get() = System.getProperty("diakonos.channel", "stable")
  val projectPath: String get() = requireNotNull(project.basePath) { "Open a project directory first" }
  private val controller: String get() = Path.of(PathManager.getHomePath(), "bin", "diakonos-agent.py").toString()

  fun workingDirectory(agent: String, scope: String? = null): String {
    val worktrees = project.service<AgentWorktrees>()
    val path = worktrees.path(agent, scope ?: worktrees.projectScope)
    return if (Files.isDirectory(path)) path.toString() else worktrees.root.toString()
  }

  fun attachCommand(agent: String, scope: String? = null): List<String> = buildList {
    val worktrees = project.service<AgentWorktrees>()
    val effectiveScope = scope ?: worktrees.projectScope
    val airRoot = System.getenv("DIAKONOS_AIR_PROJECT")?.let { Path.of(it) }
    val inAirWorktree = airRoot != null && Path.of(projectPath) == worktrees.pathUnder(airRoot, agent, effectiveScope)
    val root = if (inAirWorktree) requireNotNull(airRoot).toString() else worktrees.root.toString()
    if (effectiveScope != null) {
      addAll(listOf("/usr/bin/env", "DIAKONOS_IDE_ATTACH=$channel:${ProcessHandle.current().pid()}"))
    }
    addAll(listOf("/usr/bin/python3", controller, "attach", root, agent, "--channel", channel))
    if (effectiveScope != null) addAll(listOf("--scope", effectiveScope))
  }

  fun command(action: String, agent: String? = null, scope: String? = null, issue: String? = null): List<String> {
    require(action in listOf("start", "stop", "list"))
    require(agent == null || agent in listOf("claude", "codex"))
    val worktrees = project.service<AgentWorktrees>()
    val effectiveScope = scope ?: worktrees.projectScope
    val airRoot = System.getenv("DIAKONOS_AIR_PROJECT")?.let { Path.of(it) }
    val expectedWorktree = if (agent != null && airRoot != null)
      worktrees.pathUnder(airRoot, agent, effectiveScope) else null
    val airWorktree = agent != null && expectedWorktree != null && Path.of(projectPath) == expectedWorktree
    val root = if (airWorktree) requireNotNull(airRoot).toString() else worktrees.root.toString()
    val args = mutableListOf("/usr/bin/python3", controller, action, root)
    if (agent != null) args.add(agent)
    args.addAll(listOf("--channel", channel))
    if (effectiveScope != null) args.addAll(listOf("--scope", effectiveScope))
    if (issue != null) args.addAll(listOf("--issue", issue))
    if (action == "start") {
      val worktree = if (airWorktree) Path.of(projectPath) else worktrees.ensure(requireNotNull(agent), effectiveScope)
      args.addAll(listOf("--worktree", worktree.toString()))
    }
    val process = ProcessBuilder(args).redirectErrorStream(true).start()
    if (!process.waitFor(45, TimeUnit.SECONDS)) {
      process.destroyForcibly()
      error("Agent supervisor timed out; check the unit in the user journal")
    }
    val output = process.inputStream.bufferedReader().readText()
    check(process.exitValue() == 0) { output.take(1000) }
    return output.lineSequence().filter { it.isNotBlank() }.toList()
  }
}
