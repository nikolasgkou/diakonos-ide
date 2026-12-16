package org.diakonos.supervisor

import com.google.gson.JsonParser
import com.intellij.openapi.application.ApplicationManager
import com.intellij.openapi.components.service
import com.intellij.openapi.project.Project
import com.intellij.openapi.fileEditor.FileDocumentManager
import com.intellij.openapi.startup.ProjectActivity
import com.intellij.openapi.vcs.changes.VcsDirtyScopeManager
import com.intellij.openapi.vfs.LocalFileSystem
import com.intellij.openapi.vfs.VfsUtil
import git4idea.commands.Git
import git4idea.commands.GitCommand
import git4idea.commands.GitCommandResult
import git4idea.commands.GitBinaryHandler
import git4idea.commands.GitLineHandler
import git4idea.repo.GitRepository
import git4idea.repo.GitRepositoryManager
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext
import java.nio.file.Path
import java.security.MessageDigest
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.locks.ReentrantLock

/** A later GitHub procedure replaces this step without replacing agent/session state. */
interface IntegrationStep {
  fun integrate(project: Project, main: GitRepository, agent: String, commit: String, summary: String, scope: String? = null,
                recheck: () -> String? = { null }, beforeMutation: () -> Unit = {}): IntegrationResult
}
sealed interface IntegrationResult {
  data object Integrated : IntegrationResult
  data class Conflict(val mainCommit: String) : IntegrationResult
  data class Deferred(val reason: String) : IntegrationResult
  data class RecoveryRequired(val reason: String) : IntegrationResult
}
private fun command(project: Project, repository: GitRepository, command: GitCommand, vararg args: String): GitCommandResult {
  val handler = GitLineHandler(project, repository.root, command)
  handler.setSilent(true)
  handler.addParameters(*args)
  return Git.getInstance().runCommand(handler)
}
private fun revision(project: Project, repository: GitRepository, ref: String): String? {
  val result = command(project, repository, GitCommand.REV_PARSE, "--verify", ref)
  return result.outputAsJoinedString.trim().takeIf { result.success() && Regex("[0-9a-f]{40,64}").matches(it) }
}
private fun binary(project: Project, repository: GitRepository, command: GitCommand, vararg args: String): String {
  val handler = GitBinaryHandler(project, repository.root, command)
  handler.setSilent(true)
  handler.addParameters(*args)
  return handler.run().toString(Charsets.UTF_8)
}
private data class LocalChange(val flags: String, val path: String)
private fun localChanges(status: String): List<LocalChange> {
  val records = status.split('\u0000')
  val result = mutableListOf<LocalChange>()
  var index = 0
  while (index < records.size) {
    val record = records[index++]
    if (record.isEmpty()) continue
    check(record.length >= 4 && record[2] == ' ') { "Unrecognized Git status; repository left untouched" }
    val flags = record.take(2)
    val path = record.substring(3)
    if (!(flags == "??" && path == ".idea/")) result.add(LocalChange(flags, path))
    if ('R' in flags || 'C' in flags) {
      check(index < records.size && records[index].isNotEmpty())
      result.add(LocalChange(flags, records[index++]))
    }
  }
  return result
}
private fun status(project: Project, repository: GitRepository) =
  binary(project, repository, GitCommand.STATUS, "--porcelain=v1", "-z", "--untracked-files=normal")
private fun clean(project: Project, repository: GitRepository) = localChanges(status(project, repository)).isEmpty()
private fun unsavedPaths(): List<Path> {
  val manager = FileDocumentManager.getInstance()
  return manager.unsavedDocuments.mapNotNull { manager.getFile(it) }.filter { it.isInLocalFileSystem }
    .map { it.toNioPath().toAbsolutePath().normalize() }
}
private fun overlaps(first: String, second: String): Boolean {
  val a = first.trimEnd('/')
  val b = second.trimEnd('/')
  return a == b || a.startsWith("$b/") || b.startsWith("$a/")
}
private fun ignoredOverlap(project: Project, repository: GitRepository, incoming: List<String>): String? {
  if (incoming.isEmpty()) return null
  val ignored = binary(project, repository, GitCommand.LS_FILES, "--others", "--ignored", "--exclude-standard", "-z")
  return IgnoredMergePaths.firstOverlap(incoming, ignored)?.ifEmpty { "(name contains only control characters)" }
}

private fun ancestor(project: Project, repository: GitRepository, older: String, newer: String): Boolean {
  val result = command(project, repository, GitCommand.MERGE_BASE, "--is-ancestor", older, newer)
  result.throwOnError(1)
  return result.success()
}

