// Pure host rules for the Bandcamp relay, kept out of index.ts so `node --test`
// can load them without Electron.

/** True for a cookie domain (or hostname) that belongs to Bandcamp. */
export function isBandcampCookieDomain(domain: string | undefined): boolean {
  const d = (domain ?? '').replace(/^\./, '')
  return (
    d === 'bandcamp.com' ||
    d.endsWith('.bandcamp.com') ||
    d === 'bcbits.com' ||
    d.endsWith('.bcbits.com')
  )
}

/**
 * KAMP-638: may the relay follow a redirect from `fromUrl` to `toUrl`?
 *
 * The daemon validates only the URL it asks for. Since KAMP-638 that URL may
 * be an artist's custom domain: a server that Bandcamp vouched for by putting it
 * in the user's collection, but that the artist controls. If the relay followed
 * every redirect, that server could:
 *   - 302 to bandcamp.com, where Chromium attaches the user's session cookies,
 *     making the user's client send authenticated requests the artist chose;
 *   - 302 to http:// or a LAN address and use the relay as an SSRF oracle.
 *
 * So the redirect must be https, and only a hop from a Bandcamp host may change
 * hosts freely.  That keeps the cross-host chains Bandcamp itself uses
 * (popplers5 to bcbits, artist.bandcamp.com to a custom domain).
 *
 * The one hop a custom domain may make off itself is the one Bandcamp actually
 * serves.  Measured: every custom domain in a real collection answers
 * `303 -> https://<artist>.bandcamp.com/<identical path and query>`.  It is
 * allowed only to an artist subdomain (never apex bandcamp.com, the API
 * surface, nor bcbits), with no credentials or port, and only with the path
 * and query unchanged.  The cookies that attach there can then fetch only the
 * album page the daemon already asked for.
 *
 * `fromUrl` is the current hop, not the original request, so a chain can't
 * launder a hop through an intermediate Bandcamp host it doesn't own.
 */
export function relayRedirectAllowed(fromUrl: string, toUrl: string): boolean {
  let from: URL
  let to: URL
  try {
    from = new URL(fromUrl)
    to = new URL(toUrl)
  } catch {
    return false
  }
  if (to.protocol !== 'https:') return false
  if (to.hostname === from.hostname) return true
  if (isBandcampCookieDomain(from.hostname)) return true
  return isSamePathArtistHandoff(from, to)
}

function isSamePathArtistHandoff(from: URL, to: URL): boolean {
  return (
    to.hostname.endsWith('.bandcamp.com') &&
    to.username === '' &&
    to.password === '' &&
    to.port === '' &&
    to.pathname === from.pathname &&
    to.search === from.search
  )
}
