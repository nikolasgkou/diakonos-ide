package org.diakonos.supervisor

import java.nio.file.Files
import java.nio.file.LinkOption.NOFOLLOW_LINKS
import java.nio.file.Path
import java.nio.file.StandardCopyOption
import java.nio.file.attribute.PosixFilePermissions
import java.time.Instant

/** Host-side lane state, separate from the event producer directory mounted in the guest. */
object ScopedIdeActivity {
  private val channel = System.getProperty("diakonos.channel", "stable")
  private val root = Path.of(System.getenv("DIAKONOS_STATE_HOME")
    ?: Path.of(System.getenv("HOME") ?: System.getProperty("user.home"), ".local", "state", "diakonos").toString(),
    "ide-activity", channel)
  private val owner = ProcessHandle.current()
  private val start = owner.info().startInstant().orElseThrow().toEpochMilli()
  private val lock = Any()

  data class Record(val pid: Long, val start: Long, val focused: Boolean, val input: Long) {
    fun alive(): Boolean = ProcessHandle.of(pid).orElse(null)?.info()?.startInstant()?.orElse(null)?.toEpochMilli() == start
  }

  private fun lane(project: String, agent: String, scope: String): Path {
    require(project.matches(Regex("[0-9a-f]{16}")))
    require(agent == "claude" || agent == "codex")
    require(java.util.UUID.fromString(scope).toString() == scope)
    return root.resolve(project).resolve(scope).resolve(agent)
  }

  private fun read(file: Path): Record {
    check(Files.isRegularFile(file, NOFOLLOW_LINKS) && Files.size(file) <= 128) { "Invalid IDE activity record" }
    val fields = Files.readString(file).split(' ')
    check(fields.size == 4 && fields[2] in listOf("0", "1")) { "Invalid IDE activity record" }
    return Record(fields[0].toLong(), fields[1].toLong(), fields[2] == "1", fields[3].toLong())
  }

  fun records(project: String, agent: String, scope: String): List<Record> {
    val directory = lane(project, agent, scope)
    if (Files.notExists(directory, NOFOLLOW_LINKS)) return emptyList()
    return Files.list(directory).use { paths ->
      paths.filter { it.fileName.toString().matches(Regex("[0-9]+-[0-9]+")) }.map(::read).toList()
    }
  }

  fun publish(project: String, agent: String, scope: String, focused: Boolean? = null, input: Boolean = false) {
    synchronized(lock) {
      val directory = lane(project, agent, scope)
      val permissions = PosixFilePermissions.asFileAttribute(PosixFilePermissions.fromString("rwx------"))
      Files.createDirectories(directory, permissions)
      val file = directory.resolve("${owner.pid()}-$start")
      val previous = if (Files.exists(file, NOFOLLOW_LINKS)) read(file) else null
      val active = focused ?: previous?.focused ?: false
      val timestamp = if (input) Instant.now().let { it.epochSecond * 1_000_000_000L + it.nano }
        else previous?.input ?: 0L
      val temporary = Files.createTempFile(directory, ".activity-", null)
      try {
        Files.writeString(temporary, "${owner.pid()} $start ${if (active) 1 else 0} $timestamp")
        Files.move(temporary, file, StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
      } finally {
        Files.deleteIfExists(temporary)
      }
    }
  }
}