private fun reviewRequired(project: Project, root: Path): Boolean {
  if (project.service<AgentSupervisor>().channel != "dev") return false
  val canonical = runCatching { root.toRealPath() }.getOrElse { return true }
  val key = MessageDigest.getInstance("SHA-256").digest(canonical.toString().toByteArray())
    .joinToString("") { "%02x".format(it) }.take(16)
  val policy = Path.of(System.getenv("HOME") ?: System.getProperty("user.home"),
    ".local/state/diakonos/review/dev", key, "policy.json")
  return !java.nio.file.Files.notExists(policy)
}

private fun mergeIntent(root: Path, scope: String, sha: String): Path {
  require(Regex("[0-9a-f]{40}|[0-9a-f]{64}").matches(sha))
  require(java.util.UUID.fromString(scope).toString() == scope)
  return mergeOutcomeDirectory(root, scope).resolve("approved-$sha")
}

private fun recoverMergeOutcome(project: Project, main: GitRepository, root: Path, scope: String, sha: String) {
  val approved = java.nio.file.Files.readString(mergeIntent(root, scope, sha)).trim()
  val commits = command(project, main, GitCommand.LOG, "--format=%H", "--fixed-strings", "--grep=Diakonos-Ready: $sha")
    .getOutputOrThrow().lineSequence().filter { Regex("[0-9a-f]{40,64}").matches(it.trim()) }
  val merge = commits.firstOrNull { candidate ->
    val parents = command(project, main, GitCommand.LOG, "-1", "--format=%P", candidate.trim())
      .getOutputOrThrow().trim().split(' ')
    val trailers = command(project, main, GitCommand.LOG, "-1", "--format=%(trailers:only)", candidate.trim())
      .getOutputOrThrow().lineSequence().map(String::trim).toSet()
    parents == listOf(approved, sha) &&
      "Diakonos-Scope: $scope" in trailers && "Diakonos-Ready: $sha" in trailers
  } ?: error("No scoped merge matches this READY commit")
  persistMergeOutcome(root, scope, sha, merge.trim()) { previousMerge ->
    ancestor(project, main, previousMerge, approved)
  }
}

private fun checkReview(project: Project, root: Path, provider: String, sha: String, scope: String, attempt: String): String? {
  val helper = Path.of(com.intellij.openapi.application.PathManager.getHomePath(), "bin", "diakonos-youtrack.py")
  val args = listOf("/usr/bin/python3", "-I", helper.toString(), "check-review", root.toString(), provider, sha, scope,
    attempt, ProcessHandle.current().pid().toString())
  val check = ProcessBuilder(args).redirectErrorStream(true).start()
  if (!check.waitFor(60, java.util.concurrent.TimeUnit.SECONDS)) {
    check.destroyForcibly()
    return "cross-review check timed out"
  }
  if (check.exitValue() != 0) return check.inputStream.bufferedReader().readText().trim().takeLast(150)
    .ifEmpty { "cross-review unavailable" }
  return null
}

// The review check holds the issue's writer until this attempt ends. If this fails, our next check clears it.
private fun releaseMerge(root: Path, scope: String, attempt: String) {
  runCatching {
    val helper = Path.of(com.intellij.openapi.application.PathManager.getHomePath(), "bin", "diakonos-youtrack.py")
    val process = ProcessBuilder("/usr/bin/python3", "-I", helper.toString(), "release-merge", root.toString(), scope,
      attempt, ProcessHandle.current().pid().toString())
      .redirectErrorStream(true).redirectOutput(ProcessBuilder.Redirect.DISCARD).start()
    if (!process.waitFor(30, java.util.concurrent.TimeUnit.SECONDS)) process.destroyForcibly()
  }
}

private fun mergeOutcomeDirectory(root: Path, scope: String): Path {
  val key = MessageDigest.getInstance("SHA-256").digest(root.toRealPath().toString().toByteArray())
    .joinToString("") { "%02x".format(it) }.take(16)
  return Path.of(System.getenv("HOME") ?: System.getProperty("user.home"),
    ".local/state/diakonos/review/dev", key, "issues", scope)
}

private fun persistMergeOutcome(root: Path, scope: String, sha: String, merge: String, follows: (String) -> Boolean) {
  val directory = mergeOutcomeDirectory(root, scope)
  java.nio.file.Files.createDirectories(directory)
  val destination = directory.resolve("merge.json")
  val payload = "{\"scope\":\"$scope\",\"sha\":\"$sha\",\"merge\":\"$merge\"}\n"
  if (java.nio.file.Files.exists(destination)) {
    val previousText = java.nio.file.Files.readString(destination)
    if (previousText == payload) return
    val previous = JsonParser.parseString(previousText).asJsonObject
    val previousMerge = previous.get("merge").asString
    check(previous.get("scope").asString == scope && previous.get("sha").asString != sha &&
      Regex("[0-9a-f]{40}|[0-9a-f]{64}").matches(previousMerge) && follows(previousMerge)) {
      "A different scoped merge receipt already exists"
    }
  }
  val temporary = java.nio.file.Files.createTempFile(directory, ".merge-", ".tmp")
  try {
    java.nio.file.Files.writeString(temporary, payload, Charsets.UTF_8)
    java.nio.file.Files.move(temporary, destination, java.nio.file.StandardCopyOption.ATOMIC_MOVE,
      java.nio.file.StandardCopyOption.REPLACE_EXISTING)
  } finally { java.nio.file.Files.deleteIfExists(temporary) }
}

