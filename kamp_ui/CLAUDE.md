# Renderer and Electron main

Lessons moved out of the root CLAUDE.md so they load only when working under this directory.

## Folding a toggle into a picker: keep "off" out of the value key — KAMP-770
Merging an on/off checkbox and a style select into one picker with an `off` option looks like it wants one stored value (`'off'` or a style). Don't: an older build reads the style key unvalidated, so re-ticking its checkbox would render `--highlight-off`, a class with no CSS, and highlights silently vanish. Keep both legacy keys with their original meaning. The switch key holds on/off, the value key always holds a real value, and the picker derives `enabled ? style : 'off'`. That needs no migration and survives a downgrade. When folding any persisted toggle into a picker, check what the previous build would do with each value you might write.

## Overriding a transitive npm major: key on the version, then diff the package — KAMP-761
minimatch's DoS fix (11.0.1) has no 9.x/10.x backport, and three parents still ask for an older major, so an `overrides` entry was the only fix.
- **Key the override on the vulnerable major (`"app-builder-lib": { "minimatch@^10": "^11.0.1" }`), never on the bare name.** A bare key forces 11 onto every minimatch in that subtree, including the 3.x copies under `glob@7` and `@electron/asar`, which call minimatch 3's callable default export and would break. npm matches a keyed override against each edge's requested range, so the 3.x/5.x edges are left alone. Check with `npm ls minimatch --all`.
- **Run `npm install` once after editing `overrides`, then read the lockfile diff.** It should touch only the overridden entries and their new deps. A wider diff is the KAMP-617 cascade: revert it.
- **For an in-range transitive bump (nanoid, zod), edit the lock's `version`/`resolved`/`integrity` by hand,** with values from `npm view <pkg>@<ver> dist.integrity`. This is exactly what Dependabot does and needs no re-resolution. Check first that the new version has no dependencies of its own, then let `npm ci` verify the hash.
- **An override that reaches electron-builder needs a packaged-contents diff, not a green build.** app-builder-lib's file filter runs on minimatch and reads `Minimatch#set`, and electron-builder exits 0 when files go missing. Package `CSC_IDENTITY_AUTO_DISCOVERY=false npm run build:unpack` before and after, list the bundle tree plus `@electron/asar`'s `listPackage(app.asar)`, and diff. Explain every byte that changes: here `app.asar` grew by exactly the size of the `overrides` block in the packed `package.json`.

## Adding a top-level view — KAMP-795
Playlists moved from a Library sub-tab to its own view. Use the same checklist for the next one (KAMP-785 Wishlist).
- **The valid views live in `kamp_core/ui_views.py` (`ACTIVE_VIEWS`).** It used to be two hand-kept tuples, in `server.py` and `config.py`, and a view missing from either silently reverted to Library on relaunch. The module has no imports on purpose: `config.py` runs in spawn workers, which must not load FastAPI, and `kamp_core` must not import `kamp_daemon` at module level. The TypeScript twin is `ACTIVE_VIEWS` in `api/client.ts`.
- **A saved panel layout used to append new built-ins to the end of the slot.** Every existing user would have got the new tab after Crate. `placeNewPanel` (`shared/panelPlacement.ts`) now inserts it after its nearest registered predecessor, so **registration order in `App.tsx` is the tab order** for fresh and existing users alike. Register the new panel where it should appear. The harness's legacy-layout check catches a regression. Its positive control (append reverted) shows Playlists last.
- **`activateMain` runs for Ctrl+Tab too.** Anything that should happen only on a tab click, such as "re-click returns to the grid", needs the `fromTabClick` flag. Otherwise cycling past the view resets it.
- **Navigating into a view from a menu or a search result must clear search.** Search overlays every pane. `openPlaylist` bundles clear + switch + select, so its callers can't forget a step.
- **An older build reads an unknown `ui.active_view` unvalidated and shows an empty pane.** That can't be fixed after the fact. `loadUiState` now falls back to Library, so builds from this one on survive the next new view.
- **CDP key events never reach main's `before-input-event`**, so Ctrl+Tab can't be driven by `Input.dispatchKeyEvent` (tried as `rawKeyDown` and `keyDown`). Test the ring through the tab order, which is built from the same `ringPanels`, and check the key by hand. Any "it stayed open" check needs proof that the view really changed first, or it passes with nothing moved.
- **Run Electron on a scratch `--user-data-dir` in any harness that writes localStorage.** The scratch `LOCALAPPDATA` covers the daemon, but renderer storage lives under `%APPDATA%\Kamp`. The Electron harness (`python -m scripts.harness electron`, KAMP-817) refuses to drive anything until Chromium has created `Local Storage` in the scratch directory; it replaced `verify_playlists_view.ps1`.
- **Never cut a harness's output with `Select-Object -First N`.** Stopping the pipeline early skips the wrapper's `finally`, so the scratch daemon and Electron keep holding 47483 and 9222.
- **The pre-commit hook calls `.venv`'s python directly, not `poetry run`.** `poetry.exe` is a pip launcher stub, unsigned, and Smart App Control blocks it the way it blocked `black.exe`/`mypy.exe` (KAMP-786). `poetry.toml` pins the venv in-project, so this is the env poetry would pick anyway.

