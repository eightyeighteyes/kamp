// KAMP-867: "Lazerface", a Now Playing background in the style of a laser-portrait
// photo backdrop, built on the shared WebGL base (KAMP-780).
//
// Two layers on a dark field, from the back: a slowly turning grid, then two fans
// of crisp beams rising from below the bottom corners. Every element's colour
// cycles slowly through the album palette (cyclePalette below, mirrored by
// cycleSample in shared/lazerfaceModel.ts). A cursor crossing a beam sends a
// pulse of light outward along it (pulseGlow below, mirrored by pulseIntensity).
//
// All positions, angles and cycle positions come from the CPU model; this file
// only forwards them. Every layer is a mix() toward a tint, never an add, so a
// light theme mixes toward a deeper tone instead of clipping into grey haze. Every
// edge is a smoothstep at least 1.5 backing pixels wide, so the half-resolution
// upscale shows no stairs on a swept line (KAMP-774).

import {
  createLazerfaceState,
  lazerfaceUniforms,
  BEAMS,
  BEAMS_PER_FAN,
  FANS,
  PULSE_DECAY_S,
  PULSE_FRONT,
  PULSE_LIFE_S,
  PULSE_RISE_S,
  PULSE_SPEED,
  PULSE_TAIL
} from '../../../../../shared/lazerfaceModel'
import type { LazerfaceState } from '../../../../../shared/lazerfaceModel'
import { GLSL_ART_SKIP, setArtUniform } from '../webgl/artMask'
import { GLSL_DITHER, GLSL_HEADER, GLSL_NOISE } from '../webgl/glsl'
import type { ShaderSpec } from '../webgl/shaderEngine'
import { GLSL_TITLE_MASK, setTitleUniform } from '../webgl/titleMask'

