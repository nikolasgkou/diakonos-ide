package org.diakonos.agents.browser;

import com.intellij.notification.NotificationGroupManager;
import com.intellij.notification.NotificationType;
import com.intellij.openapi.actionSystem.AnAction;
import com.intellij.openapi.actionSystem.AnActionEvent;
import com.intellij.openapi.application.PathManager;
import com.intellij.openapi.fileEditor.FileEditor;
import com.intellij.openapi.util.Key;
import java.awt.BorderLayout;
import java.util.concurrent.TimeUnit;
import javax.swing.JButton;
import javax.swing.JLabel;
import javax.swing.JPanel;
import com.intellij.openapi.fileEditor.FileEditorManager;
import com.intellij.openapi.fileEditor.FileEditorPolicy;
import com.intellij.openapi.fileEditor.FileEditorProvider;
import com.intellij.openapi.fileEditor.FileEditorState;
import com.intellij.openapi.project.DumbAware;
import com.intellij.openapi.project.Project;
import com.intellij.openapi.util.UserDataHolderBase;
import com.intellij.openapi.vfs.VirtualFile;
import com.intellij.testFramework.LightVirtualFile;
import java.awt.image.BufferedImage;
import java.beans.PropertyChangeListener;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.attribute.BasicFileAttributes;
import java.util.Objects;
import java.util.concurrent.atomic.AtomicBoolean;
import javax.imageio.ImageIO;
import javax.swing.JComponent;
import javax.swing.Timer;

public final class BrowserEditorProvider implements FileEditorProvider, DumbAware {
  private static final class FixtureFile extends LightVirtualFile {
    final Path source;
    final String profile;
    final String ownerProject;

    FixtureFile(Path source, String profile, String ownerProject) {
      super(profile == null ? "Browser Preview" : profile.startsWith("empty-") ? "Browser · Private"
            : profile.equals("work") ? "Browser · Work" : "Browser · Personal");
      this.profile = profile;
      this.ownerProject = ownerProject;
      this.source = source;
    }
  }

  /** Internal entry point for checking the viewport in an isolated IDE instance. */
  public static final class OpenFixture extends AnAction implements DumbAware {
    @Override public void update(AnActionEvent event) {
      event.getPresentation().setEnabledAndVisible(event.getProject() != null && fixture() != null);
    }

    @Override public com.intellij.openapi.actionSystem.ActionUpdateThread getActionUpdateThread() {
      return com.intellij.openapi.actionSystem.ActionUpdateThread.BGT;
    }

    @Override public void actionPerformed(AnActionEvent event) {
      Project project = event.getProject();
      String path = fixture();
      if (project == null || path == null) return;
      FileEditorManager.getInstance(project).openFile(new FixtureFile(Path.of(path), null, null), true);
    }

    private static String fixture() {
      return System.getenv("DIAKONOS_BROWSER_PREVIEW_FRAME");
    }
  }

  public static final class OpenEmpty extends OpenProfile {
    public OpenEmpty() { super("empty"); }
  }

  public static final class OpenProjectBrowser extends OpenProfile {
    public OpenProjectBrowser() { super("project"); }
  }

  private abstract static class OpenProfile extends AnAction implements DumbAware {
    private final String profile;
    private final Key<FixtureFile> fileKey;

    OpenProfile(String profile) {
      this.profile = profile;
      fileKey = Key.create("diakonos.browser." + profile + ".file");
    }

    @Override public void update(AnActionEvent event) {
      event.getPresentation().setEnabledAndVisible(event.getProject() != null && event.getProject().getBasePath() != null
        && System.getenv("XDG_RUNTIME_DIR") != null
        && com.intellij.openapi.util.SystemInfo.isLinux);
    }

    @Override public com.intellij.openapi.actionSystem.ActionUpdateThread getActionUpdateThread() {
      return com.intellij.openapi.actionSystem.ActionUpdateThread.BGT;
    }

