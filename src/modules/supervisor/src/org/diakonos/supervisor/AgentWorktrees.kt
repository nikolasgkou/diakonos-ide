package org.diakonos.supervisor

import com.intellij.openapi.application.ApplicationManager
import com.intellij.openapi.application.PathManager
import org.diakonos.environment.ProjectEnvironment
import com.intellij.openapi.components.Service
import com.intellij.openapi.components.service
import com.intellij.openapi.project.Project
import com.intellij.openapi.vcs.ProjectLevelVcsManager
import com.intellij.openapi.vcs.VcsDirectoryMapping
import com.intellij.openapi.vcs.ex.ProjectLevelVcsManagerEx
import com.intellij.openapi.progress.ProgressManager
import com.intellij.openapi.vfs.LocalFileSystem
import com.intellij.platform.workspace.jps.entities.ContentRootEntity
import com.intellij.platform.workspace.storage.EntityStorage
import com.intellij.vcsUtil.VcsUtil
import com.intellij.workspaceModel.core.fileIndex.WorkspaceFileIndexContributor
import com.intellij.workspaceModel.core.fileIndex.WorkspaceFileSetRegistrar
import com.intellij.workspaceModel.ide.ProjectRootEntity
import git4idea.commands.Git
import git4idea.commands.GitCommand
import git4idea.commands.GitLineHandler
import git4idea.repo.GitRepository
import git4idea.repo.GitRepositoryManager
import java.nio.file.Files
import java.nio.file.LinkOption.NOFOLLOW_LINKS
import java.nio.file.Path
import java.nio.file.StandardOpenOption
import java.util.UUID
import java.util.concurrent.TimeUnit

/** Native file-index exclusion, with no persisted .idea exclusion or module rewrite. */
class AgentWorktreeExclusion : WorkspaceFileIndexContributor<ContentRootEntity> {
  override val entityClass: Class<ContentRootEntity> get() = ContentRootEntity::class.java
  override fun registerFileSets(entity: ContentRootEntity, registrar: WorkspaceFileSetRegistrar, storage: EntityStorage) {
    registrar.registerExcludedRoot(entity.url.append(".worktrees"), entity)
  }
}

/** Module-free folder projects use this native root kind instead of a module content root. */
class AgentProjectRootExclusion : WorkspaceFileIndexContributor<ProjectRootEntity> {
  override val entityClass: Class<ProjectRootEntity> get() = ProjectRootEntity::class.java
  override fun registerFileSets(entity: ProjectRootEntity, registrar: WorkspaceFileSetRegistrar, storage: EntityStorage) {
    registrar.registerExcludedRoot(entity.root.append(".worktrees"), entity)
  }
}

/** Verify Git's linked-worktree registration without starting the environment or running project tools. */
private fun canonicalScope(scope: String?): String? {
  if (scope == null) return null
  val canonical = try { UUID.fromString(scope).toString() } catch (_: IllegalArgumentException) {
    error("Issue scope must be a UUID")
  }
  require(canonical == scope) { "Issue scope must be a canonical UUID" }
  return canonical
}

private fun worktreePath(root: Path, provider: String, scope: String?): Path =
  if (scope == null) root.resolve(".worktrees").resolve(provider)
  else root.resolve(".worktrees/issues").resolve(scope).resolve(provider)

private fun branchName(provider: String, scope: String?): String =
  if (scope == null) "agent/$provider" else "agent/issues/$scope/$provider"

internal fun registeredAgentWorktrees(root: Path, scope: String? = null): List<Path> {
  if (scope != null) return registeredAgentWorktreesForScope(root, canonicalScope(scope))
  val legacy = registeredAgentWorktreesForScope(root, null)
  val issues = root.resolve(".worktrees/issues")
  if (!Files.isDirectory(issues, NOFOLLOW_LINKS)) return legacy
  val scoped = mutableListOf<Path>()
  Files.list(issues).use { scopes -> scopes.forEach { directory ->
    val value = directory.fileName.toString()
    if (Files.isDirectory(directory, NOFOLLOW_LINKS) && runCatching { canonicalScope(value) == value }.getOrDefault(false)) {
      scoped += registeredAgentWorktreesForScope(root, value)
    }
  } }
  return legacy + scoped
}

