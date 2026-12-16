package org.diakonos.build

import kotlinx.collections.immutable.persistentListOf
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.runBlocking
import org.jetbrains.intellij.build.*
import org.jetbrains.intellij.build.BuildPaths.Companion.COMMUNITY_ROOT
import org.jetbrains.intellij.build.impl.buildDistributions
import org.jetbrains.intellij.build.impl.createBuildContext

object DiakonosBuildTarget {
  @JvmStatic
  fun main(args: Array<String>) = runBlocking(Dispatchers.Default) {
    val options = BuildOptions().apply {
      incrementalCompilation = true
      useCompiledClassesFromProjectOutput = false
      targetOs = persistentListOf(OsFamily.LINUX)
      targetArch = JvmArchitecture.x64
      buildStepsToSkip += setOf(
        BuildOptions.MAC_SIGN_STEP, BuildOptions.WIN_SIGN_STEP,
        BuildOptions.WINDOWS_ZIP_STEP, BuildOptions.WINDOWS_EXE_INSTALLER_STEP,
        BuildOptions.CROSS_PLATFORM_DISTRIBUTION_STEP, BuildOptions.SOURCES_ARCHIVE_STEP,
        BuildOptions.ARCHIVE_PLUGINS, BuildOptions.MAVEN_ARTIFACTS_STEP,
        BuildOptions.NON_BUNDLED_PLUGINS_STEP, BuildOptions.SEARCHABLE_OPTIONS_INDEX_STEP,
        BuildOptions.PROVIDED_MODULES_LIST_STEP, BuildOptions.BROKEN_PLUGINS_LIST_STEP,
        BuildOptions.THIRD_PARTY_LIBRARIES_LIST_STEP, BuildOptions.DOC_AUTHORING_ASSETS_STEP,
        BuildOptions.TEAMCITY_ARTIFACTS_PUBLICATION_STEP,
      )
    }
    buildDistributions(createBuildContext(
      projectHome = COMMUNITY_ROOT.communityRoot,
      productProperties = DiakonosProperties(COMMUNITY_ROOT.communityRoot),
      setupTracer = true,
      options = options,
    ))
  }
}
