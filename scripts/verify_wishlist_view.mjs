// KAMP-807: verify the Wishlist view against the real app, over CDP.
//
// Usage (macOS/Linux):
//   node scripts/verify_wishlist_view.mjs --scratch <dir> [--skip-build] [--only a,b]
//
// Runs scripts/kamp_harness_server.py (the real create_app on a fresh synthetic
// DB, no daemon, no sync, outbound network refused) and Electron preview, both
// with HOME=<scratch>/home so the token, state dir and Electron main's paths are
// scratch, and Chromium on --user-data-dir=<scratch>/userData. Refuses to start
// if 47483 or 9222 is in use: Electron would attach to the real daemon.
//
// Phases: album (the album page, KAMP-808), queue (play and queue actions,
// queue grouping, Go to Album, Now Playing art, KAMP-809), purchase (a queued
// wishlist album bought and synced navigates to the owned album, KAMP-826),
// grid (placement,
// persistence write, grid, states, live update, navigation), restart
// (persistence across a real restart), race (config delayed, must not
// bounce), disconnected (tab gone, lands on Library).
// --only runs a subset, for mutation controls. Every check must pass.

import { spawn, spawnSync } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, rmSync } from "node:fs";
import { createConnection } from "node:net";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const REPO = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const UI = join(REPO, "kamp_ui");
const PY = join(REPO, ".venv", "bin", "python");
const API = "http://127.0.0.1:47483";
const CDP_PORT = 9222;
const SEED = 800;
// The server seeds SEED rows plus two custom-domain rows (KAMP-808), minus
// one the user already owns. The album phase buys one more before the grid.
let bought = 0;
// The remove phase (KAMP-811) takes records off the wishlist too.
let removed = 0;
const expectedVisible = () => SEED + 2 - 1 - bought - removed;

const args = process.argv.slice(2);
const flag = (n) => {
  const i = args.indexOf(n);
  return i >= 0 ? args[i + 1] : undefined;
};
const scratchArg = flag("--scratch");
if (!scratchArg) throw new Error("--scratch is required");
const SCRATCH = resolve(scratchArg);
const HOME = join(SCRATCH, "home");
const USER_DATA = join(SCRATCH, "userData");
const ONLY = (
  flag("--only") ??
  "album,queue,purchase,menus,remove,sort,scroll,grid,restart,race,disconnected,seek"
).split(",");
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

let failures = 0;
function check(ok, what, detail = "") {
  console.log(
    `${ok ? "PASS" : "FAIL"}  ${what}${detail ? `  (${detail})` : ""}`,
  );
  if (!ok) failures++;
}

const listening = (port) =>
  new Promise((res) => {
    const s = createConnection({ port, host: "127.0.0.1" });
    s.once("connect", () => (s.destroy(), res(true)));
    s.once("error", () => res(false));
  });

// ---------------------------------------------------------------------------
// Processes
// ---------------------------------------------------------------------------

let server = null;
let electron = null;

function killTree(child) {
  if (!child || child.exitCode !== null) return;
  try {
    process.kill(-child.pid, "SIGTERM"); // detached: its own process group
  } catch {
    // already gone
  }
}

async function waitUntil(fn, what, ms) {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    if (await fn()) return;
    await sleep(250);
  }
  throw new Error(`timed out waiting for ${what}`);
}

const token = () =>
  readFileSync(join(HOME, ".local/share/kamp/.token"), "utf8").trim();

async function api(path, init = {}) {
  const r = await fetch(API + path, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      "X-Kamp-Token": token(),
      ...(init.headers ?? {}),
    },
  });
  return {
    status: r.status,
    body: r.headers.get("content-type")?.includes("json")
      ? await r.json()
      : null,
  };
}
const harness = (path, body = {}) =>
  api(`/__harness/${path}`, { method: "POST", body: JSON.stringify(body) });

async function startServer({ connected = true, realEngine = false } = {}) {
  const argv = [
    "scripts/kamp_harness_server.py",
    "--home",
    HOME,
    "--seed-wishlist",
    String(SEED),
  ];
  if (!connected) argv.push("--disconnected");
  // A real mpv (no sound device) playing generated tones (KAMP-809).
  if (realEngine) argv.push("--real-engine");
  server = spawn(PY, argv, {
    cwd: REPO,
    detached: true,
    stdio: ["ignore", "inherit", "inherit"],
  });
  // Prove it is OUR server on the port before Electron looks: otherwise
  // Electron's startServer() would spawn a real daemon (KAMP-807 plan).
  await waitUntil(
    async () => {
      try {
        return (await harness("ping")).body?.harness === true;
      } catch {
        return false;
      }
    },
    "the harness server",
    30000,
  );
}

async function stopServer() {
  killTree(server);
  server = null;
  await waitUntil(
    async () => !(await listening(47483)),
    "port 47483 to free",
    15000,
  );
}

function electronEnv() {
  const env = { ...process.env, HOME };
  // A VS Code terminal exports ELECTRON_RUN_AS_NODE (KAMP-786).
  for (const k of Object.keys(env))
    if (k.startsWith("ELECTRON_") || k.startsWith("VSCODE_")) delete env[k];
  return env;
}

async function startElectron() {
  electron = spawn(
    join(UI, "node_modules", ".bin", "electron-vite"),
    [
      "preview",
      "--skipBuild",
      "--",
      `--remote-debugging-port=${CDP_PORT}`,
      `--user-data-dir=${USER_DATA}`,
    ],
    {
      cwd: UI,
      env: electronEnv(),
      detached: true,
      stdio: ["ignore", "ignore", "ignore"],
    },
  );
  await waitUntil(() => listening(CDP_PORT), "Electron debugging port", 120000);
  // Guard the real localStorage: go on only once Chromium wrote to scratch.
  await waitUntil(
    async () => existsSync(join(USER_DATA, "Local Storage")),
    "scratch Local Storage",
    60000,
  );
  return connect();
}

async function stopElectron(cdp) {
  // Never await Browser.close's reply: Chromium closes the debugging socket
  // before it answers, so the promise never settles and the run hangs here.
  try {
    void cdp?.send("Browser.close");
  } catch {
    // fall through to the kill
  }
  await sleep(1000);
  cdp?.ws.close();
  killTree(electron);
  electron = null;
  await waitUntil(
    async () => !(await listening(CDP_PORT)),
    "port 9222 to free",
    15000,
  );
}

// ---------------------------------------------------------------------------
// CDP
// ---------------------------------------------------------------------------

async function connect() {
  let page;
  await waitUntil(
    async () => {
      const targets = await (
        await fetch(`http://127.0.0.1:${CDP_PORT}/json`)
      ).json();
      page = targets.find(
        (t) => t.type === "page" && !t.url.startsWith("devtools:"),
      );
      return !!page;
    },
    "a page target",
    60000,
  );
  const ws = new WebSocket(page.webSocketDebuggerUrl);
  await new Promise((res, rej) => {
    ws.onopen = res;
    ws.onerror = rej;
  });
  let id = 0;
  const pending = new Map();
  ws.onmessage = (m) => {
    const msg = JSON.parse(m.data);
    if (msg.id && pending.has(msg.id)) {
      pending.get(msg.id)(msg);
      pending.delete(msg.id);
    }
  };
  const send = (method, params = {}) =>
    new Promise((res) => {
      pending.set(++id, res);
      ws.send(JSON.stringify({ id, method, params }));
    });
  const evaluate = async (expression) => {
    const r = await send("Runtime.evaluate", {
      expression,
      awaitPromise: true,
      returnByValue: true,
    });
    if (r.result?.exceptionDetails)
      throw new Error(`${expression}: ${r.result.exceptionDetails.text}`);
    return r.result?.result?.value;
  };
  // Run `fn` in the page with `args` passed as real CDP arguments, never
  // spliced into source text. Values that come from the API (or anywhere
  // else) must go through here, not into an evaluate() template.
  const call = async (fn, ...args) => {
    // A fresh handle per call: object ids die on every reload.
    const g = await send("Runtime.evaluate", { expression: "globalThis" });
    const objectId = g.result?.result?.objectId;
    if (!objectId) throw new Error("no page global to call on");
    const r = await send("Runtime.callFunctionOn", {
      objectId,
      functionDeclaration: fn.toString(),
      arguments: args.map((value) => ({ value })),
      awaitPromise: true,
      returnByValue: true,
    });
    if (r.result?.exceptionDetails)
      throw new Error(`call failed: ${r.result.exceptionDetails.text}`);
    return r.result?.result?.value;
  };
  return { ws, send, evaluate, call };
}

async function waitFor(cdp, expression, what, ms = 15000) {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    try {
      if (await cdp.evaluate(expression)) return true;
    } catch {
      // mid-reload
    }
    await sleep(200);
  }
  console.log(`      timed out waiting for ${what}`);
  return false;
}

const TABS = "[...document.querySelectorAll('.view-tabs__group--left button')]";
const tabTitles = (cdp) =>
  cdp.evaluate(`${TABS}.map((b) => b.textContent.trim())`);