## Removing from the wishlist — KAMP-811
- **A prompt opened from a context menu must live in the menu's owner, not the menu.** The menu closes (unmounts) before the prompt appears, taking any state it held with it. `useWishlistRemove` is held by the card and the album page, and the menu only gets an `onRemove` callback.
- **react-refresh rejects a hook file that also defines a component** (`only-export-components`, an error, not a warning). Put the modal in `components/` and import it into the hook.
- **The Crate's write path was album-only and Bandcamp-host-only.** `_collect` hardcoded `item_type: "album"`, and `_is_fetchable` refuses a custom domain. A Wishlist-view row can be a single track (`'track'`) on a walked custom domain, so `unsave_remote` takes `item_type` and `url_allowed` (the relay's rule), the way `album_tracklist` takes its host policy.
- **Single-track queue endpoints didn't check availability**, only the album ones did. `_queueable_track` refuses an unavailable track with a 409, for all three.
- **A new item in a menu or a page breaks every harness check that lists the items exactly.** Update those checks in the same change, and count rows the new phase removes (`removed`) wherever a later phase expects a total.

## Sorting the wishlist — KAMP-819
- **Sort a view's own copy, not the Library's store fields.** The Library sorts on the server through `sortOrder`/`sortDir`. Reusing those fields for the wishlist would change the Library's sort too. The wishlist sorts its ~1,000 rows on the client (`sortWishlist`), and keeps its choice in validated localStorage, the way the Playlists grid does.
- **A null sorts last in both directions.** An undated or never-played record is unknown, not oldest or least. Ties break on `wishlistKey`, so cards don't shuffle between snapshots.
- **A CDP phase that changes a per-viewer setting must reset it.** The phases share one Electron user-data dir, so a sort saved by one phase reordered the next phase's "API order" check.

## Sharing the Library album page's look — KAMP-818
- **Extract the presentational pieces, not a variant of the whole page.** `TrackList` is about 1,000 stateful lines (tag editing, hero resize, art pan, MusicBrainz, collisions). The shared seam is `AlbumHero` (the hero and its overlay) and `AlbumPlayControls` (queue, next, play), both prop-driven. Every other piece is the `track-list-*` CSS classes. A `variant` threaded through `TrackList` would have put the Library page's editing logic at risk for the sake of a read-only page.
- **Keep the data hooks, and keep a harness class on the element that replaced it.** The breadcrumb's Wishlist link keeps the old back button's `wishlist-album__back` class, which the CDP driver clicks. A check on button order becomes a check on the set when the layout reorders them.
- **`scripts/kamp_harness_server.py` (the Wishlist CDP stand-in) has no local library album,** so the Library page's side of a shared-component refactor was covered by typecheck and the user's visual pass. Corrected in KAMP-844: the `ElectronRun` path (`scripts/harness`, a real daemon seeded with `build_library`) does have one, and `scripts/drive_mb_dialog.mjs` opens it in `TrackList`. Use that path for a Library-page check.

## Every view scrolls the same `.main-content` — KAMP-827
The Library and Wishlist both swap their grid for an album page, so the grid unmounts and its offset is lost. `useRetainedScroll(key)` (`hooks/useRetainedScroll.ts`) keeps one offset per view across that swap. App's `viewScrollRef` already covers tab switches; the hook covers only the swap.
- **Read and write the offset only while the grid's own pane is active** (`closest('.view-pane--active')`). Every pane stays mounted, and they all share one scroller. A grid that mounts or unmounts in the background (an album opened from another view, a bought wishlist page closing) would otherwise move the visible view or save its offset.
- **Native `loading="lazy"` needs no help after a restore.** The layout effect scrolls before paint, so the cards are on screen when the browser decides what to load.
- **`kamp_harness_server.py` has no local library album** (the KAMP-818 note), so the Library's side of the shared hook is covered by typecheck only. The `ElectronRun` path has one (KAMP-844).
- **Run a new `verify_wishlist_view.mjs` phase in the full driver, not just `--only`.** The phases share one scratch DB. KAMP-826's purchase phase bought `a:1000010`, which the remove phase right-clicks later. Run alone, every phase passed. Run in full, the remove phase failed and the grid count was off by one. Before picking a seeded row for a phase that buys or removes, grep the driver for its id.

