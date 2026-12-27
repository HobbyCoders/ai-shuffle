# Local setup and optional remote access

Start Shuffle with its normal desktop launcher or Docker entrypoint. First-time
setup asks how to start (clean install, sign in to a Shuffle account, or join
another worker with its invite), then for the workspace and, optionally, model
providers and GitHub. It creates an owner password (optional in the desktop
app) and does not require a Shuffle account.

On the local listener (port 8000 by default) a browser on your LAN signs in with
the owner password. Tailscale counts as local: peers in 100.64.0.0/10 and
MagicDNS names under `ts.net` are treated like LAN addresses. Three cases need no
password:

- The desktop app's window, and a browser opened with its **Open in Browser**
  menu item. Any other browser that opens `localhost` on a desktop install gets
  a `403`.
- Loopback on a native worker started without the desktop app (never in Docker).
- Other machines on your LAN or tailnet while **Trusted LAN, no login** is on
  (off by default). Everyone who can reach that interface is then the owner.

Paired devices and scoped integration API keys keep their own restricted roles.
Public hostnames, public source addresses, forwarded proxy requests, and
cross-site browser requests never get access without a password.

The remote listener refuses the owner password. A browser there signs in with
the worker's Shuffle account and then waits for an approval by someone who is
already the owner (see "Browser sign-in at the remote address"). For phone
access, sign in to your Shuffle account under **Settings → Devices** and in the
Android app; Shuffle configures its managed tunnel automatically. A new phone
needs the same one approval on each worker (see "A new phone"), and is the owner
there afterwards. A phone or browser paired with a code is not: it can start
chats, but cannot open the owner's chats, the Vault or owner settings.

## Listener boundary

The built-in server runs one application and one set of background services with
two sockets:

| Socket | Purpose |
| --- | --- |
| Configured local port, normally 8000 | Direct local/LAN owner access |
| 127.0.0.1:8001 | Authenticated managed remote ingress |

The remote listener is loopback-only, including inside the Docker container.
It is not an additional published Docker port. The connector runs in that same
network namespace. Never forward a public proxy or tunnel to the local owner
listener. Public reverse proxies must use the authenticated remote listener.

The application identifies ingress using the actual server socket, with proxy
header rewriting disabled. Headers cannot grant local authority. Use the normal
desktop or Docker managed launcher so this boundary is installed;
launching the bare ASGI app with a custom server does not grant local access.

## Browser sign-in at the remote address

`app/core/browser_signin.py` holds the flow, `app/api/browser_signin.py` its
three public routes. This sign-in needs both of these:

1. **The account that owns this worker.** The browser signs in on the account
   service's own page, which hands it a one-time completion proof. The worker
   redeems the proof over its own authenticated connection. The proof is useless
   without the cookie of the browser that started the sign-in.
2. **An approval on this worker.** The browser and Settings > Devices show the
   same code. Each browser needs a decision by someone who is already the owner.

Until the approved browser collects its session, no session exists. A waiting
browser holds only the `__Host-` sign-in cookie, which no route, WebSocket or
stream accepts. The worker stores its hash. The routes answer only when the
request came through the managed tunnel's listener over HTTPS and its `Origin`
is exactly the address the account service issued.

The session belongs to a device record like a phone's, so the same live check
with the account service, revocation and socket re-checks apply. Sign-out
revokes the device and works while the account service is unreachable. While it
is unreachable, no browser can start, be approved or collect a session.

## A new phone

A phone of the account enrolls with a one-time ticket and gets its own key.
Enrollment stores no approval, and `require_worker_confirmation` refuses the key
on every route, WebSocket and push until the owner allows the phone. The phone
uses the same approval as a browser: the match code, Allow and Deny in
Settings > Devices, the notification and the three waiting places
(`app/db/browser_signins.py`).

- The request opens when the phone asks to renew its key or for a session, which
  every app does first. The refusal carries the code. The place is free again
  once the owner decides, or 15 minutes after the phone last asked. The phone
  keeps its key and works as soon as it is allowed.
- An approval names the code of the request the owner looked at. An ended or
  replaced request answers 409. Signing in again, unregistering and a repair
  with a pairing code end the open request.
- Apps renew the key in the background too, for push registration on every
  worker. They mark that with `X-Shuffle-Background`, which opens no request.
  Choosing a worker for phone tools on the phone asks like opening it. Apps up
  to 1.3.10 send no mark, so the bell rings once per phone and day.
- With all places taken the refusal says `waiting_list_full`; the next try asks.
- The refusal's `detail` text is what released apps recognize. Do not reword it.
- An approval belongs to the key record it was given for. Key renewal and signing
  in again on the same installation keep it. A phone that first signed in with
  an app before 1.2 may have to sign out and in once; it is then new. A removed
  phone that enrolls again needs a new one. A denial is final for that phone
  identity.