const activeTab = (cdp) =>
  cdp.evaluate(
    `(${TABS}.find((b) => b.classList.contains('active')) ?? {}).textContent?.trim() ?? null`,
  );
const clickTab = (cdp, title) =>
  cdp.call((wanted) => {
    const b = [
      ...document.querySelectorAll(".view-tabs__group--left button"),
    ].find((el) => el.textContent.trim() === wanted);
    if (!b) return false;
    b.click();
    return true;
  }, title);
const PANE = ".view-pane--active";
const paneState = (cdp) =>
  cdp.evaluate(
    `document.querySelector('${PANE} [data-wishlist-state]')?.dataset.wishlistState ?? null`,
  );
const cardKeys = (cdp) =>
  cdp.evaluate(
    `[...document.querySelectorAll('${PANE} [data-wishlist-key]')].map((c) => c.dataset.wishlistKey)`,
  );
const keyOf = (i) => `${i.tralbum_type}:${i.tralbum_id}`;

async function persistedView(expected) {
  const end = Date.now() + 5000;
  let last = null;
  while (Date.now() < end) {
    last = (await api("/api/v1/ui")).body?.active_view;
    if (last === expected) return last;
    await sleep(200);
  }
  return last;
}

async function appReady(cdp) {
  return waitFor(cdp, `${TABS}.length >= 3`, "the view tabs", 60000);
}

// ---------------------------------------------------------------------------
// Phases
// ---------------------------------------------------------------------------

// An existing user's saved main slot from before Wishlist, with a visible tab
// AFTER Crate. placeNewPanel puts Wishlist right after Crate; a plain append
// would put it after Now Playing, so this check tells the two apart.
const LEGACY_MAIN = [
  "kamp.base-kamp",
  "kamp.library",
  "kamp.playlists",
  "kamp.crate",
  "kamp.now-playing",
  "kamp.downloads",
];

async function phaseGrid() {
  await startServer();
  const cdp = await startElectron();
  try {
    if (!(await appReady(cdp))) throw new Error("app never rendered tabs");

    // Placement.
    await cdp.evaluate(`(() => {
      const raw = localStorage.getItem('kamp:panel-layout')
      const l = raw ? JSON.parse(raw) : { version: 1, slots: { left: [], right: [], bottom: [], main: [] }, hidden: [] }
      for (const s of Object.keys(l.slots)) l.slots[s] = l.slots[s].filter((id) => id !== 'kamp.wishlist')
      l.hidden = l.hidden.filter((id) => id !== 'kamp.wishlist')
      l.slots.main = ${JSON.stringify(LEGACY_MAIN)}
      localStorage.setItem('kamp:panel-layout', JSON.stringify(l))
      return true
    })()`);
    await cdp.send("Page.reload", {});
    await sleep(1000);
    await waitFor(
      cdp,
      `${TABS}.some((b) => b.textContent.trim() === 'Wishlist')`,
      "a Wishlist tab",
      30000,
    );
    const titles = await tabTitles(cdp);
    check(
      titles.indexOf("Wishlist") === titles.indexOf("Crate") + 1 &&
        titles.indexOf("Crate") >= 0,
      "legacy saved layout: Wishlist sits directly after Crate (the Ctrl+Tab ring is this strip)",
      titles.join(" | "),
    );
    if (ONLY.includes("placement-only")) return;

    // Activate and persist.
    await clickTab(cdp, "Wishlist");
    check(
      (await activeTab(cdp)) === "Wishlist",
      "the Wishlist tab activates the view",
      await activeTab(cdp),
    );
    check(
      (await persistedView("wishlist")) === "wishlist",
      "the server persists active_view=wishlist",
    );

    // Grid.
    const snap = (await api("/api/v1/wishlist")).body;
    const expectedOrder = snap.items.map(keyOf);
    // Compare in Node: nothing from the API goes into page source.
    const cardsDeadline = Date.now() + 30000;
    while (
      Date.now() < cardsDeadline &&
      (await cdp.evaluate(
        `document.querySelectorAll('${PANE} [data-wishlist-key]').length`,
      )) !== expectedOrder.length
    ) {
      await sleep(200);
    }
    const domKeys = await cardKeys(cdp);
    check(
      domKeys.length === expectedOrder.length &&
        expectedOrder.length === expectedVisible(),
      "one card per wishlist row, owned item excluded",
      `dom=${domKeys.length} api=${expectedOrder.length} expected=${expectedVisible()}`,
    );
    check(
      JSON.stringify(domKeys) === JSON.stringify(expectedOrder),
      "cards are in API order (newest first, undated last)",
    );
    check(!domKeys.includes("a:1000007"), "the owned release is not shown");
    const track = snap.items.find((i) => i.tralbum_type === "t");
    check(
      !!track &&
        (await cdp.call(
          (pane, key) =>
            [...document.querySelectorAll(`${pane} [data-wishlist-key]`)]
              .find((c) => c.dataset.wishlistKey === key)
              ?.querySelector(".wishlist-track-badge")?.textContent === "Track",
          PANE,
          keyOf(track),
        )),
      "a single-track item carries the Track label",
    );
    await cdp.evaluate(
      `document.querySelector('${PANE} [data-wishlist-key] img')?.scrollIntoView(); true`,
    );
    const artOk = await waitFor(
      cdp,
      `(document.querySelector('${PANE} [data-wishlist-key] img')?.naturalWidth ?? 0) > 0`,
      "cover art to load",
    );
    check(
      artOk,
      "cover art loads through the daemon proxy (BASE_URL prefix and token injection)",
    );

    // States.
    await harness("wishlist/walked-at", { age_seconds: null });
    await sleep(500);
    check(
      (await paneState(cdp)) === "items",
      "rows without a walk stamp (a partial walk) still render as a grid",
      await paneState(cdp),
    );
    await harness("wishlist/walked-at", { age_seconds: 3 * 86400 });
    const staleShown = await waitFor(
      cdp,
      `!!document.querySelector('${PANE} [data-wishlist-stale]')`,
      "the stale note",
    );
    // The wording too: a clock held in state once made this read "2 days ago".
    const staleText = await cdp.evaluate(
      `document.querySelector('${PANE} [data-wishlist-stale]')?.textContent ?? ''`,
    );
    check(
      staleShown && staleText.includes("3 days ago"),
      "a three-day-old wishlist shows the stale note, saying 3 days",
      staleText,
    );
    await harness("wishlist/walked-at", { age_seconds: 0 });
    const staleGone = await waitFor(
      cdp,
      `!document.querySelector('${PANE} [data-wishlist-stale]')`,
      "the stale note to clear",
    );
    check(staleGone, "a fresh wishlist hides the stale note");

    // Live update.
    await harness("wishlist/add", {
      tralbum_id: "7777777",
      tralbum_type: "a",
      band_name: "Live Update Artist",
      item_title: "Live Update Record",
      item_url: "https://live-update.bandcamp.com/album/x",
      item_art_id: "7777",
      added: new Date().toUTCString(),
    });
    check(
      await waitFor(
        cdp,
        `!!document.querySelector('${PANE} [data-wishlist-key="a:7777777"]')`,
        "the pushed card",
      ),
      "a wishlist.items push adds the card without a reload",
    );

    // Navigation.
    await cdp.evaluate(
      `document.querySelector('${PANE} [data-wishlist-key="a:7777777"]').click(); true`,
    );
    const opened = await waitFor(
      cdp,
      `document.querySelector('${PANE} [data-wishlist-open]')?.dataset.wishlistOpen === 'a:7777777'`,
      "the album page",
    );
    check(opened, "clicking a card opens that item (by its id and type)");
    await clickTab(cdp, "Library");
    await sleep(300);
    const away = await activeTab(cdp);
    await clickTab(cdp, "Wishlist");
    await sleep(300);
    check(
      away === "Library" &&
        !!(await cdp.evaluate(
          `!!document.querySelector('${PANE} [data-wishlist-open]')`,
        )),
      "leaving Wishlist and coming back keeps the album open",
      `away=${away}`,
    );
    await clickTab(cdp, "Wishlist");
    check(
      await waitFor(
        cdp,
        `!document.querySelector('${PANE} [data-wishlist-open]') && !!document.querySelector('${PANE} [data-wishlist-state]')`,
        "the grid",
      ),
      "clicking the Wishlist tab while on it returns to the grid",
    );

    // Empty and not-loaded states. Last: they destroy the rows.
    await harness("wishlist/clear");
    check(
      await waitFor(
        cdp,
        `document.querySelector('${PANE} [data-wishlist-state]')?.dataset.wishlistState === 'not-loaded'`,
        "not-loaded",
      ),
      'no rows and no walk stamp says "not loaded yet", live',
    );
    await harness("wishlist/walked-at", { age_seconds: 0 });
    check(
      await waitFor(
        cdp,
        `document.querySelector('${PANE} [data-wishlist-state]')?.dataset.wishlistState === 'empty'`,
        "empty",
      ),
      "no rows after a complete walk is the empty state",
    );
    // Put the view back on Wishlist for the restart phase.
    check(
      (await persistedView("wishlist")) === "wishlist",
      "active_view is still wishlist before the restart",
    );
  } finally {
    await stopElectron(cdp);
    await stopServer();
  }
}

