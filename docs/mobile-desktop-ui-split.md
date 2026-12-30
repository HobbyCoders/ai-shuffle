# Mobile and desktop UI split

Decided 2026-09-07; revised 2026-09-08; delivery changed 2026-10-02 (the
worker serves the phone UI, see "How the apps get the UI"). There are two UIs
and two builds:

- **Web UI (`frontend/`) — desktop only.** This is what a worker serves at
  `/`. Every browser, at any window width, including a phone browser, gets the
  desktop shell. A narrow window only resizes it: the sidebar becomes an
  overlay, drawers clamp to the viewport, rows wrap. It never turns into the
  mobile UI, and it carries no mobile-shell code or CSS at all.
- **Mobile UI (`mobile/`) — the phone apps'.** A separate SvelteKit static
  app (the chat list as its home screen, one bar at the thumb, its own
  composer with a controls sheet, fullscreen panels, touch-sized rows), free to diverge from the web UI over time. Every worker serves it at
  `/mobile/`, beside the web UI, and the Android and iOS apps load it from the
  paired worker.

## Why

The two UIs are separate builds so the phone UI can diverge from the desktop
one without either carrying the other's code. That separation is about
*code*; it says nothing about *where* the phone UI is delivered from.

From 2026-09-07 the Android app bundled its own build of `mobile/`, loaded it
from its asset origin and pinned workers to an API contract. That made every
phone UI change an app release: build, sign, upload to Play internal testing,
wait for testers to update. Most phone UI work is ordinary frontend work in
the shared `$lib`, so in practice almost every UI change needed a Play build,
and the phone lagged the worker until it was installed.

So the phone UI now ships with the worker, like the desktop UI. The app
release is only for what really is native: phone tools, permissions, pairing,
the WebView shell and the native bridges. The trade-off is that the page now
changes with the worker. A worker update can change what the phone shows, and
a page must cope with app builds older or newer than itself. The capability
descriptor below is the contract for that, and the apps' confinement (only the
paired worker's `/mobile/` is a chat document, only that worker may be
reached) is unchanged.

| Change | What ships it |
|---|---|
| Anything under `mobile/` or the shared `frontend/src/lib` | a worker update |
| Phone tools, permissions, pairing, a new or changed native bridge | an app release (Play internal testing / TestFlight) |
| A new native capability the page uses | an app release first, then a worker release whose page checks `nativeCapability()` |

## Where things live

| | `frontend/` (web UI) | `mobile/` (mobile UI) |
|---|---|---|
| Kind | SvelteKit static app served by the worker at `/` | SvelteKit static app served by the worker at `/mobile/` |
| Shell | `src/lib/components/layout/AppLayout.svelte` (desktop) | `src/shell/MobileAppLayout.svelte` (home, the chat list, under the chat or page) |
| Shared code | `src/lib` | the same `src/lib`, via `kit.files.lib = '../frontend/src/lib'` (`$lib` resolves there) |
| Page | `src/routes/+page.svelte` → shared `AppPage` with the desktop shell | `src/routes/+page.svelte` → the same `AppPage` with the mobile shell |
| Root layout | `src/routes/+layout.svelte` → shared `RootLayout` | `src/routes/+layout.svelte` → `RootLayout` with `mobileApp` |
| `<html data-platform>` | `desktop`, static in `src/app.html` | `mobile`, static in `src/app.html` |
| Mobile CSS | none | `src/mobile.css` (global rules) |
| Mobile-only modules | none | `src/shell/*` (AppTopBar, ThumbBar, PlacesSheet, WorkerSwitcher, UpdateChoices, mobile-composer-collapse) |
| Build flag | `VITE_SHUFFLE_SHELL` unset → desktop | `VITE_SHUFFLE_SHELL=mobile` (set by `vite.config.js`) |
| Dependencies | `node_modules` | linked to `../frontend/node_modules` (`npm run deps`) |

### How the shell is chosen

By build, and by nothing else. `frontend/src/lib/utils/platform.ts` reads
`import.meta.env.VITE_SHUFFLE_SHELL`; `platform.svelte.ts` exposes it as
`platform.isMobile` / `platform.isDesktop` (reactive) and `isMobileUi()` for
plain modules. In the web build this is a constant `desktop`: there is no
user-agent sniffing, no `?ui=` override and no localStorage key. The mobile
app additionally calls `setPlatformForMobileApp()` in its root layout, before
anything renders. The value is fixed for the life of the page; resize
listeners must not change it.

