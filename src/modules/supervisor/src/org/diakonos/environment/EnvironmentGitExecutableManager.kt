package org.diakonos.environment

import com.intellij.openapi.components.service
import com.intellij.openapi.project.Project
import git4idea.config.GitExecutable
import git4idea.config.GitExecutableManager
import git4idea.config.GitVersion
import java.nio.file.Path

/** Select managed Git at lookup time, including the first version check during project opening. */
class EnvironmentGitExecutableManager : GitExecutableManager() {
  private fun adapter(project: Project?): String? =
    project?.takeUnless { it.isDefault }?.service<ProjectEnvironment>()?.managedGitAdapter()

  override fun getPathToGit(project: Project?): String =
    adapter(project) ?: super.getPathToGit(project)

  override fun getDetectedExecutable(project: Project?, detectIfNeeded: Boolean): String? =
    adapter(project) ?: super.getDetectedExecutable(project, detectIfNeeded)

  override fun getExecutable(project: Project?, gitDirectory: Path?): GitExecutable =
    adapter(project)?.let { super.getExecutable(project, it) } ?: super.getExecutable(project, gitDirectory)

  override fun getExecutable(project: Project?, pathToGit: String): GitExecutable =
    super.getExecutable(project, adapter(project) ?: pathToGit)

  override fun getVersion(project: Project): GitVersion =
    adapter(project)?.let { super.getVersion(super.getExecutable(project, it)) } ?: super.getVersion(project)
}