const FRAG = `${GLSL_HEADER}${GLSL_NOISE}${GLSL_DITHER}
uniform vec2 uBeamDir[${BEAMS}]; // cos, sin per beam (pane-height space)
uniform vec4 uOrigin;          // fan origins: x0, y0, x1, y1 (uv, y up)
uniform vec4 uGrid;            // angle, cell (pane heights), slide x, slide y
uniform vec3 uCol;             // cycle positions: fan 0, fan 1, grid
uniform vec2 uPulse[${BEAMS}];   // per beam: pulse start along it, age (s); age 0 is off
uniform float uArtShown;
${GLSL_TITLE_MASK}
${GLSL_ART_SKIP}

// The origins sit off-screen on a side arc (at least ORIGIN_MARGIN from the pane),
// so a beam has already travelled 0.15 pane heights or more where it enters, and
// crosses the pane from the side: spread and fade are tuned for that (wider beams,
// a longer fade, so they aren't dimmer than the first build's). uOrigin arrives
// already resolved for this aspect (x over the aspect, as uv).
const float BEAM_W = 0.0022;       // beam core width at the origin, pane heights
const float BEAM_SPREAD = 0.006;   // extra core width per pane height travelled
const float BEAM_GLOW = 0.012;     // halo radius, pane heights
const float BEAM_A = 0.6;          // core opacity
const float BEAM_HALO_A = 0.16;    // halo opacity
const float BEAM_FADE = 1.8;       // pane heights over which a beam fades out
const float BEAM_COL_STEP = 0.18;  // palette slots between neighbouring beams in a fan

// A cursor pulse: the model's constants, so pulseGlow can't drift from
// pulseIntensity. toFixed keeps them float literals.
const float PULSE_SPEED = ${PULSE_SPEED.toFixed(4)};
const float PULSE_LIFE = ${PULSE_LIFE_S.toFixed(4)};
const float PULSE_RISE = ${PULSE_RISE_S.toFixed(4)};
const float PULSE_DECAY = ${PULSE_DECAY_S.toFixed(4)};
const float PULSE_TAIL = ${PULSE_TAIL.toFixed(4)};
const float PULSE_FRONT = ${PULSE_FRONT.toFixed(4)};
const float PULSE_A = 0.55;        // extra core opacity at a pulse's brightest
const float PULSE_W = 0.003;       // extra core width at a pulse's brightest, pane heights

const float GRID_W = 0.0012;       // grid line width, pane heights
const float GRID_A = 0.16;         // grid opacity at the bottom; fades upward

const float TITLE_QUIET = 0.8;     // pull toward uBg behind the title text

float lum(vec3 c) { return dot(c, vec3(0.2126, 0.7152, 0.0722)); }

// Uniform arrays may only be indexed by loop indices in GLSL ES 1.0, so pick the
// slot with a chain instead.
vec3 palAt(float i) {
  if (i < 0.5) return uPalette[0];
  if (i < 1.5) return uPalette[1];
  if (i < 2.5) return uPalette[2];
  if (i < 3.5) return uPalette[3];
  return uPalette[4];
}

// The colour at a cycle position: slot colours at whole positions, a smoothstep
// blend between neighbours, wrapping from slot 4 to slot 0 (cycleSample's mirror).
vec3 cyclePalette(float pos) {
  float p = mod(pos, 5.0);
  float i = floor(p);
  float f = p - i;
  f = f * f * (3.0 - 2.0 * f);
  float j = i > 3.5 ? 0.0 : i + 1.0;
  return mix(palAt(i), palAt(j), f);
}

// 1 on a line of width w at distance d, with an edge no narrower than aa.
float lineMask(float d, float w, float aa) {
  return 1.0 - smoothstep(0.5 * w, 0.5 * w + aa, d);
}

// Dark themes lift a laser's hot core toward white; light themes use a deeper
// tone, because a raised tone on a light background reads as grey haze.
vec3 tint(vec3 hue, float hot, float light) {
  return mix(mix(hue, vec3(1.0), hot), hue * 0.72, light);
}

// pulseIntensity's mirror: a pulse's brightness at distance along its beam, from
// its start along the beam (pu.x) and its age (pu.y). Each smoothstep spans at
// least PULSE_FRONT, so nothing here is a hard step on a moving boundary.
float pulseGlow(float along, vec2 pu) {
  float age = pu.y;
  if (age <= 0.0 || age >= PULSE_LIFE) return 0.0;
  float head = pu.x + PULSE_SPEED * age;
  float ahead = along - head;
  float front = 1.0 - smoothstep(0.0, PULSE_FRONT, ahead);
  float tailLen = max(PULSE_FRONT, min(PULSE_TAIL, PULSE_SPEED * age));
  float t = clamp(1.0 - max(0.0, -ahead) / tailLen, 0.0, 1.0);
  float rise = smoothstep(0.0, PULSE_RISE, age);
  float end = exp(-PULSE_LIFE / PULSE_DECAY);
  float decay = (exp(-age / PULSE_DECAY) - end) / (1.0 - end);
  return clamp(rise * decay * front * t * t, 0.0, 1.0);
}

vec2 rot(vec2 p, float a) {
  float c = cos(a);
  float s = sin(a);
  return vec2(c * p.x - s * p.y, s * p.x + c * p.y);
}

void main() {
  vec2 uv = gl_FragCoord.xy / uRes;
  if (behindArt(uv)) { gl_FragColor = vec4(uBg, 1.0); return; }
  float aspect = uRes.x / uRes.y;
  vec2 q = vec2(uv.x * aspect, uv.y); // pane-height units
  float px = 1.0 / uRes.y;
  float aa = 1.5 * px;
  float light = smoothstep(0.35, 0.65, lum(uBg));
  float alphaK = mix(1.0, 0.75, light);

  vec3 col = uBg;
  // A faint wash of the deepest palette colour from the bottom, under the beams.
  col = mix(col, uPalette[4] * mix(0.45, 1.0, light), 0.07 * (1.0 - uv.y) * (1.0 - 0.5 * light));

  // Grid: turned about the bottom centre, fading toward the top like a floor.
  {
    vec2 g = rot(q - vec2(0.5 * aspect, 0.0), -uGrid.x) + uGrid.zw;
    vec2 c = abs(fract(g / uGrid.y + 0.5) - 0.5) * uGrid.y;
    float d = min(c.x, c.y);
    float a = GRID_A * lineMask(d, max(GRID_W, px), aa) * (1.0 - 0.7 * uv.y);
    col = mix(col, tint(cyclePalette(uCol.z), 0.0, light), a * alphaK);
  }

  // Beams: two fans of crisp lines with a soft halo, fading with distance.
  for (int f = 0; f < ${FANS}; f++) {
    vec2 o = f == 0 ? uOrigin.xy : uOrigin.zw;
    vec2 v = q - vec2(o.x * aspect, o.y);
    float base = f == 0 ? uCol.x : uCol.y;
    for (int j = 0; j < ${BEAMS_PER_FAN}; j++) {
      vec2 dir = uBeamDir[f * ${BEAMS_PER_FAN} + j];
      float along = dot(v, dir);
      float perp = abs(v.x * dir.y - v.y * dir.x);
      // Past 3 halo radii the halo is below 1e-4, and behind the origin the fade
      // is already 0, so skipping either is not a visible edge.
      if (along <= 0.0 || perp > 3.0 * BEAM_GLOW) continue;
      // A loop-index expression, as GLSL ES 1.0 requires for a uniform array.
      vec2 pu = uPulse[f * ${BEAMS_PER_FAN} + j];
      float p = pu.y > 0.0 ? pulseGlow(along, pu) : 0.0;
      // The pulse swells the core a little near its head; still floored at a pixel.
      float core = lineMask(perp, max(BEAM_W + BEAM_SPREAD * along + PULSE_W * p, px), aa);
      float halo = exp(-(perp * perp) / (BEAM_GLOW * BEAM_GLOW));
      float fade = exp(-along / BEAM_FADE) * smoothstep(0.0, 0.04, along);
      // The pulse isn't faded with distance: its own envelope ends it.
      float a = clamp((BEAM_A * core + BEAM_HALO_A * halo) * fade
        + PULSE_A * p * max(core, 0.5 * halo), 0.0, 0.95);
      vec3 hue = cyclePalette(base + float(j) * BEAM_COL_STEP);
      // One mix toward a hotter tint, never an add: white-lifted on dark themes,
      // the deeper tone on light ones (tint).
      col = mix(col, tint(hue, clamp(0.45 * core + 0.5 * p, 0.0, 1.0), light), a * alphaK);
    }
  }

  // Keep the title legible: pull everything back toward the background behind
  // the title text, after every layer is composited.
  col = mix(col, uBg, TITLE_QUIET * titleMask(uv) * uArtShown);

  gl_FragColor = vec4(dither(clamp(col, 0.0, 1.0), uTime), 1.0);
}
`