// ---------------------------------------------------------------------------
// KAMP-808: the album page
// ---------------------------------------------------------------------------

const R = (i) => `https://harness-artist-${i}.bandcamp.com/album/r${i}`;
const CUSTOM_WALKED_URL = "https://music.harness-custom.com/album/walked";
const CUSTOM_UNWALKED_URL = "https://music.harness-unwalked.com/album/x";

const bcRequests = async (url) =>
  (await harness("bandcamp/requests", url ? { url } : {})).body.count;
const tracksHits = async () => (await harness("tracks-hits")).body.count;

// Open one card by its (type, id) key, through the grid like a user. Proves
// the page really changed before anything reads it.
async function openCard(cdp, key) {
  await clickTab(cdp, "Wishlist");
  if (
    await cdp.evaluate(
      `!!document.querySelector('${PANE} .wishlist-album__back')`,
    )
  ) {
    await cdp.evaluate(
      `document.querySelector('${PANE} .wishlist-album__back').click(); true`,
    );
  }
  await waitFor(
    cdp,
    `!!document.querySelector('${PANE} [data-wishlist-state]')`,
    "the grid",
  );
  const clicked = await cdp.call(
    (pane, k) => {
      const card = [
        ...document.querySelectorAll(`${pane} [data-wishlist-key]`),
      ].find((c) => c.dataset.wishlistKey === k);
      if (!card) return false;
      card.click();
      return true;
    },
    PANE,
    key,
  );
  if (!clicked) return false;
  // Polled through call(): the key goes in as an argument, never as source.
  const deadline = Date.now() + 15000;
  while (Date.now() < deadline) {
    const open = await cdp.call(
      (pane) =>
        document.querySelector(`${pane} [data-wishlist-open]`)?.dataset
          .wishlistOpen ?? null,
      PANE,
    );
    if (open === key) return true;
    await sleep(200);
  }
  console.log(`      timed out waiting for the album page for ${key}`);
  return false;
}

const trackRows = (cdp) =>
  cdp.evaluate(
    `[...document.querySelectorAll('${PANE} .wishlist-track')].map((r) => ({
      num: r.querySelector('.track-row-num')?.textContent ?? '',
      title: r.querySelector('.track-row-title')?.textContent ?? '',
      status: r.dataset.trackStatus,
      label: r.querySelector('.wishlist-track__status')?.textContent ?? null,
    }))`,
  );
const tracksShown = (cdp) =>
  waitFor(
    cdp,
    `!!document.querySelector('${PANE} [data-wishlist-tracks]')`,
    "the track list",
  );
const refusalShown = (cdp) =>
  cdp.evaluate(
    `document.querySelector('${PANE} [data-wishlist-refusal]')?.dataset.wishlistRefusal ?? null`,
  );

async function phaseAlbum() {
  await startServer();
  const cdp = await startElectron();
  try {
    if (!(await appReady(cdp))) throw new Error("app never rendered tabs");
    await waitFor(
      cdp,
      `${TABS}.some((b) => b.textContent.trim() === 'Wishlist')`,
      "the Wishlist tab",
      30000,
    );

    // 1-2. Statuses, labels, numbering.
    check(await openCard(cdp, "a:1000000"), "a card opens its album page");
    check(await tracksShown(cdp), "the album page shows a track list");
    const r0 = await trackRows(cdp);
    check(
      JSON.stringify(r0.map((t) => [t.num, t.status, t.label])) ===
        JSON.stringify([
          ["1", "playable", null],
          ["2", "not_streamable", "Not streamable"],
          ["3", "unreleased", "Not released yet"],
        ]),
      "playable, not streamable and not released render distinctly, labelled",
      JSON.stringify(r0),
    );
    check(
      (await cdp.evaluate(
        `document.querySelector('${PANE} .wishlist-album__buy')?.dataset.buyUrl ?? null`,
      )) === R(0),
      "[Buy] carries the vetted Bandcamp URL (the click itself is a manual check)",
    );

    // 3. One request, then reuse: the renderer holds the answer (endpoint
    // hits) and the daemon caches it (Bandcamp requests).
    const hitsBefore = await tracksHits();
    check(await openCard(cdp, "a:1000000"), "the same album reopens");
    await tracksShown(cdp);
    await sleep(500);
    check(
      (await bcRequests(R(0))) === 1 && (await tracksHits()) === hitsBefore,
      "a reopen costs no request: one Bandcamp fetch, no second renderer call",
      `bandcamp=${await bcRequests(R(0))} hits=${await tracksHits()} before=${hitsBefore}`,
    );
    const apiA = (
      await api("/api/v1/wishlist/tracks?tralbum_id=1000000&tralbum_type=a")
    ).body;
    const apiB = (
      await api("/api/v1/wishlist/tracks?tralbum_id=1000000&tralbum_type=a")
    ).body;
    check(
      (await bcRequests(R(0))) === 1 &&
        apiA?.status === "ok" &&
        apiB?.status === "ok",
      "the daemon serves repeat calls from its cache",
      `bandcamp=${await bcRequests(R(0))}`,
    );
    const raw = await (
      await fetch(
        `${API}/api/v1/wishlist/tracks?tralbum_id=1000000&tralbum_type=a`,
        {
          headers: { "X-Kamp-Token": token() },
        },
      )
    ).text();
    check(
      !raw.includes("bcbits") && !raw.includes("mp3-128"),
      "no stream URL reaches the renderer",
    );

    check(await openCard(cdp, "a:1000001"), "the unnumbered album opens");
    await tracksShown(cdp);
    check(
      JSON.stringify((await trackRows(cdp)).map((t) => t.num)) ===
        JSON.stringify(["1", "2", "3"]),
      "missing track numbers fall back to position, distinct",
    );
    check(await openCard(cdp, "t:1000024"), "the single opens");
    await tracksShown(cdp);
    const single = await trackRows(cdp);
    check(
      single.length === 1 &&
        single[0].num === "1" &&
        single[0].title === "The Single",
      "a single-track page is track 1",
      JSON.stringify(single),
    );

    // 5. Custom domains: walked is trusted, unwalked is refused unfetched.
    check(
      await openCard(cdp, "a:1900001"),
      "the walked custom-domain item opens",
    );
    check(
      (await tracksShown(cdp)) && (await bcRequests(CUSTOM_WALKED_URL)) === 1,
      "a walked custom domain is fetched",
    );
    check(
      await openCard(cdp, "a:1900002"),
      "the unwalked custom-domain item opens",
    );
    await waitFor(
      cdp,
      `!!document.querySelector('${PANE} [data-wishlist-refusal]')`,
      "a refusal",
    );
    check(
      (await refusalShown(cdp)) === "host_blocked" &&
        (await bcRequests(CUSTOM_UNWALKED_URL)) === 0,
      "an unwalked custom domain is refused with no request",
      `refusal=${await refusalShown(cdp)}`,
    );

    // 4. Rate limit: one request, a countdown, no request during the cooldown.
    await harness("bandcamp/rate-limit", { on: true });
    check(await openCard(cdp, "a:1000002"), "a rate-limited album opens");
    await waitFor(
      cdp,
      `!!document.querySelector('${PANE} [data-wishlist-refusal]')`,
      "a refusal",
    );
    const retryIn = await cdp.evaluate(
      `Number(document.querySelector('${PANE} .wishlist-album__retry')?.dataset.retryIn ?? -1)`,
    );
    check(
      (await refusalShown(cdp)) === "rate_limited" &&
        retryIn > 0 &&
        (await cdp.evaluate(
          `document.querySelector('${PANE} .wishlist-album__retry').disabled`,
        )),
      "a 429 shows the rate-limited state with a disabled countdown",
      `retryIn=${retryIn}`,
    );
    check((await bcRequests(R(2))) === 1, "the 429 cost exactly one request");
    const during = (
      await api("/api/v1/wishlist/tracks?tralbum_id=1000003&tralbum_type=a")
    ).body;
    check(
      during?.status === "rate_limited" && (await bcRequests(R(3))) === 0,
      "during the cooldown, a request is refused without reaching Bandcamp",
      `status=${during?.status} requests=${await bcRequests(R(3))}`,
    );
    // Cooldown over: the governor's clock moves; the page's clock is shifted
    // forward by the same minute so the countdown ends now, not in 60 s.
    await harness("bandcamp/rate-limit", { on: false });
    await harness("governor/advance", { seconds: 61 });
    await cdp.evaluate(
      "(() => { const real = Date.now.bind(Date); Date.now = () => real() + 61000; return true })()",
    );
    const enabled = await waitFor(
      cdp,
      `document.querySelector('${PANE} .wishlist-album__retry')?.disabled === false`,
      "the retry to enable",
    );
    await cdp.evaluate(
      `document.querySelector('${PANE} .wishlist-album__retry').click(); true`,
    );
    check(
      enabled && (await tracksShown(cdp)) && (await bcRequests(R(2))) === 2,
      "after the cooldown, Try again loads the tracks",
      `requests=${await bcRequests(R(2))}`,
    );

    // 6. A purchase: the item leaves the grid and the endpoint 404s, with no
    // request, even though its track list is cached.
    check(await openCard(cdp, "a:1000005"), "an album to buy opens");
    await tracksShown(cdp);
    const before = await bcRequests(R(5));
    await harness("buy", { tralbum_id: "1000005" });
    bought += 1;
    const closed = await waitFor(
      cdp,
      `!document.querySelector('${PANE} [data-wishlist-open]')`,
      "the page to close",
    );
    const after = await api(
      "/api/v1/wishlist/tracks?tralbum_id=1000005&tralbum_type=a",
    );
    check(
      closed && after.status === 404 && (await bcRequests(R(5))) === before,
      "a bought album's page closes and its track list is 404 with no request",
      `closed=${closed} status=${after.status}`,
    );
  } finally {
    await stopElectron(cdp);
    await stopServer();
  }
}

