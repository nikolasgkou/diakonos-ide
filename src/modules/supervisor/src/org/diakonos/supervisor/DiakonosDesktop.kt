package org.diakonos.supervisor

import com.google.gson.JsonObject
import com.google.gson.JsonParser
import java.util.concurrent.CompletableFuture
import java.util.concurrent.TimeUnit

/** Sway fallback is restricted to this JVM and an exact title from an owned AWT frame. */
object DiakonosDesktop {
  fun focus(title: String) {
    if (System.getenv("SWAYSOCK").isNullOrEmpty()) return
    runCatching {
      val process = ProcessBuilder("swaymsg", "-t", "get_tree").start()
      val output = CompletableFuture.supplyAsync { process.inputStream.bufferedReader().readText() }
      if (!process.waitFor(2, TimeUnit.SECONDS)) { process.destroyForcibly(); return }
      fun find(node: JsonObject): Long? {
        if (node.get("pid")?.takeUnless { it.isJsonNull }?.asLong == ProcessHandle.current().pid() &&
            node.get("name")?.takeUnless { it.isJsonNull }?.asString == title) return node.get("id").asLong
        for (key in listOf("nodes", "floating_nodes")) {
          for (child in node.getAsJsonArray(key) ?: continue) find(child.asJsonObject)?.let { return it }
        }
        return null
      }
      val id = find(JsonParser.parseString(output.get(1, TimeUnit.SECONDS)).asJsonObject) ?: return
      val focus = ProcessBuilder("swaymsg", "[con_id=$id]", "focus").start()
      if (!focus.waitFor(2, TimeUnit.SECONDS)) focus.destroyForcibly()
    }
  }
}