    @Override public void actionPerformed(AnActionEvent event) {
      Project project = event.getProject();
      String runtime = System.getenv("XDG_RUNTIME_DIR");
      if (project == null || project.getBasePath() == null || runtime == null) return;
      var application = com.intellij.openapi.application.ApplicationManager.getApplication();
      application.executeOnPooledThread(() -> {
        try {
          String opened = Objects.requireNonNull(project.getBasePath());
          String owner = Editor.run("/usr/bin/python3", "-I",
            Path.of(PathManager.getHomePath(), "bin", "diakonos-browser.py").toString(), "project-owner", opened).strip();
          if (profile.equals("empty")) {
            application.invokeLater(() -> {
              if (!project.isDisposed()) open(project, runtime, "empty-" + Editor.ownerKey(owner), null);
            });
            return;
          }
          String resolved = Editor.run("/usr/bin/python3", "-I",
            Path.of(PathManager.getHomePath(), "bin", "diakonos-browser.py").toString(), "project-profile", owner).strip();
          if (!resolved.equals("personal") && !resolved.equals("work")) {
            throw new IOException("The browser controller returned an invalid profile");
          }
          application.invokeLater(() -> {
            if (!project.isDisposed()) open(project, runtime, resolved, owner);
          });
        }
        catch (IOException error) {
          application.invokeLater(() -> {
            if (!project.isDisposed()) com.intellij.openapi.ui.Messages.showErrorDialog(project, error.getMessage(), "Browser");
          });
        }
      });
    }

    private void open(Project project, String runtime, String workload, String owner) {
      var file = project.getUserData(fileKey);
      if (file == null || !Objects.equals(file.profile, workload) || !Objects.equals(file.ownerProject, owner)) {
        file = new FixtureFile(Path.of(runtime, "diakonos-browser-" + workload, "frame.png"), workload, owner);
        project.putUserData(fileKey, file);
      }
      FileEditorManager.getInstance(project).openFile(file, true);
    }
  }

  @Override public boolean accept(Project project, VirtualFile file) { return file instanceof FixtureFile; }
  @Override public FileEditor createEditor(Project project, VirtualFile file) { return new Editor(project, (FixtureFile)file); }
  @Override public String getEditorTypeId() { return "diakonos-browser-preview"; }
  @Override public FileEditorPolicy getPolicy() { return FileEditorPolicy.HIDE_DEFAULT_EDITOR; }

  /** While it has focus the page gets the keys; the IDE keeps only BrowserShortcuts. */
  private static final class Viewport extends BrowserViewport implements com.intellij.ide.KeyboardAwareFocusOwner {
    Viewport(BrowserInput input, Path frames, java.util.function.BooleanSupplier allowed) {
      super(input, frames, allowed);
    }

    @Override public boolean skipKeyEventDispatcher(java.awt.event.KeyEvent event) {
      return takesKeys() && !BrowserShortcuts.ideKeeps(event.getKeyCode(), event.getKeyChar(), event.getModifiersEx());
    }
  }

  private static final class Editor extends UserDataHolderBase implements FileEditor {
    private static final java.util.Map<String, String> NOTIFIED_OOM = new java.util.HashMap<>();
    private final Project project;
    private final FixtureFile file;
    private final BrowserViewport viewport;
    private final Timer refresh;
    private final AtomicBoolean loading = new AtomicBoolean();
    private BasicFileAttributes lastFrame;
    private boolean disposed;
    private final BrowserInput input;
    private final String expectedOwner;
    private final JPanel panel = new JPanel(new BorderLayout());
    private final JLabel status = new JLabel();
    private final JLabel notice = new JLabel();
    private final AtomicBoolean changing = new AtomicBoolean();
    private long nextStatus;