// KAMP-809: the album page's queue actions, the queue panel and navigation.
// The engine is the harness's mock; the queue is real, read back over the API.
const queueNow = async () => (await api("/api/v1/player/queue")).body;
const wishlistUriOf = (t) =>
  (t.sources ?? []).map((s) => s.uri).find((u) => u.includes("wishlist/")) ??
  "";
const clickIn = (cdp, selector) =>
  cdp.call(
    (pane, sel) => {
      const el = document.querySelector(`${pane} ${sel}`);
      if (!el) return false;
      el.click();
      return true;
    },
    PANE,
    selector,
  );

async function phaseQueue() {
  await startServer();
  const cdp = await startElectron();
  try {
    if (!(await appReady(cdp))) throw new Error("app never rendered tabs");
    await waitFor(
      cdp,
      `${TABS}.some((b) => b.textContent.trim() === 'Wishlist')`,
      "the Wishlist tab",
      30000,
    );

    // No dead buttons: a page that couldn't load its tracks offers no play.
    await harness("bandcamp/rate-limit", { on: true });
    check(await openCard(cdp, "a:1000006"), "a rate-limited album opens");
    await waitFor(
      cdp,
      `!!document.querySelector('${PANE} [data-wishlist-refusal]')`,
      "a refusal",
    );
    check(
      (await cdp.evaluate(
        // Remove (KAMP-811) is always there: it needs no track list.
        `document.querySelectorAll('${PANE} [data-wishlist-action]:not([data-wishlist-action="remove"])').length`,
      )) === 0,
      "a page with no track list shows no play buttons",
    );
    // KAMP-824: the refusal (and the loading note, which shares its rule)
    // lines up with the album title, not the pane edge.
    const edges = await cdp.evaluate(
      `(() => {
        const left = (s) => {
          const el = document.querySelector('${PANE} ' + s);
          if (!el) return null;
          const r = document.createRange();
          r.selectNodeContents(el.querySelector('span') ?? el);
          return Math.round(r.getBoundingClientRect().left);
        };
        return { title: left('.track-list-album-title'), refusal: left('[data-wishlist-refusal]') };
      })()`,
    );
    check(
      edges?.title !== null &&
        edges?.refusal !== null &&
        Math.abs(edges.title - edges.refusal) <= 1,
      "the refusal text lines up with the album title",
      JSON.stringify(edges),
    );
    await harness("bandcamp/rate-limit", { on: false });
    await harness("governor/advance", { seconds: 61 });

    // Add to queue: every track, in page order, as wishlist tracks.
    check(await openCard(cdp, "a:1000001"), "an album with three tracks opens");
    await tracksShown(cdp);
    check(
      JSON.stringify(
        (
          await cdp.evaluate(
            `[...document.querySelectorAll('${PANE} [data-wishlist-action]')].map((b) => b.dataset.wishlistAction)`,
          )
        ).sort(),
      ) === JSON.stringify(["next", "play", "queue", "remove"]),
      "Play, Play next and Add to queue are offered (and Remove, KAMP-811)",
    );
    // KAMP-818: the Library album page's layout, through the shared pieces.
    check(
      await cdp.evaluate(
        `['.track-list-hero', '.track-list-identity .track-list-album-title', '.album-controls .play-all-btn', '.track-list-body .wishlist-track']
          .every((s) => !!document.querySelector('${PANE} ' + s))`,
      ),
      "the wishlist album page uses the Library's hero, identity block, controls and rows",
    );
    await clickIn(cdp, '[data-wishlist-action="queue"]');
    let q = null;
    const queued = await waitUntil(
      async () => {
        q = await queueNow();
        return q?.tracks?.length === 3;
      },
      "three tracks on the queue",
      15000,
    )
      .then(() => true)
      .catch(() => false);
    const uris = (q?.tracks ?? []).map(wishlistUriOf);
    check(
      queued &&
        JSON.stringify(uris.map((u) => u.split("/").slice(-2).join("/"))) ===
          JSON.stringify(["a1000001/1", "a1000001/2", "a1000001/3"]),
      "Add to queue puts the album's tracks on the main queue in page order",
      JSON.stringify(uris),
    );

    // A row click replaces the queue and starts at that row.
    await clickIn(cdp, '.wishlist-track[data-position="2"]');
    const fromRow = await waitUntil(
      async () => {
        q = await queueNow();
        return q?.position === 1 && q?.tracks?.length === 3;
      },
      "play from row 2",
      15000,
    )
      .then(() => true)
      .catch(() => false);
    check(
      fromRow && wishlistUriOf(q.tracks[q.position]).endsWith("a1000001/2"),
      "a row click plays the album from that track",
      `position=${q?.position}`,
    );

    // The queue panel shows the release as one album card, not three rows.
    await cdp.evaluate(
      "document.querySelector('.panel-tab--queue')?.click(); true",
    );
    await waitFor(cdp, "!!document.querySelector('.queue-panel')", "the queue");
    await cdp.evaluate(
      "(() => { const b = document.querySelector('.queue-album-toggle'); if (b && b.getAttribute('aria-pressed') !== 'true') b.click(); return true })()",
    );
    const grouped = await waitFor(
      cdp,
      `[...document.querySelectorAll('.queue-album-card')].some((c) =>
        c.querySelector('.queue-album-card-name')?.textContent === 'Harness Record 0001' &&
        c.querySelector('.queue-album-card-count')?.textContent === '3')`,
      "one album card for the release",
    );
    check(grouped, "the queue groups the wishlist release as one album card");

    // Go to Album from the transport bar lands on the wishlist page.
    await clickTab(cdp, "Library");
    await cdp.evaluate("document.querySelector('.track-album')?.click(); true");
    const landed = await waitFor(
      cdp,
      `document.querySelector('${PANE} [data-wishlist-open]')?.dataset.wishlistOpen === 'a:1000001'`,
      "the wishlist page",
    );
    check(
      landed && (await activeTab(cdp)) === "Wishlist",
      "Go to Album on a wishlist track opens its wishlist page",
      `tab=${await activeTab(cdp)}`,
    );

    // Now Playing shows the release cover, by the wishlist art route.
    await clickTab(cdp, "Now Playing");
    const art = await waitFor(
      cdp,
      `(document.querySelector('${PANE} .now-playing-art img')?.getAttribute('src') ?? '').includes('/api/v1/wishlist/art?tralbum_id=1000001&tralbum_type=a')`,
      "the release cover",
    );
    check(art, "Now Playing shows the wishlist release's cover");

    // KAMP-828: the art's menu copies the release's own Bandcamp page. The
    // clipboard is stubbed so the check reads what was written, not the OS.
    await cdp.evaluate(
      "navigator.clipboard.writeText = async (t) => { window.__kampCopied = t }; true",
    );
    await rightClick(cdp, `${PANE} .now-playing-art`);
    const menuShown = await waitFor(
      cdp,
      "!!document.querySelector('.track-context-menu')",
      "the Now Playing menu",
    );
    check(
      menuShown && (await menuItems(cdp)).includes("Copy Bandcamp link"),
      "right-clicking a wishlist track's art offers Copy Bandcamp link",
    );
    await clickMenuItem(cdp, "Copy Bandcamp link");
    const want = (await api("/api/v1/wishlist")).body.items.find(
      (i) => i.tralbum_id === "1000001" && i.tralbum_type === "a",
    );
    const copied = await cdp.evaluate("window.__kampCopied ?? null");
    const toast = await cdp.evaluate(
      "document.querySelector('.flash-toast')?.textContent ?? null",
    );
    check(
      !!want?.item_url && copied === want.item_url,
      "it copies the release's Bandcamp page",
      `copied=${copied} want=${want?.item_url}`,
    );
    check(
      toast === `Copied link to ${want?.item_title}`,
      "the toast names the release",
      String(toast),
    );
  } finally {
    await stopElectron(cdp);
    await stopServer();
  }
}

