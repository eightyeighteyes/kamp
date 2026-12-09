// Run with `npm test` (node --test; Node >= 23.6 strips TypeScript natively).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import { PassThrough, Writable } from 'node:stream'
import { guardHelperProcess } from './helperPipe.ts'

// libuv reports a write into a pipe whose reader has gone as UV_EOF on Windows
// (EPIPE on POSIX); this is the error from the KAMP-786 dialog.
const eofError = (): Error => Object.assign(new Error('write EOF'), { code: 'EOF' })

class FakeHelper extends EventEmitter {
  stdin: Writable
  stdout = new PassThrough()
  stderr = new PassThrough()
  constructor(stdin?: Writable) {
    super()
    this.stdin = stdin ?? new PassThrough()
  }
}

// A stdin whose far end has closed: the write is accepted, then fails
// asynchronously, exactly as WriteWrap.onWriteComplete does.
const closedPipe = (): Writable =>
  new Writable({
    write(_chunk, _enc, cb) {
      setImmediate(() => cb(eofError()))
    }
  })

const tick = (): Promise<void> => new Promise((r) => setImmediate(r))

test('positive control: an unguarded stream error throws', () => {
  // This is what Electron turned into the "A JavaScript error occurred" dialog.
  const helper = new FakeHelper()
  assert.throws(() => helper.stdin.emit('error', eofError()), /write EOF/)
})

test('a write into a dead helper is absorbed and reports the helper dead once', async () => {
  const helper = new FakeHelper(closedPipe())
  const reasons: string[] = []
  guardHelperProcess(helper, (reason) => reasons.push(reason))

  helper.stdin.write('{"cmd":"ping"}\n')
  helper.stdin.write('{"cmd":"ping"}\n')
  await tick()
  await tick()

  assert.equal(reasons.length, 1)
  assert.match(reasons[0], /stdin.*EOF/)
})

test('every stream error is absorbed', () => {
  const helper = new FakeHelper()
  guardHelperProcess(helper, () => {})
  assert.doesNotThrow(() => {
    helper.stdin.emit('error', eofError())
    helper.stdout.emit('error', eofError())
    helper.stderr.emit('error', eofError())
  })
})

test('a spawn failure (OS refuses the binary) reports the helper dead', () => {
  // Node emits 'error' on the ChildProcess and never 'exit' when the spawn
  // itself fails, e.g. ENOENT or Smart App Control refusing an unsigned exe.
  const helper = new FakeHelper()
  const reasons: string[] = []
  guardHelperProcess(helper, (reason) => reasons.push(reason))
  const err = Object.assign(new Error('spawn EACCES'), { code: 'EACCES' })
  assert.doesNotThrow(() => helper.emit('error', err))
  assert.equal(reasons.length, 1)
  assert.match(reasons[0], /EACCES/)
})

test('exit reports the helper dead, and later errors do not report it again', () => {
  const helper = new FakeHelper()
  const reasons: string[] = []
  guardHelperProcess(helper, (reason) => reasons.push(reason))
  helper.emit('exit', 2, null)
  helper.stdin.emit('error', eofError())
  assert.deepEqual(reasons, ['exited (code 2)'])
})
