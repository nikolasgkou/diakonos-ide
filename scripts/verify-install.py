#!/usr/bin/env python3
"""Check a channel's installed artifact before GUI verification."""
import argparse
import json
import struct
from graphlib import TopologicalSorter
from pathlib import Path
import zipfile
import xml.etree.ElementTree as ET
from codex_package import verify_codex_package


# Classes changed by patches/no-host-execution.patch; a build without the patch must not install.
GUARDED = ('com/intellij/openapi/projectRoots/JdkUtil', 'com/intellij/compiler/server/BuildManager',
           'com/intellij/javadoc/JavadocGeneratorRunProfile$MyJavaCommandLineState',
           'com/intellij/debugger/impl/attach/SAJDWPRemoteConnection$SAJDWPListeningConnector',
           'com/intellij/debugger/impl/attach/SAPidRemoteConnection$JBSAJDIClassLoader',
           'com/intellij/openapi/vfs/impl/jrt/JrtHandler', 'com/intellij/compiler/instrumentation/JrtLoader',
           'com/intellij/compiler/instrumentation/InstrumentationClassFinder',
           'com/intellij/execution/impl/JstackThreadDumpProvider', 'org/jetbrains/jps/javac/ExternalJavacManager',
           'org/jetbrains/jps/model/java/impl/JdkVersionDetectorImpl')