// KAMP-826: a wishlist album bought while it is on the queue. The queue holds
// snapshots; after the sync's promotion, Go to Album (queue menu) and the
// transport's title must open the owned album in the Library, not the
// single-track card the snapshot's NULL album_id led to.
// An album no other phase touches: buying it takes it off the wishlist, and
// the remove phase uses 1000010-1000012 later in the same scratch DB.
const PURCHASE_ID = "1000020";
const PURCHASE_KEY = `a:${PURCHASE_ID}`;
const PURCHASE_TITLE = "Harness Record 0020";
async function phasePurchase() {
  await startServer();
  const cdp = await startElectron();
  try {
    if (!(await appReady(cdp))) throw new Error("app never rendered tabs");
    await waitFor(
      cdp,
      `${TABS}.some((b) => b.textContent.trim() === 'Wishlist')`,
      "the Wishlist tab",
      30000,
    );
    check(await openCard(cdp, PURCHASE_KEY), "the album to buy opens");
    await tracksShown(cdp);
    await clickIn(cdp, '[data-wishlist-action="play"]');
    let q = null;
    const playing = await waitUntil(
      async () => {
        q = await queueNow();
        return (
          q?.tracks?.length === 2 &&
          q.tracks.every((t) => wishlistUriOf(t).includes(`a${PURCHASE_ID}/`))
        );
      },
      "the wishlist album on the queue",
      15000,
    )
      .then(() => true)
      .catch(() => false);
    // The control: before the purchase these tracks have no album.
    check(
      playing && q.tracks.every((t) => t.album_id === null),
      "the queued wishlist album starts with no library album",
      JSON.stringify((q?.tracks ?? []).map((t) => t.album_id)),
    );

    const purchase = await harness("buy", { tralbum_id: PURCHASE_ID, sync: true });
    bought += 1; // it leaves the grid
    check(
      purchase.body?.promoted === 2,
      "the sync promotes the queued wishlist tracks",
      JSON.stringify(purchase.body),
    );
    const linked = await waitUntil(
      async () => {
        q = await queueNow();
        return q?.tracks?.length === 2 && q.tracks.every((t) => t.album_id);
      },
      "the queue to carry the album id",
      15000,
    )
      .then(() => true)
      .catch(() => false);
    check(
      linked,
      "after the purchase the queue's tracks carry the owned album's id",
      JSON.stringify((q?.tracks ?? []).map((t) => t.album_id)),
    );
    const state = (await api("/api/v1/player/state")).body;
    check(
      !!state?.current_track?.album_id &&
        state.current_track.album_id === q?.tracks?.[0]?.album_id,
      "the player state's current track carries it too",
      `current=${state?.current_track?.album_id}`,
    );

    const ownedPage = () =>
      waitFor(
        cdp,
        `(${TABS}.find((b) => b.classList.contains('active'))?.textContent.trim() === 'Library') &&
          document.querySelector('${PANE} .track-list-album-title')?.textContent.trim() === ${JSON.stringify(PURCHASE_TITLE)} &&
          !document.querySelector('${PANE} [data-wishlist-open]')`,
        "the owned album's Library page",
      );

    // Go to Album from the queue panel's menu.
    await clickTab(cdp, "Wishlist");
    await cdp.evaluate("document.querySelector('.panel-tab--queue')?.click(); true");
    await waitFor(cdp, "!!document.querySelector('.queue-panel')", "the queue");
    // Track rows, not album cards: the row menu has Go to Album.
    await cdp.evaluate(
      "(() => { const b = document.querySelector('.queue-album-toggle'); if (b && b.getAttribute('aria-pressed') === 'true') b.click(); return true })()",
    );
    await waitFor(
      cdp,
      `!!document.querySelector('.queue-panel li[data-drop-idx="1"]')`,
      "queue rows",
    );
    await rightClick(cdp, '.queue-panel li[data-drop-idx="1"]');
    await waitFor(cdp, "!!document.querySelector('.track-context-menu')", "the queue row menu");
    check(await clickMenuItem(cdp, "Go to Album"), "the queue row menu offers Go to Album");
    check(
      await ownedPage(),
      "Go to Album on a bought queued track opens the owned album in the Library",
      `tab=${await activeTab(cdp)} title=${await cdp.evaluate(`document.querySelector('${PANE} .track-list-album-title')?.textContent ?? null`)}`,
    );

    // The transport's album title.
    await clickTab(cdp, "Wishlist");
    await waitFor(cdp, `(${TABS}.find((b) => b.classList.contains('active'))?.textContent.trim() === 'Wishlist')`, "the Wishlist tab");
    await cdp.evaluate("document.querySelector('.track-album')?.click(); true");
    check(
      await ownedPage(),
      "the transport's album title opens the owned album in the Library",
      `tab=${await activeTab(cdp)}`,
    );
  } finally {
    await stopElectron(cdp);
    await stopServer();
  }
}

// KAMP-809 follow-up: context menus and drag-and-drop for wishlist items.
// Drags are real DragEvents with a real DataTransfer: dragstart on the source
// (the producer's own handler writes the payload), then dragover and drop on
// the queue target (the consumer's own handler reads it).
const drag = (cdp, srcSel, dstSel) =>
  cdp.call(
    (src, dst) => {
      const from = document.querySelector(src);
      const to = document.querySelector(dst);
      if (!from || !to) return { ok: false, why: `${from ? "" : src} ${to ? "" : dst}` };
      const dt = new DataTransfer();
      from.dispatchEvent(new DragEvent("dragstart", { bubbles: true, dataTransfer: dt }));
      const payload = dt.getData("text/kamp-wishlist");
      for (const type of ["dragenter", "dragover", "drop"]) {
        to.dispatchEvent(
          new DragEvent(type, { bubbles: true, cancelable: true, dataTransfer: dt }),
        );
      }
      return { ok: true, payload };
    },
    srcSel,
    dstSel,
  );
const rightClick = (cdp, selector) =>
  cdp.call((sel) => {
    const el = document.querySelector(sel);
    if (!el) return false;
    const r = el.getBoundingClientRect();
    el.dispatchEvent(
      new MouseEvent("contextmenu", {
        bubbles: true,
        cancelable: true,
        clientX: r.left + 10,
        clientY: r.top + 10,
      }),
    );
    return true;
  }, selector);
// The open menu's own items (the first .track-context-menu; a submenu is a
// second one).
const menuItems = (cdp) =>
  cdp.evaluate(
    `[...(document.querySelector('.track-context-menu')?.querySelectorAll(':scope > .track-context-menu-item, :scope > div > .track-context-menu-item') ?? [])].map((b) => b.textContent.replace('›', '').trim())`,
  );
const clickMenuItem = (cdp, label) =>
  cdp.call((wanted) => {
    const b = [...document.querySelectorAll(".track-context-menu .track-context-menu-item")].find(
      (el) => el.textContent.replace("›", "").trim() === wanted,
    );
    if (!b) return false;
    b.click();
    return true;
  }, label);
const queueTail = (q) =>
  (q?.tracks ?? []).map((t) => wishlistUriOf(t).split("/").slice(-2).join("/"));