### The seam for shared components

Shared components keep their `platform.isMobile` *behaviour* switches — a
`$derived(platform.isMobile)` that changes what a component does is fine to
share. What they must not do is import mobile-only code. The composer's
mobile behaviour (collapse, swipe-to-open gesture, controls sheet) is reached
through `frontend/src/lib/components/chat/composer-shell.ts`: the web build
gets desktop no-op defaults, and `mobile/src/shell/register.ts` registers the
real implementations at startup. A new chat on the phone
is part of the shared composer (`chat/phone/NewChatStart.svelte`). `MainPanel` takes an optional `header`
snippet so the mobile app can put its `AppTopBar` where the web UI renders
`StudioTopBar`. In a chat that bar holds Back, the title (Chat actions), Git and
New chat; on a new chat's page, Back and the project names; on a page, the page's name and its own actions.
Chats have a dedicated second action row: transcript download pinned to the left
and the single Git dropdown pinned to the right. Other pages keep just the title
bar. The action row does not use an overflow rail that could clip the Git panel.
Swarm workflow controls, stages, and history live in that dropdown; non-Git chats
get a standalone workflow dropdown instead. The conversation's live task strip
shows only running tasks, not completed/failed receipts or full swarm boards.
At phone widths the Git trigger keeps a short label: the desktop label (or the
+/− numbers), or the branch name for an unreadable checkout, truncated with an
ellipsis to leave room for the chat title. The dimmer detail drops; the
accessible name and the opened panel still expose the full status.
Mobile header and Git-sheet actions use matching 44px touch targets; both halves
of a split action share the same height. The phone app draws the Git panel in
the shared `PhoneSheet`; the panel's contents, locks and guards are one snippet
for both shells. Its browser panel has one bar (Back, Reload, address, More,
Close); tabs, control, Design and size live in `BrowserPhoneMenu`. Vault opens from a 44px shield
icon in the phone header as a bottom sheet (an anchored panel on desktop), with
one scrolling body below a fixed close/header row. Connection details wrap within the card and
saved host-key fingerprints remain available through a disclosure. Mobile fields
retain their touch size on unfolded screens; desktop cards do not inherit mobile
spacing or platform rules. Authentication and approval behavior are unchanged.

Git writes lock by checkout/branch, not just the viewed chat. Sessions sharing a
worktree or logical branch disable mutations while status/swarm views stay
readable; independent identified branches remain usable. Fresh owner-side leases,
draining turns, and active background jobs also guard local/peer API writes.
Unknown activity fails closed. PR merges check their head/base before writing,
including a fresh check at the queued merge stage.

Git uses a draggable bottom sheet in the mobile build at every width (including
unfolded phones). A web window at phone width also uses that sheet; a wider one
has the pill and its panel. Drag the handle down
to dismiss, or tap/activate it; a short/cancelled drag snaps back. The panel
content scrolls normally, independently of the handle.

### The desktop chat's frame

Wider than phone width, a chat has no bar across the top (`chat-frame.svelte.ts`;
`MainPanel` owns it and hands it to `MessageArea` as a context):

- `ChatHead` is the first thing in the transcript: the title with its menu
  (`SessionTitleMenu`), and one line with a parent chat's link, project, branch
  and, when the chat runs elsewhere, the worker. Its height never depends on what
  it says and it keeps its room while older turns wait above the first row, so it
  cannot move the reader.
- `ChatEdge` lies over the transcript's top: a fade, and the small title once the
  large one is out of sight. It also has the button that brings the side panel
  back and, in the desktop app, the strip the window is dragged by.
- `GitHeaderActions` is a pill in the top right corner that grows into its panel
  (`pill-motion.ts`). It is absent when there is nothing to say and nothing to do.
  Where it would reach over the text column, `cornerGeometry` leaves it room. In
  the desktop app it sits below the window's buttons.
- `SessionSidePanel` frames everything beside the chat with its name, full width,
  close and a drag edge. The view inside brings only its own controls. In a narrow
  window it covers the chat.

At phone width the web UI keeps `StudioTopBar` and the Git sheet. The phone app
has none of this frame.

### Mobile CSS

