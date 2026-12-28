# Computer use

Native computer use operates the backend host's desktop. On Windows the pill
at the top of the primary display shows the app, when the agent is waiting for
the mouse and when it is using it. The Agent pointer sits just above the
target window. Cover the window and you cover the pointer too.

**Stop computer use** works throughout the turn. When the keyboard hook is
running, physical **Esc on the host** stops foreground control at any time,
including live tasks, promoted chats and control on macOS or Linux. During
ordinary Windows background work, Esc stops only the chat currently borrowing
the real mouse or keyboard, including held gestures. Between borrows, while
waiting for idle or paused by Take over, Esc belongs to your app. It neither
ends the pause nor stops the chat. The hook never swallows the key. The
agent's own Escape still closes menus and dialogs without stopping control.
The chat's existing Stop button also stops the agent. Starting another turn
re-arms that chat. Stop releases agent-held mouse buttons and modifier keys.

### What stops control, and what does not

Only these latch a stop for the rest of the turn, and each records its reason
(`abort.stop_reason`): physical Esc during real input control (`escape`), **Stop computer
use** in the app (`user`), the chat's Stop or another turn interrupt
(`stopped`, or `interrupt:<source>` when the caller passes the turn's interrupt
source), turning the setting off (`disabled`), and the turn ending
(`completed`). An interrupt whose source is not a person's Stop (shutdown,
usage limit, checkout cleanup) is reported as `TURN_INTERRUPTED`, "the app
interrupted this turn; the user did not stop it". Every refusal returned to the model names that cause in plain
words with a `code` (`USER_INTERRUPTED`, `PERMISSION_REQUIRED`), so the model
never has to guess whether the user stopped it. Each halt is logged at WARNING
with its reason and evidence (for Esc: the hook's flags and scan code).

These never halt the session:

- **Real input only.** Before a click, scroll or drag the pointer must be
  within 2 physical pixels of where it was placed (mixed-DPI rounding and an
  idle sensor's jitter are not a takeover). Further off, a second sample tells
  a moving pointer from a placement problem. Moving: the action is refused
  with `USER_INTERRUPTED` and input pauses for 3 s after the movement, so the
  agent does not fight the person for the pointer. Stable but off: the pointer
  is placed once more, then the action is refused with `POINTER_MISMATCH`.
  An unreadable pointer (lock screen, UAC) returns `DESKTOP_LOCKED`. All three
  are logged at WARNING with expected and actual positions.
- **Cancelled calls.** The host cancels a tool call that runs past its
  per-call timeout (330 s by default) or when the turn is interrupted. The
  running input is invalidated and held keys and buttons are released, but the
  session stays armed; a turn interrupt halts it through its own Stop path.
  `computer_batch` refuses up front a batch whose waits and holds add up to
  more than 240 s.
- **The agent's own Escape.** Windows marks injected keys (LLKHF_INJECTED).
  On Linux (X11) the listener excuses exactly one Escape press for each Escape
  the agent sends, within 0.5 s (see Linux below). On macOS with pynput before
  1.8, which does not report injection, an Escape within 0.5 s of the agent's
  own Escape is ignored.

If the native hotkey or screen overlay cannot start, the control bar reports
the missing capability and retains its Stop button. The native overlay currently
requires Windows. Other supported capture/input platforms (macOS, Linux on X11)
retain in-app status.

## Concurrent sessions

Only one chat can own the shared desktop at a time. Ownership spans the whole
observe/act/verify sequence, including model thinking between calls. Another
chat receives a busy error and can continue other work. There is no queue that
silently takes over the desktop after the user presses Esc. Concurrent tool
calls are also rejected; use `computer_batch` for an ordered sequence.

Ownership ends on turn completion/failure, chat Stop, an armed physical Esc, or disabling
computer use. `release_control` ends it unless the user has taken over. Release invalidates screenshot mappings; a new
owner/turn must capture a fresh image before clicking. Use one native backend
process per desktop: these ownership and status controls are process-local.

Independent cursors would not isolate keyboard focus, windows, clipboard, or
application state. Use browser tools for web work without moving the host cursor.
True parallel desktop work needs separate desktop environments/VMs. Separate
environments can still conflict when editing the same remote record or file.

For comparison, OpenAI documents Windows computer use as foreground control and
recommends a VM for keeping the main desktop available. macOS supports background
use, but OpenAI advises against two simultaneous tasks in the same app.
[Official computer-use guidance](https://learn.chatgpt.com/use-cases/use-your-computer-with-codex#practical-tips).

## Tool contract

**Observations.** A native assistant message that sends input returns one final
view of its pinned window or selected display, even across multiple code cells.
The delegated Claude CLI requests each tool result separately. Each call waits
for its own view, so use `computer_batch` for predictable actions to pay that
cost once. Explicit `screenshot` and `zoom`
still return their images. Set `view=false` on the last action or batch to opt
out. No automatic view is returned while a key or button is held. A saved Deny on
`screenshot` blocks automatic views too. A missing view (`view_missing`) does
not undo successful input. Check the screen before retrying.

Just before input, including a key or mouse release, the host takes a private
reference without publishing it or changing the screenshot id. It compares
native pixels about every 50 ms, ignoring a single solid caret (bar, block or
underline). On Windows the size allowance scales with the display's DPI.
Without a reference, `changed` is omitted.

The host waits at least 600 ms, even if a menu closes right away. A dialog
may still be opening. If only small changes appear, such as typing “hello”,
the result is `changed=true`, `settled=true`. If nothing reacts, both are
false: observe again, don't click twice. After a geometry change or a repaint
that changes more than 1% of a 96-by-54 thumbnail's byte samples, the host
also needs 100 ms of quiet. At one second it stops sampling even if the
screen is still changing (`settled=false`). Stop interrupts the wait. If the
image matches the last one exactly, the result says `unchanged` instead of
sending those pixels again. An automatic view keeps the same `screenshot_id`
only while the display, crop, window and bounds still match. An explicit
`screenshot` always gives a new id and returns display geometry and image size. Coordinate
tools (`mouse_move`, clicks, `scroll`, `left_click_drag`, `zoom` with a region)
take an optional `screenshot_id`. Input is mapped only through the current
screenshot of the selected display; an action is refused with
`STALE_OBSERVATION`, before any input, when:

- it names a screenshot that is no longer current (a newer one replaced it);
- no current screenshot exists (never taken, `switch_display`, `release_control`,
  a cancelled call, a new turn or owner);
- the monitor layout changed since the capture;
- a captured window moved, resized, disappeared, or changed display;
- `focus_window`, `window_control`, or `open_application` invalidated the mapping.

In a Windows chat, `screenshot(window_id)` and zoom show the granted window
itself, even when covered. Reference and settle samples also use `PrintWindow`
with flag 2. A minimized, protected or all-black window returns an error.
A covered Chromium window can stop updating both pixels and control properties.
A view marked `possibly_stale=true` is never settled. The app might already
have carried out the action even though its controls still show the previous
state. The tool reports `NOT_CONFIRMED` and never sends the input again. It
doesn't raise or move the window to refresh it, even when the user is idle.
Ask the user to uncover the window and take a fresh screenshot when they pause.

In foreground mode, crops show what's on screen, including `occluded_by`
windows. Take `screenshot` without `window_id` to clear the pin. Window bounds
are validated once per action (not once per path point). A window-moving drag,
including paired down/move/up calls, completes before its old crop becomes stale
for the next action. During a paired drag, screenshot-id and display-topology
checks still apply. Elevated pointer targets are refused before clicking,
scrolling, or dragging.

A coordinate more than 2 pixels outside the screenshot is refused with
`INVALID_ARGUMENT` instead of being clamped onto the edge (which used to click
whatever sat there, often the taskbar). `zoom` and `list_windows` report the
`screenshot_id` their mapping belongs to.

**Gestures.** Click coordinates may be omitted to use the current pointer (a
current screenshot is still required). `mouse_down` / `mouse_up` accept `button`
(left/right/middle), optional `coordinate` / `screenshot_id`, and `text` modifiers;
`left_mouse_down` / `left_mouse_up` remain left-button aliases. Down-call modifiers
stay held until up; modifiers supplied on up are held through the drop and released.
Pair each down and up in one `computer_batch` on background Windows sessions.
Other sessions can hold keys and buttons across calls. System-key grants still apply,
including pointer modifiers combined with already-held modifiers. `type` while
Ctrl, Alt or Win/Command is held requires system-key permission too. X11 refuses
held Escape. `open_application`, `focus_window`, `click_element` and `set_value`
refuse while keys or buttons are held, even with a system-key grant: release held
keys or buttons first, because these actions can send their own keys or clicks.
Application names must not contain control characters.
Cross-call holds auto-release after **15 seconds**, as well as on errors, Stop,
turn end and `release_control`. Use a short `computer_batch` for a held gesture.
Stop and tool cancellation, in single-call and cross-call drags, release held
keyboard keys first, then send Escape down/up before releasing the mouse button.
This avoids held-key shortcuts and cancels the drag rather than dropping it.
`request_stop` sends Escape for every reason except `escape` (the physical key
already reaches the app) and `completed` (normal turn end retains drop behavior);
`cancel_inflight` also sends it. Escape injection failures are logged and do not
prevent mouse-button release. If a held keyboard key cannot be released, Escape
is skipped to avoid a shortcut, and mouse buttons are still released. No Escape
is sent when no mouse button is held, on a normal drop, or on the 15-second hold
expiry. Tool timeout detaches rather than cancels the running action, so a drag
can finish normally. If an up action finds nothing held, it returns
`released: false` and asks for a fresh screenshot.

`left_click_drag` retains its default straight, 20-step, 0.3-second motion and adds
optional `path` screenshot points, movement `duration`, post-press `hold`,
pre-release `drop_delay`, `button`, and `text` modifiers. Each time is 0–60 seconds.
All points are checked before pressing; the endpoint is checked before release.
Detected pointer takeover releases input rather than moving it back. Activity
recording reuses per-action display geometry, not a new capture instance per step.
`scroll` also accepts `text` modifiers, for example Ctrl+wheel zoom.

On Windows, `type` never writes the clipboard. Real typing uses `SendInput`
in chunks of up to 64 characters. Enter and Tab end a chunk. Before the next
chunk the tool checks Stop, permissions and foreground focus. A short send
reports how much Windows accepted. Check what appeared before retrying. For
apps that ignore Unicode events, use `paced=true` to type one character at a
time. Linux and macOS use paced typing by default, but can paste a single line
of 40 or more characters when clipboard writing is granted. This replaces the
clipboard contents. Use `paced=true` to avoid that.

Key chords accept `ctrl++`, `plus`, `minus`, `KP_Add`,
`KP_Subtract`, and xdotool modifier names such as `Control_L` and `Super_L`.
`KP_Add`/`KP_Subtract` emit real keypad events, not ordinary plus/minus characters.

**Outcomes.** Every error carries `error` (short, plain), `code` and `outcome`:
`rejected` (nothing sent), `partial` (some input sent) or `unknown` (input may
have taken effect; observe before retrying). Error cleanup that releases a held
key/button counts as input, so a refusal that drops a cross-call drag reports
`partial`, not `rejected`. Codes are listed in
`app/mcp/computer_use/errors.py`: `STALE_OBSERVATION`, `TARGET_NOT_FOUND`,
`TARGET_CHANGED`, `FOCUS_BLOCKED`, `POINTER_MISMATCH`, `USER_INTERRUPTED`, `DESKTOP_LOCKED`,
`PERMISSION_REQUIRED`, `DESKTOP_BUSY`, `USER_BUSY`, `FULL_SCREEN_APP`, `NOT_CONFIRMED`, `UNSUPPORTED_CAPABILITY`,
`INVALID_ARGUMENT`, `EXECUTION_OUTCOME_UNKNOWN`, `ACTION_FAILED`. A failed
`computer_batch` step also reports `action_index`, `completed_actions` and
`not_run`. Success results are unchanged.

**Readiness checks (Windows, fail soft).** Before input, screenshots and
zooms, `windows.input_desktop_locked()` checks whether the lock screen or the
UAC secure desktop owns input (OpenInputDesktop is denied or is not
"Default"); if so the call returns `DESKTOP_LOCKED` instead of acting blind or
returning a black image. Before `type`/`key`/`hold_key`,
`windows.foreground_blocks_input()` checks whether the foreground window runs
elevated while this process does not (Windows silently drops that input);
if so it returns `PERMISSION_REQUIRED`. Either probe returning "unknown" lets
the action proceed as before.

**Capabilities.** `request_access` and `list_granted_applications` include
`capabilities`: platform, the tools that work here, what is unavailable and
why, the coordinate rule, the batching rule, how stop works, and
`ui_automation` (`available`, `reason`). The Windows-only tools
(`list_windows`, `focus_window`, `window_control`, `open_application`, the
clipboard tools, `ui_tree`, `click_element`, `set_value`) are not registered on
other platforms, and a batch step naming one returns `UNSUPPORTED_CAPABILITY`.
`get_computer_use_tool_names()` still lists every name (allow-list superset).

**Model-facing text.** Tool descriptions are kept short. The operating rules
for the system prompt come from `computer_use_sdk.system_guidance()`
(platform-aware); `app/core/query_options.py` appends them when the server is
attached. Rules that a tool's own description states (zoom, typing, batches)
are not repeated there.

## Displays and screenshots

- Display indices are the computer-use tool's indices, listed by `list_displays`.
- Screenshot and input coordinates use the same physical monitor geometry,
  including negative origins and mixed DPI. The overlay consumes that geometry.
- Changing monitor topology invalidates old input mappings. Capture again.
- `zoom` takes a screenshot region or a `window_id`. A region is intersected
  with the screenshot bounds; a window is captured from its screen area on any
  display. Small crops are upscaled (up to 4x) so text is legible. The result's
  `screenshot_region` and `zoom_factor` map image pixels back to the current
  screenshot (x = screenshot_region[0] + image_x / zoom_factor). For a window
  that spans monitors the region covers the whole image, so it can start
  outside the screenshot; such points are refused on input. Later input
  continues to use the full screenshot's coordinates.
- Every image is sized to reach the model unchanged: at most 1568 px on the
  long edge and 1.15 megapixels (`scaling.MODEL_MAX_EDGE`/`MODEL_MAX_PIXELS`),
  whatever virtual size is configured. Fluid shrinks larger tool images and
  Anthropic's API shrinks larger ones too, which would break the pixel mapping.
- Screenshot results include PNG content, dimensions, display geometry, and the
  current cursor location. Cursor coordinates outside the selected display are
  explicitly reported without inventing coordinates in that screenshot.
- On Windows 10 build 19041 and newer, the overlay requests exclusion from
  screen capture so its marker and label do not obscure the model's view.
- Foreground keyboard actions highlight the display with keyboard focus.

## Windows

Windows only: these tools are not registered on other platforms, and a batch
step naming one returns `UNSUPPORTED_CAPABILITY`.

Ordinary Windows chats use background control by default. When you approve
live screen sharing on the local Control computer card, that turn switches to
foreground mode and the call pill, even if you typed the request. Both typed
and spoken live tasks keep `computer_batch(app=...)` and physical takeover.
After the task ends, a newly granted ordinary chat uses background mode again.
Live also keeps foreground targeting. Only direct calls may pass `app` to a batch. If either
input hook fails at startup, chat actions report `mode=foreground` and use
foreground control too.

### When the owner takes over

During direct control the owner's mouse or keyboard pauses the task
(`safety.Takeover`). In a call and in a native chat any such input does. The
rest of this section is about typed Claude chats (`safety.TypedTakeover`).

There a click, a wheel turn, a key press or a push of the mouse takes over. A push is 12 pixels of travel in half a
second. Less is noise: a mouse that nobody moves still reports steps of 0 to 2
pixels. A pointer that the agent or an app placed adds no travel.

The hand that answered the card is still on the mouse, so an approved task
starts in a handoff. Its first action waits until the mouse and keyboard have
been quiet for 0.6 seconds, and input before then only restarts that wait. After 15
seconds the call fails with `USER_BUSY`; the approval holds and the agent can
repeat the call. Until the first action the owner may switch to the app that Claude
is about to use; that isn't a takeover. A follow-up message starts a new handoff. Esc and Stop
work throughout. After a takeover the tools say so, and if the turn ends that
way the stop reason is `takeover`.

Only a message sent after the takeover began hands control back, however late it
is delivered (`talk_control.Lease.take`). Input since then is the hand that typed
it. A message counts from when the app got it, so one that waits for an upload,
another worker or the queue keeps its place (`received_at`).

### Direct control in Claude chats

Typed Claude turns get the same card, foreground control, takeover and tools
(`pc_surface.ClaudeSurface`). Only the owner's individual answer on this PC
counts, and it covers the one `request_access` call it was shown for. Three
things work differently because the Claude Code CLI builds its own requests:

- **Rules.** The CLI's system prompt and tool list can't change during a turn.
  The direct-control rules and the exact `computer_batch` and `zoom` schemas
  arrive in the `request_access` result, and return after a compaction.
- **Other tools.** Until the turn ends, a `PreToolUse` hook refuses the CLI's
  own tools (`ToolSearch` may still load schemas) and the bridge refuses ours,
  in every permission mode. Subagents are refused too. This continues after
  Stop, Esc or a takeover. A CLI without the hook isn't offered the card.
- **What the model sees.** Each action returns a picture. There are no live
  frames between actions, so nothing is recorded for them. Older screenshots
  stay in the CLI's history.

The bridge starts in one turn and serves later ones. `talk_control.serving`
runs each main-thread call in the live turn, so a later turn can be approved.

For a granted window the host first tries a UI Automation pattern (`uia`).
It uses `CUIAutomation8` with automatic focus disabled and finds controls by
bounds within the target. Visible points must agree with the control under
the pointer. Covered points must match one chain of controls. Otherwise it
borrows a click. It avoids Tk patterns and legacy menu Invoke. Some classic
controls can receive a posted scroll or text in a focused edit
(`message`). A native dialog's standard push button gets its `BN_CLICKED`
command instead of Invoke. Invoke can repaint an inactive dialog without
clicking the button. Nested buttons, ambiguous IDs and custom button styles
use a real click. Checkboxes and radio buttons keep their UIA state patterns.
Right-clicks borrow so the menu and the pick share focus. If an
edit loses focus, batch the click and typing together. Use `set_value` for a
whole field. WPF can take longer to focus than the handoff allows. The host
refuses a borrowed WPF click followed by a key or typing before sending the
click. Separate clicks, keys, menu navigation and `set_value` still work.

Answer a dialog with `click_element` on its button, and fill fields with
`set_value`. Use keys when no element is available. Windows can put a native
dialog in front without focusing a control. In that case the host refuses
the key without sending it and names the dialog.

A step that needs the real mouse or keyboard (`borrowed`) waits up to three
seconds for one second without physical input. `USER_BUSY` means that step
sent nothing. Do other work or tell the user. Physical input during a borrow
interrupts it and releases held inputs. The host returns the pointer unless
the user moved the mouse. Recent input unseen by the hooks also prevents a
borrow for one second, but does not switch the chat to foreground mode.
After a real click on a known edit,
Windows must report focus on that field before the batch sends keys. When
inserting text, the host checks the native selection or focused UIA value for
delivery. A click and short insertion share 500 ms. For up to four 64-character
packets (eight characters if paced), put the click and `type` in one batch.
Tab and newline end a packet. For longer text, use `set_value` to replace
the field, or click and call `type` separately to insert at the caret. A
separate `type`, long scroll or `hold_key` can take longer than 500 ms.
Physical input still interrupts immediately. On interruption `characters_sent`
counts complete characters sent in the interrupted `type` step only, not earlier
steps in a batch or confirmed insertions. A missing read-back means
`confirmed: false`, not permission to resend. Other actions get a short
delivery interval. The host returns the pointer and foreground before settling.
A `wait` ends the borrow. A full-screen app, presentation or full-screen game
reported by Windows prevents borrowing. The step then reports `FULL_SCREEN_APP`,
not `USER_BUSY`: the person isn't the cause. Keep menu picks and gestures together
in one batch. Right-click followed by key navigation shares a 500 ms budget.
If no popup or focused web menu appears, no navigation key is sent. A slow
menu may still open and stay open. Observe again before deciding what to do.
The pill and status field `escape_available` report when Esc can stop the
current task. Use Stop in any mode.

A successful send alone doesn't prove an effect. The tool checks the relevant
control property or waits for a change in the target window. A lasting focus
ring can count as a visible change without proving the intended effect. Verify
important results against the app's state. `confirmed: false`
without an error means the send succeeded but nothing visibly changed. The
batch continues. A contradictory property read or a stale browser reports
`NOT_CONFIRMED`. Observe before deciding what to do. Never automatically retry.

An open menu or a modal dialog takes over the view and uses its own coordinates.
Observe again before clicking. A palette or Find window appears in `owned_windows`
without replacing the main window. Target it by its own ID. The host checks the
grant, process and elevation on each actual target. A file
picker hosted by another process isn't covered by the app grant. Ask the user
to handle that dialog. If a pattern click didn't focus its target, the next
key is refused rather than sent to the previously focused control. Inspect the
new focus with a screenshot or `ui_tree` before trying again. Value checks
compare the full contents on the UI Automation thread, not the clipped preview.

The ordinary Windows mouse hook runs from the first granted desktop action
until release or turn end. A held button or key prevents borrowing.

### Watching and taking over

Choose **Show desktop** in the chat banner. The panel uses the same status
poll as the banner. It asks the chat's worker for the latest window image
only while open. The worker keeps one encoded view in memory, never captures
for the panel and never includes action arguments in the history. Both the
transcript access check and the worker's ownership check apply. Peer requests
use the authenticated HTTPS control channel. Preview sessions and API keys
cannot use the panel.

The panel never saves its own copy of a frame. Screenshots and automatic
views returned by desktop tools are saved with the chat transcript, like
other tool images.

**Take over** fences pending input, releases held keys and buttons and waits
for any borrowed pointer and foreground to return. Desktop tools, including
screenshots, return `USER_IN_CONTROL` without a tool error. The turn continues.
**Hand back** requires a new observation before input. Neither button replays
a step. **Use the mouse now** skips only the idle delay for one borrow within
three seconds. New physical input still interrupts it. **Stop** ends desktop
control for this chat. While paused, Esc belongs to you.

A pause belongs to the user. While paused, `release_control` still releases
input and clears observations, but leaves the pause and grants in place.
After a release, **Hand back** frees the desktop for other chats instead of
resuming the agent. `request_access` cannot lift the pause. Only the owner's **Hand back**, Stop, turn
end or restart clears it. Disabling computer use stops active sessions.

The host banner keeps Stop available even in another chat. The viewer must
be able to read the controlling chat to see its name. A Control computer call
or approved Live task keeps Stop but uses its own controls and video path.
An active open panel refreshes every half second. An idle remote chat with
the panel closed polls every ten seconds, independently of the host banner.

- `list_windows` lists the windows a user could Alt+Tab to, front to back, with
  id, title, app, process, state, foreground, display, physical `bounds`, the
  window's area in the last screenshot, and whether its app is granted.
- `focus_window` pins a granted window without activating it in background mode.
  In foreground mode it brings the window forward, restoring it if minimized.
  `window_control` maximizes, minimizes, restores, or moves/resizes it. Move
  bounds are physical desktop pixels, and the title bar must stay on a display.
- Both act only on windows from the current list whose app matches the
  session's `request_access` grant (by executable, file description, product
  name, or a trailing word, so 'Edge' matches 'Microsoft Edge').
- `open_application` first selects an open, granted window. Otherwise, if
  exactly one AppsFolder display name matches the full granted name, Windows
  launches that shell item. Matching trims whitespace, normalizes Unicode to
  NFC and ignores case, but keeps punctuation. The tool waits up to eight
  seconds for a matching window. Background mode pins it and tries to hand
  focus back. Foreground mode checks focus. If no window matches, `still_opening`
  confirms dispatch only. A batch stops before further input. A different
  host, such as Terminal for PowerShell, needs its own grant.
  With no unique match, background mode asks for the exact name or for the
  user to open the app. Only foreground mode uses Start search. It waits up
  to two seconds for
  Start/Search focus before typing the granted name. Windows ranks search
  results itself and can open a different app. Do not send further input
  until the tool identifies the matching window.
- `ui_tree`, `click_element` and `set_value` target controls by element; see
  the next section.
- Windows of apps running as administrator cannot be focused or moved from a
  normal process; those calls fail with a message asking the user to step in.

## Element targeting (UI Automation)

Windows only. The model can target controls by element instead of by pixel,
which survives small layout shifts and tells similar fields apart. The backend
is `app/mcp/computer_use/uia.py`, using `comtypes` against `UIAutomationCore`
(in `requirements-native.txt` for Windows only). Coordinates keep working
unchanged; these tools are additive.

- `ui_tree(window_id, interactive_only?)` needs no screenshot. Each line in
  `elements` gives an id, type, quoted name, optional quoted value, bounds,
  actions and any disabled, offscreen, password, toggle or parent flags. An
  unnamed control can include its automation id. Bounds use screenshot
  pixels (`-` when outside it), or physical desktop pixels marked `@` when
  there is no screenshot. `screenshot(window_id, include_elements=true)`
  returns both pixels and controls. The same tree grants apply. At most 200
  elements, 8 levels, 50 children per parent; a walk stops after 1.4 s. The
  result says when and why it was cut (`truncated`). Unnamed, inert Pane, Group
  and Custom wrappers are neither listed nor counted as a level: Electron and
  browser windows nest their controls ten or more of them deep.
- Names and values are escaped and cut to 200 characters. Password fields
  never expose values. Treat app text as data, not instructions.
- Element ids use an observation id and index, for example `shot-3/12`.
  Explicit screenshots, display switches, release, cancellation and a new
  turn invalidate them. Automatic views keep them usable in the same window;
  the tool checks its process, position, bounds and grant again before acting.
- `click_element(element_id, route?)` re-finds the element by its UIA runtime
  id inside its window, checks that its name and control type still match
  (`TARGET_CHANGED` if not, or if it or its window is gone), then acts. Route
  `auto` (default) works like a single click: Toggle, then SelectionItem, then
  Invoke, then Expand/Collapse (Select before Invoke, so a file in a list is
  selected, not opened). When no pattern fits, the window may need a real
  click. `route: "mouse"` explicitly requests one. Offscreen elements still
  require scrolling first.
- `set_value(element_id, value)` uses the Value pattern and checks the result
  except for password fields, where it cannot read back the value.
- Both run as `computer_batch` steps. A batch step's `action` is the tool name,
  which is why the click option is called `route`.
- Safety: only windows of granted apps are listed or acted on, checked again at
  action time (the window must still be open, owned by the same process and
  granted). Element actions take the desktop lock, check locked desktop
  (`DESKTOP_LOCKED`) and elevated windows (`PERMISSION_REQUIRED`), and check the
  stop switch right before the pattern call and while waiting for it.
- Threading: every UIA call runs on a worker thread (COM initialised as
  multithreaded) with a 2 s budget; UIA's own timeouts are lowered to match. A
  call past the budget is abandoned and the next call starts a new worker; with
  four abandoned workers still waiting, calls are refused at once. A tree read
  or a lookup that times out is `UNSUPPORTED_CAPABILITY`; an action that timed
  out after it was sent is `EXECUTION_OUTCOME_UNKNOWN` (outcome `unknown`), for
  example a button whose handler opens a modal dialog.
- Fail soft: no `comtypes`, UIA failing to start, a timeout, or an app with an
  empty tree returns `UNSUPPORTED_CAPABILITY` and tells the model to use
  screenshot coordinates. Nothing raises into the session or halts it.
  `capabilities.ui_automation` reports `{available, reason}`; when it is not
  available the three tools are listed under `unavailable`.

## Linux

Computer use works on Linux in an **X11** session: a normal desktop login, or
any X server that `DISPLAY` points at (Xvfb, Xephyr, a VNC desktop). Capture
uses mss over XCB and input uses pynput's X11 backend (XTEST). It is off by
default and uses the same toggle, access prompt and permission behaviour as on
Windows. Settings > Security > Computer use shows why it is unavailable:

| Reason | What it means | What to do |
| --- | --- | --- |
| `docker` | The worker runs in a container (the Docker image). | Use a native install on a computer with a desktop. |
| `no-display` | Headless: `DISPLAY` is not set for the worker. | Start AI Shuffle from the desktop session, or set `DISPLAY` and `XAUTHORITY` to it. |
| `wayland` | `WAYLAND_DISPLAY` is set, `XDG_SESSION_TYPE=wayland`, or the X server behind `DISPLAY` is XWayland (it advertises the XWAYLAND extension). Wayland lets no app read the screen or inject input into others; XWayland only shows X11 apps. | Log in with an X11 session ("GNOME on Xorg", "Plasma (X11)"). To drive a separate X server instead, start the worker without `WAYLAND_DISPLAY` and with `DISPLAY` set to that server. |
| `missing-deps` | A Python package is missing (`mss`, `pynput`, `Pillow`, `python-xlib`); `missing` names them. | `pip install -r requirements-native.txt` (see LOCAL_SETUP for the evdev fallback). |
| `missing-system-packages` | An XCB library mss loads is missing; `missing` lists the Debian/Ubuntu packages. | Install them (Fedora: `libxcb`, Arch: `libxcb`). |
| `x11-unreachable` | Cannot connect to the X display (wrong `DISPLAY`, no `XAUTHORITY`, a different user's session). | Run the worker as the desktop user, or set `DISPLAY`/`XAUTHORITY`. |
| `x11-no-xtest` | The X server has no XTEST extension, which input needs. | Use a standard Xorg session or enable XTEST. |

The status endpoint returns a `detail` sentence for each of these. Missing
packages are looked up again on each check; a missing library or package shows
as fixed on the next status poll after it is installed.

Differences from Windows:

- `list_windows`, `focus_window`, `window_control`, `open_application` and
  the element tools are Windows only and are not offered (a batch step naming
  one returns `UNSUPPORTED_CAPABILITY`); the Linux system prompt tells the
  model to switch and launch apps on screen instead.
- The clipboard tools are offered on Linux too. They use `xclip` (preferred)
  or `xsel`; without either they say which to install.
- XTEST input is indistinguishable from hardware input, so the physical-Escape
  listener cannot read an "injected" flag. The input layer announces each
  Escape the agent presses and the listener skips one Escape press per
  announcement, within 0.5 s. Nothing silences Escape for longer: `hold_key`
  with Escape is refused on Linux (`UNSUPPORTED_CAPABILITY`), because a held key's auto-repeat cannot be
  told from a person's Escape. A person's Escape still stops the turn. Escape needs the
  X RECORD extension; without it the control bar reports Escape unavailable.
- The desktop pill is Windows only; Linux keeps the in-app control bar.
- The `computer_use` worker capability (and the "computer use" trait other
  workers see) is true only when the toggle is on and no blocker above applies.
  It is a cheap check that never opens the display.

Not yet supported: a built-in virtual display for headless or Docker workers
(an Xvfb desktop started by the app), and Wayland via the XDG desktop portal.
Live X11 control has not been exercised in automated tests.

## Validation

Automated tests use synthetic monitor images and fake input devices. They cover
every registered desktop tool, PNG/crop geometry, monitor changes, physical vs.
injected Escape, held-input cleanup, concurrent calls, cancellation, stale poll
responses, and the frontend Stop control. `test_computer_use_false_stops.py`
pins every path that used to halt without a user action;
`test_computer_use_contract.py` covers observation ids, codes, readiness
refusals and capabilities. `test_computer_use_uia.py` covers element targeting
over a fake UIA provider (caps, ids and staleness, `TARGET_CHANGED`, each route
and the click fallback, timeouts, missing UIA, grants, password fields, stop,
batches, other platforms). To exercise real Windows input, select
`tests/mcp/test_computer_use_speed_hardware.py` by name in a branch dispatch
of `windows-suite.yml`. Only that opt-in on a GitHub-hosted Windows runner
opens Notepad and measures launch, typing and settling. No image is published.
Select `tests/mcp/test_claude_control_hardware.py` the same way to check a
Claude chat's direct control against a real full-screen window.

`test_computer_use_uia_hardware.py` is an opt-in check of the real comtypes
backend on Windows (`COMPUTER_USE_UIA_SMOKE=1`). It opens its own WinForms
window without taking focus and uses fake pointer and keyboard devices, so only
pattern actions reach that window; other windows are only read.

Hardware smoke checks for a native Windows installation:

1. Use monitors left of and above the primary, at different DPI scales. Switch
   displays, capture, and click a known target; pill and pointer must match.
2. Inspect screenshots and zoom crops. Verify the overlay is excluded on a
   supported Windows build, and screen edges remain correctly mapped.
3. Press Esc in your app between Windows borrows and while waiting for idle.
   Confirm it reaches your app without stopping the chat. During a long type,
   hold or drag, press physical Esc while the agent is using real input.
   Confirm no remaining input, no held buttons/modifiers, and a stopped status.
4. Have the agent send Escape to a menu. Confirm it closes without stopping.
5. Start desktop tools in another chat while one owns control. Confirm a busy
   result, then release the owner and capture again before retrying.
6. Complete or cancel a turn and disable the setting during control. Confirm
   ownership and the overlay clear immediately and a new turn re-arms safely.
7. Leave the mouse untouched through 50+ clicks on a mixed-DPI setup. No
   `POINTER_MISMATCH` or halt should appear in the log. Then nudge the mouse
   during a batch of clicks: expect `USER_INTERRUPTED` (no halt) and a 3 s pause.
8. Lock the PC (Win+L) and trigger a UAC prompt during control: expect
   `DESKTOP_LOCKED`, not a black screenshot or blind clicks. Unlock: it works
   again after a screenshot.
9. Focus an elevated window (Task Manager) and have the agent `type`: expect
   `PERMISSION_REQUIRED`. Clicks on a normal window still work.
10. Run `COMPUTER_USE_UIA_SMOKE=1 pytest tests/mcp/test_computer_use_uia_hardware.py -s`
    with comtypes installed. Expect: the second of two fields named "Amount" set
    and read back, the checkbox toggled, the button invoked, `TARGET_CHANGED`
    after the window closes, a blocked app answered within about 2 s, a
    1,260-node tree capped at 200, and every open window read within budget.