- `approve_phones_in_use` keeps the phones a worker had before this rule. It runs
  once per worker, on its first start with the rule, and never again.
- A phone cannot approve before it is approved itself. If a phone is the owner's
  only device, the owner password in its browser at the worker's local address
  is the way in; on a desktop or native install, the computer itself is too.
  A browser that Trusted LAN let in has not signed in: turn Trusted LAN off,
  sign in, then approve.

## Agent-browser preview access

An agent session's browser tools cannot always present themselves as the local
owner: they may run on another host, and a branch's Vite dev server adds
forwarded headers that the local listener rejects on purpose. For that one
case the harness mints a session-scoped preview token (`app/core/preview_access.py`)
and names it in the session's "# Workspace facts" card. Opening
`/api/v1/auth/preview-access?token=...&next=/` once sets an HttpOnly cookie
that the rest of the visit rides on, including through the Vite proxy.

The cookie is honoured only on the local listener from a private-network
peer, only while the bound session exists, and expires on its own. It never
grants the mutations that change ownership or reach: auth, pairing,
credentials, settings, network, plugins and the internal control plane refuse
unsafe methods on it. Voice calls are also unavailable for every engine: the
cookie blocks voice mutations, audio WebSockets (including resume), voice
samples and client-secret minting, even if the browser is independently the
owner. Read-only voice discovery stays available. The remote listener ignores
it entirely. It is not a login: the local owner boundary above is unchanged.

A chat sent from a browser holding a live cookie is the preview's, whatever else
that browser presents, on the WebSocket and over REST alike. So if you open a
preview link in your own browser, chats you send from it on the local listener
keep the preview's limits until the cookie expires (within a day) or the bound
session is deleted: a chat without a project stays read-only, and you can't send
to a chat another worker runs. A paired device or API key used with the cookie
keeps its own identity and scope under those same limits, and a credential that
fails is never replaced by the cookie.

On owner-only routes the cookie only reads. One exception: on a launcher-owned
throwaway instance (the dev loop and `python -m app.preview run`, whose marked
data directory an installed worker never has), it may also manage projects
(`/api/v1/projects/...`: add, edit or remove a project, set one up on another
worker, cancel that), because the cookie is the only way into such an
instance. The mutation ceiling and the same-origin rule still apply there,
and every other owner-only change stays refused.

### Obsolete session cookies in an isolated preview

Browsers scope cookies to the host, not the port, so an isolated branch
preview opened in the agent browser often also receives the `session` cookie
of a different installation on the same host (or one left over from an
earlier preview). That cookie is not valid here, and it does not stop the
preview cookie from working: every surface (`/api/v1/auth/status`, protected
API reads and writes, the session's event stream and the WebSocket) honours a
valid preview grant even when such an obsolete cookie is present, so status
and the protected reads agree. The server leaves the obsolete cookie alone
rather than deleting it, because on a shared host it can be another
installation's live login.

What the obsolete cookie never does:

- It never falls back to passwordless local access. Only a valid preview
  grant is honoured behind it; without one the request is refused as before.
- It never lifts the preview limits. The mutation ceiling above and the
  same-origin requirement for unsafe methods still apply.
- A failed `Authorization: Bearer` credential is explicit, so it is never
  replaced by the preview grant: the request is refused.

To recover a preview that still shows "Not authenticated":

1. Open `/api/v1/auth/status` on the preview origin. If `preview_access` is
   `false`, the preview cookie itself is missing, expired, or bound to a
   session that does not exist in this preview's database, or the browser
   is not reaching the local listener from a private network. Open the
   session's preview URL (`/api/v1/auth/preview-access?token=...`) again, or
   mint a new one for a session in this preview's data directory.
2. If an `Authorization` header is being sent (for example by a test
   harness), remove it; an invalid Bearer is refused on purpose.
3. Clearing the obsolete `session` cookie for the preview host is safe but
   no longer required.

## Upgrading an existing installation

1. Adopt the credential key first; see
   [credential key recovery](credential-key-recovery.md#upgrade-an-existing-installation).
   Run that first start with `SHUFFLE_LOCAL_ACCESS=false`.
2. The connector verifies that its protected local listener is live, requests
   the hub's monotonic upgrade to that origin, and verifies the public route
   reaches the same worker through protected ingress. Existing tunnel identity
   and device authorization are retained.
3. Verify existing phone access, then enable local access.

Keep the old backup/configuration matched to its old data generation. Do not
launch an old application image against the migrated live database to test
rollback. Test rollback and fresh installation with isolated copies first.

`SHUFFLE_LOCAL_ACCESS=false` turns off passwordless loopback and Trusted LAN
access, and stops a local browser that is not signed in from creating the first
owner password. A browser on the local listener can still sign in with a
password that is already set. Credential-key recovery is separate and is
described in the restore guide.