Svelte scoped styles cannot be split by build, so every rule that used to sit
behind `:global(html[data-platform='mobile'])` in a shared component now
lives in `mobile/src/mobile.css` as a global rule, one section per source
file. The selector prefix there is `html:root[data-platform='mobile']`: the
`:root` adds the one class level the Svelte scoping hash used to add, so each
rule keeps exactly the specificity it had and still wins over the component's
own scoped desktop declarations. Author class names survive Svelte scoping, so
no markup changes were needed to target them. `mobile.css` is imported last by
the mobile page so it lands after the shared component styles in the bundle.

When you add mobile-specific styling to a shared component, add it to
`mobile.css` under that file's section. `frontend/scripts/check-no-mobile-ui.mjs`
(run by `npm run check` and after `npm run build`) fails the web build if
`data-platform='mobile'` reappears under `frontend/src` or in the output.

## How the apps get the UI

1. `mobile/` builds with `paths.base = '/mobile'` and an `index.html`
   fallback (client-only, no service worker, no manifest).
2. `npm run build` in `frontend/` runs `frontend/scripts/build-mobile-ui.mjs`,
   which builds the desktop UI, then `mobile/`; either failure fails the build.
   SvelteKit rewrites the desktop's generated tsconfig during config resolution
   and postbuild analysis/prerender, while mobile reads it for shared sources
   and its Vite config, so the builds must not overlap. Its `postbuild` copies
   `mobile/build` into
   `frontend/build/mobile`, then writes a gzip copy next to each larger hashed
   JS, CSS and SVG file of both UIs (`frontend/scripts/precompress.mjs`). The
   worker sends the copy to clients that accept gzip (`app/static_assets.py`).
   Every install path
   copies `frontend/build` into `app/static` (Docker image, source archive,
   desktop source build), so every worker has `app/static/mobile`. A build
   without it fails unless `SHUFFLE_SKIP_MOBILE_UI=1` is set on purpose.
3. `app/mobile_ui.py` serves it at `/mobile/`: hashed assets from
   `/mobile/_app`, real files as themselves, every other route the entry page,
   and missing file-like paths as 404. `/mobile` redirects to `/mobile/`. The
   page is public like the desktop `index.html`; every API call it makes is
   authenticated. Branch previews (`app/preview.py`) serve the branch's
   `/mobile/` under the same owner check.
4. **Android.** `ChatActivity` loads `MobileUi.indexUrl(base)`
   (`https://<worker>/mobile/`). It injects the runtime with
   `WebViewCompat.addDocumentStartJavaScript` scoped to the worker origin and
   guarded to the top-level `/mobile/` page. It confines the WebView: only the
   worker's `/mobile/` pages may be the document (`MobileUi.isUiUrl`, no dot
   segments), the paired worker may be *called* (fetch / SSE / WebSocket /
   media), and nothing else. Any other worker document (the desktop UI, an API
   response) is refused, and worker files go to the save bridge. Every native
   bridge checks `MobileUi.isUiUrl` on the top-level document.
5. **iOS.** `ChatWebController` loads `MobileUI.indexURL(base:)`. WebKit user
   scripts cannot be scoped to an origin, so the bootstrap checks
   `window.top`, `location.origin` and the `/mobile/` path itself. A content
   rule list (`ChatPolicy.contentRules`) blocks every load except the worker's
   `https://`/`wss://` origin, `data:` and `blob:`.
6. **Errors.** If the worker answers `/mobile/` with an HTTP error, both apps
   show a status instead of a page. A 404 means the worker is from before
   `/mobile/` existed: "This worker is too old to serve the phone UI. Update
   the worker, then refresh chat." A connection failure says the worker could
   not be reached.
7. **Offline demo.** The APK still bundles one copy of the phone UI, only for
   Welcome and This phone → Offline demo, which has no worker.
   `android/scripts/sync-offline-demo.sh` copies `mobile/build` to
   `android/app/src/main/assets/offline-demo/` (git-ignored), and Gradle's
   `checkOfflineDemo` task fails an APK build without it. The demo is served
   at `https://offline-demo.shuffle.invalid/mobile/demo`, so the same
   `/mobile` base works. Instrumentation smoke tests serve this copy as the
   fixture worker's `/mobile/` (`PhoneUiFixture`).

The phone UI never registers a service worker. Inside the apps it also
removes any it finds on the worker origin (`pwa.removeAppServiceWorkers`):
Android builds from before the bundled UI loaded the worker's root page, and
its `/sw.js` (scope `/`) would otherwise sit in front of `/mobile/`.

### Runtime contract (`frontend/src/lib/api/runtime.ts`)

