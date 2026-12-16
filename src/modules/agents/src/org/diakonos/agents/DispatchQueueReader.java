package org.diakonos.agents;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.LinkOption;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;
import java.util.Set;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;
import java.util.regex.Pattern;

/** Reads the product dispatcher database without opening it for writes or selecting private job fields. */
public final class DispatchQueueReader {
  private static final Pattern ISSUE = Pattern.compile("[A-Za-z][A-Za-z0-9_]*-[0-9]+");
  private static final Pattern SCOPE = Pattern.compile("[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}");
  private static final Set<String> STATES = Set.of("queued", "starting", "active", "writeback", "retiring", "retiring-manual", "merged", "manual-close");
  private static final String QUERY = String.join("\n",
      "import pathlib, sqlite3, sys",
      "uri = pathlib.Path(sys.argv[1]).resolve().as_uri() + '?mode=ro'",
      "db = sqlite3.connect(uri, uri=True, timeout=0.5)",
      "db.execute('PRAGMA query_only=ON')",
      "try:",
      "    active = db.execute(\"SELECT issue, scope, state, rowid FROM jobs WHERE state IN ('queued','starting','active','writeback','retiring','retiring-manual') ORDER BY rowid\").fetchall()",
      "    merged = db.execute(\"SELECT issue, scope, state, rowid FROM jobs WHERE state IN ('merged','manual-close') ORDER BY rowid DESC LIMIT 30\").fetchall()",
      "    for issue, scope, state, _ in sorted(active + list(reversed(merged)), key=lambda row: row[3]):",
      "        print(issue + '\\t' + (scope or '') + '\\t' + state)",
      "finally:",
      "    db.close()");

  private DispatchQueueReader() { }

  public static final class Job {
    private final String issue;
    private final String scope;
    private final String state;

    private Job(String issue, String scope, String state) {
      this.issue = issue;
      this.scope = scope;
      this.state = state;
    }

    public String issue() { return issue; }
    public String scope() { return scope; }
    public String state() { return state; }
  }

  public static List<Job> read(Path database) {
    try {
      if (!Files.isRegularFile(database, LinkOption.NOFOLLOW_LINKS)) return List.of();
      ProcessBuilder builder = new ProcessBuilder("/usr/bin/python3", "-I", "-c", QUERY, database.toString())
          .redirectError(ProcessBuilder.Redirect.DISCARD);
      builder.environment().clear();
      Process process = builder.start();
      CompletableFuture<byte[]> output = CompletableFuture.supplyAsync(() -> readAll(process.getInputStream()));
      if (!process.waitFor(3, TimeUnit.SECONDS)) {
        process.destroyForcibly();
        return null;
      }
      if (process.exitValue() != 0) return null;
      return parse(new String(output.get(1, TimeUnit.SECONDS), StandardCharsets.UTF_8));
    }
    catch (Exception ignored) {
      return null;
    }
  }

  private static byte[] readAll(InputStream input) {
    try (input; ByteArrayOutputStream output = new ByteArrayOutputStream()) {
      input.transferTo(output);
      return output.toByteArray();
    }
    catch (Exception ignored) {
      return new byte[0];
    }
  }

  private static List<Job> parse(String text) {
    List<Job> result = new ArrayList<>();
    for (String line : text.split("\\R")) {
      String[] fields = line.split("\\t", -1);
      if (fields.length != 3 || !ISSUE.matcher(fields[0]).matches() || !STATES.contains(fields[2])) continue;
      String scope = fields[1];
      if (!scope.isEmpty() && !SCOPE.matcher(scope).matches()) continue;
      result.add(new Job(fields[0], scope.isEmpty() ? null : scope, fields[2]));
    }
    return List.copyOf(result);
  }
}
