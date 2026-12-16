package org.diakonos.build

import kotlinx.collections.immutable.persistentListOf
import kotlinx.collections.immutable.plus
import org.jetbrains.intellij.build.*
import org.jetbrains.intellij.build.productLayout.CommunityModuleSets
import org.jetbrains.intellij.build.productLayout.ProductModulesContentSpec
import org.jetbrains.intellij.build.productLayout.productModules
import java.nio.file.Path
import java.nio.file.Files
import java.nio.file.StandardCopyOption

class DiakonosProperties(private val communityHome: Path) : JetBrainsProductProperties() {
  init {
    platformPrefix = "Diakonos"
    applicationInfoModule = "intellij.diakonos.customization"
    imagesDirectoryPath = communityHome.resolve("diakonos/product/customization/images")
    scrambleMainJar = false
    buildSourcesArchive = false
    buildCrossPlatformDistribution = false
    productLayout.productImplementationModules = listOf("intellij.platform.starter", applicationInfoModule)
    // Git's standard community layout includes git.rt in git4idea-rt.jar.
    productLayout.bundledPluginModules = persistentListOf(
      "intellij.terminal", "intellij.vcs.git",
      JavaPluginLayout.MAIN_MODULE_NAME,
      // Required by modules of the Java plugin.
      "intellij.java.aetherDependencyResolver.plugin",
      "intellij.libraries.misc.plugin",
      "intellij.platform.bookmarks.plugin",
      "intellij.platform.structuralSearch.plugin",
      "intellij.platform.structureView.plugin",
      "intellij.platform.testRunner.plugin",
      "intellij.platform.todo.plugin",
    )
    // The standard Java layout carries files the descriptors do not name: JDK annotations, ecj, the JPS launcher.
    productLayout.pluginLayouts = productLayout.pluginLayouts + JavaPluginLayout.javaPlugin()
    // Java editing (rename, copy, quick fixes) links to JspxLanguage, which IDEA keeps in the platform classpath.
    productLayout.addPlatformSpec { layout, _ -> layout.withModule("intellij.jsp.base") }
    // Community has no Terminal split-mode modules; upstream filters only unresolved optional content.
    productLayout.skipUnresolvedContentModules = true
    productLayout.buildAllCompatiblePlugins = false
    productLayout.prepareCustomPluginRepositoryForPublishedPlugins = false
    additionalIDEPropertiesFilePaths = listOf(communityHome.resolve("diakonos/product/build/diakonos.properties"))
  }

  override val baseFileName: String = "diakonos"

  override fun getProductContentDescriptor(): ProductModulesContentSpec = productModules {
    // Legacy core services (including MessageBusFactory) still live in this platform descriptor.
    deprecatedInclude("intellij.platform.resources", "META-INF/PlatformLangPlugin.xml")
    deprecatedInclude(applicationInfoModule, "intellij.diakonos.customization.xml")
    moduleSet(CommunityModuleSets.essentialMinimal())
    // The core action descriptor declares platform debugger actions and executors.
    moduleSet(CommunityModuleSets.debugger())
    moduleSet(CommunityModuleSets.vcs())
    module("intellij.libraries.microba")
    embeddedModule("intellij.platform.externalProcessAuthHelper")
    // PlatformExtensions registers ProjectImportCollector in the core classloader.
    embeddedModule("intellij.platform.externalSystem.impl")
    module("intellij.platform.collaborationTools")
    module("intellij.platform.lvcs.impl")
    module("intellij.platform.execution.impl.frontend")
    module("intellij.platform.execution.impl.backend")
    // Completion inserting a call with parameters asks for AutoPopupControllerHelper, which only these provide.
    module("intellij.platform.completion.common")
    module("intellij.platform.completion.frontend")
    module("intellij.platform.completion.backend")
    // Required by the bundled Terminal backend, also on Linux monoliths.
    module("intellij.platform.ide.impl.wsl")
    // Java editing. Running and building project code on the host is blocked by patches/no-host-execution.patch.
    alias("com.intellij.modules.java-capable")
    moduleSet(CommunityModuleSets.problemsView())
    moduleSet(CommunityModuleSets.xml())
    moduleSet(CommunityModuleSets.duplicates())
    embeddedModule("intellij.platform.polySymbols")
    embeddedModule("intellij.platform.polySymbols.backend")
    embeddedModule("intellij.regexp")
    module("intellij.spellchecker")
    module("intellij.platform.langInjection")
    module("intellij.platform.langInjection.backend")
    module("intellij.diakonos.supervisor")
    module("intellij.diakonos.agents")
    // Required by lang.impl and searchEverywhere; absent from this tag's minimal set.
    embeddedModule("intellij.platform.feedback")
    module("intellij.platform.scopes")
    // Required by discoverability and externalSystem, respectively.
    embeddedModule("intellij.platform.builtInServer.impl")
    embeddedModule("intellij.platform.externalSystem.dependencyUpdater")
  }

