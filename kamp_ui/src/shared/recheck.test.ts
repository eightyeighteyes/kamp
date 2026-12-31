import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  applyAllowed,
  changeLine,
  changeValue,
  errorMessage,
  fieldLabel,
  groupByFolder,
  isFollowTarget,
  loadingText,
  mayShowTracks,
  musicBrainzDown,
  outcomeBanner,
  overwriteLine,
  releaseLine,
  renameFollow,
  renameStep,
  resultSummary,
  statusText,
  type RecheckPlan,
  type RecheckResult
} from './recheck.ts'

const plan = (over: Partial<RecheckPlan> = {}): RecheckPlan => ({
  root: '/m/A/Album',
  albums: [{ album_artist: 'A', album: 'Album' }],
  skip: null,
  skip_reason: null,
  files: [],
  file_count: 2,
  change_count: 1,
  refused: [],
  album_after: { album_artist: 'A', album: 'Album' },
  token: 't',
  ...over
})

const change = (path: string): RecheckPlan['files'][number] => ({
  path,
  changes: [{ field: 'date', old: '', new: '2024' }],
  not_changed: []
})

test('files group by folder in path order, the album folder first', () => {
  const groups = groupByFolder([
    change('Disc 2/01.mp3'),
    change('02.mp3'),
    change('Disc 1/01.mp3'),
    change('01.mp3')
  ])
  assert.deepEqual(
    groups.map((g) => [g.folder, g.files.map((f) => f.name)]),
    [
      ['', ['01.mp3', '02.mp3']],
      ['Disc 1', ['01.mp3']],
      ['Disc 2', ['01.mp3']]
    ]
  )
})

test('a nested folder keeps its whole relative path as the group name', () => {
  const groups = groupByFolder([change('1987 - Album/CD 1/04.mp3')])
  assert.deepEqual(groups[0], {
    folder: '1987 - Album/CD 1',
    files: [{ ...change('1987 - Album/CD 1/04.mp3'), name: '04.mp3' }]
  })
})

test('Apply needs at least one change and no skip', () => {
  assert.equal(applyAllowed(plan()), true)
  assert.equal(applyAllowed(plan({ change_count: 0 })), false)
  assert.equal(applyAllowed(plan({ skip: 'unknown_album', skip_reason: 'x' })), false)
})

test('field names read as words, unknown ones pass through', () => {
  assert.equal(fieldLabel('date'), 'Year')
  assert.equal(fieldLabel('track_total'), 'Track total')
  assert.equal(fieldLabel('something_new'), 'something_new')
})

const album = (
  album_artist: string,
  albumName: string
): { album_artist: string; album: string } => ({
  album_artist,
  album: albumName
})

const release = {
  mbid: 'm',
  title: 'Album',
  album_artist: 'A',
  date: '1987-07-24',
  source: 'mbid'
}

/** Held with no local repair: the common "no match". */
const held = (over: Partial<RecheckPlan> = {}): RecheckPlan =>
  plan({
    change_count: 0,
    outcome: 'hold',
    reasons: [{ code: 'no_match_found', text: 'No match found' }],
    release: null,
    creates_review: true,
    musicbrainz: { available: true, retry_after: 0 },
    ...over
  })

test('Apply works for an album with nothing to write that needs a review', () => {
  assert.equal(applyAllowed(held()), true)
  assert.equal(applyAllowed(held({ creates_review: false })), false)
  assert.equal(applyAllowed(held({ skip: 'bandcamp', skip_reason: 'x' })), false)
  assert.equal(applyAllowed(held({ review_dismissed: true })), false, 'it would do nothing')
  assert.equal(applyAllowed(held({ review_dismissed: true, change_count: 1 })), true)
})

test('values read as words: nothing, a number, a yes or no', () => {
  assert.deepEqual(['', null, 0, 7, 'x', true, false].map(changeValue), [
    '(empty)',
    '(empty)',
    '(empty)',
    '7',
    'x',
    'yes',
    'no'
  ])
})

test('the banner says what was decided', () => {
  assert.equal(outcomeBanner(plan({ outcome: 'auto_fix' })), 'Kamp is confident about this match.')
  const flagged = plan({ outcome: 'fix_and_flag', creates_review: true })
  assert.equal(
    outcomeBanner(flagged),
    'Apply fixes what it can and adds this album to Needs Review.'
  )
  assert.equal(
    outcomeBanner({ ...flagged, change_count: 0 }),
    'Kamp found something to check on this album.',
    'it fixes nothing'
  )
  assert.equal(
    outcomeBanner({ ...flagged, review_dismissed: true }),
    'Kamp found something to check on this album.',
    'it adds nothing'
  )
})