    Editor(Project project, FixtureFile file) {
      this.project = project;
      this.file = file;
      expectedOwner = file.ownerProject == null ? null : ownerKey(file.ownerProject);
      String display = System.getenv("DIAKONOS_BROWSER_PREVIEW_DISPLAY");
      input = file.profile != null ? new BrowserInput(() -> {
        try {
          if (!attached()) return null;
          return Files.readString(file.source.resolveSibling("display")).strip();
        }
        catch (IOException ignored) {
          return null;
        }
      }, () -> file.source.resolveSibling("input.sock")) : display == null ? null
        : new BrowserInput(() -> display, () -> null);
      viewport = new Viewport(input, file.profile == null ? null : file.source.resolveSibling(BrowserCapture.DIRECTORY),
                                     this::attached);
      panel.add(viewport, BorderLayout.CENTER);
      panel.add(notice, BorderLayout.SOUTH);
      if (file.profile != null) {
        var controls = new JPanel(new java.awt.FlowLayout(java.awt.FlowLayout.LEADING));
        for (String action : new String[]{"start", "stop"}) {
          var button = new JButton(action.equals("start") ? "Start Browser" : "Stop Browser");
          button.addActionListener(ignored -> control(action));
          controls.add(button);
        }
        controls.add(status);
        panel.add(controls, BorderLayout.NORTH);
      }
      refresh = new Timer(120, ignored -> refreshFrame());
    }

    private void control(String action) {
      if (!changing.compareAndSet(false, true)) return;
      status.setText(action.equals("start") ? "Starting…" : "Stopping…");
      var application = com.intellij.openapi.application.ApplicationManager.getApplication();
      application.executeOnPooledThread(() -> {
        try {
          var command = new java.util.ArrayList<>(java.util.List.of("/usr/bin/python3", "-I",
            Path.of(PathManager.getHomePath(), "bin", "diakonos-browser.py").toString(), action, file.profile));
          if (file.ownerProject != null) command.addAll(java.util.List.of("--project", file.ownerProject));
          run(command.toArray(String[]::new));
        }
        catch (IOException error) {
          application.invokeLater(() -> {
            if (!disposed) com.intellij.openapi.ui.Messages.showErrorDialog(panel, error.getMessage(), "Browser");
          });
        }
        finally {
          changing.set(false);
        }
      });
    }

    private static String run(String... command) throws IOException {
      Process process = new ProcessBuilder(command).redirectErrorStream(true).start();
      try {
        if (!process.waitFor(20, TimeUnit.SECONDS)) throw new IOException("Browser controller timed out");
        String output = new String(process.getInputStream().readAllBytes(), java.nio.charset.StandardCharsets.UTF_8);
        if (process.exitValue() != 0) throw new IOException(output.strip());
        return output;
      }
      catch (InterruptedException interrupted) {
        Thread.currentThread().interrupt();
        throw new IOException("Browser controller interrupted", interrupted);
      }
      finally {
        if (process.isAlive()) process.destroyForcibly();
      }
    }

    private void refreshStatus() throws IOException {
      long now = System.nanoTime();
      if (file.profile == null || changing.get() || now < nextStatus) return;
      nextStatus = now + TimeUnit.SECONDS.toNanos(1);
      var command = new java.util.ArrayList<>(java.util.List.of("/usr/bin/python3", "-I",
        Path.of(PathManager.getHomePath(), "bin", "diakonos-browser.py").toString(), "inspect", file.profile));
      if (file.ownerProject != null) command.addAll(java.util.List.of("--project", file.ownerProject));
      String details = run(command.toArray(String[]::new));
      boolean active = details.lines().anyMatch("ActiveState=active"::equals);
      boolean oom = details.lines().anyMatch("Result=oom-kill"::equals);
      String invocation = details.lines().filter(line -> line.startsWith("InvocationID="))
        .map(line -> line.substring("InvocationID=".length())).findFirst().orElse("");
      String message = oom ? "Browser stopped after running out of memory"
        : details.lines().anyMatch("ActiveState=failed"::equals) ? "Browser stopped unexpectedly"
        : active ? "Browser running" : "Browser stopped";
      boolean software = active && !file.profile.startsWith("empty-") && "software".equals(renderer());
      com.intellij.openapi.application.ApplicationManager.getApplication().invokeLater(() -> {
        if (disposed || changing.get()) return;
        status.setText(message);
        notice.setText(software ? "Running without the GPU: slower, and websites may notice" : "");
        if (oom && !invocation.isEmpty() && !project.isDisposed()
            && !invocation.equals(NOTIFIED_OOM.put(file.profile, invocation))) {
          NotificationGroupManager.getInstance().getNotificationGroup("Diakonos browser")
            .createNotification(file.getName(), message, NotificationType.WARNING).notify(project);
        }
        if (!active && !Files.exists(file.source)) viewport.setFrame(null);
      });
    }

