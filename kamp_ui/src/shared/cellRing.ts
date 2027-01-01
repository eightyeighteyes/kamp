// Which cell Tab or Enter goes to (KAMP-849). The caller lists the cells of its
// own container: a document-wide query let one editor's Tab land in another's.

/**
 * The cell next to *from*, or null at an end. There is no wrap: past the last
 * cell, Tab belongs to the browser, which goes on to the buttons after the grid.
 */
export function ringStep<T>(cells: readonly T[], from: T | null, delta: 1 | -1): T | null {
  const at = from === null ? -1 : cells.indexOf(from)
  return at < 0 ? null : (cells[at + delta] ?? null)
}