def verify_no_host_execution(root):
    missing = {name + '.class' for name in GUARDED}
    for jar in [*(root / 'lib').rglob('*.jar'), *(root / 'plugins/java').rglob('*.jar')]:
        with zipfile.ZipFile(jar) as archive:
            for name in missing.intersection(archive.namelist()):
                assert b'Diakonos: project code does not run on the host' in archive.read(name), f'Unguarded: {name}'
                missing.discard(name)
    assert not missing, f'Guarded classes not found: {sorted(missing)}'
    assert not list((root / 'plugins/java').rglob('intellij.java.terminal*')), 'Java would change terminals'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('channel', nargs='?', choices=['stable', 'dev'], default='dev')
    channel = parser.parse_args().channel
    store = Path.home() / '.local/lib/diakonos'
    root = (store / channel).resolve(strict=True)
    pins = json.loads((root / 'bin/toolchain.json').read_text())
    codex_package = verify_codex_package(store / 'agents' / pins['directory'], pins['codex'])
    info = json.loads((root / 'product-info.json').read_text())
    for key, expected in {'name': 'Diakonos', 'productCode': 'DK', 'buildNumber': '262.8665.337',
                          'productVendor': 'Diakonos'}.items():
        assert info[key] == expected, (key, info[key])
    assert (root / 'bin/diakonos').is_file()
    for helper in ['diakonos-agent.py', 'diakonos-env.py', 'diakonos-mcp.py', 'diakonos-signer.py', 'diakonos-login.py', 'diakonos-browser.py', 'diakonos-browser-input.py', 'diakonos-browser-cdp.py', 'diakonos-pressure.py', 'diakonos-git.py', 'diakonos-build.py', 'diakonos-build-worker.py', 'diakonos-build-transport.py', 'diakonos-build-provision.py', 'diakonos-guest-build.py', 'diakonos-builds.slice', 'diakonos-import.py', 'diakonos-hook.sh', 'diakonos-ready.py', 'diakonos-collab.py', 'diakonos-youtrack.py', 'diakonos-scope.py', 'diakonos-product.py', 'diakonos-product-run.py', 'diakonos-event-inbox.py', 'diakonos-provider-ingress.py', 'diakonos-provider-ingress-transport.py', 'air/claude', 'air/codex']:
        assert (root / 'bin' / helper).is_file(), f'Missing agent support: {helper}'
    for source in ['browser/build.sh', 'browser/diakonos-frame.c', 'browser/diakonos-frame.h',
                   'browser/protocols/ext-image-capture-source-v1.xml', 'browser/protocols/ext-image-copy-capture-v1.xml']:
        assert (root / 'bin' / source).is_file(), f'Missing frame helper source: {source}'  # diakonos-frame is optional
    if channel == 'dev':
        for helper in ('diakonos-scope.py', 'diakonos-product.py', 'diakonos-product-run.py',
                       'skills/product-coordinator/SKILL.md'):
            assert (root / 'bin' / helper).is_file(), f'Missing product coordinator support: {helper}'
    assert (root / 'jbr/bin/java').is_file()
    plugins = [p for p in (root / 'plugins').iterdir() if p.name != 'plugin-classpath.txt'] if (root / 'plugins').exists() else []
    assert {p.name.lower() for p in plugins} == {
        'terminal', 'vcs-git', 'java', 'java-aetherdependencyresolver-plugin', 'libraries-misc-plugin',
        'platform-bookmarks-plugin', 'platform-structuralsearch-plugin', 'platform-structureview-plugin',
        'platform-testrunner-plugin', 'platform-todo-plugin'}, plugins
    expected_plugins = {
        'org.jetbrains.plugins.terminal', 'Git4Idea', 'com.intellij.java',
        'intellij.java.aetherDependencyResolver.plugin', 'intellij.libraries.misc.plugin',
        'intellij.bookmarks.plugin', 'intellij.structuralSearch.plugin', 'intellij.structureView.plugin',
        'intellij.testRunner.plugin', 'intellij.todo.plugin'}
    found_plugins = set()
    plugin_modules = set()
    for plugin in plugins:
        for jar in plugin.rglob('*.jar'):
            with zipfile.ZipFile(jar) as archive:
                if 'META-INF/plugin.xml' not in archive.namelist():
                    continue
                candidate = ET.fromstring(archive.read('META-INF/plugin.xml'))
                plugin_id = candidate.findtext('id')
                if plugin_id in expected_plugins:
                    found_plugins.add(plugin_id)
                    plugin_modules.update(m.get('name') for m in candidate.findall('content/module'))
    assert found_plugins == expected_plugins, found_plugins
    verify_no_host_execution(root)
    # Without these the Java plugin loads but a rename stops halfway through its edits.
    assert (root / 'plugins/java/lib/resources/jdkAnnotations.jar').is_file(), 'JDK annotations missing'
    assert any('com/intellij/psi/jsp/JspxLanguage.class' in zipfile.ZipFile(jar).namelist()
               for jar in (root / 'lib').glob('*.jar')), 'JspxLanguage missing'
    assert any(p.name == 'git4idea-rt.jar' for p in (root / 'plugins').rglob('*.jar')), 'Git runtime missing'
    metadata = (root / 'plugins/plugin-classpath.txt').read_bytes()
    assert metadata[0] == 2, 'unknown plugin-classpath format'
    core_length = struct.unpack_from('>I', metadata, 2)[0]
    assert struct.unpack_from('>H', metadata, 6 + core_length)[0] == len(expected_plugins), 'unexpected bundled plugins'
    properties = (root / 'bin/idea.properties').read_text()
    active_properties = '\n'.join(line.strip() for line in properties.splitlines()
                                  if line.strip() and not line.lstrip().startswith('#'))
    for name in ['config', 'system', 'log', 'plugins']:
        assert f'idea.{name}.path=' not in active_properties
    custom = (store / f'{channel}.properties').read_text()
    selector = info['dataDirectoryName'] + ('-dev' if channel == 'dev' else '')
    for name, suffix in {'config': f'.config/Diakonos/{selector}',
                         'system': f'.cache/Diakonos/{selector}',
                         'log': f'.cache/Diakonos/{selector}/log',
                         'plugins': f'.local/share/Diakonos/{selector}'}.items():
        assert f'idea.{name}.path=${{user.home}}/{suffix}' in custom
    assert 'ide.no.platform.update=true' in properties
    assert 'idea.disable.collect.statistics=true' in properties
    assert 'idea.suppress.statistics.report=true' in properties
    assert 'ide.native.launcher=false' not in properties
    descriptor = None
    for jar in (root / 'lib').glob('*.jar'):
        with zipfile.ZipFile(jar) as archive:
            name = 'META-INF/DiakonosPlugin.xml'
            if name in archive.namelist():
                descriptor = archive.read(name).decode()
                assert 'com.intellij.modules.java"' not in descriptor
                break
    assert descriptor is not None, 'generated core descriptor missing'
    assert 'com.intellij.util.messages.MessageBusFactory' in descriptor, 'legacy core services missing'
    modules = ET.fromstring(descriptor).findall('content/module')
    names = {module.get('name') for module in modules}
    unresolved = {}
    groups = {m.get('name'): ('core' if m.get('loading') == 'embedded' else m.get('name')) for m in modules}
    graph = {group: set() for group in groups.values()}
    for module in modules:
        if not (module.text or '').strip().startswith('<'):
            continue
        content = ET.fromstring(module.text)
        for dependency in content.findall('dependencies/module'):
            name = dependency.get('name')
            if name not in names and name not in plugin_modules:
                unresolved.setdefault(name, []).append(module.get('name'))
            elif name in groups and groups[name] != groups[module.get('name')]:
                graph[groups[module.get('name')]].add(groups[name])
    assert not unresolved, unresolved
    TopologicalSorter(graph).prepare()
    result = {'installation': str(root), 'product': info['name'],
              'build': info['productCode'] + '-' + info['buildNumber'],
              'bundled_plugins': sorted(found_plugins), 'channel': channel,
              'properties': 'isolated XDG paths and updates disabled',
              'core_descriptor_bytes': len(descriptor.encode()), 'content_modules': len(names),
              'unresolved_content_dependencies': unresolved}
    result['codex_package'] = codex_package
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