Before any page script runs, the app sets:

```js
window.__SHUFFLE_MOBILE__ = {
  apiOrigin: 'https://worker.example', // paired worker's HTTPS origin
  token: 'shc_…',                      // paired session, sent as Bearer
  version: '0.8.6',                    // app versionName (optional)
  deviceName: 'Pixel 9',               // optional
  sendCookies: false,                  // true only for Cloudflare Access workers
  native: {                            // what this app build offers
    platform: 'android',               // or 'ios'
    bridge: 1,                         // bumped when a capability changes shape
    capabilities: ['file-save', 'file-chooser', 'microphone', 'device-tools', 'worker-switch']
  }
};
```

The page uses the paired session, never the worker's cookie, even though it
is now same-origin with the worker. Every request in `$lib` goes through the
helpers:

- `apiBase()`: `'/api/v1'` on the web UI, `'https://worker/api/v1'` in the app.
- `apiOrigin()` and `apiUrl(path)`.
- `authHeaders()`: `Authorization: Bearer …` in the app.
- `requestCredentials()`: `include` on the web UI; `omit` in the app unless
  `sendCookies` is set.
- `withAuth(init)`: applies both.
- `wsUrl(path, params)` / `wsBaseUrl(path)`: `wss://worker…?token=…` in the app.
- `isBundledMobile()`.

A new token reaches a loaded page through
`window.shuffleMobileSetToken(token)` or a `message` event
`{ type: 'shuffle-mobile-token', token }` from the page's own origin, with no
reload. On the worker:

- `Authorization: Bearer shc_…` is accepted by every `require_auth` route and
  is CSRF-exempt.
- The chat, global and browser WebSockets take `?token=`.
- The origins of app builds from before `/mobile/` stay in the CORS allow-list
  (`app/core/cors.py`): Android's asset origin and iOS's `aishuffle://app`.

### Native capabilities

The page outlives any one app build: a worker update reaches every installed
app version at once. So the page must not assume a native feature exists.
`nativeBridge()` returns the descriptor, and `nativeCapability(name)` is
true only when the app showing the page offers `name`:

| Capability | Android | iOS | What it is |
|---|---|---|---|
| `file-save` | yes | no | the `shuffleFileSave` download bridge (system Save dialog) |
| `file-chooser` | yes | yes | `<input type=file>` opens the system picker |
| `microphone` | yes | yes | `getUserMedia` audio for the page's own voice mode |
| `device-tools` | yes | no | phone tools the worker can call on this device |
| `worker-switch` | yes | no | the app connects to another paired worker when the page navigates to `/mobile/?connect=<origin>` |
| `voice-routing` | yes | no | the app follows headset routes while the page reports a call (`voice-call` over `shuffleShell`) |
| `voice-call-controls` | yes | no | the app keeps a call running with the phone locked, with an ongoing notification; the page reports `voice-call-state` and answers its Mute/Hang up as a `shufflevoicecall` window event |
| `app-settings` | yes | no | the app opens its own This phone page (account, sign out, trusted devices, workers, phone tools, delete account) on `{"type":"app-settings"}` over `shuffleShell` |
| `worker-list` | yes | no | the app sends the page this phone's workers, connects to one by id, opens the native link-a-worker page, and lifts its loading surface on `ui-ready` (messages below) |

Both are false on the web UI and in app builds from before the descriptor.
Those builds bundle their own UI, so they never show a worker page anyway.
The rules for changing the contract:

- Adding a native capability means adding its name to `MobileUi.CAPABILITIES`
  (Android) or `MobileUI.capabilities` (iOS) in the same app release.
- Changing a bridge's shape incompatibly means bumping `BRIDGE_VERSION` /
  `bridgeVersion` on both platforms.
- Names are never renamed or reused.

### Switching workers and the worker bar