export const LAZERFACE_SPEC: ShaderSpec<void, LazerfaceState> = {
  name: 'lazerface',
  frag: FRAG,
  // Crisp lines need more than the ¼-resolution default (KAMP-776's starting
  // point); the user measures this against the ~20% GPU budget (TUNING.md).
  resScale: 0.5,
  fps: 30,
  // A per-mount salt, so the pane doesn't open on the same layout every launch.
  createState: () => createLazerfaceState((Math.random() * 2 ** 32) >>> 0),
  setUniforms(gl, quad, _res, frame, state) {
    // Every decision is in the model (node-tested); this only forwards it. The
    // aspect is the backing buffer's, the same uRes the shader maps beams with.
    const h = gl.drawingBufferHeight
    const u = lazerfaceUniforms(state, {
      ...frame,
      aspect: h > 0 ? gl.drawingBufferWidth / h : 1
    })
    gl.uniform2fv(quad.u('uBeamDir[0]'), u.beamDirs)
    gl.uniform4fv(quad.u('uOrigin'), u.origins)
    gl.uniform4fv(quad.u('uGrid'), u.grid)
    gl.uniform3fv(quad.u('uCol'), u.colours)
    gl.uniform2fv(quad.u('uPulse[0]'), u.pulses)
    gl.uniform1f(quad.u('uArtShown'), frame.artShown)
    setTitleUniform(gl, quad, frame)
    setArtUniform(gl, quad, frame)
  }
}