async function phaseMenus() {
  await startServer();
  const cdp = await startElectron();
  try {
    if (!(await appReady(cdp))) throw new Error("app never rendered tabs");
    await waitFor(
      cdp,
      `${TABS}.some((b) => b.textContent.trim() === 'Wishlist')`,
      "the Wishlist tab",
      30000,
    );
    await clickTab(cdp, "Wishlist");
    await waitFor(cdp, `!!document.querySelector('${PANE} [data-wishlist-key]')`, "cards");
    await cdp.evaluate("document.querySelector('.panel-tab--queue')?.click(); true");
    await waitFor(cdp, "!!document.querySelector('.queue-empty')", "an empty queue");
    // Plain rows, so a drop can target a row by its index.
    await cdp.evaluate(
      "(() => { const b = document.querySelector('.queue-album-toggle'); if (b && b.getAttribute('aria-pressed') === 'true') b.click(); return true })()",
    );

    // 1. Drag a grid card onto the empty queue: the whole release, in order.
    const d1 = await drag(cdp, `${PANE} [data-wishlist-key="a:1000001"]`, ".queue-empty");
    let q = null;
    const dropped = await waitUntil(
      async () => (q = await queueNow())?.tracks?.length === 3,
      "the dropped release",
      15000,
    )
      .then(() => true)
      .catch(() => false);
    check(
      d1.ok &&
        dropped &&
        JSON.stringify(queueTail(q)) ===
          JSON.stringify(["a1000001/1", "a1000001/2", "a1000001/3"]),
      "dragging a wishlist card onto the queue adds the release in page order",
      `payload=${d1.payload} queue=${JSON.stringify(queueTail(q))}`,
    );

    // 2. Drag one track row onto queue row 1: that track, inserted there.
    check(await openCard(cdp, "a:1000002"), "a two-track album opens");
    await tracksShown(cdp);
    await waitFor(cdp, `!!document.querySelector('.queue-panel li[data-drop-idx="1"]')`, "queue rows");
    const d2 = await drag(
      cdp,
      `${PANE} .wishlist-track[data-position="2"]`,
      '.queue-panel li[data-drop-idx="1"]',
    );
    const inserted = await waitUntil(
      async () => (q = await queueNow())?.tracks?.length === 4,
      "the dropped track",
      15000,
    )
      .then(() => true)
      .catch(() => false);
    check(
      d2.ok && inserted && queueTail(q)[1] === "a1000002/2",
      "dragging a wishlist track onto a queue row inserts just that track there",
      `payload=${d2.payload} queue=${JSON.stringify(queueTail(q))}`,
    );

    // 3. A row's context menu is the library track menu, with a real track.
    await rightClick(cdp, `${PANE} .wishlist-track[data-position="1"]`);
    await waitFor(cdp, "!!document.querySelector('.track-context-menu')", "the track menu");
    const rowItems = await menuItems(cdp);
    check(
      ["Play Next", "Add to Queue", "Add to Favorites", "Go to Album", "Add to Playlist"].every(
        (l) => rowItems.includes(l),
      ) && !rowItems.includes("Go to Artist"),
      "a track row's menu offers the track actions, and no Go to Artist without a library artist",
      JSON.stringify(rowItems),
    );
    await clickMenuItem(cdp, "Play Next");
    const nexted = await waitUntil(
      async () => {
        q = await queueNow();
        return q && q.position >= 0 && queueTail(q)[q.position + 1] === "a1000002/1";
      },
      "play next",
      15000,
    )
      .then(() => true)
      .catch(() => false);
    check(nexted, "Play Next from the track menu puts that track next", JSON.stringify(queueTail(q)));

    // 4. A grid card's menu: queue actions, no library-only items, and a
    // click on it doesn't open the card underneath.
    await clickTab(cdp, "Wishlist");
    await cdp.evaluate(
      `document.querySelector('${PANE} .wishlist-album__back')?.click(); true`,
    );
    await waitFor(cdp, `!!document.querySelector('${PANE} [data-wishlist-key]')`, "the grid");
    await rightClick(cdp, `${PANE} [data-wishlist-key="a:1000003"]`);
    await waitFor(cdp, "!!document.querySelector('.track-context-menu')", "the card menu");
    const cardItems = await menuItems(cdp);
    check(
      JSON.stringify(cardItems) ===
        JSON.stringify([
          "Play",
          "Play Next",
          "Add to Queue",
          "Add to Playlist",
          "Remove from Wishlist",
        ]),
      "a wishlist card's menu offers Play, Play Next, Add to Queue, Add to Playlist and Remove",
      JSON.stringify(cardItems),
    );
    const before = (await queueNow()).tracks.length;
    await clickMenuItem(cdp, "Add to Queue");
    const appended = await waitUntil(
      async () => (q = await queueNow())?.tracks?.length === before + 2,
      "the appended release",
      15000,
    )
      .then(() => true)
      .catch(() => false);
    check(
      appended && queueTail(q).slice(-2).join() === "a1000003/1,a1000003/2",
      "Add to Queue from the card menu appends the release",
      JSON.stringify(queueTail(q)),
    );
    check(
      !(await cdp.evaluate(`!!document.querySelector('${PANE} [data-wishlist-open]')`)),
      "clicking a card's menu item does not open the card",
    );

    // 5. Add to Playlist > New Playlist from the card menu.
    await rightClick(cdp, `${PANE} [data-wishlist-key="a:1000004"]`);
    await waitFor(cdp, "!!document.querySelector('.track-context-menu')", "the card menu");
    const trigger = await cdp.call(() => {
      const b = [...document.querySelectorAll(".track-context-menu .track-context-menu-item")].find(
        (el) => el.textContent.includes("Add to Playlist"),
      );
      if (!b) return null;
      const r = b.getBoundingClientRect();
      return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    });
    if (trigger) {
      await cdp.send("Input.dispatchMouseEvent", { type: "mouseMoved", x: trigger.x, y: trigger.y });
    }
    await waitFor(
      cdp,
      "document.querySelectorAll('.track-context-menu').length >= 2",
      "the playlist submenu",
    );
    await clickMenuItem(cdp, "New Playlist");
    let pl = null;
    const made = await waitUntil(
      async () => {
        const lists = (await api("/api/v1/playlists")).body ?? [];
        pl = lists.find((p) => p.title === "New Playlist");
        if (!pl) return false;
        const tracks = (await api(`/api/v1/playlists/${pl.id}/tracks`)).body ?? [];
        return tracks.length === 2;
      },
      "the new playlist",
      15000,
    )
      .then(() => true)
      .catch(() => false);
    check(made, "Add to Playlist > New Playlist puts the release in a new playlist");
  } finally {
    await stopElectron(cdp);
    await stopServer();
  }
}

// KAMP-811: remove from the wishlist, from the card menu and the album page.
// Bandcamp's write is a stand-in that records the request (or refuses while
// the harness rate limit is on); Kamp's side of the removal is the real one.
const wishlistKeys = async () =>
  ((await api("/api/v1/wishlist")).body?.items ?? []).map(keyOf);
const removals = async () => (await harness("bandcamp/removals")).body.removals;

async function phaseRemove() {
  await startServer();
  const cdp = await startElectron();
  try {
    if (!(await appReady(cdp))) throw new Error("app never rendered tabs");
    await waitFor(
      cdp,
      `${TABS}.some((b) => b.textContent.trim() === 'Wishlist')`,
      "the Wishlist tab",
      30000,
    );
    await clickTab(cdp, "Wishlist");
    await waitFor(cdp, `!!document.querySelector('${PANE} [data-wishlist-key]')`, "cards");

    // 1. From the card menu, with nothing in a playlist: no prompt, gone.
    await rightClick(cdp, `${PANE} [data-wishlist-key="a:1000010"]`);
    await waitFor(cdp, "!!document.querySelector('.track-context-menu')", "the card menu");
    check(
      (await menuItems(cdp)).includes("Remove from Wishlist"),
      "the card menu offers Remove from Wishlist",
    );
    await clickMenuItem(cdp, "Remove from Wishlist");
    const gone = await waitFor(
      cdp,
      `!document.querySelector('${PANE} [data-wishlist-key="a:1000010"]')`,
      "the card to go",
    );
    check(
      gone &&
        (await removals()).includes("1000010") &&
        !(await wishlistKeys()).includes("a:1000010"),
      "Remove asks Bandcamp, then the card and the row are gone",
    );
    if (gone) removed += 1;

    // 2. A refusal changes nothing.
    await harness("bandcamp/rate-limit", { on: true });
    await rightClick(cdp, `${PANE} [data-wishlist-key="a:1000011"]`);
    await waitFor(cdp, "!!document.querySelector('.track-context-menu')", "the card menu");
    await clickMenuItem(cdp, "Remove from Wishlist");
    await sleep(1500);
    check(
      (await cdp.evaluate(
        `!!document.querySelector('${PANE} [data-wishlist-key="a:1000011"]')`,
      )) && (await wishlistKeys()).includes("a:1000011"),
      "a refused removal leaves the card and the row",
    );
    await harness("bandcamp/rate-limit", { on: false });
    await harness("governor/advance", { seconds: 61 });

    // 3. With a track in a playlist: the prompt, Keep it, then Take it off.
    const mat = (
      await api("/api/v1/wishlist/materialize", {
        method: "POST",
        body: JSON.stringify({ tralbum_id: "1000012", tralbum_type: "a" }),
      })
    ).body;
    const tid = mat.tracks[0].id;
    const pl = (
      await api("/api/v1/playlists", {
        method: "POST",
        body: JSON.stringify({ title: "Keeps" }),
      })
    ).body;
    await api(`/api/v1/playlists/${pl.id}/tracks`, {
      method: "POST",
      body: JSON.stringify({ id: tid }),
    });
    check(await openCard(cdp, "a:1000012"), "an album with a track in a playlist opens");
    await clickIn(cdp, '[data-wishlist-action="remove"]');
    const prompted = await waitFor(
      cdp,
      "document.querySelector('[data-wishlist-remove-prompt]')?.dataset.wishlistRemovePrompt === '1/1'",
      "the prompt",
    );
    check(prompted, "removing a record with playlist entries asks first (1 track, 1 playlist)");
    await cdp.call(() => {
      const keep = [...document.querySelectorAll(".modal-btn")].find(
        (b) => b.textContent.trim() === "keep it",
      );
      keep?.click();
      return !!keep;
    });
    await sleep(500);
    check(
      (await wishlistKeys()).includes("a:1000012") &&
        !(await removals()).includes("1000012"),
      "Keep it removes nothing and asks Bandcamp nothing",
    );
    await clickIn(cdp, '[data-wishlist-action="remove"]');
    await waitFor(cdp, "!!document.querySelector('[data-wishlist-remove-confirm]')", "the prompt");
    await cdp.evaluate("document.querySelector('[data-wishlist-remove-confirm]').click(); true");
    const closed = await waitFor(
      cdp,
      `!document.querySelector('${PANE} [data-wishlist-open]')`,
      "the page to close",
    );
    if (closed) removed += 1;
    const entries = (await api(`/api/v1/playlists/${pl.id}/tracks`)).body ?? [];
    check(
      closed &&
        !(await wishlistKeys()).includes("a:1000012") &&
        entries.length === 1 &&
        entries[0].is_available === false,
      "Take it off removes the record, and its playlist entry stays, unavailable",
      JSON.stringify(entries.map((e) => [e.id, e.is_available])),
    );
  } finally {
    await stopElectron(cdp);
    await stopServer();
  }
}