test('a hold says why, and "not sure enough" only of a release that was found', () => {
  const unsure = held({ release, reasons: [{ code: 'low_confidence_match', text: '' }] })
  const why = (over: Partial<RecheckPlan>): string | null => outcomeBanner({ ...unsure, ...over })
  assert.equal(why({}), 'Kamp isn’t sure enough to use MusicBrainz.')
  const down = 'This album wasn’t checked against MusicBrainz.'
  assert.equal(why({ musicbrainz: { available: false, retry_after: 30 } }), down)
  assert.equal(why({ release: null, reasons: [{ code: 'lookup_failed', text: '' }] }), down)
  assert.equal(
    why({ release: null, reasons: [{ code: 'lookup_refused', text: '' }] }),
    'MusicBrainz refused Kamp’s request about this album.'
  )
  assert.equal(why({ release: null }), 'MusicBrainz has no release that looks like these files.')
})

test('a hold with local repairs says Apply makes only those', () => {
  const p = held({ release, reasons: [], change_count: 2 })
  assert.equal(
    outcomeBanner(p),
    'Kamp isn’t sure enough to use MusicBrainz. Apply makes only the fixes from your own files and adds this album to Needs Review.'
  )
  assert.equal(
    outcomeBanner({ ...p, review_dismissed: true }),
    'Kamp isn’t sure enough to use MusicBrainz. Apply makes only the fixes from your own files.'
  )
})

test('a plan without evidence, or a skipped one, has no banner and no release', () => {
  assert.equal(outcomeBanner(plan()), null)
  assert.equal(releaseLine(plan()), null)
  assert.equal(musicBrainzDown(plan()), false)
  const skipped = held({ skip: 'bandcamp', skip_reason: 'Bandcamp album', release })
  assert.equal(outcomeBanner(skipped), null)
  assert.equal(releaseLine(skipped), null)
  assert.equal(changeLine(skipped), null)
  assert.equal(
    statusText({ phase: 'preview', plan: skipped }, false),
    'Kamp will leave this album alone: Bandcamp album'
  )
})

test('the count line, and what Apply is for when there is nothing to count', () => {
  const one = plan({ files: [change('01.mp3'), { ...change('02.mp3'), changes: [] }] })
  assert.equal(changeLine(one), '1 change in 1 of 2 files.')
  assert.equal(changeLine(plan({ change_count: 0, file_count: 1 })), 'Nothing to change in 1 file.')
  assert.equal(changeLine(held()), 'Nothing to write. Apply adds this album to Needs Review.')
  assert.equal(
    changeLine(held({ review_dismissed: true })),
    'Nothing to change in 2 files. You dismissed this album in Needs Review, and it stays dismissed.'
  )
})

test('the release is the match, or for a hold only the closest one', () => {
  const p = plan({ outcome: 'auto_fix', release })
  assert.equal(releaseLine(p), 'Matched: Album by A (1987)')
  assert.equal(releaseLine({ ...p, outcome: 'hold' }), 'Closest release: Album by A (1987)')
  assert.equal(
    releaseLine({ ...p, release: { ...release, album_artist: '', date: '' } }),
    'Matched: Album'
  )
})

test('the overwrite line counts every edited field in every file', () => {
  const edited = (path: string): RecheckPlan['files'][number] => ({
    ...change(path),
    changes: [
      { field: 'title', old: 'Mine', new: 'Theirs', user: true },
      { field: 'date', old: '', new: '2024' }
    ]
  })
  assert.equal(overwriteLine(plan({ files: [change('01.mp3')] })), null)
  assert.equal(
    overwriteLine(plan({ files: [edited('01.mp3')] })),
    'Apply will overwrite 1 field you edited.'
  )
  assert.equal(
    overwriteLine(plan({ files: [edited('01.mp3'), edited('02.mp3')] })),
    'Apply will overwrite 2 fields you edited.'
  )
})

test('a refusal reads as its words, whichever shape the daemon sent', () => {
  assert.equal(
    errorMessage('Files changed since the preview', '409'),
    'Files changed since the preview'
  )
  for (const code of ['preview_expired', 'cli_preview_running']) {
    assert.equal(errorMessage({ code, message: 'Try again.' }, '409 Conflict'), 'Try again.')
  }
  for (const detail of [undefined, null, '', 7, {}, { message: '' }, [{ msg: 'x' }]]) {
    assert.equal(errorMessage(detail, '409 Conflict'), '409 Conflict')
  }
})

test('one status text per state of the dialog', () => {
  assert.equal(statusText({ phase: 'loading' }, false), loadingText(false))
  assert.equal(statusText({ phase: 'loading' }, true), 'Asking MusicBrainz…')
  assert.equal(statusText({ phase: 'applying', plan: plan() }, false), 'Applying…')
  assert.equal(statusText({ phase: 'error', message: 'No.' }, false), 'No.')
  const down = held({ musicbrainz: { available: false, retry_after: 60 } })
  assert.equal(
    statusText({ phase: 'preview', plan: down }, false),
    'Kamp can’t ask MusicBrainz right now. This album wasn’t checked against MusicBrainz. Nothing to write. Apply adds this album to Needs Review.'
  )
})

