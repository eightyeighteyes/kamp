// KAMP-867: "Lazerface", a Now Playing background in the style of a laser-portrait
// photo backdrop, built on the shared WebGL base (KAMP-780). The look lands in a
// later commit; this one only registers the id.

import { GLSL_DITHER, GLSL_HEADER, GLSL_NOISE } from '../webgl/glsl'
import type { ShaderSpec } from '../webgl/shaderEngine'

const FRAG = `${GLSL_HEADER}${GLSL_NOISE}${GLSL_DITHER}
void main() {
  gl_FragColor = vec4(dither(uBg, uTime), 1.0);
}
`

export const LAZERFACE_SPEC: ShaderSpec = {
  name: 'lazerface',
  frag: FRAG
}
