// Run with `npm test` (node --test; Node >= 23.6 strips TypeScript natively).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { isBandcampCookieDomain, relayRedirectAllowed } from './relayRedirect.ts'

const CUSTOM = 'https://music.acampbellpayne.com/album/trails-stations'

test('Bandcamp cookie domains, with or without the leading dot', () => {
  for (const d of ['bandcamp.com', '.bandcamp.com', 'artist.bandcamp.com', '.bcbits.com']) {
    assert.equal(isBandcampCookieDomain(d), true, d)
  }
  for (const d of [undefined, '', 'evilbandcamp.com', 'bandcamp.com.evil.com', 'bcbits.co']) {
    assert.equal(isBandcampCookieDomain(d), false, String(d))
  }
})

test('Bandcamp keeps its own cross-host redirects', () => {
  assert.equal(
    relayRedirectAllowed(
      'https://popplers5.bandcamp.com/download/album?id=1',
      'https://p4.bcbits.com/download/album/abc'
    ),
    true
  )
  assert.equal(relayRedirectAllowed('https://artist.bandcamp.com/album/a', CUSTOM), true)
})

test('a custom domain may redirect within itself', () => {
  assert.equal(
    relayRedirectAllowed(CUSTOM, 'https://music.acampbellpayne.com/album/trails-stations-2'),
    true
  )
})

test("a custom domain may hand off to the artist's bandcamp.com page, same path", () => {
  // Measured (KAMP-638 harness): every custom domain in the collection answers
  // 303 to https://<artist>.bandcamp.com/<identical path>.
  assert.equal(
    relayRedirectAllowed(CUSTOM, 'https://acampbellpayne.bandcamp.com/album/trails-stations'),
    true
  )
  assert.equal(
    relayRedirectAllowed(
      `${CUSTOM}?from=x`,
      'https://acampbellpayne.bandcamp.com/album/trails-stations?from=x'
    ),
    true
  )
})

test('a custom domain cannot choose a different Bandcamp request, where cookies attach', () => {
  // Different path or query on a Bandcamp subdomain.
  assert.equal(relayRedirectAllowed(CUSTOM, 'https://artist.bandcamp.com/'), false)
  assert.equal(
    relayRedirectAllowed(CUSTOM, 'https://acampbellpayne.bandcamp.com/album/trails-stations?x=1'),
    false
  )
  // Apex bandcamp.com is the API surface; bcbits is the CDN. Neither, even same-path.
  assert.equal(relayRedirectAllowed(CUSTOM, 'https://bandcamp.com/album/trails-stations'), false)
  assert.equal(relayRedirectAllowed(CUSTOM, 'https://bandcamp.com/api/fan/2/collection'), false)
  assert.equal(relayRedirectAllowed(CUSTOM, 'https://f4.bcbits.com/album/trails-stations'), false)
  // Lookalikes of a Bandcamp subdomain.
  assert.equal(
    relayRedirectAllowed(
      CUSTOM,
      'https://acampbellpayne.bandcamp.com.evil.com/album/trails-stations'
    ),
    false
  )
  // A same-path hop must still be https and have no credentials or port.
  assert.equal(
    relayRedirectAllowed(CUSTOM, 'https://u:p@acampbellpayne.bandcamp.com/album/trails-stations'),
    false
  )
  assert.equal(
    relayRedirectAllowed(CUSTOM, 'https://acampbellpayne.bandcamp.com:8443/album/trails-stations'),
    false
  )
})

test('a custom domain cannot redirect to another host or the LAN', () => {
  assert.equal(relayRedirectAllowed(CUSTOM, 'https://evil.example.com/'), false)
  assert.equal(relayRedirectAllowed(CUSTOM, 'https://192.168.1.1/admin'), false)
})

test('no redirect may leave https, from any host', () => {
  assert.equal(relayRedirectAllowed(CUSTOM, 'http://music.acampbellpayne.com/'), false)
  assert.equal(relayRedirectAllowed('https://bandcamp.com/x', 'http://bandcamp.com/x'), false)
  assert.equal(relayRedirectAllowed('https://bandcamp.com/x', 'http://192.168.1.1/'), false)
})

test('unparseable URLs fail closed', () => {
  assert.equal(relayRedirectAllowed('not a url', 'https://bandcamp.com/'), false)
  assert.equal(relayRedirectAllowed('https://bandcamp.com/', 'not a url'), false)
})
