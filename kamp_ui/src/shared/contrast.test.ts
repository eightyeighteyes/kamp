import { test } from 'node:test'
import assert from 'node:assert/strict'
import { contrastRatio, MIN_TEXT_CONTRAST } from './contrast.ts'
import { themes } from './theme.ts'
import type { ThemeTokens } from './theme.ts'

// Palettes are all dark today. The sweep is keyed on mode so a light variant
// only has to add an entry here and a token set in theme.ts.
const modes = ['dark'] as const

type Pair = { id: string; fg: (t: ThemeTokens) => string; bg: (t: ThemeTokens) => string }

// Pairs this ticket owns: they must always pass.
const REQUIRED: Pair[] = [
  { id: 'text/surface', fg: (t) => t.text, bg: (t) => t.surface },
  { id: 'mbWarning/surface', fg: (t) => t.mbWarning, bg: (t) => t.surface },
  { id: 'mbSafe/surface', fg: (t) => t.mbSafe, bg: (t) => t.surface },
  { id: 'error/surface', fg: (t) => t.error, bg: (t) => t.surface },
  // The neutral reason chip is text on a surfaceHover pill.
  { id: 'text/surfaceHover', fg: (t) => t.text, bg: (t) => t.surfaceHover },
  // A changed cell in the advanced grid (KAMP-849).
  { id: 'text/accentDim', fg: (t) => t.text, bg: (t) => t.accentDim }
]

// Pairs that already fail on screens this ticket does not touch. Fixing them
// means changing textDim or textOnAccent on every screen, so they are listed,
// not hidden. The list may only SHRINK: an entry that starts passing must be
// deleted (the test below fails until it is), and a new failure is not here, so
// it fails too.
const WATCHED: Pair[] = [
  { id: 'textDim/surface', fg: (t) => t.textDim, bg: (t) => t.surface },
  { id: 'textOnAccent/accent', fg: (t) => t.textOnAccent, bg: (t) => t.accent }
]

const KNOWN_FAILURES = new Set<string>([
  'dark/beach-house/textDim/surface',
  'dark/deep-purple/textDim/surface',
  'dark/blackpink/textDim/surface',
  'dark/golden-smog/textDim/surface',
  'dark/strawberry-switchblade/textOnAccent/accent',
  'dark/blackpink/textOnAccent/accent',
  'dark/deep-purple/textOnAccent/accent'
])

function sweep(pairs: Pair[]): Map<string, number> {
  const out = new Map<string, number>()
  for (const mode of modes) {
    for (const [name, tokens] of Object.entries(themes)) {
      for (const p of pairs) {
        out.set(`${mode}/${name}/${p.id}`, contrastRatio(p.fg(tokens), p.bg(tokens)))
      }
    }
  }
  return out
}

test('contrastRatio matches known WCAG values', () => {
  assert.equal(contrastRatio('#000000', '#ffffff'), 21)
  assert.equal(contrastRatio('#ffffff', '#ffffff'), 1)
  // Symmetric: order of foreground and background does not matter.
  assert.equal(contrastRatio('#ffffff', '#000000'), 21)
  // #777777 on white is the textbook "just under AA" grey.
  assert.ok(Math.abs(contrastRatio('#777777', '#ffffff') - 4.48) < 0.01)
})

test('contrastRatio accepts 3-digit hex', () => {
  assert.equal(contrastRatio('#fff', '#000'), 21)
})

test('positive control: a bad pair is flagged as failing', () => {
  const ratio = contrastRatio('#555555', '#1e1e1e')
  assert.ok(ratio < MIN_TEXT_CONTRAST, `expected a failing ratio, got ${ratio}`)
})

test('every palette defines the new tokens as hex colours', () => {
  for (const [name, t] of Object.entries(themes)) {
    for (const key of ['error', 'mbWarning', 'mbSafe'] as const) {
      assert.match(t[key], /^#[0-9a-f]{6}$/i, `${name}.${key}`)
    }
  }
})

test('tokens owned by the MusicBrainz components pass 4.5:1 in every palette', () => {
  const failing = [...sweep(REQUIRED)].filter(([, r]) => r < MIN_TEXT_CONTRAST)
  assert.deepEqual(
    failing.map(([k, r]) => `${k} ${r.toFixed(2)}`),
    []
  )
})

test('pre-existing failures are exactly the KNOWN_FAILURES list (shrink-only)', () => {
  const ratios = sweep(WATCHED)
  const failing = new Set([...ratios].filter(([, r]) => r < MIN_TEXT_CONTRAST).map(([k]) => k))
  const unexpected = [...failing].filter((k) => !KNOWN_FAILURES.has(k))
  const nowPassing = [...KNOWN_FAILURES].filter((k) => !failing.has(k))
  assert.deepEqual(unexpected, [], 'new contrast failure: fix the token, do not add to the list')
  assert.deepEqual(nowPassing, [], 'now passes: delete it from KNOWN_FAILURES')
})