## A per-track "where does this go" rule is a shared helper — KAMP-828
Now Playing's "Copy Bandcamp link" read only the library album's `album_url`, so a wishlist track (no album row, by design) had no menu at all. `bandcampLinkFor` (`shared/wishlistTrack.ts`) now answers the question for any track: the wishlist ref first (the release's `item_url` from the wishlist row), then the library album. It never falls back from a wishlist ref to a library album (KAMP-809).
- **Check the wishlist ref before the library album, not after.** Taking the library album first would copy a same-named library album's link for a wishlist track.
- **A context menu that renders nothing must not swallow the right-click.** Return before `preventDefault` when there is no target, as the handler already did.
- **Stub `navigator.clipboard.writeText` over CDP and read back what it was given.** That checks the copied value, not just that a menu item exists, and it never touches the real clipboard.

## Following an album the server renamed — KAMP-838, KAMP-884
Re-check can rename the open album: it strips "(Disc 1)" or joins an album artist. The store does the following (`applyRecheck`, `refreshOpenAlbum`, `loadTracks`); the rules are `renameFollow`, `renameStep` and `mayShowTracks` in `shared/recheck.ts`.
- **Record the rename before the request goes out.** The daemon renames, scans and sends `library.changed` before it answers Apply, so a reload can find the old name empty while the client still knows nothing. KAMP-838's effect, set from the answer, left an empty page in between.
- **"The new name is listed" does not mean the rename happened.** It may be an album the user has had all along. Move once the old name is gone, or once Apply has answered.
- **Swap the album and its tracks in one `set`.** `selectAlbum` first shows the new page with no tracks.
- **Check every tracks reply against the album that is open now.** Reloads overlap, and a late, empty answer about the old name would clear the renamed page.
- **A dialog about an album keeps the key it was opened with.** Given the page's live album, the Re-check dialog previewed again when the page moved and lost its result. Moving anywhere but the rename's target closes it.
- **There is no vitest.** `npm test` is `node --test` over `src/main` and `src/shared`. Put a component's decisions (grouping, button state, which album to follow) in `src/shared/<name>.ts` and test them there. The component keeps only rendering and fetches.
- **Scope a "do it once the data arrives" step with the key it started from** (`{ from, to }`), and act only while the open album is still `from`. `react-hooks/set-state-in-effect` is a lint error, so clearing state in an effect is not an option.

## Shared MusicBrainz comparison pieces — KAMP-843
`FieldDiffRow`, `SegmentedChoice`, `ReasonChip` and `CandidateNav` (components/) are prop-driven: no store, no fetches, no selection state. Their rules live in `assets/mb-compare.css`; the pure logic is `shared/mbCompare.ts`. Bulk choice (KAMP-844) and Needs Review (KAMP-846) build on them.
- **`MusicBrainzModal` keeps the state machine** (hydration cache, `prevMbid`/`trackDefaultsFor` render-time setState, Apply payload). The error, loading and unmatched rows stay in it because they do not fit `FieldDiffRow`. Do not turn the render-time updates into effects (`react-hooks/set-state-in-effect`).
- **`AlbumArtModal` still depends on `musicbrainz-modal.css`**: `mb-modal__header`, `__body`, `__footer`, `__btn*`, `__title` and `__close-btn`. Grep a class before moving or deleting its rule.
- **Contrast is guarded by `shared/contrast.test.ts`.** `error`, `mbWarning` and `mbSafe` are per-palette tokens in `theme.ts` (the `variables.css` values are first-paint fallback only). The test hard-fails `text`, those three and the chip pair below 4.5:1 on `--surface`, with a positive control so the sweep cannot pass vacuously. `KNOWN_FAILURES` lists pre-existing `textDim` and `textOnAccent` failures; it may only shrink, and fails when an entry starts passing. A new reason-chip-like pill must use a text colour that passes, not `--text-dim`.
- **The sweep takes a `modes` list, `['dark']` today.** Every palette is dark. A light palette adds a mode and a token set.
- **A render-diff proves less than it looks.** `renderToStaticMarkup` of old inline markup against the new component (esbuild bundle, run in a scratchpad) shows the presentational markup is unchanged apart from the added a11y attributes. It runs no effects and no state, so hydration and selection behaviour are covered by typecheck, the unchanged state code and a visual pass. Give it a positive control (perturb a class, expect a diff).
- **A button's `aria-label` must contain its visible text** (WCAG 2.5.3): "MB: use MusicBrainz value", not "Use MusicBrainz value".
- **A control inside an `overflow: hidden` container goes in the INSET ring block** of the `:focus-visible` allowlist in `layout.css` (`.mb-toggle__btn`).

## Bulk choice, diffs-only and More fields in the MusicBrainz dialog — KAMP-844
The dialog's decisions are pure functions in `shared/mbDialogState.ts` (rows, counts, `bulkState`, `applyAll`, filters, keymap, focus trap); the modal renders them and keeps KAMP-843's state machine.
- **A dialog that holds focus must stop EVERY key at its document listener, not just the keys it handles.** App's shortcuts are window listeners below it. Left/Right skipped tracks under the dialog, and Space toggled playback; worse, App's `preventDefault` on Space stopped the focused button activating at all. `preventDefault` only for the keys the dialog acts on, so Space and Enter still activate a focused button. Prove it with a window `keydown` spy plus a document capture spy (which shows the keys were delivered), and a mutant that removes the stop.
- **Hydration replaces the track choices, so a bulk choice made before it is half lost** and the header reads Mixed. The bulk controls, A/L and Apply wait for the release; the count says "Loading…".
- **A row whose MusicBrainz value is empty is not applicable:** not counted, not bulk-set, no toggle, default local. Apply would write `''` for a track title. Compare album rows against the hydrated release (what Apply writes), not the shallow candidate.
- **Compare an album field across every local track.** Reading only the first hid a split album; a split reads "differs across tracks" with a per-track breakdown, and counts as differing even where MB agrees with most tracks.
- **A read-only row must not announce a choice.** `FieldDiffRow`'s optional props (`differs`, `description`, `loud`, `flag`, `children`, `rowId`) render nothing when unset; a raw render-diff of KAMP-843's cases against the old component (22 cases) showed zero bytes changed.
- **Return focus to a ref the caller passes (`returnFocusTo`), not only to the opener read at mount.** The pill is disabled while searching, so focus may have left it before the dialog opens.
- **Derive "expanded" (`override ?? differs > 0`), don't store it:** the data arrives with hydration, after the candidate-change reset ran.
- **Stub an external service in the Electron harness with CDP `Fetch`**, not a product change (`scripts/harness/README.md`, KAMP-844 example): CORS headers on every fulfilled response, answer a paused `OPTIONS`, listen on `app.ws` yourself, answer every paused request. Holding one request lets a driver check a loading state.
- **For a mutant control, start each bulk check from a state set by per-row clicks,** or a failed check changes what the next one sees and the expected-failure list becomes order-dependent. Put a key-leak check last: a leaked `?` opens an overlay that swallows keys.
- **`harness-electron.yml` is non-required and runs only the KAMP-795 smoke (KAMP-897).** `kamp_ui/**` changes trigger it, but it does not run the dialog driver: dispatch it with `-f harness=kamp844_mb_dialog`.

## The Needs Review view — KAMP-846
`shared/reviewView.ts` holds what the view shows (order, selection, detail rows), `shared/reviewEntry.ts` what each reply may change. The components render, the store sends.
- **Reading a review can change it.** `GET /reviews/{id}` revalidates and may mark it stale, which fires `library.changed`, which reloads the list. So nothing loads while the pane is hidden (every pane stays mounted: take an `active` prop), and a removed row hands the selection to a neighbour once, never back.
- **A refresh is a GET, and a GET answers with the default release.** It would silently undo the user's pick. `refreshPlan` picks again when the release is stored; one that had to be fetched is kept while the tracks are unchanged, because a background refresh must never ask MusicBrainz (KAMP-808).
- **Guard replies by sequence number, not by "is it still selected".** A pick and a refresh of the same album can overtake each other.
- **A 503's `item` is not the item.** It has no release and no differences, so it may update only the MusicBrainz state and the reasons.
- **Collapse a field into one row only when every track shares the change.** Otherwise name the track or say "3 of 12 tracks"; one wrong year read as the whole album's.
- **Scope Up/Down to the listbox** and leave the detail pane its arrows for scrolling. J/K work anywhere in the view. `preventDefault` only: a `stopPropagation` in the view would take Space and Left/Right from the transport.
- **When the focused row is removed, focus falls to `<body>` and J is dead.** A layout effect moves it to the row that took over, but only if focus is adrift; it never takes focus from something the user moved to.
- **A narrow window is a container query plus `data-detail-open`,** so the side panels count too. The drawer is `display`, not an animation.
- **Adding a tab after Library changed the KAMP-795 layout check.** Its LEGACY name and expected strip list the tabs in between; update both with the next view.

## Acting on Needs Review — KAMP-847
`shared/reviewActions.ts` holds the rules (what a key does, when Accept is off, what a reply means, the undo stack, the words), `shared/reviewSession.ts` the state and every sequence (queue, accept, undo, batch). `createReviewSession({ get, set, api, isShowing, now, delay })` takes its requests and its clock as arguments, so `node --test` runs whole sequences with no store and no component.
- **Removing one auto-repeat guard is not enough to see it matter.** A held Enter acts twice: through the view's key handler, and natively, by pressing the focused button again. `keyAction` answers `'block'` (prevent the default, do nothing) for a repeated Enter anywhere in the view, and the dialog blocks held Enter and Space. The harness holds Enter in both places.
- **The confirm dialog is rendered by App, not by the view.** React events bubble through a portal to the React parent, so the view's own keys would run under the dialog.
- **Push the undo entry at the key press, not at the reply.** Ctrl+Z during a slow write would otherwise take back the action before it.
- **An accept that wrote nothing is taken back with `/reopen`, never `/undo`.** Undo would try to revert what the import wrote.
- **A row the user filed must not be reported as "changed".** The session remembers the ids it removed, with the newest list read that was out at the time; a read no newer than that may still list them.
- **Use `aria-disabled`, not `disabled`, for a button that goes off for a moment.** Accept is off while the next album loads, and a disabled button drops the focus of whoever pressed it.
- **One live region says everything.** Each toast being a `role="status"` as well read every message twice.
- **`useDialogKeys` is the one dialog key listener** (the KAMP-844 stop and the focus trap). `UndoToast` is the one Undo toast. Use both rather than copying the MusicBrainz dialog or the album page.
- **App's Space shortcut calls `preventDefault`, so Space never presses a focused button in a view** (older than this ticket; Enter does).

## What the Re-check dialog says — KAMP-884
Every sentence comes from `shared/recheck.ts` (`outcomeBanner`, `changeLine`, `releaseLine`, `overwriteLine`, `resultSummary`), so `node --test` covers the wording against the plan.
- **Promise only what the daemon will do.** `creates_review` says the outcome asks for a review; `review_dismissed` says the user dismissed this album and it stays so. With the first alone, the dialog promised a Needs Review entry that never came.
- **Apply is on with nothing to write when it records a review** (`applyAllowed`). A "no match" hold is exactly that.
- **"Not sure enough" is false of an album MusicBrainz never answered about.** The hold's words branch on its reason.
- **An error's `detail` is a string or `{ code, message }`.** `errorMessage` reads both; reading only the string hid every coded refusal.
- **`MusicBrainzWait` is the one "MusicBrainz is down" banner**, for this dialog and Needs Review. Its countdown stays out of the live region, or a screen reader reads every second.

## The advanced edit grid — KAMP-849
`shared/advancedEdit.ts` holds the rules (staging, undo, Set for all, auto-number, validation, what a save's reply means, the grid's keys), `shared/advancedSession.ts` the open, save, reload and leave sequences, `shared/mbApply.ts` the MusicBrainz dialog's Apply. The last two take their requests as arguments, so `node --test` can fail any of them.
- **A batch edit needs the version each file had when its row was read** (`?versions=true`). A background reload must not hand a pending row the new version: the user would overwrite a change they never saw. The exceptions are changes Kamp made itself: a failed row takes the version in the save's reply, and a deferred write that has run, or a save whose answer never came, is marked with `release`.
- **`library.changed` arrives before the save's own answer.** A reload during a save keeps the edits that are out, or a failed row comes back blank.
- **Everything that leaves the grid goes through `advanced.guard(fn)`,** and several calls can wait on one question: the breadcrumb clears the album and the artist in two. Changing tab is not leaving, because the pane stays mounted.
- **The grid's keys are a pure function with a "this key is mine" answer.** App's window shortcuts see whatever is not stopped (Space plays, arrows seek), and a cell holding half-typed text must keep the browser's own undo.
- **A sticky header or column needs `scroll-padding`,** or a cell focused with Tab stops underneath it.
- **One matcher for the MusicBrainz dialog, `pairTracks`, keyed by track id.** Keys made of disc and number collide on an unnumbered album, and they change under an edit. A number that the pairing itself went by can never differ, so unnumbered tracks are paired by exact, unique title; without that, a track-number row could never appear.
- **One bad field fails the whole row of a batch, its title too.** Apply leaves out a number past the file's total and names it in the toast.
- **A rescan announces nothing when only a file's mtime changed.** A harness that needs the page to reread has to make a change that sends `library.changed`, and prove the reread happened before it saves.
- **A value shown from the library may not be in the file.** A file with no disc tag shows disc 1, but the server judges the raw tag, and retyping "1" stages nothing. An edited total is sent with its number (KAMP-851).
- **Every column is one row of a table** (key, heading, group, kind). Staging, validation, Set for all, the keys and the payload read it, so a new tag field is one line plus its server name.
- **Anything that can be hidden must not hide a problem.** A column group's toggle counts its pending edits, and an error in a hidden column is said in the row heading.
- **Save a view choice before setting it in state,** with both the read and the write in `try`. A failing write must cost only the memory of it.

## The sitting's count and receipt — KAMP-852
`shared/reviewSitting.ts` derives the header count and the cleared line from the session; the session stores only `sorted` (review id to `fixed`/`kept`), so retries, batches and undo can't count twice.
- **Record a filing in the same `set` that removes the row,** and show nothing while a write is out for a row the list has already lost (`library.changed` can beat the reply), or "Nothing to review" flashes before the receipt. The session test keeps every `set` and checks each one.
- **`isShowing()` (`activeView`) is still true while search, an extension panel or the editor covers the view.** For "is the user looking", use the view's `active` prop: `visitReviews`/`leaveReviews`.
- **A hidden pane keeps its old list.** Anything that claims the list's state waits for the first read after the return (`away`).
- **One live region means a later message replaces an earlier one.** `say` carries the receipt along, whichever of the toast and the view's effect runs first.
- **To play something once per event under StrictMode, compare a counter with the last one seen** (`settleFor`); a "first run" boolean ref is spent by the double mount.
- **The pre-commit hook typechecks, so a red commit needs type-only stubs** for the state and functions its tests name.

## Sandboxed iframes (community extensions)

- **srcdoc iframes inherit the parent document's CSP** — even if the srcdoc has its own `<meta http-equiv=Content-Security-Policy>`, the parent's CSP overrides script-src. To allow an inline script, hash-whitelist it in the parent CSP (`'sha256-...'` in `src/renderer/index.html`). Recompute the hash every time the shim changes: `node -e "const s='...';console.log('sha256-'+require('crypto').createHash('sha256').update(s,'utf8').digest('base64'))"`.
- **Any change to `SANDBOX_SHIM` in `SandboxedExtensionLoader.tsx` requires updating the sha256 hash in `src/renderer/index.html`** — including seemingly unrelated changes like port numbers embedded in the shim string. A stale hash causes the shim to be silently blocked: extensions install but panels never appear.
- **Sandboxed iframes without allow-same-origin reload on DOM move** — Chromium treats them as cross-origin and navigates on reparent. The holding-area/move strategy doesn't work. Create a fresh iframe on each panel mount instead.
- **Race condition: send init and mount in the same onLoad callback** — `kamp:init` triggers an async `import()`; `kamp:panel-mount` arrives before the import resolves, so `r[panelId]` is empty and mount silently no-ops. Fix: buffer the pending mount id and fire it inside `panels.register()` if it arrived early.
- **iframe CSP needs explicit img-src** — `default-src 'none'` blocks image loads from the kamp server. Add `img-src http://127.0.0.1:47483` to the srcdoc CSP.

## The extension iframe shares the renderer's session — never let it inherit the token (KAMP-744)

The `onBeforeSendHeaders` X-Kamp-Token injector (`kamp_ui/src/main/index.ts`) used to add the token to *every* request to `127.0.0.1:47483` from *any* frame in `session.defaultSession`. The community-extension iframe lives in that session, so third-party code was silently authenticated against the whole API: it could read the raw Bandcamp cookie jar from `/session-cookies`, open the WebSocket, post forged `/bandcamp/fetch-result` bodies, or disconnect Bandcamp. No Kamp code path leaked anything; the exposure was pure *reachability*, which is why it went unnoticed.

- **The injector is an allowlist, decided by `shouldInjectKampToken` in `kampTokenScope.ts`.** The token goes to the main window's main frame (matched by `webContentsId` + the frame's `processId`/`routingId`), and to `image` requests whose pathname is *exactly* `/api/v1/album-art` from any frame (the extension SDK's `getAlbumArtUrl`). Everything else — subframes, other webContents, a `null` frame — gets nothing and is 401'd. Do not widen the URL filter, add `startsWith`/`includes` path matching, or bypass the predicate. Its unit tests run with `npm test` (`node --test`, native type stripping, so the module must stay type-only imports).
- **Fail-closed on a null frame is safe because every fetch carries its own header** (main-process `net.fetch`, preload, renderer `client.ts`). Only `<img>` art and the two WebSockets depend on injection. If either regresses in the main window, fix the frame lookup — don't relax the predicate.
- **Origin/Referer cannot tell the iframe from the main window.** The packaged renderer loads from `file://` and sends `Origin: null`, exactly like the sandboxed srcdoc iframe, which also inherits the parent's URL as referrer.
- **"Any top-level frame" is the wrong rule too** — a future `allow-popups` on the iframe sandbox would open top-level windows in the same session. Trust specific webContents, not frame position.
- **Credential-returning endpoints require `X-Kamp-Main-Token`** (`.main-token` in the state dir, written 0600 by `write_secret_file`). Only the main process reads it (`mainAuthHeaders()`); never inject it or expose it through the preload. Any new endpoint that returns a secret gets the same check — reuse `_main_token_ok` in `server.py`, and fail closed when `main_token` is unset. As of KAMP-744 `/api/v1/bandcamp/session-cookies` is the only such endpoint.
- **CSP3 `connect-src http://host:port` also matches `ws://host:port`.** The srcdoc CSP now has no `connect-src` at all (extensions use the postMessage SDK only); don't add it back.

## A wall-clock watchdog fires on every wake from sleep — KAMP-786

"A JavaScript error occurred: write EOF at WriteWrap.onWriteComplete" appeared after the machine slept. The Windows now-playing helper's heartbeat watchdog compared `SystemTime` against the last ping. `thread::sleep` doesn't count suspend time, but the wall clock jumps forward by the whole sleep, so the first 5 s tick after every wake saw ">90 s silent" and exited. Electron's next ping then wrote into the dead pipe.
- **Any timeout measured against the wall clock fires after sleep.** Use a clock that excludes suspend: `QueryUnbiasedInterruptTime` on Windows. Don't use a "large gap means we slept" heuristic, which also fires on NTP or manual clock changes.
- **Every `'error'` emitter on a ChildProcess needs a listener: the process and each stdio pipe.** `stdin.writable` stays true until a write actually fails, and the failure arrives asynchronously, so no writability check can close the race. Node throws an unhandled `'error'`, and Electron shows it as a modal dialog. A spawn failure emits `'error'` and never `'exit'`. `guardHelperProcess` (`src/main/helperPipe.ts`) is the pattern. Listeners close over the local `child`, not the module global, because quit nulls the global before the final write's error arrives.
- **`createWriteStream` open failures are asynchronous too.** A `try/catch` misses them, and `pipe()` doesn't forward a destination's errors.
- **Test a stream error with a fake, not a real child.** A `Writable` whose `_write` calls back with `{code:'EOF'}` is deterministic on every platform. Real pipe teardown is racy on Windows, and the error is EOF on Windows but EPIPE on POSIX. The positive control is synchronous: `assert.throws(() => stream.emit('error', err))` with no listener.
- **Killing the helper doesn't reproduce the dialog on the old build.** `'exit'` usually arrives before the next ping, so test 1 passing proves no regression, not the fix. The fake closed pipe is the real reproduction.
- **A packaged Kamp launched from the VS Code terminal runs as plain Node.** The extension host exports `ELECTRON_RUN_AS_NODE=1`, so `kamp.exe` exits at once with code 9 and writes no log. Clear `ELECTRON_*`/`VSCODE_*` before `Start-Process`. Unpack the installer with 7-Zip instead of running it, so the test build doesn't re-register over the real install.
- **The pre-commit hook calls tools through `python -m`.** Pip writes an unsigned launcher `.exe` for every console script (`black.exe`, `mypy.exe`), so Smart App Control blocks them even when `python.exe` is signed. Reinstalling Python doesn't fix that.

## Verifying packaged Windows behavior without a clean machine

Windows Sandbox is the ideal clean-Windows sim but requires Win11 Pro/Enterprise/Education — **not available on Win11 Home**. On Home, the cheapest realistic substitute for testing `process.resourcesPath`-style code paths is to strip Node (or whatever bundled binary is being tested) from `$env:PATH` in the shell you launch the app from, then run the installed `.exe` from that same shell:

```powershell
$env:PATH = ($env:PATH -split ';' | Where-Object { $_ -notmatch 'nodejs|npm' }) -join ';'
Get-Command npm  # must error before launching
& "$env:LOCALAPPDATA\Programs\Kamp\Kamp.exe"
```

This forces the bundled-path branch because the system fallback is unreachable. Equivalent to a clean machine for the code under test; differs only in environmental cruft (registry/user keys) that doesn't reach `execFile`. Pair with the CI-built artifact from `workflow_dispatch` on `build-app.yml` if local Electron builds fail.

## Windows SMTC (System Media Transport Controls)

Lessons from KAMP-56 (Rust helper that owns SMTC so media keys route to Kamp and the Action Center Now Playing widget shows the current track):

- **`GetForWindow` rejects `HWND_MESSAGE`.** `ISystemMediaTransportControlsInterop::GetForWindow` returns `HRESULT 0x80070057` (`E_INVALIDARG`) when handed a message-only window — Microsoft's docs say "pass the HWND of your application's main window," and that's literal. Use a real top-level window (parent `None`); it can be invisible without ever calling `ShowWindow`. Style combo for an out-of-the-way utility window: `WS_POPUP` (no border / title bar) + `WS_EX_TOOLWINDOW` (excluded from Alt+Tab and taskbar) + `WS_EX_NOACTIVATE` (never steals focus).
- **AUMID is per-process, not inherited.** Subprocesses do *not* inherit the parent's `AppUserModelID`. Without an AUMID, SMTC's Now Playing widget shows "unknown app" instead of the bundled name + icon. Every helper that touches Shell-integrated APIs (SMTC, jump lists, toast notifications) must call `SetCurrentProcessExplicitAppUserModelID(L"<appid>")` early — before any WinRT init — with the same value as `electron-builder.yml`'s `appId` and Electron main's `setAppUserModelId(...)`. The NSIS installer's Start menu shortcut registers that AUMID with the Shell, which is what makes the lookup resolve.
- **SMTC cannot be smoke-tested in CI.** GitHub Actions `windows-latest` runners execute in non-interactive Session 0, which has no Shell. `GetForWindow` returns `E_INVALIDARG` even on a well-formed binary, indistinguishable from a real bug. Don't try to wire a spawn-and-exit smoke test into `build-native.ps1` — rely on the bundle-layout pre-flight to confirm the artifact exists, and verify end-to-end on a real desktop session.
- **Packaged Electron has no visible stderr — capture it.** A packaged installer doesn't ship a console, so the helper's `eprintln!`/`console.error` lines vanish unless the user relaunches from PowerShell (`& "$env:LOCALAPPDATA\Programs\Kamp\Kamp.exe"`). For any subprocess helper, spawn with `stdio: ['pipe','pipe','pipe']` and tee `child.stderr` via `createWriteStream` to a per-launch log at `%LOCALAPPDATA%\kamp\<name>.log` (truncate-on-spawn so the file always reflects the most recent run). Pair with stage markers in the helper itself (`eprintln!("[helper] init: GetForWindow")`) so a stray HRESULT lands on a known phase rather than a bare "parameter is incorrect."

## CSS height animations in Electron

`grid-template-rows: 0fr → 1fr`, `max-height`, JS-measured `scrollHeight`, and `scaleY` + `max-height` combos all produce inconsistent or jerky results in the Electron renderer. Do not attempt to animate `height` or `max-height` for show/hide transitions. Use `display: none` / `display: block` (instant toggle) instead. If a smooth reveal is ever required, reach for a JS animation library (e.g. Framer Motion) rather than CSS property animation.

## Key order in the renderer: React root, then document, then window — KAMP-791
A view's keys and a menu's keys run in a fixed order: the view container's React `onKeyDown` (React listens at the root, below document), then `document` listeners (ContextMenu, every modal), then `window` listeners (CrateView/DownloadsView Escape, App's shortcuts). Window capture listeners (App's focus-modality tracking) run before all of them.
- **A portalled menu does not take focus, so the view's own key handler still runs under it.** The Crate's Space/`,`/`.`/C/W acted on the focused record while a menu for another record was open. Guard the container handler on the menu's state.
- **That guard must let Escape through.** Stopping Escape in the React handler means ContextMenu's document listener never sees it, and the menu can't be closed.
- `ContextMenu` stops Escape's propagation, so window-level "Escape leaves the view" handlers don't also fire. Modals are document listeners too, so this does not protect a menu opened inside a dialog.
- **Every renderer URL to `shell.openExternal` goes through `openExternalWebPage` in main** (`externalUrl.ts`: http/https only, no host allowlist because of custom artist domains). Both the `shell:open-external` IPC and `setWindowOpenHandler` use it; a new call site must too.
- `prettier --write src/main/index.ts` reflows KAMP-638's `onHeadersReceived` block. Check `git diff` after formatting and revert unrelated hunks.

## HTML5 drag and Escape-cancel in Electron (KAMP-456)

**Never attempt to cancel an HTML5 drag ghost via JavaScript.** The OS drag session (AppKit on macOS, OLE on Windows) owns the ghost. Nothing in JS can terminate it early — not synthetic `MouseEvent('mouseup')`, not synthetic `DragEvent('dragend')`, not `sendInputEvent({type:'mouseUp'})`, not `sendInputEvent({type:'keyDown', keyCode:'Escape'})`. The ~1s delay on Escape is OS drag session teardown time, not JS latency.

Four approaches were tried on KAMP-456; all failed. The correct fix (KAMP-458) is replacing HTML5 drag with pointer-events drag (`onPointerDown` + `document pointermove/pointerup`) for any drag that needs Escape-cancel. Pointer-events drag has no OS modal session — the ghost is a DOM element, keyboard events fire normally, Escape cancels immediately. Keep HTML5 drag only for cross-component drops where `dataTransfer` is essential and Escape-cancel is not required.

## UI config refresh after config-changing events
The server does NOT push config changes over WebSocket. After any event that changes server-side config (Bandcamp login, library path set, etc.), the UI store must explicitly call `loadConfig()` to pick up the new state. Without this, fields like `bandcamp.connected` stay stale from the initial mount, hiding UI elements that depend on them (e.g. the sync button).
