#!/usr/bin/env python3
"""Outline the supplied SVG legend with Cairo; render distribution PNGs with librsvg."""
import math
from pathlib import Path
import xml.etree.ElementTree as ET

import cairo
import gi
gi.require_version('Rsvg', '2.0')
from gi.repository import Rsvg

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'src/product/customization'
NS = 'http://www.w3.org/2000/svg'
ET.register_namespace('', NS)


def main():
    resources = OUT / 'resources'
    tree = ET.parse(ROOT / 'docs/brand/diakonos.svg')
    root = tree.getroot()
    text = root.find(f'{{{NS}}}text')
    legend = ''.join(text.itertext()).strip()
    ctx = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 256, 256))
    ctx.select_font_face('Noto Serif', cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    ctx.set_font_size(25)
    advances = [ctx.text_extents(c).x_advance for c in legend]
    cursor = -(sum(advances) + .5 * (len(legend) - 1)) / 2
    for char, advance in zip(legend, advances):
        angle = -math.pi / 2 + (cursor + advance / 2) / 101
        ctx.save()
        ctx.translate(128 + 101 * math.cos(angle), 128 + 101 * math.sin(angle))
        ctx.rotate(angle + math.pi / 2)
        ctx.move_to(-advance / 2, 0)
        ctx.text_path(char)
        ctx.restore()
        cursor += advance + .5
    commands = []
    for kind, coords in ctx.copy_path():
        name = {cairo.PATH_MOVE_TO: 'M', cairo.PATH_LINE_TO: 'L', cairo.PATH_CURVE_TO: 'C', cairo.PATH_CLOSE_PATH: 'Z'}[kind]
        commands.append(name + ' '.join(f'{v:.4f}' for v in coords))
    path = ET.Element(f'{{{NS}}}path', {'fill': '#1d1915', 'd': ' '.join(commands)})
    root.insert(list(root).index(text), path)
    root.remove(text)
    tree.write(resources / 'diakonos.svg', encoding='unicode')
    (resources / 'diakonos_16.svg').write_bytes((ROOT / 'docs/brand/diakonos_16.svg').read_bytes())
    handle = Rsvg.Handle.new_from_file(str(resources / 'diakonos.svg'))
    for dest, size in [(resources / 'diakonos_logo.png', 256),
                       (resources / 'diakonos_logo@2x.png', 512),
                       (OUT / 'images/linux/product_128.png', 128)]:
        dest.parent.mkdir(parents=True, exist_ok=True)
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
        viewport = Rsvg.Rectangle()
        viewport.x = viewport.y = 0
        viewport.width = viewport.height = size
        handle.render_document(cairo.Context(surface), viewport)
        surface.write_to_png(str(dest))


if __name__ == '__main__':
    main()