// KAMP-819: the Wishlist grid's sort control.
const pickSort = async (cdp, label) => {
  await cdp.call((pane) => {
    document
      .querySelector(`${pane} .album-grid-toolbar .toolbar-dropdown-trigger:not(.sort-dir-btn)`)
      ?.click();
    return true;
  }, PANE);
  await waitFor(cdp, "!!document.querySelector('.toolbar-dropdown-popover')", "the sort menu");
  return cdp.call((wanted) => {
    const opt = [...document.querySelectorAll(".toolbar-dropdown-popover [role=option]")].find(
      (b) => b.textContent.trim() === wanted,
    );
    opt?.click();
    return !!opt;
  }, label);
};
const sortState = (cdp) =>
  cdp.evaluate(
    `document.querySelector('${PANE} [data-wishlist-sort]')?.dataset.wishlistSort ?? null`,
  );

// KAMP-827: the grid keeps its scroll position across a visit to an album.
// The grid unmounts while an album is open, so without a retained offset it
// comes back at the top.
const mainScrollTop = (cdp) =>
  cdp.evaluate("document.querySelector('.main-content')?.scrollTop ?? null");
// Cards whose art box is inside the scroller's visible area.
const visibleCards = (cdp) =>
  cdp.evaluate(`(() => {
    const sc = document.querySelector('.main-content').getBoundingClientRect();
    return [...document.querySelectorAll('${PANE} [data-wishlist-key]')]
      .filter((c) => {
        const r = c.getBoundingClientRect();
        return r.bottom > sc.top && r.top < sc.bottom;
      })
      // A row with no art id has no <img> at all, so nothing to wait for.
      .map((c) => ({
        key: c.dataset.wishlistKey,
        art: !c.querySelector('img') || !!c.querySelector('.album-art.has-art'),
      }));
  })()`);

async function phaseScroll() {
  await startServer();
  const cdp = await startElectron();
  try {
    if (!(await appReady(cdp))) throw new Error("app never rendered tabs");
    await waitFor(
      cdp,
      `${TABS}.some((b) => b.textContent.trim() === 'Wishlist')`,
      "the Wishlist tab",
      30000,
    );
    await clickTab(cdp, "Wishlist");
    await waitFor(
      cdp,
      `document.querySelectorAll('${PANE} [data-wishlist-key]').length > 100`,
      "the grid",
    );
    await cdp.evaluate(
      "document.querySelector('.main-content').scrollTop = 4000; true",
    );
    await sleep(500);
    const before = await mainScrollTop(cdp);
    check(before > 1000, "the grid scrolls well past the top", `scrollTop=${before}`);
    const shown = await visibleCards(cdp);
    // Open a card that is on screen, the way a user would.
    const target = shown[Math.floor(shown.length / 2)]?.key;
    const opened = await cdp.call(
      (pane, k) => {
        const c = [...document.querySelectorAll(`${pane} [data-wishlist-key]`)].find(
          (el) => el.dataset.wishlistKey === k,
        );
        if (!c) return false;
        c.click();
        return true;
      },
      PANE,
      target,
    );
    check(
      opened &&
        (await waitFor(
          cdp,
          `!!document.querySelector('${PANE} [data-wishlist-open]')`,
          "the album page",
        )),
      "a card in the middle of the grid opens",
      target,
    );
    await cdp.evaluate(
      `document.querySelector('${PANE} .wishlist-album__back').click(); true`,
    );
    await waitFor(
      cdp,
      `!!document.querySelector('${PANE} [data-wishlist-key]')`,
      "the grid again",
    );
    const after = await mainScrollTop(cdp);
    check(
      Math.abs(after - before) <= 1,
      "back from an album, the grid is where it was",
      `before=${before} after=${after}`,
    );
    const again = await visibleCards(cdp);
    check(
      again.some((c) => c.key === target),
      "the opened card is on screen again",
      `target=${target}`,
    );
    const arted = await waitUntil(
      async () => (await visibleCards(cdp)).every((c) => c.art),
      "art for the restored cards",
      15000,
    )
      .then(() => true)
      .catch(() => false);
    check(
      arted,
      "the cards in view at the restored position show their art",
      JSON.stringify((await visibleCards(cdp)).filter((c) => !c.art).map((c) => c.key)),
    );

    // Another tab and back keeps it too (App's per-view offset).
    await clickTab(cdp, "Library");
    await sleep(300);
    await clickTab(cdp, "Wishlist");
    await sleep(300);
    check(
      Math.abs((await mainScrollTop(cdp)) - before) <= 1,
      "switching tabs and back keeps the grid's position",
      `scrollTop=${await mainScrollTop(cdp)}`,
    );
  } finally {
    await stopElectron(cdp);
    await stopServer();
  }
}

async function phaseSort() {
  await startServer();
  const cdp = await startElectron();
  try {
    if (!(await appReady(cdp))) throw new Error("app never rendered tabs");
    await waitFor(
      cdp,
      `${TABS}.some((b) => b.textContent.trim() === 'Wishlist')`,
      "the Wishlist tab",
      30000,
    );
    const libraryBefore = (await api("/api/v1/ui")).body;
    await clickTab(cdp, "Wishlist");
    await waitFor(cdp, `!!document.querySelector('${PANE} [data-wishlist-key]')`, "cards");
    check(
      (await sortState(cdp)) === "date_added:desc",
      "the grid opens sorted by Date Added, newest first",
    );

    // Artist, ascending then reversed.
    const items = (await api("/api/v1/wishlist")).body.items;
    const byArtist = [...items]
      .sort(
        (a, b) =>
          a.band_name.toLowerCase().localeCompare(b.band_name.toLowerCase()) ||
          keyOf(a).localeCompare(keyOf(b)),
      )
      .map(keyOf);
    check(await pickSort(cdp, "Artist"), "the sort menu offers Artist");
    // Artist keeps the current direction (desc); compare against reversed.
    await waitFor(cdp, `document.querySelector('${PANE} [data-wishlist-sort]')?.dataset.wishlistSort === 'artist:desc'`, "artist sort");
    check(
      JSON.stringify(await cardKeys(cdp)) === JSON.stringify([...byArtist].reverse()),
      "Artist sorts the cards by artist (descending)",
    );
    await cdp.evaluate(
      `document.querySelector('${PANE} .album-grid-toolbar .sort-dir-btn').click(); true`,
    );
    await waitFor(cdp, `document.querySelector('${PANE} [data-wishlist-sort]')?.dataset.wishlistSort === 'artist:asc'`, "asc");
    check(
      JSON.stringify(await cardKeys(cdp)) === JSON.stringify(byArtist),
      "the direction toggle reverses it",
    );

    // Most Played: a played release comes first, the never-played after it.
    const mat = (
      await api("/api/v1/wishlist/materialize", {
        method: "POST",
        body: JSON.stringify({ tralbum_id: "1000050", tralbum_type: "a" }),
      })
    ).body;
    await harness("record-play", { track_id: mat.tracks[0].id });
    await pickSort(cdp, "Most Played");
    await cdp.evaluate(
      `(() => { const b = document.querySelector('${PANE} .album-grid-toolbar .sort-dir-btn'); if (b && b.getAttribute('aria-label') === 'Sort ascending') b.click(); return true })()`,
    );
    const firstPlayed = await waitFor(
      cdp,
      `document.querySelector('${PANE} [data-wishlist-key]')?.dataset.wishlistKey === 'a:1000050'`,
      "the played release first",
    );
    check(firstPlayed, "Most Played puts the played release first");

    // The choice survives a reload; the Library's sort is untouched.
    const chosen = await sortState(cdp);
    await cdp.send("Page.reload", {});
    await appReady(cdp);
    await clickTab(cdp, "Wishlist");
    const kept = await waitFor(
      cdp,
      `document.querySelector('${PANE} [data-wishlist-sort]')?.dataset.wishlistSort === ${JSON.stringify(chosen)}`,
      "the saved sort",
    );
    check(kept, "the wishlist's sort survives a reload", String(chosen));
    const libraryAfter = (await api("/api/v1/ui")).body;
    check(
      libraryAfter.sort_order === libraryBefore.sort_order &&
        libraryAfter.sort_dir === libraryBefore.sort_dir,
      "sorting the wishlist leaves the Library's sort alone",
      `${libraryBefore.sort_order}/${libraryBefore.sort_dir} -> ${libraryAfter.sort_order}/${libraryAfter.sort_dir}`,
    );
    // Later phases share this user-data dir and expect the default order.
    await cdp.evaluate("localStorage.removeItem('kamp:wishlist-sort'); true");
  } finally {
    await stopElectron(cdp);
    await stopServer();
  }
}