private fun registeredAgentWorktreesForScope(root: Path, canonical: String?): List<Path> {
  fun line(file: Path): String? {
    if (!Files.isRegularFile(file, NOFOLLOW_LINKS) || Files.size(file) > 8192) return null
    return Files.readString(file).removeSuffix("\n").takeIf { it.isNotEmpty() && '\n' !in it }
  }
  fun pointer(file: Path, prefix: String = ""): Path? {
    val value = line(file) ?: return null
    if (!value.startsWith(prefix)) return null
    return file.parent.resolve(value.removePrefix(prefix)).toRealPath()
  }
  val git = root.resolve(".git")
  val registry = git.resolve("worktrees")
  val parent = root.resolve(".worktrees")
  if (!listOf(git, registry, parent).all { Files.isDirectory(it, NOFOLLOW_LINKS) }) return emptyList()
  return listOf("claude", "codex").mapNotNull { agent ->
    val target = worktreePath(root, agent, canonical)
    val link = target.resolve(".git")
    try {
      if (!Files.isDirectory(target, NOFOLLOW_LINKS)) return@mapNotNull null
      val record = pointer(link, "gitdir: ") ?: return@mapNotNull null
      target.takeIf {
          record.parent == registry && pointer(record.resolve("gitdir")) == link &&
          pointer(record.resolve("commondir")) == git && line(record.resolve("HEAD")) == "ref: refs/heads/${branchName(agent, canonical)}"
      }
    } catch (_: java.io.IOException) {
      null // Deleted or incomplete registration.
    } catch (_: java.nio.file.InvalidPathException) {
      null
    }
  }
}

@Service(Service.Level.PROJECT)
class AgentWorktrees(private val project: Project) {
  private val base: Path get() = Path.of(requireNotNull(project.basePath)).toRealPath()
  val projectScope: String? get() {
    val value = base
    if (value.fileName?.toString() !in listOf("claude", "codex")) return null
    val scopeDir = value.parent ?: return null
    val issues = scopeDir.parent ?: return null
    val worktrees = issues.parent ?: return null
    if (issues.fileName?.toString() != "issues" || worktrees.fileName?.toString() != ".worktrees") return null
    return canonicalScope(scopeDir.fileName?.toString())
  }
  val root: Path get() {
    val value = base
    val parent = value.parent ?: return value
    if (parent.fileName?.toString() == ".worktrees") return parent.parent ?: value
    val maybeIssues = parent.parent ?: return value
    val maybeWorktrees = maybeIssues.parent ?: return value
    if (maybeIssues.fileName?.toString() == "issues" && maybeWorktrees.fileName?.toString() == ".worktrees")
      return maybeWorktrees.parent ?: value
    return value
  }

  fun path(agent: String, scope: String? = null): Path {
    require(agent in listOf("claude", "codex"))
    return worktreePath(root, agent, canonicalScope(scope))
  }

  fun pathUnder(project: Path, agent: String, scope: String? = null): Path {
    require(agent in listOf("claude", "codex"))
    return worktreePath(project.toRealPath(), agent, canonicalScope(scope))
  }

  fun repository(path: Path): GitRepository {
    val local = LocalFileSystem.getInstance()
    local.refreshAndFindFileByNioFile(path.resolve(".git"))
    val file = local.refreshAndFindFileByNioFile(path)
      ?: error("Repository directory is unavailable: $path")
    repeat(50) {
      ProgressManager.checkCanceled()
      check(!project.isDisposed)
      GitRepositoryManager.getInstance(project).getRepositoryForRoot(file)?.let { return it }
      Thread.sleep(100)
    }
    error("Git mapping did not become ready for $path; repository left untouched")
  }

  private fun mapRoots(paths: List<Path>) {
    ApplicationManager.getApplication().invokeAndWait {
      check(!project.isDisposed)
      val manager = ProjectLevelVcsManager.getInstance(project)
      val directories = paths.map { it.toString() }.toSet()
      val current = manager.getDirectoryMappings()
      if (directories.all { dir -> current.any { it.directory == dir && it.vcs == "Git" } }) return@invokeAndWait
      val existing = current.filterNot {
        it.directory in directories || (it.directory.isEmpty() && root in paths)
      }
      manager.setDirectoryMappings(existing + paths.map { VcsDirectoryMapping(it.toString(), "Git") })
      (manager as ProjectLevelVcsManagerEx).scheduleMappedRootsUpdate()
    }
  }

  private var managedIdeaExcluded = false

