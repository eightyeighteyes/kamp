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
// Phases: grid (placement, persistence write, grid, states, live update,
// navigation), restart (persistence across a real restart), race (config
// delayed, must not bounce), disconnected (tab gone, lands on Library).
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
const ONLY = (flag("--only") ?? "grid,restart,race,disconnected").split(",");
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

async function startServer({ connected = true } = {}) {
  const argv = [
    "scripts/kamp_harness_server.py",
    "--home",
    HOME,
    "--seed-wishlist",
    String(SEED),
  ];
  if (!connected) argv.push("--disconnected");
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
        expectedOrder.length === SEED - 1,
      "one card per wishlist row, owned item excluded",
      `dom=${domKeys.length} api=${expectedOrder.length} seeded=${SEED}`,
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
