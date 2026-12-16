# Third-party acknowledgments

Diakonos IDE source is available under the [Apache License 2.0](LICENSE).
Third-party material retains its own notices and terms.

## IntelliJ Platform

The [host execution patch](patches/no-host-execution.patch) includes context
from [IntelliJ Community, tag idea/262.8665.337](https://github.com/JetBrains/intellij-community/tree/idea/262.8665.337).
The diff marks the changes Diakonos makes to upstream files to restrict host
execution. See the [JetBrains attribution](NOTICE) and [Apache License 2.0](LICENSE).
The build fetches the platform separately.

## Wayland

The [xdg-shell protocol definition](scripts/fixtures/protocols/xdg-shell.xml)
comes from the Wayland protocols project. Its copyright, permission notice
and warranty disclaimer are included at the top of the file. Preserve them
when copying the protocol.

## Artwork

The [asset generator](scripts/make-assets.py) uses Noto Serif Bold to outline
the lettering in the Diakonos logo. The font itself is distributed separately
by the [Noto project](https://github.com/notofonts/latin-greek-cyrillic).

## External software

Build dependencies and separately installed tools, including Android sources,
dtach, Claude Code, Codex and the browser, have their own terms. Before
redistributing a built product, check the exact components included and
retain their applicable licenses and notices.
