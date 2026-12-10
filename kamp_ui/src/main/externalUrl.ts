// Which URLs main will hand to shell.openExternal (KAMP-791).
//
// openExternal passes the URL to the OS's protocol handler, so an unchecked
// URL can launch a file (`file:`), a settings pane (`ms-settings:`) or any
// other registered handler, not only a browser. Renderer-supplied URLs reach it
// through the preload's `openExternal` and through window.open, and the Crate
// now passes Bandcamp item URLs it got from the daemon. Web pages only.
//
// Deliberately no host allowlist: a crate item's page can be on a custom artist
// domain (KAMP-638), and the Discord invite is not Bandcamp either. The danger
// is the scheme, not the host.
//
// Type-only/dependency-free so `node --test` can load it directly.
export function isOpenableExternalUrl(url: unknown): url is string {
  if (typeof url !== 'string' || url === '') return false
  let parsed: URL
  try {
    parsed = new URL(url)
  } catch {
    return false
  }
  return parsed.protocol === 'https:' || parsed.protocol === 'http:'
}