class NoFfIntegration : IntegrationStep {
  override fun integrate(project: Project, main: GitRepository, agent: String, commit: String, summary: String, scope: String?,
                         recheck: () -> String?, beforeMutation: () -> Unit): IntegrationResult {
    require(agent in listOf("claude", "codex"))
    require(AgentEventSpool.validSummary(summary))
    main.update()
    val branch = main.currentBranch ?: return IntegrationResult.Deferred("check out a main branch")
    val before = revision(project, main, "HEAD") ?: return IntegrationResult.Deferred("main has no commit")
    if (main.state.toString() != "NORMAL") return IntegrationResult.Deferred("main Git operation in progress")
    val beforeStatus = status(project, main)
    val local = localChanges(beforeStatus)
    // Never risk including the user's staged work in an automatic merge commit.
    if (local.any { it.flags[0] !in listOf(' ', '?') }) return IntegrationResult.Deferred("main has staged changes")
    val base = command(project, main, GitCommand.MERGE_BASE, before, commit).getOutputOrThrow().trim()
    val incoming = binary(project, main, GitCommand.DIFF, "--name-only", "--no-renames", "-z", base, commit)
      .split('\u0000').filter { it.isNotEmpty() }
    val root = main.root.toNioPath().toAbsolutePath().normalize()
    if (unsavedPaths().any { file -> file.startsWith(root) && incoming.any { overlaps(root.relativize(file).toString(), it) } }) {
      return IntegrationResult.Deferred("main has unsaved editor changes in incoming paths")
    }
    if (local.any { change -> incoming.any { overlaps(change.path, it) } }) {
      return IntegrationResult.Deferred("main has uncommitted changes in incoming paths")
    }
    main.update()
    if (main.currentBranch != branch || revision(project, main, "HEAD") != before || status(project, main) != beforeStatus) {
      return IntegrationResult.Deferred("main changed during the integration check")
    }
    val commits = command(project, main, GitCommand.LOG, "--reverse", "--format=%h %s", "$before..$commit")
      .getOutputOrThrow().trim().lineSequence().joinToString("\n") { "- $it" }
    val branchName = if (scope == null) "agent/$agent" else "agent/issues/$scope/$agent"
    val trailers = if (scope == null) "" else "\n\nDiakonos-Scope: $scope\nDiakonos-Ready: $commit"
    val message = "Merge $branchName: $summary\n\nAgent commits:\n$commits$trailers"
    val attempt = java.util.UUID.randomUUID().toString()
    fun deferred(reason: String): IntegrationResult {
      if (scope != null) releaseMerge(root, scope, attempt)
      return IntegrationResult.Deferred(reason)
    }
    if (scope != null) {
      checkReview(project, root, agent, commit, scope, attempt)?.let { return IntegrationResult.Deferred(it) }
    } else if (reviewRequired(project, root)) {
      val helper = Path.of(com.intellij.openapi.application.PathManager.getHomePath(), "bin", "diakonos-youtrack.py")
      val check = ProcessBuilder("/usr/bin/python3", "-I", helper.toString(), "check-review", root.toString(), agent, commit)
        .redirectErrorStream(true).start()
      if (!check.waitFor(60, java.util.concurrent.TimeUnit.SECONDS)) {
        check.destroyForcibly()
        return IntegrationResult.Deferred("cross-review check timed out")
      }
      if (check.exitValue() != 0) return IntegrationResult.Deferred(
        check.inputStream.bufferedReader().readText().trim().takeLast(150).ifEmpty { "cross-review unavailable" })
    }
    ignoredOverlap(project, main, incoming)?.let { path ->
      return deferred("main has an ignored file in incoming paths: $path")
    }
    recheck()?.let { return deferred(it) }
    // Either review path can wait on an external service. Revalidate the target after both gates.
    main.update()
    if (main.state.toString() != "NORMAL" || main.currentBranch != branch ||
        revision(project, main, "HEAD") != before || status(project, main) != beforeStatus) {
      return deferred("main changed before integration")
    }
    if (unsavedPaths().any { file -> file.startsWith(root) && incoming.any { overlaps(root.relativize(file).toString(), it) } }) {
      return deferred("incoming paths have unsaved edits after review")
    }
    val intent = scope?.let { mergeIntent(root, it, commit) }
    if (intent != null) {
      try {
        java.nio.file.Files.createDirectories(intent.parent)
        val temporary = java.nio.file.Files.createTempFile(intent.parent, ".approved-", ".tmp")
        try {
          java.nio.file.Files.writeString(temporary, "$before\n")
          java.nio.file.Files.move(temporary, intent, java.nio.file.StandardCopyOption.ATOMIC_MOVE,
            java.nio.file.StandardCopyOption.REPLACE_EXISTING)
        } finally { java.nio.file.Files.deleteIfExists(temporary) }
      } catch (error: Exception) {
        return deferred("Cannot persist reviewed merge intent: ${error.message?.take(100)}")
      }
    }
    beforeMutation()
    val result = command(project, main, GitCommand.MERGE, "--no-ff", "--no-overwrite-ignore", "--no-edit", "-m", message, commit)
    if (result.success()) {
      // Updating Changes alone does not reload an unfocused open document. Refresh only
      // paths changed by this merge; let the platform handle document synchronization.
      runCatching {
        val local = LocalFileSystem.getInstance()
        // The incoming paths were already checked before merging. Notify loaded editors
        // immediately, while the full three-way path delta is still being determined.
        val loaded = incoming.mapNotNull { local.findFileByNioFile(root.resolve(it)) }
          .filter { FileDocumentManager.getInstance().getCachedDocument(it) != null }
        if (loaded.isNotEmpty()) VfsUtil.markDirtyAndRefresh(true, false, false, *loaded.toTypedArray())
        val changed = if (base == before) incoming else
          binary(project, main, GitCommand.DIFF, "--name-only", "--no-renames", "-z", before, "HEAD")
            .split('\u0000').filter { it.isNotEmpty() }
        val files = changed.mapNotNull { name ->
          var path: Path? = root.resolve(name)
          var file = local.findFileByNioFile(path!!)
          while (file == null && path != null && path.startsWith(root)) {
            file = local.refreshAndFindFileByNioFile(path)
            if (file == null) path = path.parent
          }
          file
        }.distinct()
        VfsUtil.markDirtyAndRefresh(true, false, true, *files.toTypedArray())
      }.onFailure {
        // Git has already succeeded. A UI refresh failure must not re-run the merge.
        com.intellij.openapi.diagnostic.Logger.getInstance(NoFfIntegration::class.java)
          .warn("Integration succeeded but changed-file VFS refresh failed", it)
      }
      main.update()
      if (scope != null) {
        try { recoverMergeOutcome(project, main, root, scope, commit) }
        catch (error: Exception) {
          return IntegrationResult.RecoveryRequired("Merge succeeded; recovery receipt could not be saved: ${error.message?.take(100)}")
        }
      }
      VcsDirtyScopeManager.getInstance(project).dirDirtyRecursively(main.root)
      return IntegrationResult.Integrated
    }
    main.update()
    val merging = revision(project, main, "MERGE_HEAD")
    if (merging == commit && revision(project, main, "HEAD") == before && main.currentBranch == branch) {
      val unmerged = command(project, main, GitCommand.DIFF, "--name-only", "--diff-filter=U")
      if (!unmerged.success()) return IntegrationResult.RecoveryRequired("Cannot inspect merge conflicts; inspect main before retrying")
      val aborted = command(project, main, GitCommand.MERGE, "--abort")
      if (!aborted.success()) return IntegrationResult.RecoveryRequired("Integration abort failed; inspect main before retrying")
      main.update()
      if (revision(project, main, "HEAD") != before || status(project, main) != beforeStatus)
        return IntegrationResult.RecoveryRequired("Integration abort changed main; inspect the repository before retrying")
      // Only a verified abort proves this merge cannot land later; every other failure keeps the intent.
      if (intent != null) java.nio.file.Files.deleteIfExists(intent)
      com.intellij.openapi.diagnostic.Logger.getInstance(NoFfIntegration::class.java)
        .info("Integration aborted; main unchanged at $before, agent commit $commit, unmerged=${unmerged.output.isNotEmpty()}")
      if (unmerged.output.isNotEmpty() && scope != null) releaseMerge(root, scope, attempt)
      return if (unmerged.output.isNotEmpty()) IntegrationResult.Conflict(before)
      else deferred("Git could not create the integration commit")
    }
    return IntegrationResult.RecoveryRequired("Git refused integration; inspect the repository before retrying")
  }
}

