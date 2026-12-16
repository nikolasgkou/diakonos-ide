package org.diakonos.supervisor

import com.intellij.openapi.Disposable
import com.intellij.openapi.application.ApplicationActivationListener
import com.intellij.openapi.application.ApplicationManager
import com.intellij.openapi.components.Service
import com.intellij.openapi.components.service
import com.intellij.openapi.project.Project
import com.intellij.openapi.vfs.VirtualFileManager
import com.intellij.openapi.vfs.newvfs.BulkFileListener
import com.intellij.openapi.vfs.newvfs.events.VFileEvent
import com.intellij.openapi.wm.IdeFrame
import git4idea.repo.GitRepository
import git4idea.repo.GitRepositoryManager
import java.nio.file.*
import java.security.MessageDigest
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicLong

/** Cheap signals; no idle Git command loop or recursive worktree source watch. */
@Service(Service.Level.PROJECT)
class AgentRepositorySignals(private val project: Project) : Disposable {
  private val root = Path.of(requireNotNull(project.basePath)).toRealPath()
  private val key = MessageDigest.getInstance("SHA-256").digest(root.toString().toByteArray())
    .joinToString("") { "%02x".format(it) }.take(16)
  val epoch = AtomicLong(1)
  @Volatile var activeAgents: Set<String> = emptySet()
  private val pending = ConcurrentHashMap<String, Long>()
  private data class Observed(val event: Long, val input: Long, val focused: Boolean, val ready: Long)
  private val observed = mutableMapOf<String, Observed>()
  private val watched = ConcurrentHashMap.newKeySet<Path>()
  private val watch = FileSystems.getDefault().newWatchService()
  @Volatile private var disposed = false
  private var fallback = System.nanoTime()
  private var discoveredEpoch = -1L
  private var discoveredRoots: List<String> = emptyList()
  private val focusListener = java.beans.PropertyChangeListener { event ->
    val component = event.newValue as? java.awt.Component
    val oldComponent = event.oldValue as? java.awt.Component
    val window = component?.let { javax.swing.SwingUtilities.getWindowAncestor(it) }
    val oldWindow = oldComponent?.let { javax.swing.SwingUtilities.getWindowAncestor(it) }
    if (window != null && window != oldWindow && window == com.intellij.openapi.wm.WindowManager.getInstance().getFrame(project)) signalAll()
  }

  init {
    val bus = ApplicationManager.getApplication().messageBus.connect(this)
    bus.subscribe(AgentStateListener.TOPIC, AgentStateListener {
      val states = ApplicationManager.getApplication().service<AgentStates>()
      for (agent in listOf("claude", "codex")) {
        val lane = "$key/$agent"
        val scoped = states.all().filterKeys { it.startsWith("$lane/") }
        var changed = false
        for ((id, state) in scoped + (lane to states.state(key, agent))) {
          val value = Observed(state.eventNanos, state.inputNanos, state.editorFocused, state.readyRevision)
          val old = observed.put(id, value)
          if (old != value) changed = true
        }
        if (changed) signal(agent)
      }
    })
    java.awt.KeyboardFocusManager.getCurrentKeyboardFocusManager()
      .addPropertyChangeListener("permanentFocusOwner", focusListener)
    bus.subscribe(ApplicationActivationListener.TOPIC, object : ApplicationActivationListener {
      override fun applicationActivated(ideFrame: IdeFrame) { if (ideFrame.project == project) signalAll() }
    })
    bus.subscribe(VirtualFileManager.VFS_CHANGES, object : BulkFileListener {
      override fun after(events: List<VFileEvent>) {
        if (events.any {
          val path = it.path
          path.startsWith("$root/") && !path.startsWith("$root/.git/") &&
            !path.startsWith("$root/.idea/") && !path.startsWith("$root/.worktrees/")
        }) epoch.incrementAndGet()
      }
    })
    ApplicationManager.getApplication().executeOnPooledThread {
      try {
        while (!disposed) {
          val changed = watch.take()
          val directory = changed.watchable() as Path
          var relevant = false
          for (event in changed.pollEvents()) {
            val name = event.context()?.toString() ?: ""
            if (event.kind() == StandardWatchEventKinds.OVERFLOW ||
                (directory.toString().contains("/refs/heads") && !name.endsWith(".lock")) ||
                name in listOf("HEAD", "packed-refs")) relevant = true
          }
          if (!changed.reset()) watched.remove(directory)
          if (relevant) signalAll()
        }
      } catch (_: ClosedWatchServiceException) { }
      catch (error: Exception) {
        if (!disposed) com.intellij.openapi.diagnostic.Logger.getInstance(AgentRepositorySignals::class.java)
          .warn("Git ref watch unavailable; active-agent fallback remains enabled", error)
      }
    }
  }
  fun signal(agent: String) {
    pending[agent] = System.nanoTime()
    epoch.incrementAndGet()
  }
  fun signalAll() { signal("claude"); signal("codex") }

  private fun register(path: Path) {
    if (Files.isDirectory(path) && watched.add(path)) {
      try { path.register(watch, StandardWatchEventKinds.ENTRY_CREATE,
                           StandardWatchEventKinds.ENTRY_MODIFY, StandardWatchEventKinds.ENTRY_DELETE) }
      catch (error: Exception) { watched.remove(path); if (!disposed) throw error }
    }
  }
  private fun agent(repository: GitRepository): String? {
    val path = repository.root.toNioPath().toAbsolutePath().normalize()
    return if (path.parent == root.resolve(".worktrees") && path.fileName.toString() in listOf("claude", "codex"))
      path.fileName.toString() else null
  }
  /** One serialized caller debounces roots; native Changes serializes its own asynchronous updates. */
  fun refresh() {
    if (disposed || project.isDisposed) return
    val repositories = GitRepositoryManager.getInstance(project).repositories
    val epoch = epoch.get()
    val roots = repositories.map { it.root.path }.sorted()
    if (epoch != discoveredEpoch || roots != discoveredRoots) {
      discoveredEpoch = epoch
      discoveredRoots = roots
      for (repository in repositories) {
        register(repository.repositoryFiles.worktreeGitDir.toNioPath())
        val heads = repository.repositoryFiles.refsHeadsFile.toPath()
        register(heads.parent.parent)
        if (Files.isDirectory(heads)) Files.walk(heads).use { paths -> paths.filter { Files.isDirectory(it) }.forEach { register(it) } }
      }
    }
    val now = System.nanoTime()
    if (now - fallback >= 45_000_000_000L) {
      fallback = now
      (activeAgents + ApplicationManager.getApplication().service<AgentStates>().pendingReadyAgents(key)).forEach { signal(it) }
    }
    for (repository in repositories) {
      val name = agent(repository) ?: continue
      val due = pending[name] ?: continue
      if (now - due < 250_000_000L || !pending.remove(name, due)) continue
      repository.update()
      com.intellij.openapi.vcs.changes.VcsDirtyScopeManager.getInstance(project).dirDirtyRecursively(repository.root)
      this.epoch.incrementAndGet() // Re-evaluate gates after the native repository snapshot has caught up.
    }
  }
  override fun dispose() {
    disposed = true
    watch.close()
    java.awt.KeyboardFocusManager.getCurrentKeyboardFocusManager()
      .removePropertyChangeListener("permanentFocusOwner", focusListener)
  }
}