async function phaseRestart() {
  // The DB persists in HOME; a fresh process reads ui.active_view from it.
  await startServer();
  const cdp = await startElectron();
  try {
    await appReady(cdp);
    await waitFor(
      cdp,
      `${TABS}.some((b) => b.classList.contains('active'))`,
      "an active tab",
    );
    await sleep(1500);
    check(
      (await activeTab(cdp)) === "Wishlist",
      "a real restart (new server and Electron) restores Wishlist",
      await activeTab(cdp),
    );
  } finally {
    await stopElectron(cdp);
    await stopServer();
  }
}

async function phaseRace() {
  // Connected, persisted wishlist, config answered late. Without the
  // configValues !== null guard the bounce fires on the null config and the
  // user lands on Library. Kept under the splash (~1.5 s): onboarding is
  // decided from config at splash end, so a longer delay shows onboarding.
  await startServer();
  await harness("config-delay", { seconds: 1.2 });
  const cdp = await startElectron();
  try {
    await appReady(cdp);
    await sleep(4000);
    check(
      (await activeTab(cdp)) === "Wishlist" &&
        (await persistedView("wishlist")) === "wishlist",
      "a connected user is not bounced out of Wishlist while config loads",
      `tab=${await activeTab(cdp)}`,
    );
  } finally {
    await harness("config-delay", { seconds: 0 }).catch(() => {});
    await stopElectron(cdp);
    await stopServer();
  }
}

// KAMP-822: a click on the seek bar must not leave the bar holding the click
// position. The range input snaps the server's position to its step, so the
// browser's change event after pointerup looked like a user edit, re-armed
// the scrub value, and the bar ignored every position after it.
async function phaseSeek() {
  await startServer({ realEngine: true });
  const cdp = await startElectron();
  try {
    if (!(await appReady(cdp))) throw new Error("app never rendered tabs");
    const mat = await api("/api/v1/wishlist/materialize", {
      method: "POST",
      body: JSON.stringify({ tralbum_id: "1950001", tralbum_type: "a" }),
    });
    const ids = (mat.body?.tracks ?? []).map((t) => t.id);
    const played = await api("/api/v1/player/play-files", {
      method: "POST",
      body: JSON.stringify({ ids: ids.slice(0, 1), start_index: 0 }),
    });
    console.log(
      `      materialize ${mat.status} ids=${JSON.stringify(ids)}; play-files ${played.status}`,
    );
    const label = () =>
      cdp.evaluate(
        `document.querySelector('.transport-progress .time')?.textContent ?? ''`,
      );
    const seconds = (text) => {
      const m = /^(\d+):(\d\d)$/.exec(text);
      return m ? Number(m[1]) * 60 + Number(m[2]) : null;
    };
    check(
      await waitFor(
        cdp,
        `/^0:0[1-9]$/.test(document.querySelector('.transport-progress .time')?.textContent ?? '')`,
        "the tone to start playing",
        15000,
      ),
      "the transport shows a moving position before any click",
      `${await label()}; engine ${JSON.stringify((await harness("engine")).body)}`,
    );
    const bar = await cdp.evaluate(
      `(() => { const r = document.querySelector('.seek-bar').getBoundingClientRect();
        return { left: r.left, width: r.width, y: r.top + r.height / 2 }; })()`,
    );
    // Clicks between 10% and 45% of a 15 s tone, so each stays inside the
    // track: a track change would clear a wedge and hide it (KAMP-284).
    // Real hands vary: a still click, a click that drifts a few pixels before
    // release, a click on the thumb itself, and a click then an arrow key
    // (the click leaves the slider focused).
    const mouse = (type, x, buttons) =>
      cdp.send("Input.dispatchMouseEvent", {
        type,
        x,
        y: bar.y,
        button: "left",
        buttons,
        clickCount: 1,
      });
    const thumbX = () =>
      cdp.evaluate(
        `(() => { const el = document.querySelector('.seek-bar');
          const r = el.getBoundingClientRect();
          return r.left + r.width * (Number(el.value) / Number(el.max || 1)); })()`,
      );
    for (let n = 0; n < 12; n++) {
      const kind = ["still", "drift", "thumb", "key"][n % 4];
      const x =
        kind === "thumb" ? await thumbX() : bar.left + bar.width * (0.1 + n * 0.03);
      await mouse("mouseMoved", x, 0);
      await mouse("mousePressed", x, 1);
      if (kind === "drift") {
        await sleep(40);
        await mouse("mouseMoved", x + 3, 1);
        await sleep(40);
        await mouse("mouseReleased", x + 3, 0);
      } else {
        await sleep(60);
        await mouse("mouseReleased", x, 0);
      }
      if (kind === "key") {
        // The click leaves the slider focused; an arrow key then reaches it.
        for (const type of ["keyDown", "keyUp"])
          await cdp.send("Input.dispatchKeyEvent", {
            type,
            key: "ArrowRight",
            code: "ArrowRight",
            windowsVirtualKeyCode: 39,
          });
      }
      await sleep(2500);
      const server = (await api("/api/v1/player/state")).body?.position ?? -1;
      const shown = seconds(await label());
      // Playback has to be moving (every click lands past 1.5 s), or "the
      // label matches the server" is 0 = 0 and proves nothing.
      check(
        server > 1.5 && shown !== null && Math.abs(shown - server) <= 1.5,
        `after click ${n + 1} (${kind}), the bar follows playback`,
        `shows ${shown}s, playing at ${server.toFixed(1)}s`,
      );
    }
  } finally {
    await stopElectron(cdp);
    await stopServer();
  }
}

async function phaseDisconnected() {
  await startServer({ connected: false });
  const cdp = await startElectron();
  try {
    await appReady(cdp);
    await sleep(3000);
    const titles = await tabTitles(cdp);
    check(
      !titles.includes("Wishlist") && !titles.includes("Crate"),
      "disconnected: the Wishlist and Crate tabs are gone",
      titles.join(" | "),
    );
    check(
      (await activeTab(cdp)) === "Library",
      "disconnected: a persisted Wishlist view lands on Library",
      await activeTab(cdp),
    );
    check(
      (await persistedView("library")) === "library",
      "disconnected: the fallback is persisted",
    );
  } finally {
    await stopElectron(cdp);
    await stopServer();
  }
}

async function main() {
  for (const port of [47483, CDP_PORT]) {
    if (await listening(port))
      throw new Error(`port ${port} is in use; quit Kamp first`);
  }
  rmSync(SCRATCH, { recursive: true, force: true });
  mkdirSync(HOME, { recursive: true });
  mkdirSync(USER_DATA, { recursive: true });
  if (!args.includes("--skip-build")) {
    // electron-vite build directly: `npm run build` can strip kamp_ui deps.
    const b = spawnSync(
      join(UI, "node_modules", ".bin", "electron-vite"),
      ["build"],
      { cwd: UI, stdio: "inherit" },
    );
    if (b.status !== 0) throw new Error("electron-vite build failed");
  }
  // The later phases need a persisted wishlist view. phaseGrid leaves one;
  // without it, write one through a server of its own first.
  const persistWishlistView = async () => {
    if (ONLY.includes("grid")) return;
    await startServer();
    const r = await api("/api/v1/ui/active-view", {
      method: "POST",
      body: JSON.stringify({ view: "wishlist" }),
    });
    if (r.status !== 200)
      throw new Error(`could not persist the wishlist view: HTTP ${r.status}`);
    await stopServer();
  };
  // The album phase runs first: the grid phase ends by clearing every row.
  if (ONLY.includes("album")) await phaseAlbum();
  // Before grid for the same reason; it needs the seeded rows.
  if (ONLY.includes("queue")) await phaseQueue();
  if (ONLY.includes("purchase")) await phasePurchase();
  if (ONLY.includes("menus")) await phaseMenus();
  if (ONLY.includes("remove")) await phaseRemove();
  if (ONLY.includes("sort")) await phaseSort();
  if (ONLY.includes("scroll")) await phaseScroll();
  if (ONLY.includes("grid") || ONLY.includes("placement-only"))
    await phaseGrid();
  if (ONLY.includes("restart")) {
    await persistWishlistView();
    await phaseRestart();
  }
  if (ONLY.includes("race")) {
    await persistWishlistView();
    await phaseRace();
  }
  if (ONLY.includes("disconnected")) {
    await persistWishlistView();
    await phaseDisconnected();
  }
  // Last: its real-engine server seeds the playback albums into the shared
  // scratch DB, which would change the grid's card count.
  if (ONLY.includes("seek")) await phaseSeek();
  console.log(
    failures === 0 ? "\nALL CHECKS PASSED" : `\n${failures} CHECK(S) FAILED`,
  );
  return failures === 0 ? 0 : 1;
}

// A stopped run must not leave a server holding 47483: the next Kamp launch
// would attach to it.
for (const sig of ["SIGINT", "SIGTERM"]) {
  process.on(sig, () => {
    killTree(electron);
    killTree(server);
    process.exit(130);
  });
}

main()
  .then((code) => process.exit(code))
  .catch(async (e) => {
    console.error(e.message);
    killTree(electron);
    killTree(server);
    process.exit(2);
  });
