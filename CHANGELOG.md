# Changelog

All notable changes to kamp-daemon will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [1.30.0](https://github.com/eightyeighteyes/kamp/compare/v1.29.2...v1.30.0) (2027-01-02)


### Features

* **KAMP-76:** choose the MusicBrainz release by evidence ([#946](https://github.com/eightyeighteyes/kamp/issues/946)) ([db53ee1](https://github.com/eightyeighteyes/kamp/commit/db53ee1c12a9d20af9e71085f375896d169f3f80))
* **KAMP-838:** re-check tags on albums already in the library ([#941](https://github.com/eightyeighteyes/kamp/issues/941)) ([594a4e2](https://github.com/eightyeighteyes/kamp/commit/594a4e2537b76922d604881457c4c3d3b7b011dc))
* **KAMP-839:** per-album evidence model: fix, fix-and-flag, or hold ([#948](https://github.com/eightyeighteyes/kamp/issues/948)) ([eb52b29](https://github.com/eightyeighteyes/kamp/commit/eb52b29afb56d301ee0a26fea1a29b3f26cbe10e))
* **KAMP-840:** record where each tag came from ([#947](https://github.com/eightyeighteyes/kamp/issues/947)) ([805fb43](https://github.com/eightyeighteyes/kamp/commit/805fb438debf97acd17c9013a9b4b2a02346321a))
* **KAMP-841:** store flagged albums by their tracks, not their names ([#949](https://github.com/eightyeighteyes/kamp/issues/949)) ([20c82dd](https://github.com/eightyeighteyes/kamp/commit/20c82ddaf7bf79ba341dd4bb9c552d3e9f925b88))
* **KAMP-844:** bulk choice, differences-only and more fields in the MusicBrainz dialog ([#954](https://github.com/eightyeighteyes/kamp/issues/954)) ([947d4d1](https://github.com/eightyeighteyes/kamp/commit/947d4d15532a659cb23cbb678d3f9f61340699dd))
* **KAMP-845:** Review API: list, accept, pick, dismiss, restore and undo flagged albums ([#973](https://github.com/eightyeighteyes/kamp/issues/973)) ([2aa0fe8](https://github.com/eightyeighteyes/kamp/commit/2aa0fe8d84c23c53896853ae89dfd7ff12c03516))
* **KAMP-846:** Needs Review view lists what the tagger could not decide, with reasons and differences ([#975](https://github.com/eightyeighteyes/kamp/issues/975)) ([54bf7b1](https://github.com/eightyeighteyes/kamp/commit/54bf7b1f0736e464174a562efcf371bcdb5431b7))
* **KAMP-847:** Accept, skip, dismiss and undo in Needs Review, with the keyboard doing most of the work ([#976](https://github.com/eightyeighteyes/kamp/issues/976)) ([a15a776](https://github.com/eightyeighteyes/kamp/commit/a15a7766b0c236835329ed89d1d5285cab1feee9))
* **KAMP-848:** batch tag write with per-row results ([#978](https://github.com/eightyeighteyes/kamp/issues/978)) ([2da3af4](https://github.com/eightyeighteyes/kamp/commit/2da3af4d16c966e70516d4f415481291a5d95df6))
* **KAMP-849:** advanced edit grid for track and disc numbers ([#979](https://github.com/eightyeighteyes/kamp/issues/979)) ([9dbe058](https://github.com/eightyeighteyes/kamp/commit/9dbe058c483da3ac7742ccf9a8e5b94acbde8be6))
* **KAMP-850:** store, read and write totals, original date, identifiers, compilation and sort fields ([#988](https://github.com/eightyeighteyes/kamp/issues/988)) ([8e5f9cd](https://github.com/eightyeighteyes/kamp/commit/8e5f9cddba6c0a274e9911bb755c6ced9a35ffe2))
* **KAMP-851:** edit every tag field in the advanced grid ([#989](https://github.com/eightyeighteyes/kamp/issues/989)) ([7e4f34f](https://github.com/eightyeighteyes/kamp/commit/7e4f34f0e0de811b8c7759310d9757136b7f4a36))
* **KAMP-852:** a receipt, a remaining count and an accept settle in Needs Review ([#980](https://github.com/eightyeighteyes/kamp/issues/980)) ([e925f6a](https://github.com/eightyeighteyes/kamp/commit/e925f6acb1b683ca07a69c0ce3a46c686aab7c7c))
* **KAMP-861:** one MusicBrainz broker, tier-2 ranking and a 404 skip ([#960](https://github.com/eightyeighteyes/kamp/issues/960)) ([df3e974](https://github.com/eightyeighteyes/kamp/commit/df3e9748e2d52b0d20b740345eec7481ffd68f77))
* **KAMP-862:** the import pipeline decides by evidence: fix, flag or hold ([#967](https://github.com/eightyeighteyes/kamp/issues/967)) ([ebf8fee](https://github.com/eightyeighteyes/kamp/commit/ebf8feed37079bb13ce24ef5dcb5e8e07381b7ec))
* **KAMP-863:** Re-check decides by evidence: MusicBrainz via a spawn worker, outcome and reasons in the preview ([#974](https://github.com/eightyeighteyes/kamp/issues/974)) ([8f3e9ce](https://github.com/eightyeighteyes/kamp/commit/8f3e9cecc23b4054a0d7599820701b12e37ab6f5))
* **KAMP-867:** Lazerface animated laser-portrait Now Playing background ([#968](https://github.com/eightyeighteyes/kamp/issues/968)) ([a869011](https://github.com/eightyeighteyes/kamp/commit/a8690110a636ca6be9b7a06332a92d8f73796fe5))
* **KAMP-884:** Re-check modal shows outcome, reasons, user-edit markers and MusicBrainz status ([#977](https://github.com/eightyeighteyes/kamp/issues/977)) ([b75603b](https://github.com/eightyeighteyes/kamp/commit/b75603b8165c02443f420b61bddc75edf66c977f))
* **KAMP-892:** log each MusicBrainz 503 with the server's reason ([#981](https://github.com/eightyeighteyes/kamp/issues/981)) ([9edbfcf](https://github.com/eightyeighteyes/kamp/commit/9edbfcf5f07f91cd79dc8a0bc56a8a9c71628dc7))


### Bug Fixes

* **KAMP-789:** tag writers never create files; upsert_many takes the write lock first ([#934](https://github.com/eightyeighteyes/kamp/issues/934)) ([b10af85](https://github.com/eightyeighteyes/kamp/commit/b10af85e22a37bb73fcf06ac75b128129950ccd7))
* **KAMP-798:** do not index a blank track when a tag read fails ([#933](https://github.com/eightyeighteyes/kamp/issues/933)) ([45d9e25](https://github.com/eightyeighteyes/kamp/commit/45d9e2578c0245f310f8126642b72f7dc35c2586))
* **KAMP-836:** repair album tags locally on import, before MusicBrainz ([#937](https://github.com/eightyeighteyes/kamp/issues/937)) ([3c77b78](https://github.com/eightyeighteyes/kamp/commit/3c77b789d78dabd293c78662aa8f26cf750fc317))
* **KAMP-837:** keep disc numbers, per-disc totals and original date through the live pipeline ([#939](https://github.com/eightyeighteyes/kamp/issues/939)) ([dfbdc00](https://github.com/eightyeighteyes/kamp/commit/dfbdc00a7bdfaccfe2abcc774cd4f27ff0b285db))
* **KAMP-838:** let Re-check previews run side by side ([#943](https://github.com/eightyeighteyes/kamp/issues/943)) ([e3bfa95](https://github.com/eightyeighteyes/kamp/commit/e3bfa95b7b4eb6f6a03e23b01927e9588cfa8f4a))
* **KAMP-838:** remove the empty album a tag merge leaves behind ([#940](https://github.com/eightyeighteyes/kamp/issues/940)) ([9b8b274](https://github.com/eightyeighteyes/kamp/commit/9b8b274807e52cae5f7e01d4fdb8f701ff489561))
* **KAMP-860:** read and write the MP3 recording MBID through one UFID helper ([#959](https://github.com/eightyeighteyes/kamp/issues/959)) ([7d83486](https://github.com/eightyeighteyes/kamp/commit/7d834865f3240d85161080794458b77d8bb8150d))
* **KAMP-866:** write a track's artist only from its own MusicBrainz credit ([#961](https://github.com/eightyeighteyes/kamp/issues/961)) ([378fa3b](https://github.com/eightyeighteyes/kamp/commit/378fa3bff21f6fcd0467894acebcfc944f12c8e6))
* **KAMP-868:** a same-path re-import keeps user-edited artist, genre, label, date and recording id ([#962](https://github.com/eightyeighteyes/kamp/issues/962)) ([873da9e](https://github.com/eightyeighteyes/kamp/commit/873da9ede166189528c07ff82656fec094bd74eb))
* **KAMP-873:** rebuild tracks_with_stats atomically so concurrent opens can't fail ([#971](https://github.com/eightyeighteyes/kamp/issues/971)) ([6a8d35a](https://github.com/eightyeighteyes/kamp/commit/6a8d35a0336f00f8def9451dcd1872386feeb589))
* **KAMP-875:** accept BrokenPipeError in the broker hang-up test ([#965](https://github.com/eightyeighteyes/kamp/issues/965)) ([7786889](https://github.com/eightyeighteyes/kamp/commit/77868892e465ca73161451c96cc99fe1bb8e2c54))
* **KAMP-893:** time queued in the MusicBrainz broker is not a failed attempt ([#984](https://github.com/eightyeighteyes/kamp/issues/984)) ([2fb5629](https://github.com/eightyeighteyes/kamp/commit/2fb5629d61572411d30f0123a9c14f0c728e6ef0))
* **KAMP-896:** don't sleep out a pause that beats the syncer's wake clear ([#982](https://github.com/eightyeighteyes/kamp/issues/982)) ([5aff1cb](https://github.com/eightyeighteyes/kamp/commit/5aff1cb412f15e745e57a27e7fbaea742bdf1155))


### Performance Improvements

* **KAMP-894:** search MusicBrainz once per album, and per track only when needed ([#985](https://github.com/eightyeighteyes/kamp/issues/985)) ([d7df8bb](https://github.com/eightyeighteyes/kamp/commit/d7df8bb4c72234878f2c5bf11db5619fe3e8ca69))
* **KAMP-895:** retry a busy MusicBrainz sooner, within one budget ([#983](https://github.com/eightyeighteyes/kamp/issues/983)) ([9e05d82](https://github.com/eightyeighteyes/kamp/commit/9e05d8223ab0a543a912907acc190103424fd27d))


### Documentation

* **KAMP-803:** final sprint 1462 recap ([#945](https://github.com/eightyeighteyes/kamp/issues/945)) ([b4ff4e8](https://github.com/eightyeighteyes/kamp/commit/b4ff4e8b02758faa92699c288d2cd6ee0351e8b8))
* **KAMP-803:** keep sprint recaps in docs/sprints ([#944](https://github.com/eightyeighteyes/kamp/issues/944)) ([b09fb85](https://github.com/eightyeighteyes/kamp/commit/b09fb8502b0dfd68b55ca35f659a05e473493a64))
* **KAMP-803:** sprint 1463 recap ([#955](https://github.com/eightyeighteyes/kamp/issues/955)) ([dee29b7](https://github.com/eightyeighteyes/kamp/commit/dee29b76ec39dfa58963a100ee2e2e9982fdd087))
* **KAMP-829:** Windows CI is slow from SQLite fsync per test, not a few slow tests ([#931](https://github.com/eightyeighteyes/kamp/issues/931)) ([de6bcc7](https://github.com/eightyeighteyes/kamp/commit/de6bcc7fb6c74668725f3239f930ad6131c3b800))

## [1.29.2](https://github.com/eightyeighteyes/kamp/compare/v1.29.1...v1.29.2) (2026-12-13)


### Bug Fixes

* **KAMP-832:** sign mpv's bundled DLLs so Smart App Control lets mpv start ([#924](https://github.com/eightyeighteyes/kamp/issues/924)) ([c90aa4d](https://github.com/eightyeighteyes/kamp/commit/c90aa4d75acdc64d9e3c18aae2314f1f8595a2db))

## [1.29.1](https://github.com/eightyeighteyes/kamp/compare/v1.29.0...v1.29.1) (2026-12-13)


### Bug Fixes

* **KAMP-830:** bundle UCRT64 libcurl with the Windows mpv build ([#921](https://github.com/eightyeighteyes/kamp/issues/921)) ([df37584](https://github.com/eightyeighteyes/kamp/commit/df3758464c5f3177c5afa6d918a4966ebb128da8))

## [1.29.0](https://github.com/eightyeighteyes/kamp/compare/v1.28.0...v1.29.0) (2026-12-12)


### Features

* **KAMP-791:** open or copy a crate record's Bandcamp link from a right-click menu ([#895](https://github.com/eightyeighteyes/kamp/issues/895)) ([73da58f](https://github.com/eightyeighteyes/kamp/commit/73da58f9d63fa33694d4c4f89b51eb908d845e15))
* **KAMP-792:** show remaining queue time under the queue header ([#896](https://github.com/eightyeighteyes/kamp/issues/896)) ([cf9e9de](https://github.com/eightyeighteyes/kamp/commit/cf9e9debddf8ad033e006f7052d5dbd3f3440ca4))
* **KAMP-795:** make Playlists a top-level view ([#899](https://github.com/eightyeighteyes/kamp/issues/899)) ([aa64151](https://github.com/eightyeighteyes/kamp/commit/aa64151b91f16fb999dc62ee8f6fe89aca92cd12))
* **KAMP-806:** wishlist read API, refreshed after each Bandcamp sync ([#903](https://github.com/eightyeighteyes/kamp/issues/903)) ([f30a5a1](https://github.com/eightyeighteyes/kamp/commit/f30a5a13e3e5e1c76eed26715884791e2291df39))
* **KAMP-807:** Wishlist as a top-level view ([#904](https://github.com/eightyeighteyes/kamp/issues/904)) ([bc5f713](https://github.com/eightyeighteyes/kamp/commit/bc5f713a3a38a6c8531a2881f1c1c0216d7b9bba))
* **KAMP-808:** wishlist album page with track list and [Buy] ([#905](https://github.com/eightyeighteyes/kamp/issues/905)) ([0e1a4a4](https://github.com/eightyeighteyes/kamp/commit/0e1a4a40f74a80bc47e69958c5fcb26412bf9c83))
* **KAMP-809:** play wishlist albums through the main queue ([#906](https://github.com/eightyeighteyes/kamp/issues/906)) ([66a818b](https://github.com/eightyeighteyes/kamp/commit/66a818bd490318784475c2eb0e1a951bd8631baf))
* **KAMP-811:** remove an item from the wishlist in Kamp and on Bandcamp ([#908](https://github.com/eightyeighteyes/kamp/issues/908)) ([11ee57f](https://github.com/eightyeighteyes/kamp/commit/11ee57f29708493ee37fa6a3291567b3e30b4849))
* **KAMP-812:** hand a bought wishlist album to its purchase without forking ([#909](https://github.com/eightyeighteyes/kamp/issues/909)) ([777b543](https://github.com/eightyeighteyes/kamp/commit/777b543f5e074a1c6a943c78a2d2d77fabc7f00a))
* **KAMP-813:** relay wishlisted albums on custom artist domains ([#902](https://github.com/eightyeighteyes/kamp/issues/902)) ([ef4cc33](https://github.com/eightyeighteyes/kamp/commit/ef4cc33a00e2456c9e0d6bc6046ecf53dc4c3dc9))
* **KAMP-814:** respect Bandcamp streaming limits for wishlist plays ([#910](https://github.com/eightyeighteyes/kamp/issues/910)) ([9bfa1fd](https://github.com/eightyeighteyes/kamp/commit/9bfa1fdee79e751a97310f4e2fd49f06654ad699))
* **KAMP-818:** wishlist album page matches the Library album page ([#912](https://github.com/eightyeighteyes/kamp/issues/912)) ([3fb1edc](https://github.com/eightyeighteyes/kamp/commit/3fb1edcbf31c6ade9b6e2b925ecd1c1ca3b7a92d))
* **KAMP-819:** sort the Wishlist like the Library ([#911](https://github.com/eightyeighteyes/kamp/issues/911)) ([bfd2111](https://github.com/eightyeighteyes/kamp/commit/bfd2111e30a441f8c9782532f7b63319842be442))


### Bug Fixes

* **KAMP-518:** re-sort search results when sort direction is toggled ([#892](https://github.com/eightyeighteyes/kamp/issues/892)) ([4906fe4](https://github.com/eightyeighteyes/kamp/commit/4906fe4ea2d14965920319beab42bdd5a5bfc3ca))
* **KAMP-637:** give queued downloads a size estimate on Windows ([#893](https://github.com/eightyeighteyes/kamp/issues/893)) ([628e9fb](https://github.com/eightyeighteyes/kamp/commit/628e9fbd49316462ee9d69ffde5079cfff3bf776))
* **KAMP-638:** relay Bandcamp custom artist domains from the user's collection ([#894](https://github.com/eightyeighteyes/kamp/issues/894)) ([ca2c86e](https://github.com/eightyeighteyes/kamp/commit/ca2c86e7f0941aca8dc5428f879bda2b77bac29b))
* **KAMP-732:** don't scrobble or count a track that failed to load ([#890](https://github.com/eightyeighteyes/kamp/issues/890)) ([3b5ee1d](https://github.com/eightyeighteyes/kamp/commit/3b5ee1d3b3a26afdbe5cab12124032ae4fcc1b8b))
* **KAMP-786:** stop the now-playing helper's death from raising a write EOF dialog ([#887](https://github.com/eightyeighteyes/kamp/issues/887)) ([2933bfa](https://github.com/eightyeighteyes/kamp/commit/2933bfa0be6a79108e41afbe6a69d680bc4f7202))
* **KAMP-787:** sign now-playing-helper.exe so Smart App Control lets it run ([#883](https://github.com/eightyeighteyes/kamp/issues/883)) ([a486ac8](https://github.com/eightyeighteyes/kamp/commit/a486ac83af1ab9cdbe83b57bd92da8e36bf08df6))
* **KAMP-788:** survive a slow mpv start and fail with a readable error ([#886](https://github.com/eightyeighteyes/kamp/issues/886)) ([6207ab2](https://github.com/eightyeighteyes/kamp/commit/6207ab2163fe3d4b63b63285b48db53eba1b5484))
* **KAMP-790:** arm gapless lookahead for downloaded Bandcamp tracks ([#889](https://github.com/eightyeighteyes/kamp/issues/889)) ([e1326d0](https://github.com/eightyeighteyes/kamp/commit/e1326d0321f4560772f8ea65ef6f94a268fc4762))
* **KAMP-793:** Previous restarts the current track ([#897](https://github.com/eightyeighteyes/kamp/issues/897)) ([1a26797](https://github.com/eightyeighteyes/kamp/commit/1a26797c12d43ea7dab6e392967e31133c80827a))
* **KAMP-794:** keep the queue as history when it finishes ([#898](https://github.com/eightyeighteyes/kamp/issues/898)) ([97f283c](https://github.com/eightyeighteyes/kamp/commit/97f283cf9bb9d3d0726e13a65b4426cad3c16663))
* **KAMP-799:** prefetch the next playlist entry so streamed albums play gapless ([#891](https://github.com/eightyeighteyes/kamp/issues/891)) ([98b3677](https://github.com/eightyeighteyes/kamp/commit/98b3677a29c57e8ac99b0031bd183356e79535d8))
* **KAMP-810:** keep wishlist tracks out of owned-library surfaces ([#907](https://github.com/eightyeighteyes/kamp/issues/907)) ([aea8070](https://github.com/eightyeighteyes/kamp/commit/aea807098348add91cb3fb818fe23541bc60a16b))
* **KAMP-820:** repeat single stops at a wishlist track's streaming limit ([#913](https://github.com/eightyeighteyes/kamp/issues/913)) ([457e88e](https://github.com/eightyeighteyes/kamp/commit/457e88e1cb7ebda5ce26b2be06dc44faea95e194))
* **KAMP-821:** manual transport never starts a capped wishlist track ([#914](https://github.com/eightyeighteyes/kamp/issues/914)) ([4d91b73](https://github.com/eightyeighteyes/kamp/commit/4d91b7382c9ffa18cfb4f8978858792de8f9d2be))
* **KAMP-822:** the seek bar no longer freezes after a click and a key ([#915](https://github.com/eightyeighteyes/kamp/issues/915)) ([9284cb2](https://github.com/eightyeighteyes/kamp/commit/9284cb23de5f204395def211aa31b72be5d3e4b6))
* **KAMP-824:** line the wishlist page's loading and refusal text up with the title ([#916](https://github.com/eightyeighteyes/kamp/issues/916)) ([c851a54](https://github.com/eightyeighteyes/kamp/commit/c851a54aaf221c32fab561134e8dd680e8e16ec5))
* **KAMP-826:** a bought wishlist album on the queue goes to the owned album ([#917](https://github.com/eightyeighteyes/kamp/issues/917)) ([cdd945d](https://github.com/eightyeighteyes/kamp/commit/cdd945db19a33650dc8814d7af47fc02deb8a01d))
* **KAMP-827:** the wishlist grid keeps its scroll position after an album ([#918](https://github.com/eightyeighteyes/kamp/issues/918)) ([bcaa686](https://github.com/eightyeighteyes/kamp/commit/bcaa6863b647b471d53dfc33e1dbb11137a123d5))
* **KAMP-828:** Now Playing copies a wishlist track's Bandcamp link ([#919](https://github.com/eightyeighteyes/kamp/issues/919)) ([4266c00](https://github.com/eightyeighteyes/kamp/commit/4266c005f25991afc75c074dfe83a40ed5899478))


### Documentation

* **KAMP-804:** wishlist storage architecture spike ([#900](https://github.com/eightyeighteyes/kamp/issues/900)) ([9bed10a](https://github.com/eightyeighteyes/kamp/commit/9bed10acc0aac7dd015602616e223617969e8a98))
* **KAMP-805:** Bandcamp streaming limits spike ([#901](https://github.com/eightyeighteyes/kamp/issues/901)) ([1b4f385](https://github.com/eightyeighteyes/kamp/commit/1b4f3856de3f5d657527ea5cc596e55b19443617))

## [1.28.0](https://github.com/eightyeighteyes/kamp/compare/v1.27.0...v1.28.0) (2026-11-15)


### Features

* **KAMP-743:** diagnose why session writes fall back to plaintext ([eac8f4e](https://github.com/eightyeighteyes/kamp/commit/eac8f4edc29646e1dac132812bd26212b4a7635a))
* **KAMP-765:** Borealis, an aurora Now Playing background ([54f6d57](https://github.com/eightyeighteyes/kamp/commit/54f6d574305276d2758dbfc04a73cd154321f3f3))
* **KAMP-766:** pick the Now Playing animation from a registry ([3b5568e](https://github.com/eightyeighteyes/kamp/commit/3b5568e905d52feb94215582525a92473e015c05))
* **KAMP-767:** Sparks, a campfire-sparks Now Playing background ([d290c2f](https://github.com/eightyeighteyes/kamp/commit/d290c2f98cdd79221c53309e08f2033ef7ea14a7))
* **KAMP-768:** Wintermute, a snowfall Now Playing background ([ff23d15](https://github.com/eightyeighteyes/kamp/commit/ff23d150627c1b2b7a7c38a2c6e396d4e0aea464))
* **KAMP-769:** let the user hide the album art in Now Playing ([2cf05bd](https://github.com/eightyeighteyes/kamp/commit/2cf05bd45859b031dc3bf0e4baefe3eb435e4ae4))
* **KAMP-770:** one New Arrival Highlight picker, with off pinned first ([8f26d8b](https://github.com/eightyeighteyes/kamp/commit/8f26d8b8372a8812c149e0216ae982bd9ee4e84a))
* **KAMP-772:** Tannhäuser, condensation on a rainy-night window ([becb4e9](https://github.com/eightyeighteyes/kamp/commit/becb4e928aced910a8a7b9b9f80f18977528fdfc))
* **KAMP-773:** Castalia, sand settling into a resonant figure for each album ([a9701a3](https://github.com/eightyeighteyes/kamp/commit/a9701a39a94db027b08e275e7e5496a21114d653))
* **KAMP-774:** Halation, a film-grain Now Playing background ([f028e4f](https://github.com/eightyeighteyes/kamp/commit/f028e4f4208e7a0ec0df570f9c97c44f9afcaf73))
* **KAMP-775:** Chapel, a Now Playing background of slowly breathing color fields ([640c8a1](https://github.com/eightyeighteyes/kamp/commit/640c8a177bca8c632f6b38add669f16ea94e8fb3))
* **KAMP-781:** Chapel — texture, tension and stronger cursor response ([10fd636](https://github.com/eightyeighteyes/kamp/commit/10fd6368f3469407d0fe48f84a8b0eaea63e4118))
* **KAMP-782:** Bokeh depth of field — per-orb blur and rack focus onto the accents ([d8ea676](https://github.com/eightyeighteyes/kamp/commit/d8ea676c13bf2db5d3905bd0da7a4c67e6985972))


### Bug Fixes

* **KAMP-642:** default sync_collection_stream's apply_bandcamp_genres to off ([6f5ced4](https://github.com/eightyeighteyes/kamp/commit/6f5ced4e49840195f09d21bf72de54b56517f3df))
* **KAMP-744:** keep the Bandcamp cookie jar out of extension iframes' reach ([9032748](https://github.com/eightyeighteyes/kamp/commit/90327488781c50596fef0b49f1d1bd3424a24fd5))
* **KAMP-745:** move Bandcamp authentication to a dedicated session partition ([d5db336](https://github.com/eightyeighteyes/kamp/commit/d5db336008cee7c3dd17f31255673381012eb637))
* **KAMP-746:** persist only the Bandcamp cookies authentication needs ([fd4f61c](https://github.com/eightyeighteyes/kamp/commit/fd4f61c43f56073df984bc7c8c40d3f47862a0d3))
* **KAMP-747:** confine the Bandcamp login window's navigation ([86ce88c](https://github.com/eightyeighteyes/kamp/commit/86ce88c88f6ed9e786ad739378306e20888b9a95))
* **KAMP-748:** erase removed credentials from the DB files, not just the row ([3ba8a12](https://github.com/eightyeighteyes/kamp/commit/3ba8a12abdca3165d952666a8cb8b99e3c792c3b))
* **KAMP-749:** fall back to the Login Keychain when the helper cannot run ([f0d8aec](https://github.com/eightyeighteyes/kamp/commit/f0d8aec5cc71bcbd715c02a5833b3fee112b516a))
* **KAMP-750:** fail closed instead of storing credentials as plaintext ([49becae](https://github.com/eightyeighteyes/kamp/commit/49becaed73d884587f95536f558914e65fc9127f))
* **KAMP-753:** ship the keychain helper as a provisioned bundle so the Data Protection Keychain works ([5bdb8c4](https://github.com/eightyeighteyes/kamp/commit/5bdb8c4f8d605450ef42118b571bd251fe7e2894))
* **KAMP-755:** move plaintext credential rows into the keychain at startup ([d2a7675](https://github.com/eightyeighteyes/kamp/commit/d2a76750c9ec513bb1e1e9564073a784a2a85163))
* **KAMP-759:** keep the album's known release date on Bandcamp downloads ([d6f46ff](https://github.com/eightyeighteyes/kamp/commit/d6f46ff8d718f4c4583680088786aa10ca4a5c56))
* **KAMP-779:** keep the Bokeh background consistently populated ([0f310e1](https://github.com/eightyeighteyes/kamp/commit/0f310e1fbb285cd49dacc81d19512e678285586f))
* **KAMP-783:** Now Playing animation picker is lowercase and alphabetical, with off pinned first ([0d984b3](https://github.com/eightyeighteyes/kamp/commit/0d984b3ec8a1e1b7301f4730d7b4ea5d6cdbcd55))


### Performance Improvements

* **KAMP-777:** bake Bokeh's blur into sprites (66% -&gt; 8% GPU busy) ([0e9f477](https://github.com/eightyeighteyes/kamp/commit/0e9f4778564ff321f49963fe6978ed429922e1a5))


### Dependencies

* **KAMP-715:** upgrade Electron 41 -&gt; 45 ([545541a](https://github.com/eightyeighteyes/kamp/commit/545541a14d2d5af4c846727d91f53c363a628fca))
* **KAMP-761:** resolve Dependabot and npm audit alerts ([f02bbca](https://github.com/eightyeighteyes/kamp/commit/f02bbca17536f3afc8c71224e4d17e940fc70946))


### Documentation

* **KAMP-776:** WebGL Now Playing backgrounds spike findings ([4244aa6](https://github.com/eightyeighteyes/kamp/commit/4244aa6e83a36b31bc3e9b9c7ac18fac44fc2729))

## [1.27.0](https://github.com/eightyeighteyes/kamp/compare/v1.26.1...v1.27.0) (2026-10-24)


> Release-please generated only the KAMP-645, KAMP-646, KAMP-661 and KAMP-674 entries and the release chore. KAMP-784 backfilled the rest: their squash merges lacked a conventional-commit prefix, so release-please skipped them.

### ⚠ BREAKING CHANGES

* **KAMP-674:** remove 'pass' from the Crate ([#761](https://github.com/eightyeighteyes/kamp/issues/761))


### Features

* **KAMP-645:** discovery groundwork — schema v61, seed profile, provider ABC ([#744](https://github.com/eightyeighteyes/kamp/issues/744)) ([f97c81c](https://github.com/eightyeighteyes/kamp/commit/f97c81ce2f37f8fa52ddb3588882919433f137a6))
* **KAMP-646:** Bandcamp rate-limit governor + calibrated crate budget ([#746](https://github.com/eightyeighteyes/kamp/issues/746)) ([1b68335](https://github.com/eightyeighteyes/kamp/commit/1b68335728928e4fe14e8912f4a3f9583f4ab0a8))
* **KAMP-657:** keep the surplus, fill a thin crate from it ([#776](https://github.com/eightyeighteyes/kamp/issues/776)) ([ac24bb7](https://github.com/eightyeighteyes/kamp/commit/ac24bb722a744a3833b602c9632fb9b194f63196))
* **KAMP-658:** four more ways to dig ([#772](https://github.com/eightyeighteyes/kamp/issues/772)) ([fcda653](https://github.com/eightyeighteyes/kamp/commit/fcda65372e4f23f6a7bfea14473efd5dfe148dcf))
* **KAMP-661:** let the crate's reachable pool grow with use ([#764](https://github.com/eightyeighteyes/kamp/issues/764)) ([44b6caa](https://github.com/eightyeighteyes/kamp/commit/44b6caab1103be640f22dcf0421497b708014256))
* **KAMP-663:** end-of-crate ceremony — the closing beat, and a way out ([#778](https://github.com/eightyeighteyes/kamp/issues/778)) ([e327e4b](https://github.com/eightyeighteyes/kamp/commit/e327e4b0e573f22072254ebdc25519dd469485f5))
* **KAMP-664:** clerk note copy pass — variation, and claims the library can support ([#777](https://github.com/eightyeighteyes/kamp/issues/777)) ([b4ca36e](https://github.com/eightyeighteyes/kamp/commit/b4ca36e0602323eeabca47e0334ab2f7d1b68536))
* **KAMP-665:** spread a crate across seeds instead of leaning on one ([#765](https://github.com/eightyeighteyes/kamp/issues/765)) ([25fa610](https://github.com/eightyeighteyes/kamp/commit/25fa6108dad84acfceba18abb828b31afe4e22d6))
* **KAMP-674:** remove 'pass' from the Crate ([#761](https://github.com/eightyeighteyes/kamp/issues/761)) ([54dcb71](https://github.com/eightyeighteyes/kamp/commit/54dcb71f17a689cef1bbd8d1fa768b36c15589ca))
* **KAMP-675:** make the installer DMG read as putting a record on a turntable ([#809](https://github.com/eightyeighteyes/kamp/issues/809)) ([d142d80](https://github.com/eightyeighteyes/kamp/commit/d142d80f8b06895c9e3006512fd0cebd7c59848e))
* **KAMP-676:** restore the window's maximized and fullscreen state ([#801](https://github.com/eightyeighteyes/kamp/issues/801)) ([4b397cb](https://github.com/eightyeighteyes/kamp/commit/4b397cb59b218551c964d7d6a1dfec7e647a34f6))
* **KAMP-678:** always show the deck's transport, and keep the record on it ([#769](https://github.com/eightyeighteyes/kamp/issues/769)) ([e3366ef](https://github.com/eightyeighteyes/kamp/commit/e3366ef0efef81677acf94a73231d4ff3de496a1))
* **KAMP-679:** double-click, drag or Enter to put a record on the deck ([#770](https://github.com/eightyeighteyes/kamp/issues/770)) ([d443326](https://github.com/eightyeighteyes/kamp/commit/d443326cd8fd6076530f5467d9f928e0fac572c6))
* **KAMP-683:** fewer cards that only know your genre, more that name a record ([#779](https://github.com/eightyeighteyes/kamp/issues/779)) ([d4ad7b2](https://github.com/eightyeighteyes/kamp/commit/d4ad7b223650fdd12f6eb58bd5b8d5aff6b50037))
* **KAMP-689:** one record per artist, and one per seed ([#782](https://github.com/eightyeighteyes/kamp/issues/782)) ([054803b](https://github.com/eightyeighteyes/kamp/commit/054803b2ee0ce00fbe5ea7d0de03f64a0080d879))
* **KAMP-690:** give the thin criteria something to rotate through ([#783](https://github.com/eightyeighteyes/kamp/issues/783)) ([65d0571](https://github.com/eightyeighteyes/kamp/commit/65d0571ec7edc4b6848e12c60c26a1c100a38760))
* **KAMP-693:** a better transition state while digging the next crate ([#786](https://github.com/eightyeighteyes/kamp/issues/786)) ([5399b37](https://github.com/eightyeighteyes/kamp/commit/5399b37c5f684d590aecf3c7012d521a5fd86cb0))
* **KAMP-699:** drop the "that's the crate" line, always offer the way out ([#788](https://github.com/eightyeighteyes/kamp/issues/788)) ([60ba10d](https://github.com/eightyeighteyes/kamp/commit/60ba10dd1b720ced8916033c3d47f1253f1aa1b6))
* **KAMP-702:** take the divider card out of the bin ([#789](https://github.com/eightyeighteyes/kamp/issues/789)) ([6da420c](https://github.com/eightyeighteyes/kamp/commit/6da420c57e15115d1773b83a4d228121ff97d19b))
* **KAMP-716:** measure before guessing — per-process diagnostics sampling ([#794](https://github.com/eightyeighteyes/kamp/issues/794)) ([0de7325](https://github.com/eightyeighteyes/kamp/commit/0de73254a4f23b0bb2dd9fe32b6a2021f9540d1a))
* **KAMP-735:** let the record on the deck breathe instead of sitting at a flat fade ([#813](https://github.com/eightyeighteyes/kamp/issues/813)) ([240b3f4](https://github.com/eightyeighteyes/kamp/commit/240b3f4698086f48111139aae0e98109abb1bd79))


### Bug Fixes

* **KAMP-670:** don't hand someone a record they cannot hear ([#780](https://github.com/eightyeighteyes/kamp/issues/780)) ([8ef025a](https://github.com/eightyeighteyes/kamp/commit/8ef025a404c80b3041a670cb59145a5d6380356b))
* **KAMP-673:** a stale preview re-signs itself instead of going quiet ([#781](https://github.com/eightyeighteyes/kamp/issues/781)) ([622c8e5](https://github.com/eightyeighteyes/kamp/commit/622c8e5e675efca5cf12632a036ec23c33592468))
* **KAMP-682:** treat tralbum_id as the release identity so a re-purchase doesn't duplicate ([#802](https://github.com/eightyeighteyes/kamp/issues/802)) ([14bb280](https://github.com/eightyeighteyes/kamp/commit/14bb280770ee604504e6d7989822a73a0741a6f8))
* **KAMP-685:** no focus ring from the mouse, by construction rather than by blur ([#784](https://github.com/eightyeighteyes/kamp/issues/784)) ([50f93bf](https://github.com/eightyeighteyes/kamp/commit/50f93bf06589c763b00743c903c8e9e497811fe8))
* **KAMP-686:** seeking the deck moves playback but the bar reports the previous position ([#785](https://github.com/eightyeighteyes/kamp/issues/785)) ([7df8a73](https://github.com/eightyeighteyes/kamp/commit/7df8a73931f3f0cf50932b3fbac44555faba814f))
* **KAMP-717:** bound the WebSocket telemetry sink (hardening — not the leak) ([#798](https://github.com/eightyeighteyes/kamp/issues/798)) ([2779cb3](https://github.com/eightyeighteyes/kamp/commit/2779cb307fd663b27f848f850d1bd54662a205ed))
* **KAMP-718:** the demuxer cache is not what grows — plus the stall bug it exposed ([#796](https://github.com/eightyeighteyes/kamp/issues/796)) ([f7691a3](https://github.com/eightyeighteyes/kamp/commit/f7691a3b828abf11879947aa8fe4bc37fc24ec89))
* **KAMP-719:** measure the footprint macOS actually charges us, not ps rss ([#797](https://github.com/eightyeighteyes/kamp/issues/797)) ([91211ad](https://github.com/eightyeighteyes/kamp/commit/91211ad38585222d035e0815a4abb4b086c7e58b))
* **KAMP-720:** retire a thread's SQLite connection when the thread dies ([#799](https://github.com/eightyeighteyes/kamp/issues/799)) ([afb9247](https://github.com/eightyeighteyes/kamp/commit/afb924730c12106fa7d761cda0c2c4fa14aad8b8))
* **KAMP-726:** one thread owns Bandcamp sync, and reload() no longer restarts it ([#803](https://github.com/eightyeighteyes/kamp/issues/803)) ([da55d39](https://github.com/eightyeighteyes/kamp/commit/da55d39f1ce2806163ae973e0919c6ebefc748cd))
* **KAMP-728:** serialise Bandcamp sync so a manual press cannot stack on a running one ([#804](https://github.com/eightyeighteyes/kamp/issues/804)) ([31f6b8b](https://github.com/eightyeighteyes/kamp/commit/31f6b8b3329db03cc6bacf9f280ffe52453a00ca))
* **KAMP-729:** stop the stream sync running above Bandcamp's measured rate ceiling ([#805](https://github.com/eightyeighteyes/kamp/issues/805)) ([1437e1e](https://github.com/eightyeighteyes/kamp/commit/1437e1e96209da6156e6b39bba085e49eebbca3f))
* **KAMP-736:** pause the record you can hear, not the queue you cannot ([#814](https://github.com/eightyeighteyes/kamp/issues/814)) ([cba8c15](https://github.com/eightyeighteyes/kamp/commit/cba8c157ca76eeb50a77813f580d71c4318358bf))
* **KAMP-737:** mark_collection_synced must not assert columns it does not own ([#824](https://github.com/eightyeighteyes/kamp/issues/824)) ([77f0cd0](https://github.com/eightyeighteyes/kamp/commit/77f0cd00e841d073e29154ee5b766efa2d5c1c72))
* **KAMP-738:** show a private release kamp cannot index, instead of dropping it ([#825](https://github.com/eightyeighteyes/kamp/issues/825)) ([ff8dea9](https://github.com/eightyeighteyes/kamp/commit/ff8dea9c22dfe375baf7b1a8c070ea0ac2bd756d))


### Performance Improvements

* **KAMP-666:** persist the Bandcamp wishlist instead of re-walking it every launch ([#808](https://github.com/eightyeighteyes/kamp/issues/808)) ([947fd5f](https://github.com/eightyeighteyes/kamp/commit/947fd5f425eb0c3a4ab1ae2c1c0d9afcf4a9ab60))
* **KAMP-680:** extract album art once — daemon memory roughly halved ([#795](https://github.com/eightyeighteyes/kamp/issues/795)) ([6068210](https://github.com/eightyeighteyes/kamp/commit/6068210d202ccf69ecdc89e774b3309698b330bf))
* **KAMP-684:** stop kamp burning CPU while idle ([#767](https://github.com/eightyeighteyes/kamp/issues/767)) ([3ebb3ff](https://github.com/eightyeighteyes/kamp/commit/3ebb3ffd1c942f2d2b5cc2463719af5046978ba7))
* **KAMP-698:** halve the time a crate takes to dig ([#787](https://github.com/eightyeighteyes/kamp/issues/787)) ([0b3a380](https://github.com/eightyeighteyes/kamp/commit/0b3a38046063d0400863bdd978ad5cc4754eda96))
* **KAMP-730:** deliver library.changed once, and coalesce the reloads it triggers ([#806](https://github.com/eightyeighteyes/kamp/issues/806)) ([cdce9a0](https://github.com/eightyeighteyes/kamp/commit/cdce9a025537430400b55836b435b0b745310b87))


### Dependencies

* **KAMP-707:** cryptography 48.0.1 -> 50.0.2 ([#817](https://github.com/eightyeighteyes/kamp/issues/817)) ([ebac7a7](https://github.com/eightyeighteyes/kamp/commit/ebac7a7656933659ee851835e44bb978c148838e))
* **KAMP-708:** fastapi 0.139.0 -> 0.141.1, uvicorn 0.51.0 -> 0.52.4 ([#818](https://github.com/eightyeighteyes/kamp/issues/818)) ([25db5e7](https://github.com/eightyeighteyes/kamp/commit/25db5e7f8282f4481c84e53744efad3987791318))
* **KAMP-709:** pylast, types-requests, urllib3, anyio ([#819](https://github.com/eightyeighteyes/kamp/issues/819)) ([cd4dca5](https://github.com/eightyeighteyes/kamp/commit/cd4dca5913944e1e82ed75f8532035bc62963715))
* **KAMP-710:** npm transitive security cluster (audit 12 -> 5) ([#820](https://github.com/eightyeighteyes/kamp/issues/820)) ([736b7c0](https://github.com/eightyeighteyes/kamp/commit/736b7c0e8b6538627301861a7edb9ab5504280ba))
* **KAMP-711:** prettier 3.8.3 -> 3.9.6, @tanstack/react-virtual 3.14.2 -> 3.14.8 ([#821](https://github.com/eightyeighteyes/kamp/issues/821)) ([e8ed042](https://github.com/eightyeighteyes/kamp/commit/e8ed042b5f6ed6bc2c49baea251c83584373a4fa))
* **KAMP-740:** httpx2 and httpcore2 2.3.0 -> 2.16.0 ([#829](https://github.com/eightyeighteyes/kamp/issues/829)) ([f347b44](https://github.com/eightyeighteyes/kamp/commit/f347b441cb863daf0b0aadfd412ed604f8d0f2ee))
* **KAMP-741:** pillow 12.3.0 -> 13.0.0 ([#830](https://github.com/eightyeighteyes/kamp/issues/830)) ([e6a5206](https://github.com/eightyeighteyes/kamp/commit/e6a52062c9fc1b18f9e1f40f8e7ffd2a895d9bf6))


### Miscellaneous Chores

* release the Crate work as 1.27.0, not 2.0.0 ([#766](https://github.com/eightyeighteyes/kamp/issues/766)) ([7e0779d](https://github.com/eightyeighteyes/kamp/commit/7e0779d50ac6e41003bae4b245d369118a5fc877))

## [1.26.1](https://github.com/eightyeighteyes/kamp/compare/v1.26.0...v1.26.1) (2026-08-02)


### Bug Fixes

* read _ensure_track_source fields from the view, not dropped tracks columns ([#736](https://github.com/eightyeighteyes/kamp/issues/736)) ([6e957c1](https://github.com/eightyeighteyes/kamp/commit/6e957c1fc6a66d94f66eb020868aac71bd72c7e9))

## [1.26.0](https://github.com/eightyeighteyes/kamp/compare/v1.25.1...v1.26.0) (2026-07-30)


### ⚠ BREAKING CHANGES

* **api:** address missing albums by track_id, drop album-granularity file_path (KAMP-554) ([#639](https://github.com/eightyeighteyes/kamp/issues/639))
* **library:** drop tracks.file_path + sale_item_id; id-native track API (KAMP-552) ([#638](https://github.com/eightyeighteyes/kamp/issues/638))
* **library:** drop the duplicated per-source/stat columns from tracks (KAMP-539) ([#636](https://github.com/eightyeighteyes/kamp/issues/636))

### Features

* **api:** address missing albums by track_id, drop album-granularity file_path (KAMP-554) ([#639](https://github.com/eightyeighteyes/kamp/issues/639)) ([f38ff45](https://github.com/eightyeighteyes/kamp/commit/f38ff45960e1961970d6f63a8001f4172155c042))
* **bandcamp:** apply album tags as genres for streamed albums (KAMP-588) ([#671](https://github.com/eightyeighteyes/kamp/issues/671)) ([3d6cd16](https://github.com/eightyeighteyes/kamp/commit/3d6cd16cbfadbd5159a75357feec366be2f995bf))
* collapse to canonical track identity — fixes KAMP-532 (KAMP-541) ([#632](https://github.com/eightyeighteyes/kamp/issues/632)) ([0556466](https://github.com/eightyeighteyes/kamp/commit/0556466adde8716ed6d1f6a56095da94edf8e380))
* **downloads:** 'downloads' view scaffolding — nav, store, WS/REST wiring (KAMP-568) ([#656](https://github.com/eightyeighteyes/kamp/issues/656)) ([ec4b440](https://github.com/eightyeighteyes/kamp/commit/ec4b440e15fce922936d045da421bd2b7a3a9029))
* **downloads:** background size-backfill for queued downloads (KAMP-574) ([#658](https://github.com/eightyeighteyes/kamp/issues/658)) ([92434e7](https://github.com/eightyeighteyes/kamp/commit/92434e7c475fb92a1d6d5ddc7a9ed9d0fcb1ad56))
* **downloads:** byte-level progress + structured WebSocket download-state events (KAMP-566) ([#654](https://github.com/eightyeighteyes/kamp/issues/654)) ([bcc01ff](https://github.com/eightyeighteyes/kamp/commit/bcc01ffb39eba06e04a09728ca14fcd8298e4e26))
* **downloads:** Downloads view visuals — sections, cards, progress bar, empty states (KAMP-569) ([#657](https://github.com/eightyeighteyes/kamp/issues/657)) ([4d3bbbe](https://github.com/eightyeighteyes/kamp/commit/4d3bbbeb8227d6052412a01c671958f4c445ed9f))
* **downloads:** enqueue-then-process download engine with per-item failure capture (KAMP-565) ([#653](https://github.com/eightyeighteyes/kamp/issues/653)) ([7fb8069](https://github.com/eightyeighteyes/kamp/commit/7fb8069e8655cef3565d85be20a54291e0a6e1bc))
* **downloads:** persistent download-queue model + state machine (KAMP-564) ([#652](https://github.com/eightyeighteyes/kamp/issues/652)) ([0b5dfdf](https://github.com/eightyeighteyes/kamp/commit/0b5dfdf573baee3c6874382f9bc4e452c4985518))
* **downloads:** pulsing tag badge on the card during post-download processing (KAMP-562) ([#649](https://github.com/eightyeighteyes/kamp/issues/649)) ([d4561ca](https://github.com/eightyeighteyes/kamp/commit/d4561cac8559bc14b6ec08dea43dcea932d0ce5a))
* **downloads:** queued reorder (pointer-events drag) + retry + cancel (KAMP-570) ([#659](https://github.com/eightyeighteyes/kamp/issues/659)) ([f5e5ce2](https://github.com/eightyeighteyes/kamp/commit/f5e5ce2a35ca8e387c3f3fbc053e1688858b80ff))
* **downloads:** REST endpoints for queue list/reorder/retry/cancel (KAMP-567) ([#655](https://github.com/eightyeighteyes/kamp/issues/655)) ([f7026c0](https://github.com/eightyeighteyes/kamp/commit/f7026c0170125f80555d3a435e951f761eb0b291))
* **downloads:** top-down album-art reveal from byte-progress (KAMP-436) ([#648](https://github.com/eightyeighteyes/kamp/issues/648)) ([a430952](https://github.com/eightyeighteyes/kamp/commit/a4309523ddc304bdca06f0f790ff04e03a885553))
* **genre:** Last.fm genre enrichment after ingest (KAMP-587) ([#672](https://github.com/eightyeighteyes/kamp/issues/672)) ([3114745](https://github.com/eightyeighteyes/kamp/commit/31147452ff8cd21615ef4c68900edb922927b713))
* **genre:** multi-value genre model — chips, autocomplete, normalized tables (KAMP-586) ([#667](https://github.com/eightyeighteyes/kamp/issues/667)) ([6d7960b](https://github.com/eightyeighteyes/kamp/commit/6d7960b56609ba92cf5c9e6041f37795d3e7238f))
* **genres:** library-wide genre backfill with progress + cancel (KAMP-591) ([#673](https://github.com/eightyeighteyes/kamp/issues/673)) ([852f283](https://github.com/eightyeighteyes/kamp/commit/852f2839ab71c22b37d6272f9a6387f1d09b1c28))
* **genres:** make bandcamp label-as-genre application optional ([#674](https://github.com/eightyeighteyes/kamp/issues/674)) ([92258e2](https://github.com/eightyeighteyes/kamp/commit/92258e23f0a036d785d567c9ed08e8fc959923f7))
* **library:** add track_sources + track_stats tables (KAMP-535) ([#629](https://github.com/eightyeighteyes/kamp/issues/629)) ([05e6138](https://github.com/eightyeighteyes/kamp/commit/05e61387b93992c18bbe73f2b28eb84140fd2d51))
* **library:** drop the duplicated per-source/stat columns from tracks (KAMP-539) ([#636](https://github.com/eightyeighteyes/kamp/issues/636)) ([9026b11](https://github.com/eightyeighteyes/kamp/commit/9026b11192eb0b5e5f5fd93852278bb22cbaa8e7))
* **library:** drop tracks.file_path + sale_item_id; id-native track API (KAMP-552) ([#638](https://github.com/eightyeighteyes/kamp/issues/638)) ([f41aa8f](https://github.com/eightyeighteyes/kamp/commit/f41aa8fb92186fa58f9c7ce390cbdfd43fd21912))
* **library:** genre filter with Artists|Genres sidebar mini-tabs (KAMP-550) ([#668](https://github.com/eightyeighteyes/kamp/issues/668)) ([6ec42c7](https://github.com/eightyeighteyes/kamp/commit/6ec42c749029c62880d5bb2881b8305336bea203))
* **library:** populate track_sources/track_stats + dual-write (KAMP-540) ([#631](https://github.com/eightyeighteyes/kamp/issues/631)) ([e9045bf](https://github.com/eightyeighteyes/kamp/commit/e9045bfd25dd81f54bc94baeedb607510e14e829))
* **library:** re-surface pre-order albums on new tracks/release (KAMP-544) ([#651](https://github.com/eightyeighteyes/kamp/issues/651)) ([e1fbeaa](https://github.com/eightyeighteyes/kamp/commit/e1fbeaaad146aaf53cc13c6076f11bd644943c0f))
* **prefs:** dedicated Tagging preferences tab; deprecate trust-MB (KAMP-589) ([#670](https://github.com/eightyeighteyes/kamp/issues/670)) ([12179c1](https://github.com/eightyeighteyes/kamp/commit/12179c1f721a58115350fd74a053102d1b9c9892))
* **search:** full-text search matches genre (KAMP-601) ([#669](https://github.com/eightyeighteyes/kamp/issues/669)) ([06b8641](https://github.com/eightyeighteyes/kamp/commit/06b8641e6c27fe487eb5464762c5e361cf7ba48e))
* **tagging:** manual MusicBrainz lookup by artist/album with lazy candidate hydration (KAMP-584) ([#663](https://github.com/eightyeighteyes/kamp/issues/663)) ([13e3e9e](https://github.com/eightyeighteyes/kamp/commit/13e3e9e33f0bebfdf8109c4c2c5a21e204219618))
* **tagging:** per-track artist editing — local tags + streaming display override (KAMP-582) ([#664](https://github.com/eightyeighteyes/kamp/issues/664)) ([0be8a4c](https://github.com/eightyeighteyes/kamp/commit/0be8a4ced72c1b4f19cc5a9de0060ea3ca89d6e3))
* **tagging:** track artists in the manual MusicBrainz fetch (KAMP-583) ([#665](https://github.com/eightyeighteyes/kamp/issues/665)) ([7646c02](https://github.com/eightyeighteyes/kamp/commit/7646c02eb8a3110fde56762f54fa0bca6f9685f4))
* **ui:** address tracks by canonical id, not file_path (KAMP-538) ([#635](https://github.com/eightyeighteyes/kamp/issues/635)) ([8e775b1](https://github.com/eightyeighteyes/kamp/commit/8e775b1899fe3ac7ab31166852821a6ad57948da))
* **ui:** clicking a genre pill navigates to its genre filter (KAMP-611) ([#676](https://github.com/eightyeighteyes/kamp/issues/676)) ([f6519e3](https://github.com/eightyeighteyes/kamp/commit/f6519e30594924d14640e4a7989a5e0cf3b1214e))
* **ui:** functional pipeline indicator with folder/copy/tag states (KAMP-558) ([#650](https://github.com/eightyeighteyes/kamp/issues/650)) ([d6d20aa](https://github.com/eightyeighteyes/kamp/commit/d6d20aa02561b100a224dced1dca98a0091181a2))
* **ui:** global download progress bar above transport + error toast (KAMP-571) ([#660](https://github.com/eightyeighteyes/kamp/issues/660)) ([184edff](https://github.com/eightyeighteyes/kamp/commit/184edff44e1b09dd9807b9ede632665935e14121))


### Bug Fixes

* **config:** include artwork.save_format in the startup snapshot (KAMP-576) ([#666](https://github.com/eightyeighteyes/kamp/issues/666)) ([eff2b9f](https://github.com/eightyeighteyes/kamp/commit/eff2b9fb47d4965529ab00b841764f17c510b614))
* **downloads:** align size column across card sections (KAMP-579) ([#662](https://github.com/eightyeighteyes/kamp/issues/662)) ([263db77](https://github.com/eightyeighteyes/kamp/commit/263db7703b0eefe7510aa809f5f50cfca3ac0582))
* **downloads:** persist redownload_url to end per-item collection re-fetch (KAMP-575) ([#661](https://github.com/eightyeighteyes/kamp/issues/661)) ([869e78c](https://github.com/eightyeighteyes/kamp/commit/869e78cc6ce5717dec113d47f86a4dbfbb1e6cb7))
* **library:** album source badge shows 'mixed' for mixed albums (KAMP-546) ([#641](https://github.com/eightyeighteyes/kamp/issues/641)) ([0eadae1](https://github.com/eightyeighteyes/kamp/commit/0eadae1210aa00ed11bed0b5ece8277626355bd5))
* **library:** behavior-neutral read-switch onto track_stats/track_sources (KAMP-542) ([#633](https://github.com/eightyeighteyes/kamp/issues/633)) ([c1276e4](https://github.com/eightyeighteyes/kamp/commit/c1276e450241018bacd58b78a90bb2d58987c9ac))
* **library:** heal case-variant artist splits + prevent recurrence (KAMP-545) ([#637](https://github.com/eightyeighteyes/kamp/issues/637)) ([d66de32](https://github.com/eightyeighteyes/kamp/commit/d66de323b4e9d911f961698b4178e626c33bb733))
* **ui:** enlarge some teeny weeny icons ([#681](https://github.com/eightyeighteyes/kamp/issues/681)) ([7663d19](https://github.com/eightyeighteyes/kamp/commit/7663d197575f41ef2fe5e68fe859836fc26f88f7))


### Documentation

* **design:** canonical track identity model (KAMP-534) ([#627](https://github.com/eightyeighteyes/kamp/issues/627)) ([dee2d47](https://github.com/eightyeighteyes/kamp/commit/dee2d477387ad8d0f40960172c53f8b7b5e5182e))
* licenses ([#442](https://github.com/eightyeighteyes/kamp/issues/442)) ([5c20f24](https://github.com/eightyeighteyes/kamp/commit/5c20f24b3db3243341f81d66bea0566a63ce394c))


### Miscellaneous Chores

* force release 1.26.0 (override 2.0.0 major bump) ([#642](https://github.com/eightyeighteyes/kamp/issues/642)) ([d05c741](https://github.com/eightyeighteyes/kamp/commit/d05c74126e2422624ccab3aebfe3cd6964c1a314))

## [1.25.1](https://github.com/eightyeighteyes/kamp/compare/v1.25.0...v1.25.1) (2026-07-07)


### Bug Fixes

* **bandcamp:** identity-based provenance so downloads re-attach to origin (KAMP-523) ([#615](https://github.com/eightyeighteyes/kamp/issues/615)) ([1a44e27](https://github.com/eightyeighteyes/kamp/commit/1a44e279b5e98e811cc6bc8cf087b788fa0ec3a4))
* **bandcamp:** materialize stream tracks before removing a download (KAMP-527) ([#622](https://github.com/eightyeighteyes/kamp/issues/622)) ([f2fb0b9](https://github.com/eightyeighteyes/kamp/commit/f2fb0b9bb04514ef191f5df7a5e41b60f0bb927e))
* **bandcamp:** persist track-level provenance so standalone singles are recoverable (KAMP-528) ([#623](https://github.com/eightyeighteyes/kamp/issues/623)) ([5c7634d](https://github.com/eightyeighteyes/kamp/commit/5c7634dbbf8c43bc0628bc9b9c65c965afb04bba))
* **bandcamp:** support standalone single-track purchases (index, playback, download) — KAMP-526 ([#613](https://github.com/eightyeighteyes/kamp/issues/613)) ([5afa27f](https://github.com/eightyeighteyes/kamp/commit/5afa27f861e9e981fff7e00bf0dc610de1f4d0c4))
* **base-kamp:** give magic playlist random re-shuffle a cooldown (KAMP-530) ([#626](https://github.com/eightyeighteyes/kamp/issues/626)) ([acef4b0](https://github.com/eightyeighteyes/kamp/commit/acef4b0210e94cb186f2f97c6d531c74e45cc704))
* **library:** dedupe local files against streaming collection rows (KAMP-529) ([#624](https://github.com/eightyeighteyes/kamp/issues/624)) ([9257fec](https://github.com/eightyeighteyes/kamp/commit/9257fecd1d104c71ea2776e3aa6c8545d54a0573))
* **library:** prune empty local albums when their files are deleted (KAMP-522) ([#616](https://github.com/eightyeighteyes/kamp/issues/616)) ([9dd5542](https://github.com/eightyeighteyes/kamp/commit/9dd554241ca690730e6809330e948d1547a57671))
* **ui:** hide shelf arrows when there's nothing to scroll to (KAMP-531) ([#625](https://github.com/eightyeighteyes/kamp/issues/625)) ([2af8a59](https://github.com/eightyeighteyes/kamp/commit/2af8a59339f1afb71660dd424e7be87580deed8d))

## [1.25.0](https://github.com/eightyeighteyes/kamp/compare/v1.24.0...v1.25.0) (2026-06-27)


### Features

* **library:** sort by release date (KAMP-512) ([#601](https://github.com/eightyeighteyes/kamp/issues/601)) ([c783eee](https://github.com/eightyeighteyes/kamp/commit/c783eeed629796a7d2a36b391e2079fcf6c1c44a))
* **queue:** album card double-click, straddle track drag, toggle relocation (KAMP-498) ([#593](https://github.com/eightyeighteyes/kamp/issues/593)) ([bd660ff](https://github.com/eightyeighteyes/kamp/commit/bd660ff4bb3468f6a33ed9e08636cbbbe9e5a508))
* **queue:** album-aware shuffle in album view (KAMP-499) ([#594](https://github.com/eightyeighteyes/kamp/issues/594)) ([90eb4dc](https://github.com/eightyeighteyes/kamp/commit/90eb4dc54625ce2e2e1b90138b5499451df34a87))
* **queue:** discoverable album view toggle (KAMP-492) ([#587](https://github.com/eightyeighteyes/kamp/issues/587)) ([b6dd573](https://github.com/eightyeighteyes/kamp/commit/b6dd57355963dc0287d08e5fe284c11ac28781cd))
* **queue:** show now-playing album card in album view (KAMP-493) ([#592](https://github.com/eightyeighteyes/kamp/issues/592)) ([dfb06e3](https://github.com/eightyeighteyes/kamp/commit/dfb06e39812287518559dfcea4899b38b2ef4296))
* **ui:** add Discord logo to the Join Discord button in Preferences ([#605](https://github.com/eightyeighteyes/kamp/issues/605)) ([b068f95](https://github.com/eightyeighteyes/kamp/commit/b068f95ddc04223aa472da0b47f3210afdbc838c))
* **ui:** color palette theme picker with 7 band-named themes (KAMP-504) ([#597](https://github.com/eightyeighteyes/kamp/issues/597)) ([6e4c5ef](https://github.com/eightyeighteyes/kamp/commit/6e4c5ef62b4477418a72f64463a9870532451223))
* **ui:** hover-to-favorite button on track rows (KAMP-509) ([#600](https://github.com/eightyeighteyes/kamp/issues/600)) ([68fc959](https://github.com/eightyeighteyes/kamp/commit/68fc959e6f361e4636bb61bb31567be267d4103e))
* **ui:** multi-track selection in album TrackList (KAMP-514) ([#602](https://github.com/eightyeighteyes/kamp/issues/602)) ([491c5ac](https://github.com/eightyeighteyes/kamp/commit/491c5aca8fd05e27d0f8ab298e3321939ae38612))
* **ui:** style rail with palette toggle for dynamic style settings (KAMP-505) ([#596](https://github.com/eightyeighteyes/kamp/issues/596)) ([8bf93c4](https://github.com/eightyeighteyes/kamp/commit/8bf93c41be42a750edca48b34eacf98cdcf11eb3))
* **ui:** zoom shortcuts, view menu cleanup, and display scaling constraints (KAMP-516) ([#598](https://github.com/eightyeighteyes/kamp/issues/598)) ([65715e7](https://github.com/eightyeighteyes/kamp/commit/65715e763bad4f0bd925dfdb270c8b7390eb83ea))


### Bug Fixes

* **build:** re-enable Lua in bundled mpv so transport controls work (KAMP-519) ([#604](https://github.com/eightyeighteyes/kamp/issues/604)) ([700f232](https://github.com/eightyeighteyes/kamp/commit/700f2326c1e07ee47accf11f0afa8c006079c046))
* **config:** add release_date to ui.sort_order allowed values ([#608](https://github.com/eightyeighteyes/kamp/issues/608)) ([d223fe6](https://github.com/eightyeighteyes/kamp/commit/d223fe62e1422a5ec9089fe35e65f775570be195))
* **queue:** album cards accept external drops between albums ([#589](https://github.com/eightyeighteyes/kamp/issues/589)) ([28efca1](https://github.com/eightyeighteyes/kamp/commit/28efca1804b51612454390833a24720203758387))
* **queue:** album view groups by contiguous run, not album identity ([#590](https://github.com/eightyeighteyes/kamp/issues/590)) ([0536fad](https://github.com/eightyeighteyes/kamp/commit/0536fadc36483db5e07c219f178a5414a2d18e1c))
* **queue:** correct computeNewOrder insert position for downward drags (KAMP-494) ([#591](https://github.com/eightyeighteyes/kamp/issues/591)) ([f17fdfe](https://github.com/eightyeighteyes/kamp/commit/f17fdfed9d72b0444913aee0ee03dcbc36a12eaf))
* **queue:** unbind Escape from dismissing album grouping mode (KAMP-502) ([#595](https://github.com/eightyeighteyes/kamp/issues/595)) ([938b0c0](https://github.com/eightyeighteyes/kamp/commit/938b0c027b10c783c83546ea3e8624e83ae0b12b))
* **ui:** widen album lookup predicate to match display_album after rename (KAMP-503) ([#599](https://github.com/eightyeighteyes/kamp/issues/599)) ([92f0101](https://github.com/eightyeighteyes/kamp/commit/92f01013f57134c984a2d1cce5f2ff92c3f5aae5))

## [1.24.0](https://github.com/eightyeighteyes/kamp/compare/v1.23.0...v1.24.0) (2026-06-18)


### Features

* **KAMP-247:** Magic Playlist Base Kamp module ([#562](https://github.com/eightyeighteyes/kamp/issues/562)) ([bbeac75](https://github.com/eightyeighteyes/kamp/commit/bbeac7563e9da80708c07367a1aecddfc749c805))
* **KAMP-257:** add Top Tracks home module ([#560](https://github.com/eightyeighteyes/kamp/issues/560)) ([3244248](https://github.com/eightyeighteyes/kamp/commit/3244248406090db860854afc6b77be43880d744f))
* **KAMP-258:** Top Artists module ([#561](https://github.com/eightyeighteyes/kamp/issues/561)) ([816a889](https://github.com/eightyeighteyes/kamp/commit/816a8890652060d61c0d09bcf6786aa9459e65ea))
* **KAMP-431:** add keyboard shortcut reference overlay ([#577](https://github.com/eightyeighteyes/kamp/issues/577)) ([989a6eb](https://github.com/eightyeighteyes/kamp/commit/989a6eba607034ef0604b4d9ba113843352c701a))
* **KAMP-452:** buffering indicator for remote stream loading ([#558](https://github.com/eightyeighteyes/kamp/issues/558)) ([0b28da3](https://github.com/eightyeighteyes/kamp/commit/0b28da37ee12fe9ca0ac3fbe466dfcd1ac4e8280))
* **KAMP-457:** Favorite Playlists Base Kamp module ([#563](https://github.com/eightyeighteyes/kamp/issues/563)) ([63f8605](https://github.com/eightyeighteyes/kamp/commit/63f860544338b5c94ceedff593629f8b83694685))
* **KAMP-459:** magic playlist criteria data model ([#539](https://github.com/eightyeighteyes/kamp/issues/539)) ([bef3b15](https://github.com/eightyeighteyes/kamp/commit/bef3b15a134ebd8aec4aa078b50df67e5b9719f6))
* **KAMP-460:** criteria SQL query engine for magic playlists ([#541](https://github.com/eightyeighteyes/kamp/issues/541)) ([4c56c0f](https://github.com/eightyeighteyes/kamp/commit/4c56c0f87accee2e3d5857e846f5931ee36115f9))
* **KAMP-461:** magic playlist API endpoints ([#542](https://github.com/eightyeighteyes/kamp/issues/542)) ([4341481](https://github.com/eightyeighteyes/kamp/commit/43414811257d146a67e1319b3f2049d126481357))
* **KAMP-462:** reactive magic playlist auto-refresh via WebSocket ([#543](https://github.com/eightyeighteyes/kamp/issues/543)) ([6de77a7](https://github.com/eightyeighteyes/kamp/commit/6de77a75f6110f63a09d293524d227ca10c57396))
* **KAMP-463:** magic playlist visual identity + collection filter ([#544](https://github.com/eightyeighteyes/kamp/issues/544)) ([2f3ec26](https://github.com/eightyeighteyes/kamp/commit/2f3ec26cddeabdc0bbbbfc92313b31f085930f97))
* **KAMP-464:** criteria builder modal for magic playlists ([#545](https://github.com/eightyeighteyes/kamp/issues/545)) ([0b0eb8f](https://github.com/eightyeighteyes/kamp/commit/0b0eb8f8eaaa251405873e955687493bd0517086))
* **KAMP-465:** display mode toggle + album grid + delight animations for magic playlists ([#546](https://github.com/eightyeighteyes/kamp/issues/546)) ([64fcce6](https://github.com/eightyeighteyes/kamp/commit/64fcce641c415dcbe9b9d701ffb1e542323d9c83))
* **KAMP-467:** editable display tags + year/genre/label for streaming albums ([#547](https://github.com/eightyeighteyes/kamp/issues/547)) ([1c30443](https://github.com/eightyeighteyes/kamp/commit/1c3044337b5d466efef52bfa5e308d07ff65103c))
* **KAMP-468:** tooltip hint for art reposition gesture on streaming albums ([#548](https://github.com/eightyeighteyes/kamp/issues/548)) ([afe11dd](https://github.com/eightyeighteyes/kamp/commit/afe11dd44ee438b1a5d6e50db6aac8745d1b19ae))
* **KAMP-469:** remove download — revert downloaded Bandcamp album to streaming ([#551](https://github.com/eightyeighteyes/kamp/issues/551)) ([f3c964e](https://github.com/eightyeighteyes/kamp/commit/f3c964efa89d3d1c7202c33a097cc41a145fd0e8))
* **KAMP-471:** fix edit-mode field widths and album title font-size ([#550](https://github.com/eightyeighteyes/kamp/issues/550)) ([fe75c94](https://github.com/eightyeighteyes/kamp/commit/fe75c943eebc7dd4ae316d71ddd16cb29adc01c9))
* **KAMP-472:** unify app font to DM Sans — kill Arial ([#549](https://github.com/eightyeighteyes/kamp/issues/549)) ([1724aeb](https://github.com/eightyeighteyes/kamp/commit/1724aebf228541c672f40ce7d6be989c67819104))
* **KAMP-475:** add 'date added to library' sort to playlists ([#571](https://github.com/eightyeighteyes/kamp/issues/571)) ([d1418e3](https://github.com/eightyeighteyes/kamp/commit/d1418e3137f827d5c7325768e33f2c1976af570e))
* **KAMP-477:** add 'album plays' criteria for magic playlists ([#572](https://github.com/eightyeighteyes/kamp/issues/572)) ([11f0d1d](https://github.com/eightyeighteyes/kamp/commit/11f0d1d307f62917c88259e1e1fd6b6556605aa8))
* **KAMP-480:** new-arrival highlight for list-view album rows ([#565](https://github.com/eightyeighteyes/kamp/issues/565)) ([86747b5](https://github.com/eightyeighteyes/kamp/commit/86747b561c017b6a42af2f3632887191bef28574))
* **KAMP-481:** Stats module — library counts and listening highlights ([#564](https://github.com/eightyeighteyes/kamp/issues/564)) ([db0251e](https://github.com/eightyeighteyes/kamp/commit/db0251e51829810bca6d742f20a0ff2a3d5addfb))
* **KAMP-482:** show play count average in Top Albums module ([#559](https://github.com/eightyeighteyes/kamp/issues/559)) ([3b8cc02](https://github.com/eightyeighteyes/kamp/commit/3b8cc0267773bb19d95ebaeef3981166c999cf67))
* **KAMP-483:** format aggregated durations as compact multi-unit strings ([#575](https://github.com/eightyeighteyes/kamp/issues/575)) ([b7d1d9b](https://github.com/eightyeighteyes/kamp/commit/b7d1d9bc9bd5c1136c2d9d39ede827e58106519d))
* **KAMP-81:** queue album-grouping mode via Shift+mousedown ([#576](https://github.com/eightyeighteyes/kamp/issues/576)) ([1984a2c](https://github.com/eightyeighteyes/kamp/commit/1984a2cec56af3c949c802ce279e2321652b1cdd))


### Bug Fixes

* **KAMP-466:** playlist album-grid drag enqueues only playlist-filtered tracks ([#567](https://github.com/eightyeighteyes/kamp/issues/567)) ([57b5fcf](https://github.com/eightyeighteyes/kamp/commit/57b5fcf5e1d0852cbc1e663649b916e457156638))
* **KAMP-470:** restore liner notes label centering in album-meta toggle bar ([#566](https://github.com/eightyeighteyes/kamp/issues/566)) ([76b2754](https://github.com/eightyeighteyes/kamp/commit/76b27543e0e1ff5189116ebc6ad7f3da817489e4))
* **KAMP-474:** include last_played_at in search_library AlbumOut ([#568](https://github.com/eightyeighteyes/kamp/issues/568)) ([0d73b5d](https://github.com/eightyeighteyes/kamp/commit/0d73b5dc99048933a541965cf74c34d60a9b6460))
* **KAMP-476:** use local date parts for Stereo Rack date-line comparison ([#569](https://github.com/eightyeighteyes/kamp/issues/569)) ([eed3050](https://github.com/eightyeighteyes/kamp/commit/eed30504bee7c4597712b084107713df6f27f1cc))
* **KAMP-485:** exclude unavailable pre-order tracks from magic playlists ([#570](https://github.com/eightyeighteyes/kamp/issues/570)) ([e64ff4a](https://github.com/eightyeighteyes/kamp/commit/e64ff4ac3904eefeff64f14cebecfe1165415061))
* **KAMP-486:** refresh selectedPlaylist after updating magic criteria ([#574](https://github.com/eightyeighteyes/kamp/issues/574)) ([2a95bca](https://github.com/eightyeighteyes/kamp/commit/2a95bca3bd6129ec273efd91acc9015c744e18c6))
* **KAMP-487:** navigate to library view when selecting playlist from module ([#573](https://github.com/eightyeighteyes/kamp/issues/573)) ([6e4311f](https://github.com/eightyeighteyes/kamp/commit/6e4311f34f8f5c0916cc2a64726f1de829231f19))

## [1.23.0](https://github.com/eightyeighteyes/kamp/compare/v1.22.0...v1.23.0) (2026-06-11)


### Features

* **KAMP-442:** search returns playlists by name and via track/artist results ([#530](https://github.com/eightyeighteyes/kamp/issues/530)) ([562e4c8](https://github.com/eightyeighteyes/kamp/commit/562e4c85c3b28c37b4b3280479352534f095e444))
* **KAMP-443:** playlist cover art ([#531](https://github.com/eightyeighteyes/kamp/issues/531)) ([2370be7](https://github.com/eightyeighteyes/kamp/commit/2370be75378244b165775120d072d39f4bf3a6c4))
* **KAMP-445:** add artist breadcrumb to album grid ([#536](https://github.com/eightyeighteyes/kamp/issues/536)) ([fafc9bc](https://github.com/eightyeighteyes/kamp/commit/fafc9bc1e5917aa2887764a0a89617bfad648ba5))
* **KAMP-446:** drag to reposition album hero art vertically ([#537](https://github.com/eightyeighteyes/kamp/issues/537)) ([d668204](https://github.com/eightyeighteyes/kamp/commit/d668204cb29eb96865ea15353d0456294b36fd90))
* **KAMP-450:** track when a playlist was last played ([#529](https://github.com/eightyeighteyes/kamp/issues/529)) ([06caa3d](https://github.com/eightyeighteyes/kamp/commit/06caa3d90e06d96eaec405f90f082f8da8880db6))
* **KAMP-453:** warn before adding duplicate tracks to a playlist ([#532](https://github.com/eightyeighteyes/kamp/issues/532)) ([759a6ae](https://github.com/eightyeighteyes/kamp/commit/759a6ae4403ba0b35882b198f41c1f12c432e971))
* **KAMP-454:** go to album / go to artist in track context menu ([#533](https://github.com/eightyeighteyes/kamp/issues/533)) ([273cfe7](https://github.com/eightyeighteyes/kamp/commit/273cfe73ebe2463b213a90f132d0becf377e8041))


### Bug Fixes

* **KAMP-437:** allow available streaming tracks to be dragged into queue ([#535](https://github.com/eightyeighteyes/kamp/issues/535)) ([1b61ec4](https://github.com/eightyeighteyes/kamp/commit/1b61ec4dfa91b037679cbb46927b0e9e66cebed4))
* **KAMP-448:** use track_id FK in playlist_tracks instead of file_path ([#528](https://github.com/eightyeighteyes/kamp/issues/528)) ([9900f55](https://github.com/eightyeighteyes/kamp/commit/9900f550dfb71d7f4278e4db091ab3b6a3a56642))
* **KAMP-449:** double-clicking a playlist track now starts playback from that track ([#525](https://github.com/eightyeighteyes/kamp/issues/525)) ([74cc805](https://github.com/eightyeighteyes/kamp/commit/74cc805656396df9235e231a59d8eff3938afe91))
* **KAMP-451:** validate remote stream URLs with HEAD before playback ([#527](https://github.com/eightyeighteyes/kamp/issues/527)) ([1ea0443](https://github.com/eightyeighteyes/kamp/commit/1ea04436f9260bf57548638ef5a8469bba52cf78))
* **KAMP-455:** persist sort direction across app restarts ([#534](https://github.com/eightyeighteyes/kamp/issues/534)) ([80943ec](https://github.com/eightyeighteyes/kamp/commit/80943ecd35b22816f2255b6b45937d04b08aa1d9))

## [1.22.0](https://github.com/eightyeighteyes/kamp/compare/v1.21.0...v1.22.0) (2026-06-05)


### Features

* **KAMP-367:** copy Bandcamp link from Now Playing and album grid ([#507](https://github.com/eightyeighteyes/kamp/issues/507)) ([e77e3cf](https://github.com/eightyeighteyes/kamp/commit/e77e3cf808748029cbc45dfc9412ffd67bf27138))
* **KAMP-381:** migrate bandcamp_state.json to bandcamp_collection DB table ([#463](https://github.com/eightyeighteyes/kamp/issues/463)) ([62cd945](https://github.com/eightyeighteyes/kamp/commit/62cd945e5dc73d2ef1957d94e96c43cfae0b24a1))
* **KAMP-382:** remote track schema — source, stream_url, playback_uri ([#465](https://github.com/eightyeighteyes/kamp/issues/465)) ([127812b](https://github.com/eightyeighteyes/kamp/commit/127812bbdcf4d2d305e5d6bbed2794c2f4b0a637))
* **KAMP-383:** integrate remote tracks into AlbumInfo, scanner guard, and queue state ([#466](https://github.com/eightyeighteyes/kamp/issues/466)) ([b810cb7](https://github.com/eightyeighteyes/kamp/commit/b810cb777b0e16ed70db42bf2a0823b4a818408e))
* **KAMP-384:** expose source and has_remote_tracks on Album and Track API responses ([#480](https://github.com/eightyeighteyes/kamp/issues/480)) ([6477a72](https://github.com/eightyeighteyes/kamp/commit/6477a72a19becb3f91c6c8f18142034042d48426))
* **KAMP-385:** AlbumCard source badge and offline dimming for remote albums ([#481](https://github.com/eightyeighteyes/kamp/issues/481)) ([00dcddb](https://github.com/eightyeighteyes/kamp/commit/00dcddb02776765f99238390e9a82b32b6b22dba))
* **KAMP-386:** TrackList remote album mode ([#482](https://github.com/eightyeighteyes/kamp/issues/482)) ([a1e0164](https://github.com/eightyeighteyes/kamp/commit/a1e0164bcccbe6de56ad61ddcd416fe905432b03))
* **KAMP-387:** remote/local filter chips and remote-aware context menus ([#483](https://github.com/eightyeighteyes/kamp/issues/483)) ([aef9009](https://github.com/eightyeighteyes/kamp/commit/aef90096e3510852b38ddf470baafb07df31943f))
* **KAMP-388:** proxy and cache Bandcamp CDN art for remote albums ([#467](https://github.com/eightyeighteyes/kamp/issues/467)) ([18d9fd3](https://github.com/eightyeighteyes/kamp/commit/18d9fd3ccfacec7fecc8131fbb7720218964f01c))
* **KAMP-389:** make queue and playback engine compatible with remote tracks ([#468](https://github.com/eightyeighteyes/kamp/issues/468)) ([a2df3d1](https://github.com/eightyeighteyes/kamp/commit/a2df3d1224c8f7ed063be4b69966753d7e7c408c))
* **KAMP-390:** Bandcamp collection mode — stream vs. download ([#469](https://github.com/eightyeighteyes/kamp/issues/469)) ([1187863](https://github.com/eightyeighteyes/kamp/commit/11878632ddae6c4908afbcdabe1186b76f0bdb3c))
* **KAMP-393:** custom version tag for tester builds + version in preferences ([#485](https://github.com/eightyeighteyes/kamp/issues/485)) ([5f16eb3](https://github.com/eightyeighteyes/kamp/commit/5f16eb35aaabbef33df5d263a175be6f4d9ff6f4))
* **KAMP-394:** suppress new-arrival glow on initial Bandcamp sync ([#491](https://github.com/eightyeighteyes/kamp/issues/491)) ([b3e4015](https://github.com/eightyeighteyes/kamp/commit/b3e4015ed4bd3a44bf95ab41458d7581d3485670))
* **KAMP-397:** prefer mp3-v0 over mp3-128 when streaming ([#484](https://github.com/eightyeighteyes/kamp/issues/484)) ([a4b2261](https://github.com/eightyeighteyes/kamp/commit/a4b2261eeba80bbb1b300a27bddd377938c213ec))
* **KAMP-398:** keep Bandcamp icon in status rail after logout ([#493](https://github.com/eightyeighteyes/kamp/issues/493)) ([5cabce0](https://github.com/eightyeighteyes/kamp/commit/5cabce027956d9a88a4b103be05c3b3eb2e00516))
* **KAMP-399:** track and album duration display ([#508](https://github.com/eightyeighteyes/kamp/issues/508)) ([48ded17](https://github.com/eightyeighteyes/kamp/commit/48ded1706c9cfe9ea765c6d12e817117a7c70184))
* **KAMP-400:** download indicator on Album Card — brightness pulse + frosted glass art blur ([#488](https://github.com/eightyeighteyes/kamp/issues/488)) ([95e0b8e](https://github.com/eightyeighteyes/kamp/commit/95e0b8eaff8c20e3ad009127c70a97de5a6a7572))
* **KAMP-402:** prefetch album art during stream sync ([#489](https://github.com/eightyeighteyes/kamp/issues/489)) ([c8d6a73](https://github.com/eightyeighteyes/kamp/commit/c8d6a73852b3041c041ba8b0c2f0b1180e3cf065))
* **KAMP-403:** remote search — source filter in SearchView + SourceControl in toolbar ([#487](https://github.com/eightyeighteyes/kamp/issues/487)) ([9d36f83](https://github.com/eightyeighteyes/kamp/commit/9d36f8378cd5172ab3b81cf6fe83de185d834014))
* **KAMP-404:** stream albums into library incrementally during first sync ([#490](https://github.com/eightyeighteyes/kamp/issues/490)) ([3d6db40](https://github.com/eightyeighteyes/kamp/commit/3d6db40c1b074bf8eb8e713beccae19ce94e6ec7))
* **KAMP-406:** gapless playback for remote (Bandcamp streaming) tracks ([#494](https://github.com/eightyeighteyes/kamp/issues/494)) ([4aeab43](https://github.com/eightyeighteyes/kamp/commit/4aeab433be9c75af7c3712e9fb5e249853af1b96))
* **KAMP-408:** serialize Bandcamp album downloads to prevent rate limiting ([#496](https://github.com/eightyeighteyes/kamp/issues/496)) ([440db5f](https://github.com/eightyeighteyes/kamp/commit/440db5f05e8fa6e8ab88107a8ce4b68123708faa))
* **KAMP-413:** replace download icon with new design; use it in context menu ([#502](https://github.com/eightyeighteyes/kamp/issues/502)) ([f246b6e](https://github.com/eightyeighteyes/kamp/commit/f246b6eb6b8c6ed7a472f97780d872ef0ca5b7c9))
* **KAMP-418:** promote albums to first-class entity — schema v24 ([#497](https://github.com/eightyeighteyes/kamp/issues/497)) ([50b2a67](https://github.com/eightyeighteyes/kamp/commit/50b2a67c9f43f04a2cf3fe4b5863dae6f66c57ea))
* **KAMP-421:** set poll_interval_minutes to 15 when onboarding in stream mode ([#503](https://github.com/eightyeighteyes/kamp/issues/503)) ([2f68271](https://github.com/eightyeighteyes/kamp/commit/2f68271ba9863100afe055b21aa2bca7d64151fe))
* **KAMP-423:** show pre-order status on streaming albums ([#505](https://github.com/eightyeighteyes/kamp/issues/505)) ([359e0f9](https://github.com/eightyeighteyes/kamp/commit/359e0f9356c8a5e5250aea6fdfa610d15c67fe66))
* **KAMP-424:** stream pre-orders for download-mode users; inherit play counts on release ([#506](https://github.com/eightyeighteyes/kamp/issues/506)) ([a1b58a9](https://github.com/eightyeighteyes/kamp/commit/a1b58a908d145acc54a25fa031a7a0f1b04e9761))
* **KAMP-427:** transport title/artist/album as nav links ([#509](https://github.com/eightyeighteyes/kamp/issues/509)) ([cf0d992](https://github.com/eightyeighteyes/kamp/commit/cf0d99285366eb719c23ad6cdd36cfac9948f0b2))
* **KAMP-428:** gear icon opens Preferences; delete PanelPicker ([#510](https://github.com/eightyeighteyes/kamp/issues/510)) ([c33e37f](https://github.com/eightyeighteyes/kamp/commit/c33e37f33d053f193dbf150b5f1c2bee655e813c))
* **KAMP-429:** add share button and hero context menu to album page ([#513](https://github.com/eightyeighteyes/kamp/issues/513)) ([d82cfa6](https://github.com/eightyeighteyes/kamp/commit/d82cfa63d596c637b12a60c03b0180853d33e5b9))


### Bug Fixes

* **KAMP-391:** move hideTimerRef cancel into show() to fix phantom tooltip ([#512](https://github.com/eightyeighteyes/kamp/issues/512)) ([3ff0537](https://github.com/eightyeighteyes/kamp/commit/3ff0537fce77c366d1af81a3c5c415d5effccbc5))
* **KAMP-392:** extrapolate progress bar position when mpv time-pos events stall ([#495](https://github.com/eightyeighteyes/kamp/issues/495)) ([1f063d9](https://github.com/eightyeighteyes/kamp/commit/1f063d9f4646eec55c55f98505749c95edb56c5e))
* **KAMP-396:** resolve stream URL on EOF auto-advance for remote tracks ([#478](https://github.com/eightyeighteyes/kamp/issues/478)) ([e841a4c](https://github.com/eightyeighteyes/kamp/commit/e841a4cdcfcf7e552920aa440a82201e8a73db8c))
* **KAMP-401:** preserve remote tracks in queue across restarts ([#486](https://github.com/eightyeighteyes/kamp/issues/486)) ([92200e7](https://github.com/eightyeighteyes/kamp/commit/92200e7ea3f13f8646d4d4031797299bed46cdb7))
* **KAMP-411:** strip backslashes in remote art lookup; hide img on load error ([#504](https://github.com/eightyeighteyes/kamp/issues/504)) ([5d0738e](https://github.com/eightyeighteyes/kamp/commit/5d0738e808227ce17a8bd9891d821cad4a410dd9))
* **KAMP-412:** dedup c-typed collection items shadowed by a p-typed entry ([#500](https://github.com/eightyeighteyes/kamp/issues/500)) ([5d28fa6](https://github.com/eightyeighteyes/kamp/commit/5d28fa67cbad9d0ef17109da85cc0ad8eb02f387))
* **KAMP-415:** replace SearchAlbumCard with canonical AlbumCard in search results ([#499](https://github.com/eightyeighteyes/kamp/issues/499)) ([d0e0f77](https://github.com/eightyeighteyes/kamp/commit/d0e0f77063f282d7c4ac7d6ca5701ac78128848c))
* **KAMP-419:** propagate track mutations to albums entity; catch rename collision ([#498](https://github.com/eightyeighteyes/kamp/issues/498)) ([1734157](https://github.com/eightyeighteyes/kamp/commit/1734157cd338776bd90395a26023d74f4d191e33))
* **KAMP-422:** pass pause=yes in loadfile options to prevent streaming autoplay on startup ([#501](https://github.com/eightyeighteyes/kamp/issues/501)) ([5141186](https://github.com/eightyeighteyes/kamp/commit/51411868a61f96ebd2a58b6e27fd2ff286f38e5d))
* **KAMP-425:** hide 'Reveal in Finder' for streaming-only tracks ([#515](https://github.com/eightyeighteyes/kamp/issues/515)) ([0f6e2be](https://github.com/eightyeighteyes/kamp/commit/0f6e2beb4159acb1ba2a627602768dd805db37a9))
* **KAMP-430:** add windowsHide:true to all subprocess spawns ([#517](https://github.com/eightyeighteyes/kamp/issues/517)) ([acdbdd4](https://github.com/eightyeighteyes/kamp/commit/acdbdd4e1e4974da4203904312e0096a8c7c8b81))

## [1.21.0](https://github.com/eightyeighteyes/kamp/compare/v1.20.0...v1.21.0) (2026-05-29)


### Features

* **KAMP-260:** replace native title= with custom tooltip system ([#451](https://github.com/eightyeighteyes/kamp/issues/451)) ([27a1c02](https://github.com/eightyeighteyes/kamp/commit/27a1c027c3dff0c08d3f09fcd43f6b334cafbfad))
* **KAMP-294:** library sort dropdown, sticky filter rail, and favorites filtering ([#450](https://github.com/eightyeighteyes/kamp/issues/450)) ([3551ec4](https://github.com/eightyeighteyes/kamp/commit/3551ec4b8d11f19df83074de138fbba03246fd8a))
* **KAMP-349:** remove launchd service management dead code ([#452](https://github.com/eightyeighteyes/kamp/issues/452)) ([5883094](https://github.com/eightyeighteyes/kamp/commit/5883094879820bd20c00ee3859d3b02f3c86ad47))
* **KAMP-353:** shuffle and repeat transport bar buttons ([#449](https://github.com/eightyeighteyes/kamp/issues/449)) ([60ea18b](https://github.com/eightyeighteyes/kamp/commit/60ea18bb4409e90e79ea83ded77d18f6f351b1df))
* **KAMP-355:** remove single or selected tracks from queue ([#454](https://github.com/eightyeighteyes/kamp/issues/454)) ([2313ab7](https://github.com/eightyeighteyes/kamp/commit/2313ab76a6eb64aa03e589a2bde01a25533c2beb))
* **KAMP-356:** multi-select queue ([#453](https://github.com/eightyeighteyes/kamp/issues/453)) ([dffc3a5](https://github.com/eightyeighteyes/kamp/commit/dffc3a5a8c7dc28746c717d681fda8ef9be8cf40))
* **KAMP-358:** resizable album page hero via Liner Notes drag handle ([#457](https://github.com/eightyeighteyes/kamp/issues/457)) ([52036f7](https://github.com/eightyeighteyes/kamp/commit/52036f72fdab3b951fceee46e5f77b8f5f62bcd7))
* **KAMP-359:** collapsible history section in queue panel ([#456](https://github.com/eightyeighteyes/kamp/issues/456)) ([ace843d](https://github.com/eightyeighteyes/kamp/commit/ace843da5755896feb7fbf867b91e4766143637f))
* **KAMP-361:** Queue Next context menu item ([#455](https://github.com/eightyeighteyes/kamp/issues/455)) ([e34f648](https://github.com/eightyeighteyes/kamp/commit/e34f64869bc1b4205148c00e0465950435d3b489))
* **KAMP-362:** resizable queue panel via left-edge drag handle ([#458](https://github.com/eightyeighteyes/kamp/issues/458)) ([f967e5f](https://github.com/eightyeighteyes/kamp/commit/f967e5f9dc68c3539fb3eae215e9dfd7f74d86b9))
* **KAMP-363:** resizable artist panel via right-edge drag handle ([#459](https://github.com/eightyeighteyes/kamp/issues/459)) ([29a6739](https://github.com/eightyeighteyes/kamp/commit/29a6739622c311e2cc183f33b1e042037089d686))
* **KAMP-364:** apply library filters to search view albums and tracks ([#462](https://github.com/eightyeighteyes/kamp/issues/462)) ([3213426](https://github.com/eightyeighteyes/kamp/commit/3213426f05fdbe06a5da21e2592d11c35e560910))
* **KAMP-365:** update last_played on track start, not on EOF ([#460](https://github.com/eightyeighteyes/kamp/issues/460)) ([3cfaea3](https://github.com/eightyeighteyes/kamp/commit/3cfaea322cfa65270a61aa4cc13f2153569db145))


### Bug Fixes

* **KAMP-350:** set MACOSX_DEPLOYMENT_TARGET=11.0 for mpv; trust KAMP_MPV_BIN unconditionally ([#444](https://github.com/eightyeighteyes/kamp/issues/444)) ([4c29251](https://github.com/eightyeighteyes/kamp/commit/4c2925137e631ace6eb90f5c211b4bfc3a206121))
* **KAMP-366:** remove animated scroll from history section ([#461](https://github.com/eightyeighteyes/kamp/issues/461)) ([6287a10](https://github.com/eightyeighteyes/kamp/commit/6287a109b5c773e42942085f67eebe726c3fac5c))
* prevent hero image from being draggable on album page ([#446](https://github.com/eightyeighteyes/kamp/issues/446)) ([0a56dd7](https://github.com/eightyeighteyes/kamp/commit/0a56dd70b8912393a83ca441954568ee1e0065a5))

## [1.20.0](https://github.com/eightyeighteyes/kamp/compare/v1.19.0...v1.20.0) (2026-05-21)


### Features

* **KAMP-230:** MusicBrainz fetch & compare in album edit mode ([#426](https://github.com/eightyeighteyes/kamp/issues/426)) ([93fafaa](https://github.com/eightyeighteyes/kamp/commit/93fafaa2620ef778b484a19045d2774304207abf))
* **KAMP-231:** MusicBrainz candidate navigation ([#427](https://github.com/eightyeighteyes/kamp/issues/427)) ([edd4ce0](https://github.com/eightyeighteyes/kamp/commit/edd4ce0506c2ab0fa938289d4de16ac278035aa0))
* **KAMP-273:** add bonus dynamic and static strings for onboarding ([#436](https://github.com/eightyeighteyes/kamp/issues/436)) ([4f4ebe4](https://github.com/eightyeighteyes/kamp/commit/4f4ebe4b48def444fc822e690eb6696d42c3e7d5))
* **KAMP-319:** real-time per-channel audio levels via mpv stdout ([#400](https://github.com/eightyeighteyes/kamp/issues/400)) ([a601f4a](https://github.com/eightyeighteyes/kamp/commit/a601f4a987bd75f3d50fb163c775449efbb38b59))
* **KAMP-320:** StereoRackModule shell — context, rAF loop, Zustand level subscription ([#409](https://github.com/eightyeighteyes/kamp/issues/409)) ([ed53c0b](https://github.com/eightyeighteyes/kamp/commit/ed53c0b3ae5d4f8e85237adc7bf0aa6cc047e6a8))
* **KAMP-321:** VUMeter component — 24-segment layout, zone coloring, design tokens ([#410](https://github.com/eightyeighteyes/kamp/issues/410)) ([536d7a3](https://github.com/eightyeighteyes/kamp/commit/536d7a329efdb020e03e1b4cd9c691ce885f014d))
* **KAMP-322:** VU meter imperative draw — levelDb → segments, 18dB/sec decay ([#411](https://github.com/eightyeighteyes/kamp/issues/411)) ([0ccd92c](https://github.com/eightyeighteyes/kamp/commit/0ccd92c5172bad666626fdb7e89a749497eef6c7))
* **KAMP-323:** VU meter peak hold — 1.5s hold, 600ms CSS fade ([#412](https://github.com/eightyeighteyes/kamp/issues/412)) ([e9c0a55](https://github.com/eightyeighteyes/kamp/commit/e9c0a55b96e25840d6cadd66cacea7f76341bc4e))
* **KAMP-324:** Oscilloscope canvas — HiDPI, ResizeObserver, parametric waveform ([#413](https://github.com/eightyeighteyes/kamp/issues/413)) ([5c5f082](https://github.com/eightyeighteyes/kamp/commit/5c5f082c73b28afa54dbef938d5660e92848d62e))
* **KAMP-325:** TrackDisplay layout — monospace 11px, artist/title/time, format badge ([#414](https://github.com/eightyeighteyes/kamp/issues/414)) ([d531f46](https://github.com/eightyeighteyes/kamp/commit/d531f46a5b428ae51f7c16cb28e41fce490a04f8))
* **KAMP-326:** TrackDisplay scroll state machine ([#415](https://github.com/eightyeighteyes/kamp/issues/415)) ([8965b18](https://github.com/eightyeighteyes/kamp/commit/8965b1841757d09c51eb7266eb064a100da64ca3))
* **KAMP-327:** Container query compact variant — VU stacking, oscilloscope collapse ([#419](https://github.com/eightyeighteyes/kamp/issues/419)) ([97d4e68](https://github.com/eightyeighteyes/kamp/commit/97d4e68f373ec9b66aaae069c59e59a2237af3f2))
* **KAMP-328:** Cold Boot Calibration — VU sweep, oscilloscope sine, INIT stamp ([#416](https://github.com/eightyeighteyes/kamp/issues/416)) ([a1a75c6](https://github.com/eightyeighteyes/kamp/commit/a1a75c696efccc88b8cd1e9b3620f038f8672cec))
* **KAMP-329:** Pause Pendulum — oscilloscope drift, half-rate cursor blink, VU decay ([#421](https://github.com/eightyeighteyes/kamp/issues/421)) ([723208b](https://github.com/eightyeighteyes/kamp/commit/723208b55fd37c524bbefbbfd01b5b38e154c943))
* **KAMP-330:** Dead Air — thermal noise, blinking cursor, --:-- display ([#417](https://github.com/eightyeighteyes/kamp/issues/417)) ([fcc0dde](https://github.com/eightyeighteyes/kamp/commit/fcc0ddee602fbba6868bc7a58dcd3a1e50928733))
* **KAMP-332:** First Track of the Day — localStorage date compare, 8s date line ([#418](https://github.com/eightyeighteyes/kamp/issues/418)) ([02eafdf](https://github.com/eightyeighteyes/kamp/commit/02eafdf8ce6d8be2de40bead9ea1343a64007fdb))
* **KAMP-334:** Stereo Rack polish — remove bottom pad, add to default setup ([#423](https://github.com/eightyeighteyes/kamp/issues/423)) ([e0446e9](https://github.com/eightyeighteyes/kamp/commit/e0446e9d886e9506c101a4e590ee73be3df9d74d))
* **KAMP-336:** Stereo Rack preferences ([#422](https://github.com/eightyeighteyes/kamp/issues/422)) ([c847f2b](https://github.com/eightyeighteyes/kamp/commit/c847f2bcdce2c3815fdfa5007eaeaa6d0f2bf2a0))
* **KAMP-339:** clear search when navigating to a view tab ([#425](https://github.com/eightyeighteyes/kamp/issues/425)) ([b1d5d58](https://github.com/eightyeighteyes/kamp/commit/b1d5d58b7adaddcd22c7720b13b2fd96e8e27491))
* **KAMP-341:** fetch album art from iTunes Search API ([#430](https://github.com/eightyeighteyes/kamp/issues/430)) ([98428b8](https://github.com/eightyeighteyes/kamp/commit/98428b8dfaba41fefbe01c22d99c18a43ecb9c6c))
* **KAMP-342/348:** in-app update notification banner and release notes modal ([#439](https://github.com/eightyeighteyes/kamp/issues/439)) ([4862ba3](https://github.com/eightyeighteyes/kamp/commit/4862ba3cd60795255abbd0eba02912eb82396b3b))
* **KAMP-344:** local file album art ([#432](https://github.com/eightyeighteyes/kamp/issues/432)) ([ec51d09](https://github.com/eightyeighteyes/kamp/commit/ec51d098b33eda4b57af2691ace45ab05a38f95a))
* **KAMP-345:** COV link in album art modal ([#433](https://github.com/eightyeighteyes/kamp/issues/433)) ([5cef5eb](https://github.com/eightyeighteyes/kamp/commit/5cef5ebcaddae36f7cc96a29341368118fc10e60))
* **KAMP-347:** add Discord link to Preferences About section ([#441](https://github.com/eightyeighteyes/kamp/issues/441)) ([ad99abb](https://github.com/eightyeighteyes/kamp/commit/ad99abbc68e8b23d554655a76689bef6ec79e3ef))
* **KAMP-82:** save album art as cover file or embedded per preference ([#435](https://github.com/eightyeighteyes/kamp/issues/435)) ([45661e2](https://github.com/eightyeighteyes/kamp/commit/45661e2028d8576feef8e201b77988e87d341279))
* oscilloscope standing-wave with transient reactivity ([#420](https://github.com/eightyeighteyes/kamp/issues/420)) ([a60f4f4](https://github.com/eightyeighteyes/kamp/commit/a60f4f42ec2567a1a1f2f0dc649a9e4c63db41a9))


### Bug Fixes

* **KAMP-317, KAMP-80:** rename MusicBrainz Release Id → Album Id (Picard canonical) ([#428](https://github.com/eightyeighteyes/kamp/issues/428)) ([8777a99](https://github.com/eightyeighteyes/kamp/commit/8777a99fd3e49574c5435753235be4b1e9c2ab54))
* **KAMP-335:** start playback when add/play-next called with no track loaded ([#424](https://github.com/eightyeighteyes/kamp/issues/424)) ([f831b36](https://github.com/eightyeighteyes/kamp/commit/f831b36d01a4ac88ba7e06c0b5a31181c4c64766))
* **KAMP-338:** gate artist panel render on library view ([#437](https://github.com/eightyeighteyes/kamp/issues/437)) ([abec303](https://github.com/eightyeighteyes/kamp/commit/abec303dc58c506ca03785e6f31b4e6ecd3f4b85))
* **KAMP-341:** post-review corrections to album art fetch ([#431](https://github.com/eightyeighteyes/kamp/issues/431)) ([b6f37a1](https://github.com/eightyeighteyes/kamp/commit/b6f37a1253f7674b90db84ba8c6436251001dd25))
* **KAMP-346:** use FavoriteIcon with inverted prop in album and track context menus ([#438](https://github.com/eightyeighteyes/kamp/issues/438)) ([b40a137](https://github.com/eightyeighteyes/kamp/commit/b40a1373f2b22ff49ca59ad6ab1e65fdd5854d3e))


### Documentation

* update readme ([#434](https://github.com/eightyeighteyes/kamp/issues/434)) ([f752bb8](https://github.com/eightyeighteyes/kamp/commit/f752bb8adfc4d1c051489b8b8adfe62add0123d3))

## [1.19.0](https://github.com/eightyeighteyes/kamp/compare/v1.18.0...v1.19.0) (2026-05-16)


### Features

* **KAMP-303:** Liner Notes panel — genre, label, and year in album view ([#399](https://github.com/eightyeighteyes/kamp/issues/399)) ([464bb11](https://github.com/eightyeighteyes/kamp/commit/464bb11e314dbc6035ccf8c7035b0909160cc008))
* **KAMP-308:** album title and artist rename with cascading file fan-out ([#397](https://github.com/eightyeighteyes/kamp/issues/397)) ([eaa1162](https://github.com/eightyeighteyes/kamp/commit/eaa11627d949660ad3d77a952d2e7586c131b3f6))
* **KAMP-309:** defer tag/rename ops for currently-playing tracks ([#398](https://github.com/eightyeighteyes/kamp/issues/398)) ([567c196](https://github.com/eightyeighteyes/kamp/commit/567c196ab568d29a554f1202ff7c9473b99faa82))
* rename track file on disk after tag edit (KAMP-307) ([#396](https://github.com/eightyeighteyes/kamp/issues/396)) ([72e1d37](https://github.com/eightyeighteyes/kamp/commit/72e1d372020be30563e437cf6946658d9c45cbe5))
* **ui:** add Status Rail to nav bar, visible on all views (KAMP-302) ([#390](https://github.com/eightyeighteyes/kamp/issues/390)) ([9768c50](https://github.com/eightyeighteyes/kamp/commit/9768c503d8ace5d289a7263c114a456395d73c01))
* **ui:** Edit/Done toggle on album-page breadcrumb (KAMP-305) ([#395](https://github.com/eightyeighteyes/kamp/issues/395)) ([ec5d54d](https://github.com/eightyeighteyes/kamp/commit/ec5d54d3075a5651b10f34057f45dbc313379d28))


### Bug Fixes

* **ui:** hide artist panel on all non-library views (KAMP-310) ([#391](https://github.com/eightyeighteyes/kamp/issues/391)) ([ac8601e](https://github.com/eightyeighteyes/kamp/commit/ac8601e01758d7575946cabf3d5e6d0a69d68f3c))
* **ui:** pin preferences dialog to fixed height so geometry doesn't shift between tabs (KAMP-233) ([#388](https://github.com/eightyeighteyes/kamp/issues/388)) ([f154b18](https://github.com/eightyeighteyes/kamp/commit/f154b18ed9d39e1d9635e92c419a2e232d714b58))
* **ui:** remove translateY lift on album-card hover (KAMP-299) ([#386](https://github.com/eightyeighteyes/kamp/issues/386)) ([3013457](https://github.com/eightyeighteyes/kamp/commit/30134578f2f81a8ab426491f208874cc0a05944e))
* **ui:** replace glyph play/pause/favorite icons with SVGs (KAMP-301) ([#389](https://github.com/eightyeighteyes/kamp/issues/389)) ([26918ef](https://github.com/eightyeighteyes/kamp/commit/26918efd8b217b28854ccbe0941f62384ce257a4))
* **ui:** retry indefinitely in packaged mode to survive Defender cold start (KAMP-300) ([#392](https://github.com/eightyeighteyes/kamp/issues/392)) ([39d3b86](https://github.com/eightyeighteyes/kamp/commit/39d3b862f7be473e71766feb5a35e36e819d0a72))
* **ui:** set correct publisher and homepage in package.json (KAMP-311) ([#393](https://github.com/eightyeighteyes/kamp/issues/393)) ([ac81ea8](https://github.com/eightyeighteyes/kamp/commit/ac81ea8170393450641d14cab42f6e912c020976))

## [1.18.0](https://github.com/eightyeighteyes/kamp/compare/v1.17.0...v1.18.0) (2026-05-13)


### Features

* **ci:** Windows code signing via Azure Trusted Signing (KAMP-279) ([#385](https://github.com/eightyeighteyes/kamp/issues/385)) ([e2d4c99](https://github.com/eightyeighteyes/kamp/commit/e2d4c99e64aa867e68862a5bc623dfe64586dd14))
* **search:** boost favorite tracks and albums to top of results (KAMP-295) ([#383](https://github.com/eightyeighteyes/kamp/issues/383)) ([0fc8ebe](https://github.com/eightyeighteyes/kamp/commit/0fc8ebeaa412d215e6cb09f6482da8c46aaba161))
* **ui:** album favorites — heart button + card badge (KAMP-293) ([#382](https://github.com/eightyeighteyes/kamp/issues/382)) ([8345de3](https://github.com/eightyeighteyes/kamp/commit/8345de37008751a21ac23b7c6560c4d24bc29235))
* **ui:** breadcrumb nav in album view (KAMP-236) ([#379](https://github.com/eightyeighteyes/kamp/issues/379)) ([54a5e7c](https://github.com/eightyeighteyes/kamp/commit/54a5e7c5e1ec6002c381b51a4f98064c5d1ad95b))
* **ui:** clicking Library tab resets to All Artists (KAMP-297) ([#381](https://github.com/eightyeighteyes/kamp/issues/381)) ([e159d17](https://github.com/eightyeighteyes/kamp/commit/e159d17f2f7d4167cd47e376db38b5fb345d0cb3))
* **ui:** play button toggles pause on current album (KAMP-296) ([#380](https://github.com/eightyeighteyes/kamp/issues/380)) ([57935f6](https://github.com/eightyeighteyes/kamp/commit/57935f628abdd246ae0c8e67832eb5b08093cf95))
* **ui:** queue and play-next buttons on album page (KAMP-298) ([#384](https://github.com/eightyeighteyes/kamp/issues/384)) ([6fffcec](https://github.com/eightyeighteyes/kamp/commit/6fffceced9165ba1a654117a5e6435252a4b9936))
* **ui:** replace ♥ glyphs with shared FavoriteIcon SVG (KAMP-234) ([#378](https://github.com/eightyeighteyes/kamp/issues/378)) ([b9824e8](https://github.com/eightyeighteyes/kamp/commit/b9824e8735cf674bd1fc13175eb38638e1b41dcd))
* **windows:** bootstrap dev env + Windows CI (KAMP-281, KAMP-36) ([#361](https://github.com/eightyeighteyes/kamp/issues/361)) ([ad2416e](https://github.com/eightyeighteyes/kamp/commit/ad2416e8d17b53144dabf4f256f874b85c77275c))
* **windows:** build pipeline for NSIS installer (KAMP-278) ([#363](https://github.com/eightyeighteyes/kamp/issues/363)) ([86fff9b](https://github.com/eightyeighteyes/kamp/commit/86fff9b49a69e571c1e45abeff0ecc253be7359d))
* **windows:** DPAPI credential storage + login fix (KAMP-280/282) ([#367](https://github.com/eightyeighteyes/kamp/issues/367)) ([ccfbbd0](https://github.com/eightyeighteyes/kamp/commit/ccfbbd0f67478887262e43b5afdc647aa20055d7))
* **windows:** SMTC media keys + Now Playing widget (KAMP-56) ([#375](https://github.com/eightyeighteyes/kamp/issues/375)) ([1e21ca2](https://github.com/eightyeighteyes/kamp/commit/1e21ca2149485f278f62e714969432464213e65a))


### Bug Fixes

* **daemon:** suppress album-art access-log noise (KAMP-288) ([#369](https://github.com/eightyeighteyes/kamp/issues/369)) ([f3016b7](https://github.com/eightyeighteyes/kamp/commit/f3016b711d73602f28e60c69d4add452db00456e))
* **playback:** narrow mpv-engine lock + async scrobbler + state-reset (KAMP-284) ([#376](https://github.com/eightyeighteyes/kamp/issues/376)) ([2c48709](https://github.com/eightyeighteyes/kamp/commit/2c48709cd92f64f6cf89f138b249d6845bdb62c8))
* **ui:** replace transport-bar system glyphs with inline SVGs (KAMP-291) ([#377](https://github.com/eightyeighteyes/kamp/issues/377)) ([293fe25](https://github.com/eightyeighteyes/kamp/commit/293fe25a01e19919c4c7dc47294ef8b2b05d9f0a))
* **windows:** block Windows system roots in library/watch-folder validation (KAMP-285) ([#372](https://github.com/eightyeighteyes/kamp/issues/372)) ([8c4d298](https://github.com/eightyeighteyes/kamp/commit/8c4d2981110dd24dc84172628e1305c81afcc71a))
* **windows:** bundled node binary resolution on win32 (KAMP-287) ([#374](https://github.com/eightyeighteyes/kamp/issues/374)) ([ebceb72](https://github.com/eightyeighteyes/kamp/commit/ebceb72b752e280aaee61f0ba094f9505c441fc5))
* **windows:** kill orphan mpv via Job Object (KAMP-283) ([#365](https://github.com/eightyeighteyes/kamp/issues/365)) ([3e28f2f](https://github.com/eightyeighteyes/kamp/commit/3e28f2fec29334584a96455669c0a9fadbc5f102))
* **windows:** route Bandcamp API through Electron proxy in dev too (KAMP-290) ([#368](https://github.com/eightyeighteyes/kamp/issues/368)) ([60128ff](https://github.com/eightyeighteyes/kamp/commit/60128ff840aa41fa0bcd38d0a22a7a9c9bc09af3))
* **windows:** set NSIS install dir to "Kamp" (KAMP-286) ([#371](https://github.com/eightyeighteyes/kamp/issues/371)) ([c10aab5](https://github.com/eightyeighteyes/kamp/commit/c10aab530d0cca7506e2ba27a754a496bf5ee013))
* **windows:** suppress native title bar (KAMP-289) ([#370](https://github.com/eightyeighteyes/kamp/issues/370)) ([1317e13](https://github.com/eightyeighteyes/kamp/commit/1317e1313d0e6dd973fda713cd75e07c78f0067e))


### Documentation

* **windows:** defer code signing, capture option matrix (KAMP-279) ([#364](https://github.com/eightyeighteyes/kamp/issues/364)) ([a82ceae](https://github.com/eightyeighteyes/kamp/commit/a82ceae6c61915d57a4024de4b2346650c6b4233))

## [1.17.0](https://github.com/eightyeighteyes/kamp/compare/v1.16.0...v1.17.0) (2026-05-05)


### Features

* **ui:** add Favorite toggle to queue context menu (KAMP-264) ([#357](https://github.com/eightyeighteyes/kamp/issues/357)) ([013c2cc](https://github.com/eightyeighteyes/kamp/commit/013c2ccd0e002d21dc785ab2e08a2595bee6d7f5))
* **ui:** add module inline from Base Kamp edit mode (KAMP-254) ([#340](https://github.com/eightyeighteyes/kamp/issues/340)) ([7935485](https://github.com/eightyeighteyes/kamp/commit/793548594e6c1566aadd72236d0e73642c922984))
* **ui:** boring highlight style — static blue ribbon NEW→wow! (KAMP-266) ([#350](https://github.com/eightyeighteyes/kamp/issues/350)) ([4b29627](https://github.com/eightyeighteyes/kamp/commit/4b296274cef2952a4e87c6f8e02737433b4d030f))
* **ui:** dismiss new arrival highlight after first play (KAMP-275) ([#356](https://github.com/eightyeighteyes/kamp/issues/356)) ([68e66ca](https://github.com/eightyeighteyes/kamp/commit/68e66ca818b681ef91712f0e7eaea9b900e74c9b))
* **ui:** fall back to most-recently-added when New Arrivals window is empty (KAMP-274) ([#358](https://github.com/eightyeighteyes/kamp/issues/358)) ([7cea8ba](https://github.com/eightyeighteyes/kamp/commit/7cea8baa0f3767de452412c22f38f2eb673eeb91))
* **ui:** highlight preferences — enable/disable, day window, style picker (KAMP-263) ([#348](https://github.com/eightyeighteyes/kamp/issues/348)) ([b546245](https://github.com/eightyeighteyes/kamp/commit/b5462458c85d39824b356d4fd365540df9929d1e))
* **ui:** inline Base Kamp module configuration (KAMP-259) ([#337](https://github.com/eightyeighteyes/kamp/issues/337)) ([30118e9](https://github.com/eightyeighteyes/kamp/commit/30118e9198582bafa6dbe89bed9e710609773eb9))
* **ui:** module drag handles for inline reordering (KAMP-232) ([#338](https://github.com/eightyeighteyes/kamp/issues/338)) ([4a3906a](https://github.com/eightyeighteyes/kamp/commit/4a3906a25ffed722092ce4450002fdc1cf21d1ed))
* **ui:** New Arrivals live update on library change (KAMP-241) ([#342](https://github.com/eightyeighteyes/kamp/issues/342)) ([7aa617f](https://github.com/eightyeighteyes/kamp/commit/7aa617fdbfe77c8a8741b384a6d8fba1599a17d5))
* **ui:** newmoji highlight style — 🆕 badge with idle bob + hover pop (KAMP-265) ([#349](https://github.com/eightyeighteyes/kamp/issues/349)) ([0fbf278](https://github.com/eightyeighteyes/kamp/commit/0fbf278ed525353e5b363777c8c202b79bdbcb13))
* **ui:** pressed highlight — white vinyl glint + breathing ring (KAMP-269) ([#353](https://github.com/eightyeighteyes/kamp/issues/353)) ([555b36e](https://github.com/eightyeighteyes/kamp/commit/555b36ee2a5093498aef93041ac5412a9cda4761))
* **ui:** proud highlight — Progress Pride barber pole (KAMP-268) ([#352](https://github.com/eightyeighteyes/kamp/issues/352)) ([6e3eef5](https://github.com/eightyeighteyes/kamp/commit/6e3eef5e68e5a1718fd5112f5eedc3fcdc6a700b))
* **ui:** remove module button on Base Kamp inline toolbar (KAMP-255) ([#339](https://github.com/eightyeighteyes/kamp/issues/339)) ([4c3d3f5](https://github.com/eightyeighteyes/kamp/commit/4c3d3f574dc1b43eec571270e8db668e988f36fc))
* **ui:** shiny golden aura + shimmer for albums added in the past 3 days (KAMP-57) ([#347](https://github.com/eightyeighteyes/kamp/issues/347)) ([32f117d](https://github.com/eightyeighteyes/kamp/commit/32f117d5ce82fe23350f601ef6efeaac1235444c))
* **ui:** static highlight — electrical spark crackle on new arrivals (KAMP-271) ([#355](https://github.com/eightyeighteyes/kamp/issues/355)) ([6f4fdf6](https://github.com/eightyeighteyes/kamp/commit/6f4fdf65f3901587789f47e6f4ce6f3de4b7d55d))
* **ui:** Top Albums module for Base Kamp (KAMP-256) ([#341](https://github.com/eightyeighteyes/kamp/issues/341)) ([770cc03](https://github.com/eightyeighteyes/kamp/commit/770cc038f921855c3572f9c911630c215b223455))
* **ui:** vaporwave highlight — neon halo + CRT scan-line overlay (KAMP-267) ([#351](https://github.com/eightyeighteyes/kamp/issues/351)) ([5343035](https://github.com/eightyeighteyes/kamp/commit/53430351ab1e14406b4aa641fd662197dc9072d3))


### Bug Fixes

* **playback:** remove gapless lookahead before seeking to prevent seek bar freeze ([#344](https://github.com/eightyeighteyes/kamp/issues/344)) ([12abc20](https://github.com/eightyeighteyes/kamp/commit/12abc2093062a954413e5c67540487e90747d7c6))
* **playback:** reset position/duration on file-loaded to re-arm gapless lookahead (KAMP-276) ([#359](https://github.com/eightyeighteyes/kamp/issues/359)) ([6759403](https://github.com/eightyeighteyes/kamp/commit/675940318d9261f555fd45ac573df57210207b8f))
* **playback:** skip preload_next append near end of track to prevent queue freeze ([#345](https://github.com/eightyeighteyes/kamp/issues/345)) ([cbdfd1b](https://github.com/eightyeighteyes/kamp/commit/cbdfd1b6a30c0fe42e18f1ac8292c1deb822b0f4))
* **ui:** add drag-to-queue support for Base Kamp list view items (KAMP-244) ([#335](https://github.com/eightyeighteyes/kamp/issues/335)) ([79810f3](https://github.com/eightyeighteyes/kamp/commit/79810f349df0e3d3fca59509b98557fad50038b5))
* **ui:** fix now-playing ring clipping on first shelf card (KAMP-253) ([#343](https://github.com/eightyeighteyes/kamp/issues/343)) ([05621d9](https://github.com/eightyeighteyes/kamp/commit/05621d9a3bdac8261aaef8f0d3fc0f7dd365f558))

## [1.16.0](https://github.com/eightyeighteyes/kamp/compare/v1.15.0...v1.16.0) (2026-05-03)


### Features

* **ui:** Base Kamp landing view with module registry (KAMP-83) ([#317](https://github.com/eightyeighteyes/kamp/issues/317)) ([99933ec](https://github.com/eightyeighteyes/kamp/commit/99933eca6a02d6235c9e86f1a97967cf96303aed))
* **ui:** configurable count and days window for Recently Added module (KAMP-242) ([#327](https://github.com/eightyeighteyes/kamp/issues/327)) ([4f11035](https://github.com/eightyeighteyes/kamp/commit/4f110359af621b8bcc5fd547fcd01b2e5302d08a))
* **ui:** configurable days window for Last Played module (KAMP-240) ([#326](https://github.com/eightyeighteyes/kamp/issues/326)) ([675f0de](https://github.com/eightyeighteyes/kamp/commit/675f0def66f95d19af928b3433e84262cbd536fe))
* **ui:** Grid view for Base Kamp modules (KAMP-87) ([#322](https://github.com/eightyeighteyes/kamp/issues/322)) ([cb7801e](https://github.com/eightyeighteyes/kamp/commit/cb7801e244e960437ac24b95890a9dfefb22440e))
* **ui:** Last Played module (KAMP-85) ([#320](https://github.com/eightyeighteyes/kamp/issues/320)) ([fb15596](https://github.com/eightyeighteyes/kamp/commit/fb15596cc2b7927cdc35aa98fef535b3d4bcba24))
* **ui:** List view for Base Kamp modules (KAMP-88) ([#325](https://github.com/eightyeighteyes/kamp/issues/325)) ([5796284](https://github.com/eightyeighteyes/kamp/commit/579628427d48b00b61a21531755595434b66f756))
* **ui:** New Arrivals module with shared AlbumCard (KAMP-84) ([#319](https://github.com/eightyeighteyes/kamp/issues/319)) ([0e74b91](https://github.com/eightyeighteyes/kamp/commit/0e74b91eb6c2db84c2da0f3d42ca924dc09eb84a))
* **ui:** Shelf view + display style picker for Base Kamp modules (KAMP-86) ([#321](https://github.com/eightyeighteyes/kamp/issues/321)) ([ea3366e](https://github.com/eightyeighteyes/kamp/commit/ea3366ef1d44c7dafb889a35b26c336b6e168d4d))


### Bug Fixes

* **ci:** expand mypy coverage to kamp_core (KAMP-228) ([#334](https://github.com/eightyeighteyes/kamp/issues/334)) ([f6db394](https://github.com/eightyeighteyes/kamp/commit/f6db39443095ae9200f06954aaef172c8c5dbcc3))
* **server:** add 'home' to active-view allow-list (KAMP-238) ([#323](https://github.com/eightyeighteyes/kamp/issues/323)) ([65df11d](https://github.com/eightyeighteyes/kamp/commit/65df11dcca58b6d8f7fea56c78056de2789d5a03))
* **ui:** add context menu to module List View items (KAMP-243) ([#328](https://github.com/eightyeighteyes/kamp/issues/328)) ([1883f5f](https://github.com/eightyeighteyes/kamp/commit/1883f5f52b3d87d4d7f34d2ed581899e6e7a10f3))
* **ui:** re-fetch Base Kamp modules once server is reachable (KAMP-237) ([#324](https://github.com/eightyeighteyes/kamp/issues/324)) ([7eb7d12](https://github.com/eightyeighteyes/kamp/commit/7eb7d127de265e5da68c6bbe22672a4308c3da09))

## [1.15.0](https://github.com/eightyeighteyes/kamp/compare/v1.14.0...v1.15.0) (2026-05-02)


### Features

* **playback:** gapless track transitions via mpv playlist lookahead (KAMP-30) ([#312](https://github.com/eightyeighteyes/kamp/issues/312)) ([996b72c](https://github.com/eightyeighteyes/kamp/commit/996b72c2e05f6fafc68452c1eaf274d6bebf25ac))


### Bug Fixes

* **ui:** eliminate seek-bar double-seek stutter (KAMP-226) ([#314](https://github.com/eightyeighteyes/kamp/issues/314)) ([b25eac6](https://github.com/eightyeighteyes/kamp/commit/b25eac6fb8363c619601071f79d8f16649cdfdfa))
* **ui:** fixed transport position and add marquee on hover (KAMP-227) ([#316](https://github.com/eightyeighteyes/kamp/issues/316)) ([d0e45b1](https://github.com/eightyeighteyes/kamp/commit/d0e45b1311fa1f75a8fa24b057799394128d9850))

## [1.14.0](https://github.com/eightyeighteyes/kamp/compare/v1.13.1...v1.14.0) (2026-05-01)


### Features

* **ui:** Reveal in Finder / Show in Explorer / Show in Files (KAMP-222) ([#311](https://github.com/eightyeighteyes/kamp/issues/311)) ([c049e99](https://github.com/eightyeighteyes/kamp/commit/c049e99dcfca8ae6527142f4607477d3c2473475))


### Bug Fixes

* **onboarding:** remove default library path so onboarding always shows on fresh install (KAMP-221) ([#308](https://github.com/eightyeighteyes/kamp/issues/308)) ([c78397d](https://github.com/eightyeighteyes/kamp/commit/c78397df62f9849be4d34f5ea658a55ea6ac39f4))
* **ui:** add createDirectory property to library folder picker (KAMP-223) ([#310](https://github.com/eightyeighteyes/kamp/issues/310)) ([5301325](https://github.com/eightyeighteyes/kamp/commit/5301325454f28b0afe7b7e4e6ca3970b35a28324))

## [1.13.1](https://github.com/eightyeighteyes/kamp/compare/v1.13.0...v1.13.1) (2026-05-01)


### Bug Fixes

* **ui:** enable drag-to-queue from search results (TASK-186) ([#304](https://github.com/eightyeighteyes/kamp/issues/304)) ([bb2575a](https://github.com/eightyeighteyes/kamp/commit/bb2575a7f2af4da926f6e9d2af276da5907b97c3))
* **ui:** require double-click to play tracks (TASK-187) ([#306](https://github.com/eightyeighteyes/kamp/issues/306)) ([18ef2fc](https://github.com/eightyeighteyes/kamp/commit/18ef2fc113e322b5db5c86efe39328b71047723c))

## [1.13.0](https://github.com/eightyeighteyes/kamp/compare/v1.12.0...v1.13.0) (2026-04-25)


### Features

* Bandcamp sync status in GUI (TASK-13) ([#288](https://github.com/eightyeighteyes/kamp/issues/288)) ([585e354](https://github.com/eightyeighteyes/kamp/commit/585e35418647471360d068c33d97a865c68fee23))
* Data Protection Keychain to eliminate post-update keychain dialogs (TASK-168) ([#285](https://github.com/eightyeighteyes/kamp/issues/285)) ([87c9d00](https://github.com/eightyeighteyes/kamp/commit/87c9d00ca631828cda1982d2b8087b2e6467db8f))
* pipeline status indicator in UI, deprecate menu bar (TASK-177) ([#289](https://github.com/eightyeighteyes/kamp/issues/289)) ([87f1be9](https://github.com/eightyeighteyes/kamp/commit/87f1be95f3168ce77bd6de0658723896441601a1))
* Re-download all Bandcamp purchases (TASK-173) ([#290](https://github.com/eightyeighteyes/kamp/issues/290)) ([4c72aa4](https://github.com/eightyeighteyes/kamp/commit/4c72aa458716f55e33eb01c4c1128119803ab484))


### Bug Fixes

* sanitize proxy-fetch headers to prevent ByteString crash (TASK-179, TASK-181) ([#292](https://github.com/eightyeighteyes/kamp/issues/292)) ([7e86e0e](https://github.com/eightyeighteyes/kamp/commit/7e86e0e22d01e3ff98dae0962b9a63b27436e692))

## [1.12.0](https://github.com/eightyeighteyes/kamp/compare/v1.11.2...v1.12.0) (2026-04-23)


### Features

* add Last.fm login step to onboarding flow (TASK-170) ([#281](https://github.com/eightyeighteyes/kamp/issues/281)) ([117fa52](https://github.com/eightyeighteyes/kamp/commit/117fa52244afbf433a1707389ac546fef1f9b2ab))
* dynamic rotating strings in onboarding Almost Done screen (TASK-169) ([#283](https://github.com/eightyeighteyes/kamp/issues/283)) ([1bbea71](https://github.com/eightyeighteyes/kamp/commit/1bbea713436a426ca8450705bf28afc620838d61))
* multi-step onboarding flow with animated vinyl record (TASK-139) ([#278](https://github.com/eightyeighteyes/kamp/issues/278)) ([eed2958](https://github.com/eightyeighteyes/kamp/commit/eed29582caff0d4a3f63f2f26633a5354917bbe0))
* onboarding exit polish — "All set!" string and art-preload delay (TASK-171) ([#280](https://github.com/eightyeighteyes/kamp/issues/280)) ([00cab96](https://github.com/eightyeighteyes/kamp/commit/00cab962a4ad192d81fffc684f0eb1ce5d292af9))


### Bug Fixes

* guard against watch folder matching library folder (TASK-172) ([#282](https://github.com/eightyeighteyes/kamp/issues/282)) ([458365c](https://github.com/eightyeighteyes/kamp/commit/458365c18f089367e5c7042c7fdff3a78ee0be46))

## [1.11.2](https://github.com/eightyeighteyes/kamp/compare/v1.11.1...v1.11.2) (2026-04-21)


### Bug Fixes

* eliminate repeated Keychain access dialogs (TASK-167) ([#277](https://github.com/eightyeighteyes/kamp/issues/277)) ([039bf17](https://github.com/eightyeighteyes/kamp/commit/039bf17bc281389ec7371f0d447f89667c150e15))
* pass X-Kamp-Token header in proxy-fetch requests (TASK-149) ([#275](https://github.com/eightyeighteyes/kamp/issues/275)) ([52f9d0e](https://github.com/eightyeighteyes/kamp/commit/52f9d0e58b20033a0dffb8debb5082619c333da0))

## [1.11.1](https://github.com/eightyeighteyes/kamp/compare/v1.11.0...v1.11.1) (2026-04-20)


### Bug Fixes

* bandcamp polling interval changes apply immediately (TASK-166) ([#273](https://github.com/eightyeighteyes/kamp/issues/273)) ([9155e07](https://github.com/eightyeighteyes/kamp/commit/9155e07f81f8aac8d1c882bbc2befcf89e99f7f7))

## [1.11.0](https://github.com/eightyeighteyes/kamp/compare/v1.10.0...v1.11.0) (2026-04-19)


### Features

* move application configuration into SQLite database (TASK-132) ([#230](https://github.com/eightyeighteyes/kamp/issues/230)) ([4b28d2c](https://github.com/eightyeighteyes/kamp/commit/4b28d2c49064a0103f35a9dcf7f27e408438da72))


### Bug Fixes

* artist panel open on Now Playing view on first load (TASK-153) ([#241](https://github.com/eightyeighteyes/kamp/issues/241)) ([1969754](https://github.com/eightyeighteyes/kamp/commit/1969754ec2878c4cd30cee2d67c07202f51a43f1))
* set restrictive permissions on SQLite database file (TASK-142) ([#228](https://github.com/eightyeighteyes/kamp/issues/228)) ([15fba4e](https://github.com/eightyeighteyes/kamp/commit/15fba4e4ec6f88764149f5693923af60e1b8aec8))
* show Bandcamp connected state and extract username from logout cookie ([#231](https://github.com/eightyeighteyes/kamp/issues/231)) ([c43f8a3](https://github.com/eightyeighteyes/kamp/commit/c43f8a3baef23cc9dc4961377d7d97ecd1f810f0))
* suppress recurring CodeQL alert in SandboxedExtensionLoader ([#266](https://github.com/eightyeighteyes/kamp/issues/266)) ([b6d14ca](https://github.com/eightyeighteyes/kamp/commit/b6d14ca5b8192a541248abf225cbde612fe338ca))

## [1.10.0](https://github.com/eightyeighteyes/kamp/compare/v1.9.0...v1.10.0) (2026-04-18)


### Features

* area below queue tracks is a drop target (TASK-138) ([#219](https://github.com/eightyeighteyes/kamp/issues/219)) ([4535434](https://github.com/eightyeighteyes/kamp/commit/4535434b4e879cd059f4497903af5ea4271f0018))
* cache album art via URL-based version stamp (TASK-94) ([#221](https://github.com/eightyeighteyes/kamp/issues/221)) ([5fa657e](https://github.com/eightyeighteyes/kamp/commit/5fa657e270d738407e351f0ccc6ba0c771132776))
* cover art in macOS Control Center Now Playing widget (TASK-46) ([#216](https://github.com/eightyeighteyes/kamp/issues/216)) ([6a2e3ea](https://github.com/eightyeighteyes/kamp/commit/6a2e3ea7f17bb2a4baacd6963e8f138076f8b943))
* media keys via Swift Now Playing helper (TASK-48) ([#214](https://github.com/eightyeighteyes/kamp/issues/214)) ([8025f7a](https://github.com/eightyeighteyes/kamp/commit/8025f7acda334c7ee65ace72e47208f926a6dff0))
* show tracks without album tags as individual library entries (TASK-137) ([#218](https://github.com/eightyeighteyes/kamp/issues/218)) ([2f60910](https://github.com/eightyeighteyes/kamp/commit/2f60910a4308e22f4dc30857a985e1908f80a8cd))


### Bug Fixes

* clean up build warnings (TASK-141) ([#223](https://github.com/eightyeighteyes/kamp/issues/223)) ([2ccc402](https://github.com/eightyeighteyes/kamp/commit/2ccc40284cfdfc9fdbd296071366dbf74fee8da8))
* FLAC/OGG blank tags + Last.fm 400 errors (TASK-136) ([#217](https://github.com/eightyeighteyes/kamp/issues/217)) ([2b9d638](https://github.com/eightyeighteyes/kamp/commit/2b9d6385198268a1a48a66b379456fcb8481e10e))
* queue panel opens at current track without visible scroll (TASK-95) ([#220](https://github.com/eightyeighteyes/kamp/issues/220)) ([be2a86f](https://github.com/eightyeighteyes/kamp/commit/be2a86f92e4650a650b8eff73d1750cad19d83d8))
* restore playback position between sessions (TASK-140) ([#224](https://github.com/eightyeighteyes/kamp/issues/224)) ([0ae3ff4](https://github.com/eightyeighteyes/kamp/commit/0ae3ff48d49cb9c273bb46a76103dd45935cc8bb))
* treat kamp and kamp_ui as a single release unit ([#225](https://github.com/eightyeighteyes/kamp/issues/225)) ([5ce5b95](https://github.com/eightyeighteyes/kamp/commit/5ce5b953c96fe12796a2d49494202e08dec013e7))
* wire kamp_ui into release-please so installer version tracks releases ([#222](https://github.com/eightyeighteyes/kamp/issues/222)) ([6c57023](https://github.com/eightyeighteyes/kamp/commit/6c57023f517534a542242e370382b358cc288540))

## [1.9.0](https://github.com/eightyeighteyes/kamp/compare/v1.8.0...v1.9.0) (2026-04-14)


### Features

* add Services tab to Preferences (TASK-125) ([#205](https://github.com/eightyeighteyes/kamp/issues/205)) ([f86a740](https://github.com/eightyeighteyes/kamp/commit/f86a740daf80b85e38d8832a396d577bea372d06))
* extract Bandcamp username from session after login (TASK-121) ([#209](https://github.com/eightyeighteyes/kamp/issues/209)) ([c07acf2](https://github.com/eightyeighteyes/kamp/commit/c07acf21264dc3876202ccd07b6d4ea088ff093c))
* move Bandcamp session to DB (TASK-120) ([#208](https://github.com/eightyeighteyes/kamp/issues/208)) ([6a24a9f](https://github.com/eightyeighteyes/kamp/commit/6a24a9f39f100b5751b8cdab2cd9691f03fac043))
* move Groover + Stats panel out of app bundle; prep Groover for npm ([#211](https://github.com/eightyeighteyes/kamp/issues/211)) ([d0411d3](https://github.com/eightyeighteyes/kamp/commit/d0411d382ccba223c97b56de526c50c3a09e1079))
* remove Download Format and Sync Frequency from menu bar (TASK-123) ([#207](https://github.com/eightyeighteyes/kamp/issues/207)) ([d8c84e7](https://github.com/eightyeighteyes/kamp/commit/d8c84e766ab0ba51ed4094bf66c65110ed8e86c2))
* rename staging folder to watch folder (TASK-124) ([#206](https://github.com/eightyeighteyes/kamp/issues/206)) ([70544ba](https://github.com/eightyeighteyes/kamp/commit/70544bad54816c4fdc10b46542180b5b1afb4f8b))
* replace Playwright with plain HTTP for Bandcamp sync (TASK-119) ([#202](https://github.com/eightyeighteyes/kamp/issues/202)) ([715b6b2](https://github.com/eightyeighteyes/kamp/commit/715b6b2bc780cfa2c6b2e4b322f15df9cd5d4c4f))
* route Bandcamp HTTP requests through Electron net module (TASK-127) ([#203](https://github.com/eightyeighteyes/kamp/issues/203)) ([430bab1](https://github.com/eightyeighteyes/kamp/commit/430bab1a48947f7a092bab2a251d9c1848a47291))
* self-contained macOS .app bundle (TASK-49) ([#194](https://github.com/eightyeighteyes/kamp/issues/194)) ([6470926](https://github.com/eightyeighteyes/kamp/commit/6470926a3108b73fd8bb896ee49d48e71729f3e1))
* separate arm64 and x64 builds via matrix job (TASK-117) ([#201](https://github.com/eightyeighteyes/kamp/issues/201)) ([1d2505b](https://github.com/eightyeighteyes/kamp/commit/1d2505b4cb4ffbc40b8df864625c1d3e0b45fb6d))
* skip ID3 tags when MusicBrainz conflicts with existing file tags (TASK-88) ([#193](https://github.com/eightyeighteyes/kamp/issues/193)) ([6fc616c](https://github.com/eightyeighteyes/kamp/commit/6fc616ceae220bb65a30b01be448b6e1169470f6))
* unify kamp daemon and server into a single process (TASK-96) ([#190](https://github.com/eightyeighteyes/kamp/issues/190)) ([51b6dac](https://github.com/eightyeighteyes/kamp/commit/51b6dacbfe83509f8a1da3933c7817798ad5bfe3))


### Bug Fixes

* broaden x64ArchFiles to Contents/Resources/** for universal build ([#198](https://github.com/eightyeighteyes/kamp/issues/198)) ([95fc268](https://github.com/eightyeighteyes/kamp/commit/95fc2680c0bef46cafcbbf6ddcdc2bd6465a1886))
* build universal macOS app for Intel + Apple Silicon ([#196](https://github.com/eightyeighteyes/kamp/issues/196)) ([e32aec7](https://github.com/eightyeighteyes/kamp/commit/e32aec73c061b57b3337596b81926f37d289caea))
* commit entitlements plist and app icon for CI build ([#195](https://github.com/eightyeighteyes/kamp/issues/195)) ([f3ce29b](https://github.com/eightyeighteyes/kamp/commit/f3ce29b406cf2ca4c5f4d208ec39e12b38c42eea))
* pre-sign PyInstaller bundle in parallel to avoid 1-hour codesign timeout ([#200](https://github.com/eightyeighteyes/kamp/issues/200)) ([f44d3d0](https://github.com/eightyeighteyes/kamp/commit/f44d3d063ac0c29597c1577913d812ad29e797b4))
* prefer exact cover stem over substring matches in local artwork selection (TASK-89) ([#192](https://github.com/eightyeighteyes/kamp/issues/192)) ([a763d32](https://github.com/eightyeighteyes/kamp/commit/a763d32c068fc64bdcabd979601fce3034db5f28))
* reload Bandcamp cookies from DB into Electron session before proxy-fetch (TASK-129) ([#210](https://github.com/eightyeighteyes/kamp/issues/210)) ([3119d12](https://github.com/eightyeighteyes/kamp/commit/3119d12ac238b48a15da9ceefbbd70edf16ee4d2))
* remove contact email from config and fix post-ingest pipeline bugs (TASK-126) ([#204](https://github.com/eightyeighteyes/kamp/issues/204)) ([86ac058](https://github.com/eightyeighteyes/kamp/commit/86ac0588d48f21d9427b654d428e8d3b3c434f93))
* x64ArchFiles for universal build with arm64-only PyInstaller bundle ([#197](https://github.com/eightyeighteyes/kamp/issues/197)) ([6fd1e3b](https://github.com/eightyeighteyes/kamp/commit/6fd1e3bc92d78468576b917cdf26cc79a3e8932f))


### Documentation

* code signing and notarization guide ([#199](https://github.com/eightyeighteyes/kamp/issues/199)) ([9ebcb64](https://github.com/eightyeighteyes/kamp/commit/9ebcb64ed5c71790398a4cb96a1b8ee4bb4eecc2))

## [1.8.0](https://github.com/eightyeighteyes/kamp/compare/v1.7.0...v1.8.0) (2026-04-09)


### Features

* Last.fm scrobble integration (TASK-27) ([#189](https://github.com/eightyeighteyes/kamp/issues/189)) ([0d226c0](https://github.com/eightyeighteyes/kamp/commit/0d226c0a17cd7e2d382a203f7397f32690629f68))
* server-push player events — track.changed and play_state.changed WebSocket notifications (TASK-115) ([#186](https://github.com/eightyeighteyes/kamp/issues/186)) ([6f3311b](https://github.com/eightyeighteyes/kamp/commit/6f3311b1f645127273a629896a637a17f5288027))

## [1.7.0](https://github.com/eightyeighteyes/kamp/compare/v1.6.0...v1.7.0) (2026-04-09)


### Features

* BaseSyncer ABC, ctx.stage(), and KampBandcampSyncer wrapper (TASK-18.1) ([#173](https://github.com/eightyeighteyes/kamp/issues/173)) ([d2489ec](https://github.com/eightyeighteyes/kamp/commit/d2489ec548b16ef1aba9ad7e8e306a4b5388f1aa))
* community extension install/uninstall flow (TASK-93) ([#182](https://github.com/eightyeighteyes/kamp/issues/182)) ([89b2d17](https://github.com/eightyeighteyes/kamp/commit/89b2d170e2aa4b8c9d406e837f90f45aa0fc5e69))
* contextBridge API and frontend panel registration system (TASK-19) ([#174](https://github.com/eightyeighteyes/kamp/issues/174)) ([4f10484](https://github.com/eightyeighteyes/kamp/commit/4f10484e17a16ddecb3d695f71ba158a64972ec2))
* declarative permissions system for extensions (TASK-82) ([#177](https://github.com/eightyeighteyes/kamp/issues/177)) ([67d02ba](https://github.com/eightyeighteyes/kamp/commit/67d02bac9642bfe4502bfcd2315f017ebb40e3cc))
* extension entry-point discovery and ABC conformance (TASK-17.1) ([#163](https://github.com/eightyeighteyes/kamp/issues/163)) ([973d6f0](https://github.com/eightyeighteyes/kamp/commit/973d6f0760b663d4a296fa28e8b22e94512d54da))
* extension invocation policy — wire tagger/artwork extensions into the pipeline (TASK-90) ([#181](https://github.com/eightyeighteyes/kamp/issues/181)) ([f08261d](https://github.com/eightyeighteyes/kamp/commit/f08261d920a2909b0566aeaf6ef27d67858baec2))
* extension settings UI (TASK-22) ([#179](https://github.com/eightyeighteyes/kamp/issues/179)) ([c286c3e](https://github.com/eightyeighteyes/kamp/commit/c286c3e092f23ebd8347683a89789420bbe796f4))
* extension worker subprocess lifecycle and crash isolation (TASK-17.2) ([#164](https://github.com/eightyeighteyes/kamp/issues/164)) ([39a6a79](https://github.com/eightyeighteyes/kamp/commit/39a6a7907928b940a942530f8187a81b7243556d))
* frontend extension SDK — api.player/api.library replace raw fetch (TASK-97) ([#184](https://github.com/eightyeighteyes/kamp/issues/184)) ([cbc98e2](https://github.com/eightyeighteyes/kamp/commit/cbc98e2dd0939fa70b4495ed9160ca9f2b4c3589))
* hash-pinning for installed extensions (TASK-84) ([#170](https://github.com/eightyeighteyes/kamp/issues/170)) ([22ef278](https://github.com/eightyeighteyes/kamp/commit/22ef27839549b03156fe9ee5f525c7c812b0ad44))
* iframe sandboxing for community (Phase 2) extensions (TASK-21) ([#178](https://github.com/eightyeighteyes/kamp/issues/178)) ([51a7737](https://github.com/eightyeighteyes/kamp/commit/51a7737334332d6286bda308b1b74a9d7844e95a))
* import-time execution probe for backend extensions (TASK-83) ([#169](https://github.com/eightyeighteyes/kamp/issues/169)) ([0250344](https://github.com/eightyeighteyes/kamp/commit/0250344309085ffb705f03eee0a179cf62b629e1))
* KampContext structured data types and corrected ABC signatures (TASK-17.3) ([#165](https://github.com/eightyeighteyes/kamp/issues/165)) ([0625812](https://github.com/eightyeighteyes/kamp/commit/0625812784995a36ab05715076a7fa307b84d590))
* KampGround API — context, playback snapshot, and event subscription (TASK-17.4) ([#166](https://github.com/eightyeighteyes/kamp/issues/166)) ([9f8884f](https://github.com/eightyeighteyes/kamp/commit/9f8884fe884c681ef53a8c46c58bc0867947f0d1))
* KampGround.fetch() — proxied network capability (TASK-17.5) ([#167](https://github.com/eightyeighteyes/kamp/issues/167)) ([91efcad](https://github.com/eightyeighteyes/kamp/commit/91efcad689b265cc9abd56b8d44d4df027742b32))
* library.write — named atomic mutations on KampGround (TASK-17.6) ([#168](https://github.com/eightyeighteyes/kamp/issues/168)) ([b7b26d1](https://github.com/eightyeighteyes/kamp/commit/b7b26d1335309c2171edec1a928ef960b1a19adc))
* library.write audit log (TASK-85) ([#171](https://github.com/eightyeighteyes/kamp/issues/171)) ([954f45a](https://github.com/eightyeighteyes/kamp/commit/954f45ace1b5dcc5c734a5fe6a85219d75b3c050))
* OS-level extension sandboxing — macOS sandbox_init + Linux landlock/seccomp (TASK-87) ([#180](https://github.com/eightyeighteyes/kamp/issues/180)) ([91c686e](https://github.com/eightyeighteyes/kamp/commit/91c686ebd0b2dbe2ce8f4265b0cd597ab3e1dfd1))
* Phase 1 first-party extension allow-list (TASK-86) ([#176](https://github.com/eightyeighteyes/kamp/issues/176)) ([2816c5f](https://github.com/eightyeighteyes/kamp/commit/2816c5f32b461a2ea7e59a94ddae502c67ddf812))
* Preferences dialog (TASK-36) ([#161](https://github.com/eightyeighteyes/kamp/issues/161)) ([c0ee56d](https://github.com/eightyeighteyes/kamp/commit/c0ee56dc31060357452a491771de3fb927e8e260))
* refactor MusicBrainz tagger and artwork fetcher as built-in extensions (TASK-18) ([#172](https://github.com/eightyeighteyes/kamp/issues/172)) ([84b2178](https://github.com/eightyeighteyes/kamp/commit/84b2178e8ac237452e447d1a3f2bec12df021675))
* UI slot API — declarative panel manifests (TASK-20) ([#175](https://github.com/eightyeighteyes/kamp/issues/175)) ([604b101](https://github.com/eightyeighteyes/kamp/commit/604b10155448fe320e6e8947f8d85d6e3cd5f3d8))


### Bug Fixes

* isolate main-panel extension containers with React key (TASK-114) ([#185](https://github.com/eightyeighteyes/kamp/issues/185)) ([9f5363d](https://github.com/eightyeighteyes/kamp/commit/9f5363d402dea6a9c1b6c43fbd5464da0ecfd79b))

## [1.6.0](https://github.com/eightyeighteyes/kamp/compare/v1.5.0...v1.6.0) (2026-04-04)


### Features

* album page glow-up (TASK-69) ([#147](https://github.com/eightyeighteyes/kamp/issues/147)) ([e658a87](https://github.com/eightyeighteyes/kamp/commit/e658a878def6d7c2f79fe6d399512fd41b51d814))
* context menus in search results (TASK-81) ([#156](https://github.com/eightyeighteyes/kamp/issues/156)) ([996a78c](https://github.com/eightyeighteyes/kamp/commit/996a78c780722d574ab17fbebee065e3f00b1bf0))
* no text selection, now playing links (TASK-60, TASK-76) ([#152](https://github.com/eightyeighteyes/kamp/issues/152)) ([eae0312](https://github.com/eightyeighteyes/kamp/commit/eae0312ec5e4f09353afd39d549dcfa2dacac23f))
* remove native title bar, promote view-tabs to drag region (TASK-52) ([#150](https://github.com/eightyeighteyes/kamp/issues/150)) ([bf50c24](https://github.com/eightyeighteyes/kamp/commit/bf50c24266feb7614e5e18b83eaee340b4f995dc))
* scroll queue to show 5 history rows above current track (TASK-77) ([#153](https://github.com/eightyeighteyes/kamp/issues/153)) ([c098c15](https://github.com/eightyeighteyes/kamp/commit/c098c15f86af041d1a2d4680d8a6cd95b1a2d979))
* splash screen with spinning vinyl record (TASK-53) ([#149](https://github.com/eightyeighteyes/kamp/issues/149)) ([a677bea](https://github.com/eightyeighteyes/kamp/commit/a677bea313efd37b44c188f45866a25f177a0400))
* SVG heart glyph in transport (TASK-68) ([#158](https://github.com/eightyeighteyes/kamp/issues/158)) ([ae52e2c](https://github.com/eightyeighteyes/kamp/commit/ae52e2cfd728beff90da8445d5316f8aec92ce19))
* window bounds, context menu edge detection, queue navigation (TASK-78, TASK-79, TASK-80) ([#155](https://github.com/eightyeighteyes/kamp/issues/155)) ([593ed9f](https://github.com/eightyeighteyes/kamp/commit/593ed9f125d6eb4fd23c58417456531ea4caa655))


### Bug Fixes

* surface mpv startup errors and add poetry dev config ([#157](https://github.com/eightyeighteyes/kamp/issues/157)) ([e48afbf](https://github.com/eightyeighteyes/kamp/commit/e48afbfced85a2eb2314d990056a596d5269485a))

## [1.5.0](https://github.com/eightyeighteyes/kamp/compare/v1.4.0...v1.5.0) (2026-04-02)


### Features

* favorite indicator in track list and queue (TASK-62, TASK-63) ([#146](https://github.com/eightyeighteyes/kamp/issues/146)) ([7ed18e3](https://github.com/eightyeighteyes/kamp/commit/7ed18e38bc79d673528cc6bec7d28fa27ca76a39))
* favorite tracks — heart toggle in transport + track list context menu (TASK-39) ([#140](https://github.com/eightyeighteyes/kamp/issues/140)) ([bd65a68](https://github.com/eightyeighteyes/kamp/commit/bd65a689c6a4652e152bcaab361690717cc9472d))
* re-index tracks when file mtime changes (TASK-66) ([#145](https://github.com/eightyeighteyes/kamp/issues/145)) ([f3d6c91](https://github.com/eightyeighteyes/kamp/commit/f3d6c9169caf5d331b3d4afde8cd5c267ff2585c))
* track play count (TASK-28) ([#143](https://github.com/eightyeighteyes/kamp/issues/143)) ([cc2d3e3](https://github.com/eightyeighteyes/kamp/commit/cc2d3e3e2a38ed9f324badadf90011be0c73faf6))


### Bug Fixes

* preserve album grid scroll position on back navigation (TASK-61) ([#144](https://github.com/eightyeighteyes/kamp/issues/144)) ([d6918fa](https://github.com/eightyeighteyes/kamp/commit/d6918faea90fe2df21224f00c33557ef1ac70ebb))

## [1.4.0](https://github.com/eightyeighteyes/kamp/compare/v1.3.0...v1.4.0) (2026-04-01)


### Features

* add album to queue and play next (TASK-42) ([#133](https://github.com/eightyeighteyes/kamp/issues/133)) ([de460a3](https://github.com/eightyeighteyes/kamp/commit/de460a3c09ac6fd80b13bf5c53f62095b9e886ca))
* add to queue, play next, and queue rearrangement (TASK-41, TASK-54) ([#132](https://github.com/eightyeighteyes/kamp/issues/132)) ([9b96ca9](https://github.com/eightyeighteyes/kamp/commit/9b96ca95ec7fc659f030dfd7e1156e0f35ec4953))
* clear queue / clear remaining via context menu (TASK-57) ([#136](https://github.com/eightyeighteyes/kamp/issues/136)) ([939e1f9](https://github.com/eightyeighteyes/kamp/commit/939e1f92940b072e7403ce2db8b29d857e5c96e5))
* collapsible queue panel (TASK-40) ([#131](https://github.com/eightyeighteyes/kamp/issues/131)) ([501962a](https://github.com/eightyeighteyes/kamp/commit/501962ac5ba5466a9d421b867e67439e1bf7f4af))
* double-click queue track to skip to it (TASK-56) ([#134](https://github.com/eightyeighteyes/kamp/issues/134)) ([198fe13](https://github.com/eightyeighteyes/kamp/commit/198fe133aa926dd8cd66a6df7e48cd7ffc1e6beb))
* lock current track in queue (not draggable) (TASK-59) ([#137](https://github.com/eightyeighteyes/kamp/issues/137)) ([12fd067](https://github.com/eightyeighteyes/kamp/commit/12fd067e8e82aa46d5d3c363af164950256f5be9))
* persist playback queue across restarts (TASK-47) ([#129](https://github.com/eightyeighteyes/kamp/issues/129)) ([71e2444](https://github.com/eightyeighteyes/kamp/commit/71e24447f7ee10e9cea8c113bbb8b280802eaa5d))


### Bug Fixes

* persist queue panel visibility ([#139](https://github.com/eightyeighteyes/kamp/issues/139)) ([19313af](https://github.com/eightyeighteyes/kamp/commit/19313affabafadfe9b63b5e56d22b135f5a8079f))
* persist sort order across app restarts (TASK-58) ([#135](https://github.com/eightyeighteyes/kamp/issues/135)) ([b03bf5a](https://github.com/eightyeighteyes/kamp/commit/b03bf5a778f540c4779dfd111cc84ee85c5e130a))

## [1.3.0](https://github.com/eightyeighteyes/kamp/compare/v1.2.0...v1.3.0) (2026-03-31)


### Features

* auto-scan library after path is selected in setup ([#112](https://github.com/eightyeighteyes/kamp/issues/112)) ([7720741](https://github.com/eightyeighteyes/kamp/commit/7720741a18b88075039701f12d25efd56335b14e))
* automatic library watching (TASK-5) ([#121](https://github.com/eightyeighteyes/kamp/issues/121)) ([199d5e0](https://github.com/eightyeighteyes/kamp/commit/199d5e05c57c0a454be217ef6d5b30f0779d96a2))
* full-text search (TASK-6) ([#124](https://github.com/eightyeighteyes/kamp/issues/124)) ([9effbc7](https://github.com/eightyeighteyes/kamp/commit/9effbc75a8794da113e90215c84e2475af469564))
* library sort by artist, album, date added, last played (TASK-43) ([#125](https://github.com/eightyeighteyes/kamp/issues/125)) ([31f7724](https://github.com/eightyeighteyes/kamp/commit/31f7724d172f458b3bf8fe100c6a184e40af9860))
* Now Playing view (TASK-7) ([#117](https://github.com/eightyeighteyes/kamp/issues/117)) ([a6d2ed1](https://github.com/eightyeighteyes/kamp/commit/a6d2ed12e7447815d0fe5c82cb745d8fac3f5a23))
* panel layout persistence and keyboard shortcuts (TASK-10) ([#120](https://github.com/eightyeighteyes/kamp/issues/120)) ([f28a2cb](https://github.com/eightyeighteyes/kamp/commit/f28a2cbfb77d2d8127c532ae640fa2d033a51376))
* Phase 2 onboarding — native library picker and scan progress bar ([#110](https://github.com/eightyeighteyes/kamp/issues/110)) ([a84b4f0](https://github.com/eightyeighteyes/kamp/commit/a84b4f0ab09d1e16203176b19311f93eb0a3755d))
* re-scan trigger in panel footer; style library picker ([#116](https://github.com/eightyeighteyes/kamp/issues/116)) ([aa19a82](https://github.com/eightyeighteyes/kamp/commit/aa19a82217ad68b785a937cb7781716d5883da0f))
* restore last track and position on daemon restart (TASK-8) ([#119](https://github.com/eightyeighteyes/kamp/issues/119)) ([f92f131](https://github.com/eightyeighteyes/kamp/commit/f92f131ab68fa6d04c3e90e8e7c5407074ac795d))
* sort order in search results (TASK-44) ([#127](https://github.com/eightyeighteyes/kamp/issues/127)) ([2a8ee9d](https://github.com/eightyeighteyes/kamp/commit/2a8ee9d30eb216add663d7ca86c4e805bb2ec150))
* UI polish, library picker, and Backlog.md setup ([#113](https://github.com/eightyeighteyes/kamp/issues/113)) ([6617187](https://github.com/eightyeighteyes/kamp/commit/66171877f23d222c0a4ba6c1ac6f94a441fcce6e))


### Bug Fixes

* reconnect WebSocket with backoff after sleep/wake ([#114](https://github.com/eightyeighteyes/kamp/issues/114)) ([920b8e4](https://github.com/eightyeighteyes/kamp/commit/920b8e482e4cd9db85705581381def4f7ccb5ec4))
* rename Tune-Shifter to Kamp in menu bar and notifications ([#115](https://github.com/eightyeighteyes/kamp/issues/115)) ([2879ae4](https://github.com/eightyeighteyes/kamp/commit/2879ae426996eecc96649f91fbd7cb8b99143cbf))
* stop pauses and seeks to start instead of unloading file (TASK-38) ([#118](https://github.com/eightyeighteyes/kamp/issues/118)) ([3593547](https://github.com/eightyeighteyes/kamp/commit/3593547af6e5d264a63e9cbdcdf5e3d0da97b7ac))
* window bounds persistence and white gutter on resize (TASK-29, TASK-37) ([#122](https://github.com/eightyeighteyes/kamp/issues/122)) ([b0a4c50](https://github.com/eightyeighteyes/kamp/commit/b0a4c50aafacbf3f1743b86b655d6305a257ec04))

## [1.2.0](https://github.com/eightyeighteyes/kamp/compare/v1.1.1...v1.2.0) (2026-03-28)


### Features

* album art ([#105](https://github.com/eightyeighteyes/kamp/issues/105)) ([f7945f8](https://github.com/eightyeighteyes/kamp/commit/f7945f8e67bd63e43f3876d914f43441a7ab0ae9))
* Electron + React UI (kamp Phase 1) ([#104](https://github.com/eightyeighteyes/kamp/issues/104)) ([4c68463](https://github.com/eightyeighteyes/kamp/commit/4c684634198aa8511ab37684ff19560369ff9fdd))
* error states for server offline and reconnecting ([#106](https://github.com/eightyeighteyes/kamp/issues/106)) ([5f84472](https://github.com/eightyeighteyes/kamp/commit/5f84472c2e28958afab1fe9c599947add5f28d31))
* FastAPI REST + WebSocket server (kamp_core Phase 1) ([#103](https://github.com/eightyeighteyes/kamp/issues/103)) ([84aca6b](https://github.com/eightyeighteyes/kamp/commit/84aca6b0ef19144ac4ce6ea87d6e1ca0847fe1c9))
* first-run setup screen with library scan ([#107](https://github.com/eightyeighteyes/kamp/issues/107)) ([be935a7](https://github.com/eightyeighteyes/kamp/commit/be935a7f64e4052acc4bf95a8958d35c0802a782))
* PlaybackEngine and PlaybackQueue (kamp_core Phase 1) ([#102](https://github.com/eightyeighteyes/kamp/issues/102)) ([64a262e](https://github.com/eightyeighteyes/kamp/commit/64a262e39c7c8aa52b2c8ad236fd73ac3ffa39f8))
* SQLite library index and scanner (kamp_core Phase 1) ([#100](https://github.com/eightyeighteyes/kamp/issues/100)) ([7e866d6](https://github.com/eightyeighteyes/kamp/commit/7e866d62f7a4253a43fbf047b3714276b73a4be7))


### Bug Fixes

* enable WAL journal mode to prevent database is locked errors ([#108](https://github.com/eightyeighteyes/kamp/issues/108)) ([ff4a30d](https://github.com/eightyeighteyes/kamp/commit/ff4a30d81edf85730661c168a10125b4a4ffc427))

## [1.1.1](https://github.com/eightyeighteyes/kamp/compare/v1.1.0...v1.1.1) (2026-03-27)


### Bug Fixes

* homebrew install sometimes points to pyenv shim ([#98](https://github.com/eightyeighteyes/kamp/issues/98)) ([c052a7d](https://github.com/eightyeighteyes/kamp/commit/c052a7d9b34b4b88772ef409bf0ff5223f0d1c1a))

## [1.1.0](https://github.com/eightyeighteyes/kamp/compare/v1.0.2...v1.1.0) (2026-03-23)


### Features

* AcoustID fingerprint-based release lookup (Tier 0) ([#96](https://github.com/eightyeighteyes/kamp/issues/96)) ([f460380](https://github.com/eightyeighteyes/kamp/commit/f460380a5ceb76dcf22dbc5795e719e1bf57712c))

## [1.0.2](https://github.com/eightyeighteyes/kamp/compare/v1.0.1...v1.0.2) (2026-03-23)


### Bug Fixes

* run first-run setup when config missing before install-service ([#94](https://github.com/eightyeighteyes/kamp/issues/94)) ([9ef9ed5](https://github.com/eightyeighteyes/kamp/commit/9ef9ed5acf36da14ebe39ea52fb946b60785cda5))

## [1.0.1](https://github.com/eightyeighteyes/kamp-daemon/compare/v1.0.0...v1.0.1) (2026-03-23)


### Bug Fixes

* use joinphrase for multi-artist releases ([#89](https://github.com/eightyeighteyes/kamp-daemon/issues/89)) ([7a524f7](https://github.com/eightyeighteyes/kamp-daemon/commit/7a524f76926e9dde1cc6934c13ea580357ffefd5))

## [1.0.0](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.18.0...v1.0.0) (2026-03-21)


### Bug Fixes

* suppress asyncio and PIL.TiffImagePlugin debug log noise ([#87](https://github.com/eightyeighteyes/kamp-daemon/issues/87)) ([0d20c61](https://github.com/eightyeighteyes/kamp-daemon/commit/0d20c6162cb666a89a397e44436caf8f85b01a2f))

## [0.18.0](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.17.0...v0.18.0) (2026-03-21)


### Features

* **artwork:** compress oversized CAA images instead of skipping ([#83](https://github.com/eightyeighteyes/kamp-daemon/issues/83)) ([56e6b14](https://github.com/eightyeighteyes/kamp-daemon/commit/56e6b146d0e683b8ea87e233b028b02dde192d74))
* **menu-bar:** add Sync Frequency submenu with radio-style checkmarks ([#81](https://github.com/eightyeighteyes/kamp-daemon/issues/81)) ([6ff797f](https://github.com/eightyeighteyes/kamp-daemon/commit/6ff797f344fc2fe45dadd65c4a7e8db2c5b0ee11))
* **tagger:** per-track MusicBrainz lookup to fix track-count edition mismatches ([#79](https://github.com/eightyeighteyes/kamp-daemon/issues/79)) ([29db197](https://github.com/eightyeighteyes/kamp-daemon/commit/29db197bb7defa8a68462d3c54ec680c77098274))

## [0.17.0](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.16.1...v0.17.0) (2026-03-21)


### Features

* **logout:** add kamp-daemon logout command and menu bar item ([#77](https://github.com/eightyeighteyes/kamp-daemon/issues/77)) ([ca18a37](https://github.com/eightyeighteyes/kamp-daemon/commit/ca18a379a940f16ffe772a6e75a1de064799a70e))
* **notifications:** macOS notifications for pipeline and sync failures ([#75](https://github.com/eightyeighteyes/kamp-daemon/issues/75)) ([194c0f3](https://github.com/eightyeighteyes/kamp-daemon/commit/194c0f3ca567c52a72b60680c88df2c00046d343))
* **syncer:** auto-mark collection on first sync; add --download-all ([#78](https://github.com/eightyeighteyes/kamp-daemon/issues/78)) ([be19a70](https://github.com/eightyeighteyes/kamp-daemon/commit/be19a705268375aa2a6270a660315cbae8c919b0))

## [0.16.1](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.16.0...v0.16.1) (2026-03-21)


### Bug Fixes

* **menu_bar,syncer:** wire status_callback at init; suppress library log noise ([#73](https://github.com/eightyeighteyes/kamp-daemon/issues/73)) ([722b202](https://github.com/eightyeighteyes/kamp-daemon/commit/722b202ee205b59afc96b31ff28dc2a728488ba7))

## [0.16.0](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.15.3...v0.16.0) (2026-03-19)


### Features

* **artwork:** skip CAA fetch when all files have qualifying embedded art ([#67](https://github.com/eightyeighteyes/kamp-daemon/issues/67)) ([e9dc2b8](https://github.com/eightyeighteyes/kamp-daemon/commit/e9dc2b84e72480117db3300a89058d5ecd1b68e6))
* **pipeline:** schedule individual audio files dropped into staging ([#69](https://github.com/eightyeighteyes/kamp-daemon/issues/69)) ([b11f432](https://github.com/eightyeighteyes/kamp-daemon/commit/b11f432be2c3923383799bbc7a1526be12a3ac63))


### Performance Improvements

* **pipeline:** isolate mutagen/musicbrainzngs/PIL/requests in subprocess ([#71](https://github.com/eightyeighteyes/kamp-daemon/issues/71)) ([cd4e146](https://github.com/eightyeighteyes/kamp-daemon/commit/cd4e146810972dbd09aa62a48d9e075d080bbc90))
* **syncer:** isolate playwright in subprocess for true memory release ([#70](https://github.com/eightyeighteyes/kamp-daemon/issues/70)) ([6ca6602](https://github.com/eightyeighteyes/kamp-daemon/commit/6ca6602f64df8a260e8efacd2de44f52e5979128))

## [0.15.3](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.15.2...v0.15.3) (2026-03-18)


### Bug Fixes

* compile launcher to buildpath then bin.install ([#64](https://github.com/eightyeighteyes/kamp-daemon/issues/64)) ([f8bb106](https://github.com/eightyeighteyes/kamp-daemon/commit/f8bb10679386db6ae8e62186366673420f1295ab))

## [0.15.2](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.15.1...v0.15.2) (2026-03-18)


### Bug Fixes

* remove single-quote wrapping from -DVENV_PYTHON compiler flag ([#62](https://github.com/eightyeighteyes/kamp-daemon/issues/62)) ([700b5b3](https://github.com/eightyeighteyes/kamp-daemon/commit/700b5b324f166e997aa8a12902f61c867ac29aed))

## [0.15.1](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.15.0...v0.15.1) (2026-03-18)


### Bug Fixes

* include launcher/main.c in sdist ([#60](https://github.com/eightyeighteyes/kamp-daemon/issues/60)) ([540ee13](https://github.com/eightyeighteyes/kamp-daemon/commit/540ee13959ef26839b510d14b2437ce8829404a5))

## [0.15.0](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.14.0...v0.15.0) (2026-03-18)


### Features

* config reload fix, download status callback, format selector ([#56](https://github.com/eightyeighteyes/kamp-daemon/issues/56)) ([ab9d9c8](https://github.com/eightyeighteyes/kamp-daemon/commit/ab9d9c8b652297b57353e8ab1ce1774da98bc393))
* rename process to kamp-daemon via setproctitle ([#59](https://github.com/eightyeighteyes/kamp-daemon/issues/59)) ([b62150d](https://github.com/eightyeighteyes/kamp-daemon/commit/b62150d7f625460fb2a40cf06424fcc6a0d5c7b1))
* show pipeline stage in menu bar status item ([#58](https://github.com/eightyeighteyes/kamp-daemon/issues/58)) ([a2d8fdd](https://github.com/eightyeighteyes/kamp-daemon/commit/a2d8fdd0e7d1f26817e1d939bb0d48b51a7c1352))

## [0.14.0](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.13.0...v0.14.0) (2026-03-18)


### Features

* add daemon pause/resume for internal pipeline control ([#51](https://github.com/eightyeighteyes/kamp-daemon/issues/51)) ([de57e27](https://github.com/eightyeighteyes/kamp-daemon/commit/de57e2769715a6b2880cfc59be3815605ee1e023))
* add MenuBarApp and --menu-bar flag for macOS menu bar daemon ([#54](https://github.com/eightyeighteyes/kamp-daemon/issues/54)) ([805359e](https://github.com/eightyeighteyes/kamp-daemon/commit/805359ec9309a5148dc1ae9c8281aca840cf968a))
* add rumps dep and extract DaemonCore for menu bar support ([#53](https://github.com/eightyeighteyes/kamp-daemon/issues/53)) ([13ceb19](https://github.com/eightyeighteyes/kamp-daemon/commit/13ceb1951a1ad269de38ba045763ee8a45d491ea))

## [0.13.0](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.12.1...v0.13.0) (2026-03-17)


### Features

* add stop, play, status service commands ([#49](https://github.com/eightyeighteyes/kamp-daemon/issues/49)) ([6244ed8](https://github.com/eightyeighteyes/kamp-daemon/commit/6244ed8736eb7377ef0ee8e08b0cecf48caaa9f0))

## [0.12.1](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.12.0...v0.12.1) (2026-03-17)


### Bug Fixes

* include completions/_kamp-daemon in sdist ([#46](https://github.com/eightyeighteyes/kamp-daemon/issues/46)) ([15dc783](https://github.com/eightyeighteyes/kamp-daemon/commit/15dc7833dbe85bfee017b8edeeb59690013b0c55))

## [0.12.0](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.11.0...v0.12.0) (2026-03-17)


### Features

* zsh tab completion ([#44](https://github.com/eightyeighteyes/kamp-daemon/issues/44)) ([eb9fb49](https://github.com/eightyeighteyes/kamp-daemon/commit/eb9fb49b8f91e1bbab86da8a435755f2a272c761))

## [0.11.0](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.10.0...v0.11.0) (2026-03-17)


### Features

* hardcode MusicBrainz app name, remove from config ([#42](https://github.com/eightyeighteyes/kamp-daemon/issues/42)) ([f709271](https://github.com/eightyeighteyes/kamp-daemon/commit/f709271eb3d59d2253a99c6c4c8f09b0d262c948))

## [0.10.0](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.9.0...v0.10.0) (2026-03-17)


### Features

* config show/set subcommands ([#38](https://github.com/eightyeighteyes/kamp-daemon/issues/38)) ([978a650](https://github.com/eightyeighteyes/kamp-daemon/commit/978a65061925db0485234c560544db7feb3b9a1a))
* derive MusicBrainz app version from package, not config ([#40](https://github.com/eightyeighteyes/kamp-daemon/issues/40)) ([28236e0](https://github.com/eightyeighteyes/kamp-daemon/commit/28236e0bc924b4acb0a62fb47fc0bb06bd297977))
* live-reload config without daemon restart ([#41](https://github.com/eightyeighteyes/kamp-daemon/issues/41)) ([283ac9e](https://github.com/eightyeighteyes/kamp-daemon/commit/283ac9e20b92b384c5050ad6dda9ddd7553423cb))

## [0.9.0](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.8.1...v0.9.0) (2026-03-16)


### Features

* FLAC support ([#36](https://github.com/eightyeighteyes/kamp-daemon/issues/36)) ([00bc8fc](https://github.com/eightyeighteyes/kamp-daemon/commit/00bc8fc19756e8ce7ca4466d0b704b865db9f165))
* OGG Vorbis support ([#37](https://github.com/eightyeighteyes/kamp-daemon/issues/37)) ([a4711b1](https://github.com/eightyeighteyes/kamp-daemon/commit/a4711b197f6ec796ee92a9ef0c11439b8521565f))
* skip MusicBrainz lookup for already-tagged files ([#34](https://github.com/eightyeighteyes/kamp-daemon/issues/34)) ([3dac571](https://github.com/eightyeighteyes/kamp-daemon/commit/3dac5712881a8b4110bc2ff859f7b6cd8971b18a))

## [0.8.1](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.8.0...v0.8.1) (2026-03-15)


### Bug Fixes

* include USAGE.md in Poetry sdist for Homebrew formula ([#29](https://github.com/eightyeighteyes/kamp-daemon/issues/29)) ([a6e1ef7](https://github.com/eightyeighteyes/kamp-daemon/commit/a6e1ef76742b0abc082e4b3d259452a24817f9b2))

## [0.8.0](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.7.0...v0.8.0) (2026-03-15)


### Features

* enforce 95% code coverage in CI ([#26](https://github.com/eightyeighteyes/kamp-daemon/issues/26)) ([fe78eb7](https://github.com/eightyeighteyes/kamp-daemon/commit/fe78eb720630c97cea03bdec64e3f591109b18e0))
* migrate from setuptools to Poetry ([#27](https://github.com/eightyeighteyes/kamp-daemon/issues/27)) ([7f58471](https://github.com/eightyeighteyes/kamp-daemon/commit/7f5847161c25493ad4d857fffc2a204e111ba85b))
* scan staging directory for existing items on daemon start ([#22](https://github.com/eightyeighteyes/kamp-daemon/issues/22)) ([cc4de25](https://github.com/eightyeighteyes/kamp-daemon/commit/cc4de255966473bca23f469ce3b332e2cb817ed4))


### Bug Fixes

* prevent concurrent pipeline runs on the same staging item ([#24](https://github.com/eightyeighteyes/kamp-daemon/issues/24)) ([3177906](https://github.com/eightyeighteyes/kamp-daemon/commit/31779064f7e95e887447f50b782e9ede53d264ac))
* suppress noisy musicbrainzngs INFO logs ([#25](https://github.com/eightyeighteyes/kamp-daemon/issues/25)) ([e27d444](https://github.com/eightyeighteyes/kamp-daemon/commit/e27d44470a3755f10fe03ad81a697966e428683c))

## [0.7.0](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.6.0...v0.7.0) (2026-03-15)


### Features

* ask mark-synced question on first Bandcamp setup ([#20](https://github.com/eightyeighteyes/kamp-daemon/issues/20)) ([a247acd](https://github.com/eightyeighteyes/kamp-daemon/commit/a247acd585fa9e3c4af7eed3f21b1c88a7f14662))
* interactive Bandcamp setup when sync has no config ([#19](https://github.com/eightyeighteyes/kamp-daemon/issues/19)) ([24ef672](https://github.com/eightyeighteyes/kamp-daemon/commit/24ef6725aa81d87b520cfe20625094c376ad6c7f))


### Bug Fixes

* use rmtree to fully remove staging dir after ingest ([#17](https://github.com/eightyeighteyes/kamp-daemon/issues/17)) ([c291518](https://github.com/eightyeighteyes/kamp-daemon/commit/c29151800ddaf1a90fbf48bf7415a5f91f8d44c0))

## [0.6.0](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.5.0...v0.6.0) (2026-03-15)


### Features

* log version and install path when daemon starts ([#16](https://github.com/eightyeighteyes/kamp-daemon/issues/16)) ([4f49ba4](https://github.com/eightyeighteyes/kamp-daemon/commit/4f49ba44abc9433418f28a6cfb22fc0deb88275a))
* write full MusicBrainz tag set with exponential backoff retry ([#13](https://github.com/eightyeighteyes/kamp-daemon/issues/13)) ([59af752](https://github.com/eightyeighteyes/kamp-daemon/commit/59af75248daf5db8c2b3ca1dea628c3fe822744f))


### Bug Fixes

* sanitize tag values before path template rendering ([#15](https://github.com/eightyeighteyes/kamp-daemon/issues/15)) ([1941bb6](https://github.com/eightyeighteyes/kamp-daemon/commit/1941bb6945e010775c7020fd3375e1ad4af9fec3))

## [0.5.0](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.4.0...v0.5.0) (2026-03-15)


### Features

* interactive first-run configuration setup ([91365a6](https://github.com/eightyeighteyes/kamp-daemon/commit/91365a69be44323cae646c878513877dd6425577))
* interactive first-run configuration setup ([a7f62ac](https://github.com/eightyeighteyes/kamp-daemon/commit/a7f62acfa883da8a8bfb086fff5347bd857a0c88))


### Documentation

* update USAGE.md for interactive first-run setup ([e318da9](https://github.com/eightyeighteyes/kamp-daemon/commit/e318da90095bece1e56ed18dda896e2852fab0ca))

## [0.4.0](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.3.0...v0.4.0) (2026-03-15)


### Features

* prefer bundled artwork from archive over Cover Art Archive ([88ad795](https://github.com/eightyeighteyes/kamp-daemon/commit/88ad7954fad1dd244c1f330b845b9745724f90b4))
* prefer bundled artwork from archive over Cover Art Archive ([ef33820](https://github.com/eightyeighteyes/kamp-daemon/commit/ef33820f93dcdcc4ac8fa76fd0d7a2829a4092d6))


### Bug Fixes

* add get_release_by_id mock to pipeline tests ([27169c9](https://github.com/eightyeighteyes/kamp-daemon/commit/27169c9183f1418d932440b93a299098ff939de6))
* fetch full release details and fall back to release-group artwork ([e37ca19](https://github.com/eightyeighteyes/kamp-daemon/commit/e37ca19442d8217175f2ddaa7fec5297b530c120))
* M4A tagging — full release details and release-group artwork fallback ([7879e74](https://github.com/eightyeighteyes/kamp-daemon/commit/7879e742c8a2a0c1147e595cb3968a7e7b15c3c1))

## [0.3.0](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.2.3...v0.3.0) (2026-03-15)


### Features

* handle macOS FSEvents coalescing for M4A folder ingest ([7fbfc7e](https://github.com/eightyeighteyes/kamp-daemon/commit/7fbfc7efeafe33fa5a2403224e1dfda3317108a6))
* handle macOS FSEvents coalescing for M4A folder ingest ([726b506](https://github.com/eightyeighteyes/kamp-daemon/commit/726b506ae39d47c8e2ef367e6ac441d2c7d455db))
* handle macOS FSEvents coalescing for M4A folder ingest  on_modified handler scans staging root on DirModifiedEvent so folders dragged in via Finder are processed even when FSEvents drops the DirCreatedEvent/DirMovedEvent. Also retries MusicBrainz searches with edition suffixes stripped (Deluxe Edition, Remastered, etc.). ([7fbfc7e](https://github.com/eightyeighteyes/kamp-daemon/commit/7fbfc7efeafe33fa5a2403224e1dfda3317108a6))

## [Unreleased]

### Added

- `on_moved` handler in watcher: items dragged into staging on the same filesystem (macOS Finder) are now scheduled for processing
- `on_modified` handler in watcher: fixes macOS FSEvents coalescing drag-and-drop renames into `DirModifiedEvent` on the staging parent instead of emitting `DirCreatedEvent`/`DirMovedEvent` for the new item — the root cause of M4A folders being silently ignored
- MusicBrainz edition-suffix retry in tagger: album names with iTunes suffixes like "(Deluxe Edition)" or "(Remastered)" are stripped and retried once before failing, so those releases are matched correctly

---

## [0.2.3](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.2.2...v0.2.3) (2026-03-15)


### Bug Fixes

* install dependencies so they are in virtualenv after brew install ([048298c](https://github.com/eightyeighteyes/kamp-daemon/commit/048298c146c7272147defa00a9b123cccd9da2f2))

## [0.2.2](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.2.1...v0.2.2) (2026-03-15)


### Bug Fixes

* homebrew symlink doesn't exist ([046c19d](https://github.com/eightyeighteyes/kamp-daemon/commit/046c19d62e3f51df2d11df3840716594d1163b58))

## [0.2.1](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.2.0...v0.2.1) (2026-03-15)


### Bug Fixes

* work around release please trigger limitation ([09f3f05](https://github.com/eightyeighteyes/kamp-daemon/commit/09f3f05a2740cb993e52f217b77773d138a47e34))

## [Unreleased]


---

## [0.2.0](https://github.com/eightyeighteyes/kamp-daemon/compare/v0.1.0...v0.2.0) (2026-03-15)

### Added

- **GitHub Actions CI** — runs `black`, `mypy`, and `pytest` on every push to `main` and on pull requests
- **Homebrew distribution** — `brew tap eightyeighteyes/kamp-daemon && brew install kamp-daemon` installs the app; USAGE.md is displayed inline after install via formula `caveats`
- **Automated releases via Release Please** — merging a Release PR (opened automatically from Conventional Commits) tags the release, builds and attaches the sdist, and syncs the Homebrew formula; `pyproject.toml` version is bumped automatically

### Features

* add release please ([75d8180](https://github.com/eightyeighteyes/kamp-daemon/commit/75d81801d702400ffdc76cf73136ce842c63dbde))

## [0.1.0] - 2026-03-14

### Added

- **Filesystem watcher** — monitors a configurable staging directory using `watchdog`; automatically processes any ZIP archive or extracted folder dropped into it
- **ZIP extraction** — unpacks Bandcamp download archives and discovers audio files within
- **MusicBrainz tagging** — looks up each release by artist and album title; writes canonical tags (artist, album artist, album, year, track number, disc number, MusicBrainz release ID) using `mutagen`; auto-selects the highest-scoring match when multiple results are returned
- **Cover art embedding** — fetches front cover art from the MusicBrainz Cover Art Archive; validates minimum dimensions (≥ 1000 × 1000 px) and maximum file size (≤ 1 MB) before embedding into every track
- **Library organiser** — moves finished files into the user's library using a configurable path template (`{album_artist}/{year} - {album}/{track:02d} - {title}.{ext}`)
- **Error quarantine** — failed items are moved to `staging/errors/` so nothing loops or blocks the queue
- **Bandcamp auto-download** — polls a Bandcamp collection for new purchases and downloads them automatically; authenticates via a one-time interactive Playwright browser login (no credentials stored); session is serialised to disk with owner-only permissions (`0600`) and reused on subsequent runs
- **Persistent session validation** — on each run, the saved Playwright session is validated against Bandcamp's authenticated API before use; re-prompts for interactive login only when the session has expired
- **Format selection** — supports `mp3-v0`, `mp3-320`, and `flac` download formats; format is selected via DOM interaction with Bandcamp's Knockout.js-driven download page
- **State tracking** — records downloaded purchase IDs in a local JSON state file so nothing is ever re-downloaded; `sync --mark-synced` bootstraps the state from an existing collection without downloading any files
- **Background daemon** — `kamp-daemon daemon` runs the watcher and Bandcamp poller together; handles `SIGINT` and `SIGTERM` for clean shutdown
- **macOS service installation** — `kamp-daemon install-service` registers the daemon as a launchd user agent that starts at login and restarts on crash; `kamp-daemon uninstall-service` removes it
- **One-shot sync** — `kamp-daemon sync` downloads new purchases to staging and exits, for use without the daemon
- **TOML configuration** — config file written to `~/.config/kamp-daemon/config.toml` on first run with sensible defaults; all paths, MusicBrainz contact, artwork constraints, library template, and Bandcamp options are configurable
- **MP3 and AAC/M4A support**

[Unreleased]: https://github.com/eightyeighteyes/kamp-daemon/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/eightyeighteyes/kamp-daemon/releases/tag/v0.1.0