  private fun excludeManagedIdea() {
    if (managedIdeaExcluded || !project.service<ProjectEnvironment>().enrolled()) return
    // Git's common info/exclude is shared by the root and all linked worktrees.
    // Git still reports changes to tracked .idea files. Resolve/write entirely in the guest.
    val controller = Path.of(PathManager.getHomePath(), "bin", "diakonos-env.py")
    val script = """
      from pathlib import Path
      from subprocess import check_output
      exclude = Path(check_output(['git', 'rev-parse', '--git-path', 'info/exclude'], text=True).rstrip('\n'))
      exclude.parent.mkdir(parents=True, exist_ok=True)
      if not exclude.exists() or b'/.idea/' not in exclude.read_bytes().splitlines():
          with exclude.open('ab') as out:
              out.write(b'\n/.idea/\n')
    """.trimIndent()
    val process = ProcessBuilder("/usr/bin/python3", "-I", controller.toString(), "exec", root.toString(),
                                 "--cwd", root.toString(), "--", "/usr/bin/python3", "-I", "-c", script)
      .redirectOutput(ProcessBuilder.Redirect.DISCARD).redirectError(ProcessBuilder.Redirect.DISCARD).start()
    if (!process.waitFor(20, TimeUnit.SECONDS)) {
      process.destroyForcibly()
      error("Timed out configuring the managed Git metadata exclusion")
    }
    check(process.exitValue() == 0) { "Could not configure the managed Git metadata exclusion" }
    managedIdeaExcluded = true
  }

  @Synchronized
  fun mapRegistered(scope: String? = null): Set<Path> {
    val agents = registeredAgentWorktrees(root, scope)
    if (agents.isEmpty()) return emptySet()
    excludeManagedIdea()
    val paths = listOf(root) + agents
    mapRoots(paths)
    return paths.toSet()
  }

  /** Called off EDT only on explicit Start; existing worktrees and branches are never forced. */
  @Synchronized
  fun ensure(agent: String, scope: String? = null): Path {
    val canonical = canonicalScope(scope)
    val target = path(agent, canonical)
    val parent = target.parent
    val managedParents = if (canonical == null) listOf(root.resolve(".worktrees"), parent)
      else listOf(root.resolve(".worktrees"), root.resolve(".worktrees/issues"), parent)
    check((managedParents + target).none(Files::isSymbolicLink)) { "Agent worktree paths must not be symlinks" }
    check(managedParents.all { !Files.exists(it) || Files.isDirectory(it) }) { "$parent is not a directory" }
    mapRoots(listOf(root))
    val main = repository(root)
    main.update()
    val source = main.currentBranch ?: error("Check out a branch before starting an agent")
    check(main.currentRevision != null) { "Commit the initial repository state before starting an agent" }
    val branch = branchName(agent, canonical)
    val git = Git.getInstance()
    val existing = git.listWorktrees(main).firstOrNull { Path.of(it.path.path).toAbsolutePath().normalize() == target }
    if (existing != null) {
      check(!existing.isPrunable && existing.currentBranch?.name == branch && Files.isDirectory(target)) {
        "Existing worktree at $target is not the expected $branch; it was left untouched"
      }
    }
    else {
      check(!Files.exists(target)) { "$target already exists and is not a registered worktree; left untouched" }
      check(main.branches.localBranches.none { it.name == branch }) {
        "$branch already exists outside the expected worktree; left untouched"
      }
      Files.createDirectories(parent)
      git.createWorkingTree(main, VcsUtil.getFilePath(target.toFile(), true), source, branch).throwOnError()
    }
    val exclude = main.repositoryFiles.excludeFile.toPath()
    val lines = if (Files.exists(exclude)) Files.readAllLines(exclude) else emptyList()
    if (lines.none { it.trim() in listOf("/.worktrees/", ".worktrees/") }) {
      Files.createDirectories(exclude.parent)
      Files.writeString(exclude, "\n# Diakonos agent worktrees\n/.worktrees/\n",
                        StandardOpenOption.CREATE, StandardOpenOption.APPEND)
    }
    val trackedIdea = GitLineHandler(project, main.root, GitCommand.LS_FILES).apply {
      setSilent(true)
      addParameters("--", ".idea")
    }.let { git.runCommand(it).getOutputOrThrow().isNotEmpty() }
    if (!project.service<ProjectEnvironment>().enrolled() && !trackedIdea && lines.none { it.trim() in listOf("/.idea/", ".idea/") }) {
      Files.createDirectories(exclude.parent)
      Files.writeString(exclude, "\n# Native IDE project state\n/.idea/\n",
                        StandardOpenOption.CREATE, StandardOpenOption.APPEND)
    }
    LocalFileSystem.getInstance().refreshAndFindFileByNioFile(target.resolve(".git"))
    check(target in mapRegistered(canonical)) { "Agent worktree registration changed before mapping: $target" }
    repository(target).update()
    return target
  }
}
