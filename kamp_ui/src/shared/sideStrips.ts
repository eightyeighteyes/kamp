// KAMP-867: the strips beside the album art where a background's detail stays
// visible while the art is shown, used by Borealis's flicker placement
// (KAMP-765). A shared module so the next background that places detail beside
// the art reuses these strips instead of copying them. Framework-free so
// `node --test` covers it.

/** Side strips beside the art, as normalised x ranges: left, then right. */
export const ART_SIDE_STRIPS: readonly [number, number][] = [
  [0.04, 0.22],
  [0.78, 0.96]
]

/**
 * A point in one side strip. `sideU` picks the strip (below 0.5 is the left one)
 * and `u` places the point across it, both uniform 0..1 samples.
 */
export function stripX(sideU: number, u: number): number {
  const [lo, hi] = ART_SIDE_STRIPS[sideU < 0.5 ? 0 : 1]
  return lo + (hi - lo) * u
}