@com.intellij.openapi.components.Service(com.intellij.openapi.components.Service.Level.PROJECT)
class AgentReadyRequests(private val project: Project) {
  fun request(agent: String, scope: String? = null) {
    require(agent in listOf("claude", "codex"))
    val worktrees = project.service<AgentWorktrees>()
    require(scope == null || Regex("[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}").matches(scope))
    val repository = worktrees.repository(worktrees.path(agent, scope))
    val main = worktrees.repository(worktrees.root)
    repository.update()
    val expectedBranch = if (scope == null) "agent/$agent" else "agent/issues/$scope/$agent"
    check(repository.currentBranch?.name == expectedBranch) { "Check out $expectedBranch first" }
    check(clean(project, repository)) { "Commit all agent worktree changes before integrating" }
    val head = requireNotNull(revision(project, repository, "HEAD"))
    val mainHead = requireNotNull(revision(project, main, "HEAD"))
    check(!ancestor(project, main, head, mainHead)) { "Agent HEAD is already included in main" }
    val summary = command(project, repository, GitCommand.LOG, "-1", "--format=%s", head).getOutputOrThrow().trim()
    check(AgentEventSpool.validSummary(summary)) { "Commit subject must be a single non-empty line" }
    val key = MessageDigest.getInstance("SHA-256").digest(worktrees.root.toString().toByteArray())
      .joinToString("") { "%02x".format(it) }.take(16)
    val producer = Path.of(com.intellij.openapi.application.PathManager.getHomePath(), "bin", "diakonos-hook.sh")
    val channel = project.service<AgentSupervisor>().channel
    val argv = if (project.service<org.diakonos.environment.ProjectEnvironment>().enrolled()) {
      listOf("/usr/bin/python3", "-I", producer.resolveSibling("diakonos-env.py").toString(), "publish-ready",
        worktrees.root.toString(), channel, agent, head, summary, scope.orEmpty())
    } else listOf("/bin/sh", producer.toString(), key, agent, channel, "READY", head, summary, scope.orEmpty())
    val process = ProcessBuilder(argv).redirectErrorStream(true).start()
    process.inputStream.bufferedReader().readText()
    check(process.waitFor() == 0) { "Cannot persist READY in the runtime spool; fix permissions and retry" }
  }
}

