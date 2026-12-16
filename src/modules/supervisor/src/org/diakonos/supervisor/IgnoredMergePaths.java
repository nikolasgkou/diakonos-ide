package org.diakonos.supervisor;

import java.util.HashSet;
import java.util.List;
import java.util.Set;

public final class IgnoredMergePaths {
  private IgnoredMergePaths() {}

  public static String firstOverlap(List<String> incoming, String ignored) {
    var paths = new HashSet<>(incoming);
    var directories = new HashSet<String>();
    for (String path : paths) {
      for (int end = path.lastIndexOf('/'); end >= 0; end = path.lastIndexOf('/', end - 1)) {
        directories.add(path.substring(0, end));
      }
    }
    for (String entry : ignored.split("\\x00")) {
      String path = entry.endsWith("/") ? entry.substring(0, entry.length() - 1) : entry;
      if (path.isEmpty()) continue;
      if (directories.contains(path) || containsPathOrParent(paths, path)) {
        return path.codePoints().filter(c -> !Character.isISOControl(c) && Character.getType(c) != Character.FORMAT
              && Character.getType(c) != Character.LINE_SEPARATOR && Character.getType(c) != Character.PARAGRAPH_SEPARATOR)
            .limit(120).collect(StringBuilder::new, StringBuilder::appendCodePoint, StringBuilder::append).toString();
      }
    }
    return null;
  }

  private static boolean containsPathOrParent(Set<String> paths, String path) {
    if (paths.contains(path)) return true;
    for (int end = path.lastIndexOf('/'); end >= 0; end = path.lastIndexOf('/', end - 1)) {
      if (paths.contains(path.substring(0, end))) return true;
    }
    return false;
  }
}