    private static String ownerKey(String owner) {
      try {
        byte[] path = Path.of(owner).toRealPath().toString().getBytes(java.nio.charset.StandardCharsets.UTF_8);
        var digest = java.security.MessageDigest.getInstance("SHA-256").digest(path);
        return java.util.HexFormat.of().formatHex(digest, 0, 8);
      }
      catch (IOException | java.security.NoSuchAlgorithmException error) {
        throw new IllegalStateException("Cannot identify the selected browser project", error);
      }
    }

    /** "gpu" or "software", as the controller wrote it when the browser started; empty when unknown. */
    private String renderer() {
      try {
        return Files.readString(file.source.resolveSibling("renderer")).strip();
      }
      catch (IOException ignored) {
        return "";
      }
    }

    private boolean attached() {
      if (expectedOwner == null) return true;
      try {
        return expectedOwner.equals(Files.readString(file.source.resolveSibling("owner")));
      }
      catch (IOException ignored) {
        return false;
      }
    }

    private void refreshFrame() {
      if (!loading.compareAndSet(false, true)) return;
      var application = com.intellij.openapi.application.ApplicationManager.getApplication();
      application.executeOnPooledThread(() -> {
        try {
          refreshStatus();
          if (!attached()) {
            lastFrame = null;
            boolean showingAnother = Files.isRegularFile(file.source.resolveSibling("owner"));
            application.invokeLater(() -> {
              if (disposed) return;
              viewport.setFrame(null);
              if (showingAnother && !changing.get()) status.setText("Browser is attached to another project");
            });
            return;
          }
          if (Files.exists(file.source.resolveSibling(BrowserCapture.DIRECTORY).resolve("ctl.sock"))) return;  // capture
          BasicFileAttributes current = Files.readAttributes(file.source, BasicFileAttributes.class);
          if (lastFrame != null && current.lastModifiedTime().equals(lastFrame.lastModifiedTime())
              && current.size() == lastFrame.size() && Objects.equals(current.fileKey(), lastFrame.fileKey())) return;
          BufferedImage frame = ImageIO.read(file.source.toFile());
          if (frame == null) return;
          lastFrame = current;
          application.invokeLater(() -> {
            if (!disposed) viewport.setFrame(frame);
          });
        }
        catch (IOException ignored) {
          // The fixture producer can pause or replace its frame file.
        }
        finally {
          loading.set(false);
        }
      });
    }

    @Override public JComponent getComponent() { return panel; }
    @Override public JComponent getPreferredFocusedComponent() { return viewport; }
    @Override public String getName() { return file.getName(); }
    @Override public VirtualFile getFile() { return file; }
    @Override public void setState(FileEditorState state) {}
    @Override public boolean isModified() { return false; }
    @Override public boolean isValid() { return file.isValid(); }
    @Override public void addPropertyChangeListener(PropertyChangeListener listener) {}
    @Override public void removePropertyChangeListener(PropertyChangeListener listener) {}
    @Override public void selectNotify() {
      refresh.start();
      viewport.setWanted(true);
      refreshFrame();
    }
    @Override public void deselectNotify() {
      refresh.stop();
      viewport.setWanted(false);
    }
    @Override public void dispose() {
      disposed = true;
      if (input != null) input.close();
      viewport.close();
      refresh.stop();
    }
  }
}
