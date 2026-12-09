// Run with `npm test` (node --test; Node >= 23.6 strips TypeScript natively).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  EXIT_MPV_START,
  STDERR_TAIL_CHARS,
  appendStderrTail,
  describeDaemonExit
} from './daemonFatal.ts'

const LOG = 'C:\\Users\\me\\AppData\\Local\\kamp\\logs\\daemon.log'

test('mirrors the daemon exit code (kamp_daemon/__main__.py EXIT_MPV_START)', () => {
  assert.equal(EXIT_MPV_START, 78)
})

test('ignores every exit that is not an mpv start failure', () => {
  // 1 is what taskkill /F leaves; null is a signal exit; 0 is a clean stop.
  for (const code of [0, 1, null, 2, 77, 79]) {
    assert.equal(describeDaemonExit(code, 'KAMP_FATAL mpv_start: x\n', LOG), null)
  }
})

test('names the audio engine and carries the daemon detail and log path', () => {
  const tail =
    'INFO boot\nKAMP_FATAL mpv_start: mpv IPC pipe did not become connectable within 30s\n'
  const fatal = describeDaemonExit(EXIT_MPV_START, tail, LOG)
  assert.ok(fatal)
  assert.match(fatal.title, /audio engine/i)
  assert.match(fatal.message, /did not become connectable within 30s/)
  assert.ok(fatal.message.includes(LOG))
})

test('the exit code alone is enough when the marker was lost', () => {
  const fatal = describeDaemonExit(EXIT_MPV_START, 'Traceback: nothing useful', LOG)
  assert.ok(fatal)
  assert.match(fatal.title, /audio engine/i)
  assert.ok(fatal.message.includes(LOG))
  assert.doesNotMatch(fatal.message, /Traceback/)
})

test('uses the last marker when several were printed', () => {
  const tail = 'KAMP_FATAL mpv_start: first\nKAMP_FATAL mpv_start: second\n'
  const fatal = describeDaemonExit(EXIT_MPV_START, tail, LOG)
  assert.ok(fatal?.message.includes('second'))
  assert.ok(!fatal?.message.includes('first'))
})

test('a marker split across stderr chunks is reassembled', () => {
  let tail = ''
  tail = appendStderrTail(tail, 'INFO ok\nKAMP_FATAL mpv_st')
  tail = appendStderrTail(tail, 'art: pipe never appeared\n')
  const fatal = describeDaemonExit(EXIT_MPV_START, tail, LOG)
  assert.ok(fatal?.message.includes('pipe never appeared'))
})

test('the stderr tail stays bounded and keeps the newest output', () => {
  let tail = ''
  for (let i = 0; i < 1000; i++) tail = appendStderrTail(tail, `line ${i} ${'x'.repeat(50)}\n`)
  tail = appendStderrTail(tail, 'KAMP_FATAL mpv_start: newest\n')
  assert.ok(tail.length <= STDERR_TAIL_CHARS, `length ${tail.length}`)
  assert.ok(describeDaemonExit(EXIT_MPV_START, tail, LOG)?.message.includes('newest'))
})

test('caps a pathologically long detail', () => {
  const tail = `KAMP_FATAL mpv_start: ${'y'.repeat(5000)}\n`
  const fatal = describeDaemonExit(EXIT_MPV_START, tail, LOG)
  assert.ok(fatal)
  assert.ok(fatal.message.length < 2000, `length ${fatal.message.length}`)
})