  override suspend fun copyAdditionalFiles(targetDir: Path, context: BuildContext) {
    Files.createDirectories(targetDir.resolve("bin"))
    Files.createDirectories(targetDir.resolve("bin/air"))
    for (agent in listOf("claude", "codex")) {
      val adapter = targetDir.resolve("bin/air/$agent")
      Files.copy(communityHome.resolve("diakonos/runtime/air/${agent}-terminal.py"), adapter, StandardCopyOption.REPLACE_EXISTING)
      check(adapter.toFile().setExecutable(true, false))
    }
    val coordinatorSkill = targetDir.resolve("bin/skills/product-coordinator/SKILL.md")
    Files.createDirectories(coordinatorSkill.parent)
    Files.copy(communityHome.resolve("diakonos/runtime/skills/product-coordinator/SKILL.md"),
               coordinatorSkill, StandardCopyOption.REPLACE_EXISTING)
    for (file in listOf("diakonos-agent.py", "diakonos-env.py", "diakonos-mcp.py", "diakonos-signer.py", "diakonos-login.py", "diakonos-browser.py", "diakonos-browser-input.py", "diakonos-browser-cdp.py", "diakonos-pressure.py", "diakonos-git.py", "diakonos-import.py", "diakonos-build.py", "diakonos-build-worker.py", "diakonos-build-transport.py", "diakonos-build-provision.py", "diakonos-guest-build.py", "diakonos-builds.slice", "diakonos-hook.sh", "diakonos-ready.py", "diakonos-collab.py", "diakonos-youtrack.py", "diakonos-scope.py", "diakonos-product.py", "diakonos-product-run.py", "diakonos-event-inbox.py", "diakonos-provider-ingress.py", "diakonos-provider-ingress-transport.py", "agent-instructions.md", "toolchain.json")) {
      Files.copy(communityHome.resolve("diakonos/runtime/$file"),
                 targetDir.resolve("bin/$file"), StandardCopyOption.REPLACE_EXISTING)
    }
    // The frame helper is C: its sources ship here and channels.py compiles them on the install machine.
    Files.createDirectories(targetDir.resolve("bin/browser/protocols"))
    for (file in listOf("build.sh", "diakonos-frame.c", "diakonos-frame.h",
                        "protocols/ext-image-capture-source-v1.xml", "protocols/ext-image-copy-capture-v1.xml")) {
      Files.copy(communityHome.resolve("diakonos/runtime/browser/$file"),
                 targetDir.resolve("bin/browser/$file"), StandardCopyOption.REPLACE_EXISTING)
    }
  }

  override fun getSystemSelector(appInfo: ApplicationInfoProperties, buildNumber: String): String = "Diakonos${appInfo.majorVersion}.${appInfo.minorVersionMainPart}"
  override fun getBaseArtifactName(appInfo: ApplicationInfoProperties, buildNumber: String): String = "diakonos-$buildNumber"
  override fun getOutputDirectoryName(appInfo: ApplicationInfoProperties): String = "diakonos"
  override fun createWindowsCustomizer(projectHome: Path): WindowsDistributionCustomizer? = null
  override fun createMacCustomizer(projectHome: Path): MacDistributionCustomizer? = null
  override fun createLinuxCustomizer(projectHome: Path): LinuxDistributionCustomizer = linuxCustomizer(projectHome) {
    rootDirectoryName { _, _ -> "diakonos" }
  }
}