/** Deferred READYs survive missed events and remain retryable. */
class IntegrateAgents : ProjectActivity {
  override suspend fun execute(project: Project) {
    if (project.basePath == null) return
    val worktrees = project.service<AgentWorktrees>()
    val root = worktrees.root
    val key = MessageDigest.getInstance("SHA-256").digest(root.toString().toByteArray())
      .joinToString("") { "%02x".format(it) }.take(16)
    // A worktree window observes the owner's lane events without integrating into itself.
    val worker = if (worktrees.projectScope == null) IntegrationWorker(project, root, key, NoFfIntegration()) else null
    ApplicationManager.getApplication().service<AgentStates>().watchProject(key).use {
      while (!project.isDisposed) {
        delay(500)
        if (worker != null) withContext(Dispatchers.IO) { worker.tick() }
      }
    }
  }
}

private object IntegrationLocks {
  private val locks = ConcurrentHashMap<Path, ReentrantLock>()
  fun forRoot(root: Path) = locks.computeIfAbsent(root.toAbsolutePath().normalize()) { ReentrantLock() }
}

private data class AgentTarget(val provider: String, val scope: String?, val repository: GitRepository)

private fun agentTarget(root: Path, repository: GitRepository): AgentTarget? {
  val path = repository.root.toNioPath().toAbsolutePath().normalize()
  if (path.parent == root.resolve(".worktrees") && path.fileName.toString() in listOf("claude", "codex")) {
    return AgentTarget(path.fileName.toString(), null, repository)
  }
  if (path.parent?.parent == root.resolve(".worktrees/issues") &&
      path.fileName.toString() in listOf("claude", "codex")) {
    val scope = path.parent.fileName.toString()
    if (Regex("[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}").matches(scope))
      return AgentTarget(path.fileName.toString(), scope, repository)
  }
  return null
}