// ---------------------------------------------------------------- following a rename

const from = album('A', 'Album (Disc 1)')
const to = album('a', 'ALBUM')
const follow = { from, to: album('A', 'Album'), done: false }

test('only an Apply that renames the album is followed', () => {
  assert.deepEqual(renameFollow(from, follow.to), follow)
  assert.equal(renameFollow(from, null), null)
  assert.equal(renameFollow(from, album('a', 'album (DISC 1)')), null, 'case is no rename')
  assert.equal(isFollowTarget(follow, to), true, 'matched without case')
  assert.equal(isFollowTarget(follow, from), false)
  assert.equal(isFollowTarget(null, to), false)
})

test('the page moves when the old album is gone and the new one is listed', () => {
  assert.deepEqual(renameStep(from, follow, [to]), { step: 'swap', album: to })
  assert.deepEqual(renameStep(from, follow, []), { step: 'keep' }, 'neither listed: wait')
  assert.deepEqual(renameStep(from, follow, [from]), { step: 'normal' }, 'not written yet')
})

test('a rename into an album that was there all along waits for Apply', () => {
  assert.deepEqual(renameStep(from, follow, [from, to]), { step: 'normal' })
  assert.deepEqual(renameStep(from, { ...follow, done: true }, [from, to]), {
    step: 'swap',
    album: to
  })
})

test('a page showing another album is never moved', () => {
  assert.deepEqual(renameStep(album('B', 'Other'), { ...follow, done: true }, [to]), {
    step: 'normal'
  })
  assert.deepEqual(renameStep(to, { ...follow, done: true }, [to]), { step: 'normal' }, 'arrived')
  assert.deepEqual(renameStep(from, null, [to]), { step: 'normal' })
})

test('a late reply for a page that moved on is dropped', () => {
  assert.equal(mayShowTracks(from, from, null, 3), true)
  assert.equal(mayShowTracks(from, to, follow, 0), false)
  assert.equal(mayShowTracks(from, to, null, 3), false, 'even with tracks in it')
  assert.equal(mayShowTracks(from, null, null, 3), false, 'back at the grid')
  const untitled = (track_id: number): Parameters<typeof mayShowTracks>[0] => ({
    ...album('A', ''),
    track_id
  })
  assert.equal(mayShowTracks(untitled(1), untitled(2), null, 1), false)
  assert.equal(mayShowTracks(untitled(1), untitled(1), null, 1), true)
})

test('an album being renamed never shows as empty; any other may', () => {
  assert.equal(mayShowTracks(from, from, follow, 0), false)
  assert.equal(mayShowTracks(from, from, follow, 2), true)
  assert.equal(mayShowTracks(from, from, null, 0), true)
})

test('the result line counts written, left alone and failed files', () => {
  const result: RecheckResult = {
    ...plan(),
    status: 'applied',
    written: [
      { path: '01.mp3', fields: ['date'] },
      { path: '02.mp3', fields: ['date'] }
    ],
    failed: [{ path: '03.mp3', error: 'Permission denied' }],
    skipped: [{ path: '04.mp3', reason: 'Playing now' }]
  }
  assert.equal(resultSummary(result), 'Updated 2 files. 1 left alone. 1 could not be written.')
  assert.equal(
    resultSummary({ ...result, written: [result.written[0]], failed: [], skipped: [] }),
    'Updated 1 file.'
  )
})

test('the result line says what became of the review, and only then', () => {
  const result = (over: Partial<RecheckResult>): RecheckResult => ({
    ...held(),
    status: 'applied',
    written: [],
    failed: [],
    skipped: [],
    ...over
  })
  assert.equal(resultSummary(result({ review: 'open' })), 'Added to Needs Review.')
  assert.equal(
    resultSummary(result({ review: 'dismissed' })),
    'It stays dismissed in Needs Review.'
  )
  assert.equal(
    resultSummary(result({ review: 'not_saved' })),
    'Kamp could not add it to Needs Review.'
  )
  assert.equal(
    resultSummary(result({ written: [{ path: '1', fields: ['date'] }], review: 'open' })),
    'Updated 1 file. Added to Needs Review.'
  )
  assert.equal(
    resultSummary(result({ skipped: [{ path: '1', reason: 'Playing now' }] })),
    'Updated 0 files. 1 left alone.'
  )
  assert.equal(resultSummary(result({})), 'Nothing was written.')
  assert.equal(
    resultSummary(result({ status: 'skipped', skip: 'x', skip_reason: 'Bandcamp album' })),
    'Kamp will leave this album alone: Bandcamp album'
  )
})
