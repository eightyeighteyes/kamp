// Run with `npm test` (node --test; Node >= 23.6 strips TypeScript natively).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { isOpenableExternalUrl } from './externalUrl.ts'

test('web pages open, including custom artist domains', () => {
  for (const url of [
    'https://artist.bandcamp.com/album/some-record',
    'https://music.acampbellpayne.com/album/trails-stations',
    'https://discord.gg/abc123',
    'http://example.com/'
  ]) {
    assert.equal(isOpenableExternalUrl(url), true, url)
  }
})

test('anything the OS would hand to a non-browser handler is refused', () => {
  for (const url of [
    'file:///C:/Windows/System32/calc.exe',
    'javascript:alert(1)',
    'ms-settings:privacy',
    'smb://host/share',
    'vbscript:msgbox',
    'data:text/html,<script>1</script>'
  ]) {
    assert.equal(isOpenableExternalUrl(url), false, url)
  }
})

test('garbage and non-strings are refused rather than thrown on', () => {
  for (const url of [undefined, null, 42, {}, '', 'not a url', '//no-scheme.example.com']) {
    assert.equal(isOpenableExternalUrl(url), false, String(url))
  }
})