private class IntegrationWorker(private val project: Project, private val root: Path, private val key: String,
                                private val step: IntegrationStep) {
  private val states = ApplicationManager.getApplication().service<AgentStates>()
  private var lastProcessCheck = 0L
  private val conflictMessages = mutableSetOf<String>()
  private var blocked = false
  // Set before a Git merge starts; a failure after that point leaves the repository state uncertain.
  private var mutating = false
  private var lastCheckFailure = ""
  private var reviewRetryAt = Long.MAX_VALUE
  private var checkedEpoch = -1L
  private val signals = project.service<AgentRepositorySignals>()

  private fun belongsToIde(process: ProcessHandle, channel: String, records: List<ScopedIdeActivity.Record>): Boolean {
    val current = ProcessHandle.current()
    val launcher = current.info().command().orElse("")
    val prefix = "DIAKONOS_IDE_ATTACH=$channel:"
    val marker = if (records.isEmpty() || !launcher.endsWith("/bin/diakonos")) null else runCatching {
      java.nio.file.Files.newInputStream(Path.of("/proc", process.pid().toString(), "environ")).use {
        it.readNBytes(131072).toString(Charsets.UTF_8).split('\u0000').firstOrNull { it.startsWith(prefix) }
      }
    }.getOrNull()
    var parent = process.parent().orElse(null)
    while (parent != null) {
      if (parent.pid() == current.pid()) return true
      val pid = parent.pid()
      if (marker == "$prefix$pid" && parent.info().command().orElse("") == launcher &&
          records.any { it.pid == pid && it.alive() }) return true
      parent = parent.parent().orElse(null)
    }
    return false
  }

  private fun defer(agent: String, reason: String, scope: String? = null) = states.change(key, agent, scope) { it.copy(deferral = reason) }
  private fun runtimeKey(scope: String?): String {
    if (scope == null) return key
    val input = root.toRealPath().toString().toByteArray() + byteArrayOf(0) + scope.toByteArray()
    return MessageDigest.getInstance("SHA-256").digest(input).joinToString("") { "%02x".format(it) }.take(16)
  }
  private fun outsideAttacher(agent: String, scope: String? = null,
                              records: List<ScopedIdeActivity.Record> = emptyList()): Boolean {
    val channel = project.service<AgentSupervisor>().channel
    val socket = Path.of(System.getenv("HOME") ?: System.getProperty("user.home"), ".cache/Diakonos/agents", channel, runtimeKey(scope), "$agent.sock").toString()
    return ProcessHandle.allProcesses().use { processes -> processes.anyMatch { process ->
      val info = process.info()
      val args = info.arguments().orElse(emptyArray())
      info.command().orElse("").endsWith("/dtach") && "-a" in args && socket in args &&
        !belongsToIde(process, channel, records)
    } }
  }
  private fun gate(agent: String, repository: GitRepository, ready: AgentEventSpool.Ready? = null,
                   scope: String? = null): String? {
    if (!states.eventsSettled(key)) return "waiting for queued state events"
    val records = scope?.let { ScopedIdeActivity.records(key, agent, it) }.orEmpty()
    if (outsideAttacher(agent, scope, records)) {
      // An external attacher may leave an unsent draft. Require renewed authorization after it leaves.
      states.change(key, agent, scope) { it.copy(externalAttached = true, externalAttachNanos = System.nanoTime()) }
      return "external attacher present"
    }
    val state = states.state(key, agent, scope)
    if (state.editorFocused || records.any { it.focused && it.alive() }) return "agent editor focused"
    val authorized = ready?.let { states.monotonic(it.epochNanos()) } ?: state.doneNanos
    if (state.externalAttachNanos > authorized) return "waiting for READY after external attach"
    if (ready == null && (state.doneNanos == 0L || state.phase !in listOf(AgentPhase.DONE, AgentPhase.EXITED))) {
      return "waiting for agent done before branch update"
    }
    val siblingInput = records.maxOfOrNull { states.monotonic(it.input) } ?: 0L
    if (maxOf(state.inputNanos, siblingInput) > authorized) return if (ready == null) "newer user input" else "newer user input; publish READY again"
    val root = repository.root.toNioPath().toAbsolutePath().normalize()
    if (unsavedPaths().any { it.startsWith(root) }) return "agent has unsaved editor changes"
    if (!clean(project, repository)) return "agent has uncommitted changes"
    return null
  }
  fun tick() {
    if (project.isDisposed) return
    val lock = IntegrationLocks.forRoot(root)
    lock.lock()
    try { tickLocked() } finally { lock.unlock() }
  }

  // Timed from the end of the failed check, which may itself have taken a whole timeout.
  private fun retryCheck(error: Exception? = null) {
    reviewRetryAt = minOf(reviewRetryAt, System.nanoTime() + 30_000_000_000L)
    val failure = error?.toString() ?: return
    if (failure == lastCheckFailure) return
    lastCheckFailure = failure
    com.intellij.openapi.diagnostic.Logger.getInstance(IntegrationWorker::class.java).warn("Integration check failed; retrying", error)
  }

  private fun tickLocked() {
    if (project.isDisposed) return
    try {
      mutating = false
      val now = System.nanoTime()
      if (now - lastProcessCheck > 2_000_000_000L) {
        lastProcessCheck = now
        val running = project.service<AgentSupervisor>().command("list")
        signals.activeAgents = running.toSet()
        for (agent in listOf("claude", "codex")) {
          val state = states.state(key, agent)
          if (agent !in running && state.phase != AgentPhase.EXITED) states.phase(key, agent, AgentPhase.EXITED)
          else if (agent in running && state.phase == AgentPhase.EXITED) states.phase(key, agent, AgentPhase.RUNNING)
        }
      }
      if (blocked) return
      if (!states.eventsSettled(key)) {
        for (agent in listOf("claude", "codex")) defer(agent, "waiting for queued state events")
        return
      }
      for (agent in listOf("claude", "codex")) {
        val state = states.state(key, agent)
        if (state.externalAttached) {
          if (!outsideAttacher(agent)) {
            states.change(key, agent) { it.copy(externalAttached = false, deferral = "waiting for READY after external attach") }
            signals.epoch.incrementAndGet()
          } else if (states.pendingReady(key, agent).any { states.monotonic(it.epochNanos()) >= state.externalAttachNanos }) {
            states.change(key, agent) { it.copy(externalAttachNanos = System.nanoTime()) }
          }
        }
      }
      val epoch = signals.epoch.get()
      if (epoch == checkedEpoch && now < reviewRetryAt) return
      reviewRetryAt = Long.MAX_VALUE
      checkedEpoch = epoch
      val repositories = GitRepositoryManager.getInstance(project).repositories
      val main = repositories.firstOrNull { it.root.toNioPath().toAbsolutePath().normalize() == root } ?: return
      main.update()
      val mainHead = revision(project, main, "HEAD") ?: return
      val targets = repositories.mapNotNull { agentTarget(root, it) }
      for (target in targets) {
        val agent = target.provider
        val scope = target.scope
        val repository = target.repository
        mutating = false
        try {
          repository.update()
          val expectedBranch = if (scope == null) "agent/$agent" else "agent/issues/$scope/$agent"
          if (repository.currentBranch?.name != expectedBranch) { defer(agent, "agent branch changed", scope); continue }
          val head = revision(project, repository, "HEAD") ?: continue
          var state = states.state(key, agent, scope)
          if (state.externalAttached && !outsideAttacher(agent, scope,
              scope?.let { ScopedIdeActivity.records(key, agent, it) }.orEmpty())) {
            states.change(key, agent, scope) { it.copy(externalAttached = false, deferral = "waiting for READY after external attach") }
            signals.epoch.incrementAndGet()
            state = states.state(key, agent, scope)
          }
          val requests = states.pendingReady(key, agent, scope)
          if (requests.isEmpty()) {
            if (head == mainHead) { defer(agent, "", scope); continue }
            if (!ancestor(project, main, head, mainHead)) {
              defer(agent, "commits awaiting diakonos-ready", scope)
            } else {
              val reason = gate(agent, repository, scope = scope)
              if (reason != null) { defer(agent, reason, scope); continue }
              val incoming = binary(project, repository, GitCommand.DIFF, "--name-only", "--no-renames", "-z", head, mainHead)
                .split('\u0000').filter { it.isNotEmpty() }
              val ignored = ignoredOverlap(project, repository, incoming)
              if (ignored != null) {
                defer(agent, "worktree has an ignored file in incoming paths: $ignored", scope)
                continue
              }
              mutating = true
              command(project, repository, GitCommand.MERGE, "--ff-only", "--no-overwrite-ignore", "--no-edit", mainHead).throwOnError()
              repository.update()
              VcsDirtyScopeManager.getInstance(project).dirDirtyRecursively(repository.root)
              defer(agent, "", scope)
            }
            continue
          }
          val missing = requests.firstOrNull { revision(project, repository, "${it.commit()}^{commit}") == null }
          if (missing != null) { defer(agent, "READY commit ${missing.commit()} is not in this repository; READY retained", scope); retryCheck(); continue }
          val reviewed = scope != null || reviewRequired(project, root)
          val first = requests.first()
          if (ancestor(project, main, first.commit(), mainHead)) {
            // A completed merge is evidence of the prior decision. New criteria
            // can veto future merges but cannot invalidate the historical receipt.
            // Reachable from main without its own receipt, for example carried by the next writer's merge.
            if (scope != null && java.nio.file.Files.exists(mergeIntent(root, scope, first.commit())))
              try { recoverMergeOutcome(project, main, root, scope, first.commit()) }
            catch (error: Exception) {
              defer(agent, "merge already reached main; recovery receipt unavailable: ${error.message?.take(100)}", scope)
              continue
            }
            states.completeReady(key, setOf(first.sequence()))
            defer(agent, "", scope)
            continue
          }
          val needsRenewal = state.inputNanos > states.monotonic(first.epochNanos()) ||
            state.externalAttachNanos > states.monotonic(first.epochNanos()) || first.conflictMain() == mainHead
          val ready = if (reviewed) {
            requests.lastOrNull { it.commit() == head } ?: run {
              defer(agent, "waiting for READY at current agent HEAD", scope)
              null
            } ?: continue
          } else if (needsRenewal) requests.drop(1).firstOrNull {
            state.inputNanos <= states.monotonic(it.epochNanos()) &&
              state.externalAttachNanos <= states.monotonic(it.epochNanos()) &&
              ancestor(project, repository, first.commit(), it.commit())
          } ?: first else first
          val reason = gate(agent, repository, ready, scope)
          if (reason != null) { defer(agent, reason, scope); retryCheck(); continue }
          if (!ancestor(project, repository, ready.commit(), head)) {
            defer(agent, "READY commit is no longer in the agent branch", scope); continue
          }
          if (main.state.toString() != "NORMAL" || main.currentBranch == null) {
            defer(agent, "main Git operation in progress", scope); continue
          }
          val conflictKey = "$agent/${scope.orEmpty()}/$mainHead/${ready.sequence()}"
          val conflictPrefix = "$agent/${scope.orEmpty()}/"
          conflictMessages.removeIf { it.startsWith(conflictPrefix) && it != conflictKey }
          if (conflictKey in conflictMessages) { defer(agent, "waiting for conflict resolution READY", scope); continue }
          val previousConflict = ready.conflictMain().takeIf { it == mainHead }?.let { IntegrationResult.Conflict(it) }
          when (val result = previousConflict ?: step.integrate(project, main, agent, ready.commit(), ready.summary(), scope,
              recheck = { gate(agent, repository, ready, scope) }) { mutating = true }) {
            IntegrationResult.Integrated -> {
              // A renewed/conflict-resolution request may supersede older requests only if it contains their work.
              val completed = requests.takeWhile { it.sequence() <= ready.sequence() }.filter {
                ancestor(project, main, it.commit(), ready.commit())
              }.map { it.sequence() }.toSet()
              states.completeReady(key, completed)
              defer(agent, "", scope)
              break // Re-read main before touching another request/agent.
            }
            is IntegrationResult.Deferred -> {
              defer(agent, result.reason, scope)
              if (reviewed) reviewRetryAt = now + 5_000_000_000L
            }
            is IntegrationResult.RecoveryRequired -> {
              defer(agent, result.reason, scope)
              break
            }
            is IntegrationResult.Conflict -> {
              states.conflict(key, ready.sequence(), result.mainCommit)
              val text = "Diakonos could not integrate READY commit ${ready.commit()} because it conflicts with main commit ${result.mainCommit}. " +
                "In your own worktree, merge ${result.mainCommit}, resolve the conflicts, commit the resolution, then run diakonos-ready with a one-line summary again. Do not edit the main worktree."
              val sent = if (scope != null) {
                try {
                  val helper = Path.of(com.intellij.openapi.application.PathManager.getHomePath(), "bin", "diakonos-youtrack.py")
                  val process = ProcessBuilder("/usr/bin/python3", "-I", helper.toString(), "enqueue-conflict",
                    root.toString(), scope, ready.commit(), ready.sequence().toString(), result.mainCommit).start()
                  if (!process.waitFor(60, java.util.concurrent.TimeUnit.SECONDS)) {
                    process.destroyForcibly()
                    false
                  } else process.exitValue() == 0
                } catch (_: Exception) { false }
              } else gate(agent, repository, ready, scope) == null && states.send(key, agent, text, ready)
              if (sent) {
                conflictMessages.add(conflictKey)
                defer(agent, "waiting for conflict resolution READY", scope)
              } else defer(agent, if (scope != null)
                "waiting for scoped conflict notification to be persisted"
                else "waiting for idle attached agent to receive conflict instructions", scope)
            }
          }
        } catch (error: CancellationException) { throw error }
        catch (error: Exception) {
          // No Git merge started for this target, so retry it after a pause.
          if (mutating) throw error
          defer(agent, "integration check failed: ${error.message?.take(160)}", scope)
          retryCheck(error)
        }
      }
    }
    catch (error: CancellationException) { throw error }
    catch (error: Exception) {
      if (mutating) {
        // An uncertain Git mutation must be inspected rather than retried blindly.
        blocked = true
        for (agent in listOf("claude", "codex")) defer(agent, "integration stopped: ${error.message?.take(160)}")
        com.intellij.openapi.diagnostic.Logger.getInstance(IntegrationWorker::class.java).warn("Automatic integration stopped", error)
      } else {
        for (agent in listOf("claude", "codex")) defer(agent, "integration check failed: ${error.message?.take(160)}")
        retryCheck(error)
      }
    }
  }
}
