// Render an SVG to a PNG at an exact size (KAMP-831).
//
//   node scripts/svg-render/render.mjs <in.svg> <width> <height> <out.png>
//
// Replaces `rsvg-convert -w W -h H in.svg -o out.png`. librsvg came from
// Homebrew, which has no Intel bottles since September 2026, so installing it
// on the macos-15-intel runner compiled cairo, pango, glib and Rust. resvg
// ships prebuilt for both macOS architectures.
//
// Fonts are the system's. The SVGs name their font (icon_source.svg asks for
// Verdana, the font librsvg's fontconfig picked for `sans-serif` on macOS), so
// the output doesn't depend on how a renderer resolves a generic family.

import { readFileSync, writeFileSync } from 'node:fs'
import { Resvg } from '@resvg/resvg-js'

const [src, w, h, out] = process.argv.slice(2)
const width = Number(w)
const height = Number(h)
if (!src || !out || !Number.isInteger(width) || !Number.isInteger(height)) {
  console.error('usage: render.mjs <in.svg> <width> <height> <out.png>')
  process.exit(2)
}

const resvg = new Resvg(readFileSync(src), {
  fitTo: { mode: 'width', value: width },
  font: { loadSystemFonts: true, defaultFontFamily: 'Verdana' }
})
const image = resvg.render()
// fitTo keeps the aspect ratio, so a height that doesn't follow from the width
// means the SVG and the caller disagree about the canvas. Fail rather than
// ship a stretched or cropped asset.
if (image.width !== width || image.height !== height) {
  console.error(`${src}: rendered ${image.width}x${image.height}, expected ${width}x${height}`)
  process.exit(1)
}
writeFileSync(out, image.asPng())