The connected worker's name is the first line of the phone's menu (the desktop's has none)
(`frontend/src/lib/components/layout/places/WorkerName.svelte`). Home does not repeat it (owner,
2026-12-26): a line under its headline appears only while that worker is out of
reach, offline or being switched. A tap on it opens the
Workers sheet, and a tap on a worker there switches
(`mobile/src/shell/WorkerSwitcher.svelte`). In a chat the worker row in Chat
actions opens the same sheet. The line shows when there is more than one worker,
when the viewer may update them, and always in the app, where it is also the way to
add one. A chat's own bar
names the worker only when it is out of reach or is not the first one this
phone connected through. The component stays mounted under every chat and page,
so the app's own bar never comes back.

Each row has the worker's name and one state: needs you, working, idle or
offline. The current worker is first, then those that need the owner, then the
last used, and offline ones are last. The app's list and the page's directory
(`/cluster/installs`) are joined by origin (`worker-connection.ts`), so a worker
shows once; an origin that two workers share joins nothing. The app's id decides
what a tap connects to. The page sees no chats of a worker it cannot match, such
as one paired with the phone alone, so that one says "Online" instead of "Idle".

An owner updates the workers from this sheet too. One row after them is the next
step in words (check, download, restart), with what it is about or how the last
check ended under it, and a worker's row says how its update stands when there is
something to say. The rules, the only poll and the requests stay in
`DesktopUpdateButton.svelte`, which home's header always keeps mounted, also under
an open chat. It lends them to the sheet through `sidebar/update-control.svelte.ts`.
On the phone the button itself is only the sign that there is an update: a tap
opens the sheet. A restart that would stop running work opens the choices as a
page of the sheet (`UpdateChoices.svelte`), and the second tap of a double tap
cannot press one of them (`tap-shield.ts`). Claude Code and Antigravity updates are
part of the same step, and there is no separate notice for them. A notice in the phone's bell never
restarts or stops anything; its one button opens this sheet.

The account's workers and the ones this phone knows are two lists, so a step always
names the workers it reaches, by the rule the server sends it by
(`_send` in `app/core/update_workers.py`): a download only those that are behind or
have a provider update, a restart only those that are ready, and one that is up to
date neither (`sidebar/update-reach.ts`). Before a
restart is sent every worker is asked again: if it would reach one that was not named at
the tap, nothing is sent and the choices show the new names. Every request also carries
the workers that were shown (`pressed` in `update-reach.ts`), and the server acts on no
other, so one that joins after that reading is safe too. How a check ended is decided in one
place for the sheet, the bell and the desktop button's notice (`sidebar/update-check-result.ts`),
by evidence Settings shares (`settings/pages/update-check.ts`): a worker is up
to date only when it shows that this check ran. Otherwise the check failed there, with
the reason, or it gave no answer.

Chats of the owner's other workers are already in home's list and open there
without a switch. What a switch changes is the worker behind the page: where a
new chat runs by default, whose files, terminals and settings the pages show,
and whether chats load at all while the old one is out of reach.

A draft survives a switch, and a new chat's draft keeps its project. The app
closes the page for the next worker's, so a pick in this sheet leaves one copy of
the unsent drafts in `localStorage`, under the account (`handed-drafts.ts`). The
next page on this worker takes it once, when that account's sign-in is confirmed.
A switch that fails, or a page that is shown again, takes the copy back, and
signing out or another account signing in removes it. A pick waits for a message
that is still being sent; closing the sheet or another pick replaces it. A page a
voice call keeps leaves none. Closing the page any other way keeps nothing, and a
new chat's branch and worktree follow the account's defaults, as after a reload.

#### With `worker-list`

The page sends these over `shuffleShell` (JSON, at most 256 characters), next to
`{"type":"worker-bar","shown":false}` on a screen that cannot name the worker
(the sign-in problems), so the app's bar with its way back in shows there:

| Message | What the app does |
| --- | --- |
| `{"type":"ui-ready"}` | Takes its loading surface away. Sent once, after the first useful screen (home, chat or sign-in problem) has painted |
| `{"type":"worker-list"}` | Sends its workers, and again after every change |
| `{"type":"connect","worker":"<id>"}` | Connects to that worker |
| `{"type":"add-worker"}` | Opens its page for linking a worker |
| `{"type":"app-settings","section":"account"\|"workers"\|"tools"}` | Opens its "This phone" page at that section |

The app answers with window `CustomEvent`s:

- `shuffleworkers`, `detail: {"workers":[{"id","name","online","current","authorized","origin"}]}`,
  most recently used first. `online` is null while unknown. `origin` is null for
  a worker paired directly with the phone.
- `shuffleconnect`, `detail: {"worker","state","message"?}`, where `state` is
  `connecting` or `refused`. A refusal brings the sheet back with the message on
  the row that was tapped. No answer within 5 seconds of the tap, or 30 seconds
  after `connecting`, counts as one. An answer about any other worker, or after
  the page gave up, is ignored.

The page treats both as untrusted input: it checks every field and only shows
them as text (`frontend/src/lib/api/native-shell.ts`). A live voice call is
asked about before a switch ends it.

#### Without `worker-list`

Tapping one in an Android build with `worker-switch` navigates the page to
`/mobile/?connect=<worker origin>`. The app's WebView client catches that
navigation and never loads it (`ui/WorkerSwitch.kt`). A refusal is the app's own
notice; the page hears nothing and is itself again after 5 seconds. The app checks:

- The URL must be exactly `/mobile/?connect=<value>` on the current worker,
  with no other parameter and no fragment.
- The value must be a bare HTTPS origin: no path, query, fragment or
  credentials.
- It must equal, after normalisation, the saved origin of a worker this phone
  is already paired with (local pairings and the signed-in account's).

The Android launcher (`ui/LaunchActivity`) has no screen of its own. With a
saved worker it opens the last-used one in chat at once, without checking the
others first; with none it opens Welcome. Until the page has drawn, one plain
surface in the app's background colour covers it (`ui/LoadingSurface.kt`). It
lifts on `ui-ready`, or for an older page once the page has visibly drawn. If
neither happens within eight seconds of the load it lifts off whatever the page
shows; a page that shows nothing at all stays covered, and the app says so and
offers Try again. The same surface carries a switch from one worker to another.

What the app says over the page (a file saved or not, another worker opened, a
switch refused) rests just above the page's bottom bar or composer, whose place
it reads from `[data-thumb-bar]` and `.input-slot` (a new chat's page fills the
screen, so its buttons carry `data-thumb-bar` and its slot has no box), and above a headline standing
right over those. It is announced once and leaves after about five seconds or on
a tap; "Saving file…" stays until the save ends. Keep those two hooks when the
page's bottom changes: without them the app leaves room for the usual bar. What
waits on the person above the composer is a box of its own (`.prompt-stack`) and
carries `data-thumb-bar` too.

If the last-used worker does not answer promptly, or its session bootstrap or
main-frame load fails, the app checks the others in parallel, opens the most
recently used one that answers and says so in a short notice after its page
loads. Only workers this phone already has authorization for are eligible; an
account's worker listing alone is not authorization. Failed origins are backed
off for one minute, doubling on repeated outages up to five minutes, across
activity hand-offs. A working connection is never moved just because a
preferred worker comes back. A worker the owner has just picked by hand, or
reached by tapping its notification, is never replaced by another: the app says
it is not answering and offers the choice. With no reachable worker, "No worker
is answering" (`ui/ConnectActivity`) lists the saved workers with their status,
keeps asking, and opens chat as soon as one answers. A silent worker holds the
launch up for about eleven seconds at most, and one that answers without giving a
session for thirty. `ui/ChatOpening.kt` holds these stages, their deadlines and
what coming back to the app does in each.

A manual switch opens the selected worker's chat list. A paired account worker
this phone holds no key for is authorized through its account enrollment first,
which saves this phone's per-worker key, then opens; automatic failover skips
keyless workers. The URL and the messages never carry credentials, and neither
path pairs a new worker. The current worker's chip status uses live request
evidence when available, otherwise its directory status, never an unconditional
online state.

The app has a plain bar of its own (worker name, menu with Refresh chat, Open
another worker and This phone) for a page that never reports a worker switcher.
It stays hidden until that is certain, so it never flashes. The page reports
over the `shuffleShell` web-message bridge, which is scoped like
`shuffleFileSave` to the top-level phone UI page:

- `{"type":"worker-bar","shown":true}` when the worker line mounts with the
  shell, `false` when it goes. The app hides or shows its bar.
- The app's own page, This phone (`ui/ThisPhoneActivity`: account, sign out,
  trusted devices, workers, phone tools, delete account), opens above chat from
  phone Settings, in the group "This phone": Account and devices, Workers on this
  phone, Phone tools. They send `{"type":"app-settings"}` with a `"section"` of
  `"account"`, `"workers"` or `"tools"`; no section, or any other value, opens
  the top. A browser does not have the group. A viewer without Settings has
  "This phone" in the menu. The intent uses SINGLE_TOP, so repeated messages do
  not stack the same screen.
- `{"type":"workers"}`, from older pages, opens This phone at Workers.
- App builds without `worker-list` have older pages in that group: `workers`
  opens their native Workers screen, which is also what "Add worker" does there,
  and `app-settings`, in builds with that capability, their Settings screen. The
  Workers screen has a Settings button for builds without it. Removing that
  fallback still waits for an enforced minimum app build with direct settings
  support (#964).
- With `worker-list`:
  - `{"type":"ui-ready"}`: the page has drawn; the app lifts its loading surface.
  - `{"type":"worker-list"}`: the app answers with a `shuffleworkers` window
    event, `detail: {workers: [{id, name, online, current, authorized,
    origin}]}`, most recently used first, and sends it again whenever it
    changes while this page is shown. `online` is `null` until known. `origin`
    is filled only for workers of the signed-in account; for a directly paired
    worker it is `null`, and its `name` is the one that worker gives itself, or
    "Worker" and a few letters while the app does not know it: never its address.
    No key, device id or account id is ever sent.
  - `{"type":"connect","worker":"<id>"}`: connect to that saved worker. The id
    is only matched against workers this install may open. The answer is a
    `shuffleconnect` event, `detail: {worker, state: "connecting" | "refused",
    message?}`. Every request gets one. After "connecting" the other worker opens
    or "refused" follows within 25 seconds, before the page's own 30 run out, and
    nothing opens after a "refused".
  - A worker with a live call opens in the page that has the call, from every
    native page and notification (`ChatActivity.returnToCall`). For a chat
    notification that page gets an `open-session` event, `detail: {sessionId,
    focus?}`, where `focus` is the agent post to scroll to. A page that does not
    know `focus` opens the chat.
  - `{"type":"add-worker"}`: open the native link-a-worker page; success returns
    to chat on the new worker.
  - A page can only open native pages. Signing in or out, approving a device,
    deleting the account, turning on phone tools and removing a pairing are
    done by the person on the native page, never by a message.
- `{"type":"voice-call","active":…}` and `{"type":"voice-call-state",…}`
  from the voice call (`frontend/src/lib/services/voiceCall.ts` and
  `voiceCallNative.ts`): the app follows headset routes and keeps the call
  running with the phone locked, with an ongoing notification whose Mute and
  Hang up buttons come back as a `shufflevoicecall` window event. Details in
  `android/docs/native-chat-capabilities.md`.

A worker UI from before the page drew its own worker switcher sends nothing, so
the app shows its own bar there. When the page fails to load or chat cannot
open, the loading surface says why, with Try again, Open another worker and
This phone. That also covers a page that loads itself again (after a worker
update) and stays empty; an ordinary reload is not covered. The page side is in `frontend/src/lib/api/native-shell.ts` and
`mobile/src/shell/worker-connection.ts`.

Worker-hosted media on Android uses `WorkerAssetLoader` in the native WebView
client. It intercepts approved file/media URLs and supplies the paired Bearer
token through the existing worker HTTP client. Responses stream with
Range/206 headers intact. It does not put tokens in URLs or grant other worker
documents the native bridge. Redirects and credentials stay restricted to the
paired origin, and token or worker changes cancel in-flight transfers.
Ordinary note attachment links and download anchors use the native save
bridge. Only the Cloudflare Access cookie is forwarded when needed, never a
worker session cookie. iOS has no equivalent yet: WKWebView cannot intercept
`https`.

### Release ordering

**Workers first, then the apps.** An app that loads `/mobile/` needs a worker
that serves it; an older worker answers 404 and the app shows "update the
worker".

1. Release and deploy workers that serve `/mobile/`. Check
   `https://<worker>/mobile/` in a browser. It is served if it shows the phone
   UI, or the phone UI's "session expired" screen when the browser is not
   signed in to that worker.
   Already-installed apps keep working throughout: they bundle their own UI
   and still reach the worker through CORS.
2. Only then build the apps. On Android, a versioned release publishes to Play
   internal testing only with the repository variable
   `ANDROID_WORKERS_READY=true`; a manual workflow run needs
   `publish_download=true`. On iOS, `IOS_WORKERS_READY=true` plays the same
   role (`ios/RELEASING.md`). Leave each unset until step 1 has been verified
   on the workers that testers use.
3. After that, phone UI changes need only step 1. An app release is needed
   only for native changes. If a worker change needs a new capability, ship
   the app first and gate the page on `nativeCapability()`.

Building an APK or a Docker image does not update running workers.

## Rules for component code

**Script.** Anything that means "mobile" reads `platform.isMobile`, never
`window.innerWidth`. Window width may drive desktop-shell narrow-window
resizing but must not gate mobile-only behaviour. Mobile-only *modules* go in `mobile/src/shell` and are wired in
through a seam in `$lib` (see above), never imported by shared code.

**Styles.** Shared components carry desktop styles only. Mobile overrides go
in `mobile/src/mobile.css`:

```css
/* mobile/src/mobile.css */
html:root[data-platform='mobile'] .composer { … }
```

Keep the rule bodies as they would be in the component; the prefix supplies
the specificity.

**Smaller width queries stay.** `max-width: 639px`, `560px`, `767px` and
similar are the "minor resizing" the desktop shell keeps in a narrow browser
window. They also apply naturally inside the app because a phone is narrow.
Convert one of them only if its body switches to a different UI (hides the
desktop chrome, shows a mobile-only control) rather than tightening spacing —
and then it belongs in `mobile.css`.

**Input-modality queries stay.** `(pointer: coarse)` and `(hover: none)` are
about the input device, not the shell, and remain valid on touch laptops.

**Slide-out panels and drawers.** On the mobile shell they are fullscreen. On
the desktop shell they are side drawers at every width; clamp them with
`max-width: 100vw` (or `min(<design width>, 100vw)`) instead of switching to
fullscreen at 1080px.

**Tests.** A test of a shared component's mobile *behaviour* calls
`platform.set('mobile')` from `$lib/stores/platform.svelte` (and resets to
`'desktop'`). A test that needs the mobile shell itself (the sheet, the
gesture, mobile CSS) lives in `mobile/src/shell/*.test.ts`, calls
`installMobileShell()` from `./register`, and reads styles from
`src/mobile.css`.

## Sidebar behaviour by shell

| | Desktop, wide | Desktop, narrow (≤1080px) | Mobile |
|---|---|---|---|
| Top bar | None in a chat (its frame, above) | None in a chat; StudioTopBar at phone width | AppTopBar in a chat or page; home has none. ThumbBar at the bottom of home and of every page |
| Sidebar | Docked, resizable, collapse persisted | Overlay, starts collapsed, not persisted | The home screen itself, full size, under every chat and page |
| Dismiss | Toggle in the list; once hidden, at the chat's top edge | Scrim click or any navigation | Opening a chat or page; Back or a right swipe returns |
| Places | `DeskMenu`, from the menu in the Ask anything bar at the panel's foot | Same | `PlacesSheet`, from the menu in ThumbBar |
| A page's list, and search | In the side panel, in place of the chats; Back is in the Ask anything bar | Same | The page itself, over home |
| Chat rows | `StateLine` (one line that weaves, opens, breaks or lies flat), title and clock, then facts | Same | The same line, a large title and the time, then one plain sentence |
| More, Filter, Snooze, Notifications | Popovers | Same | `PhoneSheet` |

### Home and Back in the phone app

Home is a place in history like a chat (`home` in an entry's state,
`lib/navigation/phone-home.svelte.ts`) and the lowest one. A chat, page or new
chat is an entry over it, and a layer over it on screen: `MobileAppLayout` keeps
both mounted and shows one. Back closes the top-most sheet, then steps back
through what is open, then shows home, then leaves the app. The app opens on
home unless its address names a chat or a Settings page; Back from a linked chat
is home too. A chat's own Back and the right swipe go straight home from any
depth (`goHome`).

## Running each

```sh
# Web UI (desktop), served by the worker
cd frontend && npm ci && npm run dev            # http://localhost:5173
cd frontend && npm run check && npm test && npm run build   # → build/, plus build/mobile

# Mobile UI, in a desktop browser against a local backend (same /api proxy)
cd mobile && npm run deps && npm run dev        # http://localhost:5173/mobile/
cd mobile && npm run check && npm test && npm run build   # → mobile/build

# A worker running from this checkout serves both: / and /mobile/

# APK (bundles the offline demo copy first)
bash android/scripts/sync-offline-demo.sh
cd android && ./gradlew testDebugUnitTest assembleDebug
```

Manual checks:

- Load the web build in a desktop browser at 390px wide. Confirm the desktop
  shell (StudioTopBar, floating sidebar), not the app bar.
- Open a worker in the Android app and confirm the mobile shell. In DevTools,
  the document should be `https://<worker>/mobile/`, and API calls should go
  to the worker with an `Authorization: Bearer shc_…` header and no cookie.
- Pair the app with a worker from before `/mobile/`. It should show the
  "update the worker" message.
