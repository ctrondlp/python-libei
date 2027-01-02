# Changelog

All notable changes to python-libei are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[semantic versioning](https://semver.org/spec/v2.0.0.html) — with the usual
0.x caveat that the API may still change between minor versions.

## [0.10.0] - 2027-01-01

### Added

- **`close()` and `with` on `ei.Sender`, `ei.Receiver`, `eis.Eis` and
  `oeffis.Oeffis`.** The portal sessions already had both. On a context,
  `close()` is `release()`.

- **`RemoteDesktopSession.devices`**, the device types the user granted. They
  may be fewer than were asked for, and nothing said so before. `None` where
  the portal does not say.

- **`PortalError.restore_token`.** When the user approved and only
  `ConnectToEIS` then failed, the token the portal had just issued was lost,
  so the next run asked for consent again. The error now carries it.

### Fixed

- **Objects you keep stay usable, and releasing a context ends it.** The docs
  say objects taken from an event are safe to keep, but libei's objects only
  point back at their parents. Once the last Python reference to an `Eis`,
  `Sender` or device went, using something obtained from it read freed memory:
  a segfault on the server side, silent misbehavior on the client side. Each
  wrapper now keeps every parent up to the context alive. So a device you keep
  also holds its connection open: drop it, or call `release()` on the context,
  which closes the connection whatever else you still hold. Using an object
  after its context was released raises `RuntimeError`.

- **The portal works under a pushed GLib context.** With a thread-default
  `GLib.MainContext` pushed, `libei.portal` waited in the global context for
  replies delivered to the pushed one, so every negotiation timed out.

- **A portal timeout is reported when it expires.** The cleanup after one made
  a blocking call to the portal that had just failed to answer, which could add
  another 25 seconds.

- **A missing portal says so.** Negotiating on a desktop without the
  RemoteDesktop or InputCapture portal now names what is needed, rather than
  only repeating the D-Bus error.

- **Out-of-range integers raise `ValueError`.** Keycodes, buttons, keysyms,
  discrete scroll steps, sequences, timestamps and modifier masks wrapped
  silently to another value, and a keycode above the protocol's limit made the
  server disconnect.

- **A failed `set_fd()` no longer leaks the descriptor.** libei closes it
  only once setup has succeeded. The documentation, and the 0.8.3 entry
  below, said it was closed either way, so nothing closed it. It is now
  closed on failure, as documented.

## [0.9.0] - 2026-12-31

### Changed

- **Breaking: `Seat.bind()`, `request_device()` and `unbind()` refuse a bare
  `DeviceCapability` with `TypeError`.** `seat.bind(DeviceCapability.POINTER)`
  worked on Python 3.11 and later, where an `IntFlag` value can be iterated,
  and failed on 3.10, where it cannot. The same call now means the same thing
  on every supported interpreter. Wrap the value in a tuple, as the
  documentation always has: `seat.bind((DeviceCapability.POINTER,))`. The
  server side follows the same rule, in `eis.Seat.configure_capabilities()`
  and `eis.Device.configure()`. The refusal recognizes the *sibling*
  module's identically named enum too — `ei`'s passed to an `eis` call or
  the other way round, which a harness driving both ends can do — since a
  guard checking only its own class would let the twin fall through into
  the iteration being refused.

- **`text_utf8()` raises `ValueError` for text libei cannot send.** libei takes
  1 to 254 bytes of UTF-8 per call. It dropped an empty or longer text with only
  a log line, and a NUL cut the text short without even that. All three now
  raise, on the client and the server side. The recipes page shows how to send
  longer text in pieces.

### Fixed

- **A `Disable` that fails outright keeps the unread activation, and one
  that times out can no longer leak a stale one past the next `Enable`.**
  The forget ran in a `finally`, which was both too eager and not eager
  enough. Too eager: on a definite refusal (`AccessDenied`) the portal
  changed nothing and the capture may still be live, yet the forget threw
  away the `activation_id` that `release()` needs, leaving `close()` as
  the only way to hand the input back — now a definite failure preserves
  it, and only success and timeout invalidate. Not eager enough: a
  timed-out `Disable` has no reply to order against, so a pre-disable
  `Activated` could arrive *after* the forget, sit unread, and be handed
  to the first wait after the next `Enable` as if the new barriers had
  been crossed. `enable()` now flushes once more after its own reply —
  the first moment provably ordered after every such signal, since the
  portal emitted it before answering the `Disable` and answered the
  `Disable` before answering the `Enable` — so a wait after `Enable`
  answers only for what that `Enable` armed.

- **A `CreateSession2` whose reply misses the deadline no longer waits up
  to another 25 seconds to clean up.** The cleanup `Session.Close` on the
  token-derived path was a synchronous call with GDBus's default reply
  timeout — against a portal that had just spent the caller's whole
  deadline not answering. It is now sent without waiting for a reply and
  with `NO_AUTO_START`, exactly as the unanswered-request `Request.Close`
  already was, so the caller's `PortalTimeoutError` is raised when their
  own deadline expires rather than half a minute later.

- **`Seat.bind()` decomposes an OR'd capability instead of hanging on it.**
  `DeviceCapability` is an `enum.IntFlag`, so `bind((POINTER | KEYBOARD,))`
  is the most natural thing the type invites — and the variadic C call
  reads one individual value per vararg and switches on each exact one, so
  that single composite matched no case, silently bound nothing, and left
  the caller waiting forever for a DEVICE_ADDED that was never coming. The
  in-code comment stated that measured consequence while the validation
  checked only emptiness. Composites are now taken apart into their members
  before the call — by masking against the enum's declared members, since
  iterating an `IntFlag` instance only arrived in Python 3.11 and the floor
  is 3.10 — and the same decomposition guards `request_device()` and
  `unbind()`, whose composite would silently ask for or release nothing. A
  value carrying bits that match no member raises `ValueError` naming them,
  because dropping them would recreate the hang one bit at a time; and
  `DeviceCapability(0)` — which sent as-is *is* the vararg sentinel, ending
  the list before anything bound — decomposes to nothing and hits the
  existing empty-set refusal.

- **A malformed `CreateSession2` reply no longer strands the portal session
  it created.** The reply was the last one still unpacked on faith: a
  wrong-arity tuple raised a bare `ValueError` and a non-dict results a
  bare `AttributeError`, both escaping the `except PortalError` the
  troubleshooting page promises covers negotiation — the exact bug class
  `_request` and `_portal_version` already document having fixed for their
  replies. Worse, both escaped *before* the cleanup-guarded region, and the
  call had already returned: a session existed inside xdg-desktop-portal
  with nothing left holding anything to close it by. The reply is now
  checked structurally and raises the family's `PortalProtocolError`, and
  on any parse failure the session is closed first — addressed by the path
  the portal spec derives from this side's own `session_handle_token`,
  which is the one address that exists when the reply itself is unreadable.
  The same derived-path close now covers a `CreateSession2` call whose
  reply never arrives at all — a client-side timeout cancels only the
  wait, never the call already sent, so the portal may well have created
  the session — and the two v1 `CreateSession` paths raise the same
  `PortalProtocolError` (still a `PortalError`) where they answered
  approved but carried no usable `session_handle`.

- **Server-side capability lists decompose an OR'd value too.**
  `eis.Seat.configure_capabilities()` and `eis.Device.configure()` had the same
  defect as `bind()`: a composite such as `POINTER | KEYBOARD` matched nothing
  in the C call, so the seat or device was announced without either. Each
  member is now announced on its own, and a bit that matches no member raises
  `ValueError`.

- **`eis.Event.seat_capabilities` answers for a `SEAT_DEVICE_REQUESTED`
  event.** It raised `TypeError` for anything but a `SEAT_BIND`, although libei
  carries the capabilities on both, so a server had no way to see what a client
  had asked for.

- **A capture session no longer loses what happens between two waits.**
  `InputCaptureSession` listened for a signal only while a wait for it was
  running, and D-Bus replays nothing to a late subscriber. A capture that began
  or ended while the caller was doing something else was therefore lost, and the
  next wait blocked — forever, on the default `timeout=None` — for a signal
  that had already come. So did a wait on a session that had been closed in the
  meantime. The session now listens for its whole life, from negotiation to
  `close()`, and keeps the newest activation and the newest deactivation until
  a wait takes them. `disable()` and `set_pointer_barriers()`, which stop
  capture until the next `enable()`, forget an activation no wait has taken —
  also when the call itself times out or is denied, since the portal may
  have acted on it all the same, and a stale activation kept through that
  would be served after the next `enable()` as if the new state had
  triggered it. A malformed payload is still kept for the next wait to
  raise as `PortalProtocolError`, but it no longer *displaces* a
  deliverable one nobody has taken yet. A wait that finds the session over
  raises `PortalSessionClosedError` at once. And the whole-life
  subscriptions end with the session even when nobody calls `close()`: a
  finalizer removes them when an abandoned session is garbage-collected,
  where they used to stay registered on GLib's shared bus connection —
  dispatching every later capture signal into dead closures and counting
  against dbus-daemon's per-connection match-rule quota — for the life of
  the process.

- **A capture wait ends when the session does, whatever ended it.** Calling
  `close()` from a GLib callback during a wait, or the portal process dying,
  left the wait blocked for good, because neither sends a `Closed` signal. Both
  now raise `PortalSessionClosedError`.

- **A portal request that goes unanswered is withdrawn.** When `negotiate()`
  timed out, or was interrupted with Ctrl-C, the request stayed open inside the
  portal, so its consent dialog stayed on screen for a program that had stopped
  listening. The request is now closed, which takes the dialog with it. The
  withdrawal is sent with `NO_AUTO_START` — it goes to the portal's
  well-known name, and a plain call would D-Bus-activate a portal that had
  died just to deliver a Close to a request the dead one took with it — and
  is not sent at all when the method call itself failed outright
  (`ServiceUnknown` and friends), where no request was ever created.

- **`restore_token` is validated before it is stored.** It was the one
  portal-supplied value still kept unchecked, into attributes annotated
  `str | None` and documented as the thing a caller stores and hands back
  on the next negotiation — so a non-string either crashed that later run,
  packing the `s` variant, or quietly poisoned the caller's token store. A
  non-string, non-absent value now raises `PortalProtocolError` naming the
  field, on both the RemoteDesktop and InputCapture paths, from inside the
  regions whose failures close the approved session.

- **`eis.Client.name` and `ei.Seat.name` answer `None` instead of crashing
  on a nameless peer.** The handshake client name and the seat name event
  are both optional in the EI protocol, and neither side's library fills a
  default in — checked in upstream's source rather than assumed — so a
  foreign client that never announced a name, or a server that never named
  its seat, made the unconditional `.decode()` raise `AttributeError`, out
  of `repr()` of all places. Both getters now return `None` and say so in
  their type hints. The device getters stay plain `str` deliberately: libei
  and libeis each pre-fill `unnamed device` at creation, so NULL is
  unreachable there — the same source check, with the opposite answer.

- **The `libei.eis` module docstring example now actually runs.** It
  iterated `server.events` without ever calling `dispatch()` — the
  package's own documented first trap, the one the troubleshooting
  checklist opens with — so its loop body executed exactly zero times. The
  identical rot in `ei`'s example had been fixed and guarded by the suite
  while `eis`'s kept shipping broken, because the guard covered the README
  and `ei` only. The example now pumps `dispatch()` in the loop shape the
  recipes page teaches, and the suite both executes it against the real
  libraries and checks the dispatch-before-drain property as text where
  the libraries are absent, so neither module's example can rot silently
  again.

- **The documentation matches the code it describes again, in the places a
  reader acts on.** The README's requirements and the install page's Debian
  row now say that Debian 13 ships libei 1.3.901, one of the two releases
  `Sender`/`Receiver` creation refuses. The README, `CONTRIBUTING.md` and
  `verification.md` now list all four releases the weekly `libei-floor` job
  builds from source: 1.0.0, 1.1.0, 1.3.901 and 1.4.0. The
  install page no longer claims a missing *library* raises an error naming
  the wanted symbol — the loader names the library; the symbol appears only
  when a library loaded but is too old. `RemoteDesktopSession.close()`'s
  docstring no longer contradicts itself about the `ei.Sender`: a claimed
  fd is left alone, but closing the portal session ends the EIS connection
  the Sender talks over. The troubleshooting exception table's
  `PortalVersionError` and `PortalDeniedError` rows predate InputCapture
  and were written as closed lists; both now describe the raising condition
  by shape so the next method cannot date them, and the
  `PortalSessionClosedError` and `PortalProtocolError` rows cover the two
  fixes above. And the recipes page's
  `text_keysym` snippet sent only the press half of a press/release pair,
  leaving the compositor holding a key down — it now releases what it
  presses, the way the keycode examples always did. The receiver recipe could
  not receive anything: it read events once, before any could have arrived,
  and never bound a capability. It is now a working loop, and the suite runs
  it. The first program in `getting-started.md` waited forever if the
  compositor offered no pointer or hung up; it now raises. And
  `CONTRIBUTING.md`'s recipe for testing against an old libei ran `pytest` from
  libei's own checkout, not this one. `Eis.create_for_socket()` now says
  that it cannot work on FreeBSD, where libeis's own setup call is refused.

## [0.8.6] - 2026-12-17

### Added

- **`InputCaptureSession.capabilities`: the device types the portal
  actually granted, rather than the ones that were asked for.** Both
  negotiation paths already received this — version 1 answers it in
  `CreateSession`, version 2 in `Start` — and both read only the session
  handle and restore token, dropping the rest on the floor. A caller was
  therefore left with its own request as the only evidence of what the
  session can capture, which is not evidence at all: a compositor that
  cannot capture a keyboard will not grant one however politely it is
  asked. The first consumer is pyguitest, whose `inputcapture` backend
  declares `INPUT_CAPTURE` and had nothing to condition that declaration on.

  `None` means the portal said nothing — an implementation without the
  field, or a response that omitted it — and is deliberately distinct from
  `0`, which means it answered and granted nothing. Anything deciding
  whether to advertise capture has to tell "unknown" from "refused":
  reading silence as a refusal would withhold the capability from a portal
  that works, and that asymmetry is the whole reason the attribute is
  three-valued.

  The conversion goes through `_spec_int`, not a bare `int()`, for the
  reason that helper already documents: `int(0.9)` is `0`, and `0` here is
  not "unreadable" but the portal explicitly granting nothing, so a
  truncated malformed double would report a refusal the portal never made.
  Rejecting every float also keeps `inf` away from `int()`, which raises
  `OverflowError` — caught alongside the rest, because on the version-1 path
  this parse happens *before* the cleanup region and an escaping exception
  would strand an approved portal session.

  A plain `int` rather than a `DeviceType`, and that is the one place this
  module declines to reuse that enum: `DeviceType` is the *request*
  vocabulary, where `ALL_DEVICES = 0` means "ask for everything", while a
  granted mask of zero means the opposite. Wrapping it would print
  `DeviceType.ALL_DEVICES` for a session that may capture nothing at all.
  The flag members still test against the int directly.

## [0.8.5] - 2026-12-13

### Added

- **`ei.unusable_reason()` and `ei.installed_version()`, so a caller can ask
  instead of constructing something and catching.** `is_available()` reports
  that the library *loaded*, which 0.8.4's refusal makes a different question
  from whether a context can be created — and the first consumer of that
  distinction is pyguitest, whose `eiinput` backend decides between input
  paths by probing rather than by provoking exceptions, and whose session
  composition only understands its own "backend unavailable" vocabulary.
  `unusable_reason()` returns `None` when creation will work and otherwise
  the exact sentence creation would raise, override included, built from the
  same string the exception carries so a probe and an exception cannot drift
  into two stories. `installed_version()` surfaces the version that answer
  rests on, `None` meaning unknown rather than old — read from the mapped
  file name, since libei publishes no runtime version call.

- **The gate script's tag check no longer fires on a dirty tree.** It compares
  the packaged version with HEAD's tag, which only describes what was built
  when nothing is uncommitted — and preparing a release leaves exactly that:
  a bumped version sitting on the previous release's tag. It failed this
  release's own prep. CI, which the check exists for, always builds a clean
  checkout, so the protection is unchanged where it matters.

## [0.8.4] - 2026-12-13

### Fixed

- **No context is created on a libei whose teardown segfaults — 1.3.901 and
  1.4.0.** Found by running the suite against Debian trixie's own libei for
  the first time, extracted from that distribution's packages: it died
  mid-run, in `ei_disconnect()`, on a context whose handshake had never
  completed. Upstream's `ei_disconnect()` calls
  `ei_connection_remove_pending_callbacks(ei->connection)` for every state but
  `EI_STATE_NEW`, while the connection object is created only when the
  server's handshake message is handled — so in `EI_STATE_BACKEND` (transport
  set up, nothing exchanged yet) the pointer is still NULL and that helper
  walks its list unguarded. The crashing call arrived in 1.3.901 and upstream
  widened the guard to `state != EI_STATE_NEW && state != EI_STATE_BACKEND` in
  1.5.0, which makes those two releases the whole affected set — read in
  upstream's source rather than inferred from the crash. Three paths reach it:
  `disconnect()`, the finalizer's `ei_unref()`, and libei's own error handling
  inside `ei_dispatch()` when the connection drops before the handshake
  completes. The third is not interceptable from Python, so `Sender` and
  `Receiver` creation now refuses on those releases instead of handing out a
  context that cannot be freed, and says what to install instead;
  `PYTHON_LIBEI_ALLOW_PRE_HANDSHAKE_CRASH=1` lifts the refusal, with a
  warning, for a caller whose server always completes the handshake. The
  version behind the refusal is read from the mapped library's file name —
  libei has no runtime version accessor and 1.5.0 added no public symbol to
  probe for — and a version that cannot be read is treated as unaffected,
  since not knowing is not evidence of a broken library. That reading
  tolerates the two things `/proc/self/maps` does to a path, both measured
  here rather than assumed: the kernel's `(deleted)` suffix on a library
  replaced while still mapped, without which a package upgrade under a
  running process switches the refusal off exactly when two libei versions
  are in play; and a filename *elsewhere* in the map that is not valid UTF-8,
  which a plain text read turns into a `UnicodeDecodeError` raised out of
  every context creation, on any libei.

- **`set_socket()` raises on libei 1.0.x/1.1.x when the connect fails,
  instead of silently succeeding on a dead socket.** Found by the weekly
  libei-floor job, red on both floor builds: those releases' `xconnect()`
  breaks out of its signal-blocking block when `connect()` fails and
  returns the still-unconnected socket fd — its `sockfd == -1` error test
  cannot see a failed connect once the fd exists (`util-io.h` on both
  tags; rewritten upstream to return `-errno` in 1.2.0). So
  `ei_setup_backend_socket()` reported success for a nonexistent path,
  this binding's documented "raises `Error` on failure" never fired, and
  the failure surfaced only later, as a connection error during dispatch.
  `set_socket()` now checks the consequence those releases cannot hide:
  the handshake write inside the same C call fails on the unconnected
  socket, so the context comes back with a `DISCONNECT` event already
  queued — measured against the real 1.1.0 libraries, where it is queued
  before `ei_setup_backend_socket()` returns. A context born disconnected
  is a failed connect on any libei, so `set_socket()` peeks the event
  queue (which leaves it untouched) and raises the promised `Error` when
  the first event is `DISCONNECT`. A libei that reports the failure in its
  return code never reaches the check. Reproduced and fixed against the
  real 1.1.0 libraries; a regression test supplies that measured shape,
  because the libei CI runs on every push can never produce it.

### Added

- **Stricter gates: a deprecation is an error, coverage has a floor, and
  more of ruff watches the tree.** `filterwarnings = error::DeprecationWarning`
  so a Python 3.15/3.16 removal is found here before a user's interpreter
  finds it (the suite is clean with no ignores); CI's test job and the gate
  script run the suite under `coverage` with a `fail_under` floor set two
  points below the measured number; and ruff now gates blind excepts
  (`BLE`), `exec`/`eval` and exception-swallowing loops (`S102`, `S110`,
  `S112`, `S307`), and ruff's own `RUF` rules — with `RUF100` keeping every
  `noqa` in the tree honest. The deliberate cases carry reasoned `noqa`s
  (portal's probe-and-degrade imports, the documented-example runner's
  `exec`); `RUF005`/`RUF022` are ignored with reasons, matching the same
  judgment calls made in pyguitest-recorder.

- **CI hardening around the publish path.** Every job now runs under a
  top-level `permissions: contents: read` (publish alone widens itself to
  the OIDC `id-token` it mints the PyPI credential with), checkouts no
  longer persist the repo-scoped token in `.git/config`, the actions are
  bumped off the Node-20 runtimes (`checkout` and `setup-python` to v7,
  the artifact pair to upload v7/download v8 — v8 fails the publish on a
  hash mismatch rather than carrying on), and a Dependabot config watches
  the action tags weekly, which is what keeps deliberate version-tag pins
  current instead of hash pins.

- **The weekly from-source CI job builds the two releases its matrix used to
  bracket.** It ran 1.0.0 and 1.1.0 (the declared floor) while the `test` job
  covered Ubuntu's 1.2.1 and development tracked 1.6.x — so 1.3.901 and 1.4.0
  sat between the legs, which is how a segfault on the libei Debian trixie
  ships reached a release of this package without a single job able to see it.
  Both are now built and run against weekly, and the job asserts that the
  version it reads out of the mapped file name agrees with the release it just
  built, so a library installed under an unexpected name fails the job rather
  than quietly switching the refusal off.

### Documented

- **The pages that describe the declared floor now describe the job that
  executes it.** README, CONTRIBUTING, AGENTS and the verification page all
  still called the 1.0.0 floor header-checked only, which stopped being
  true when the weekly from-source `libei-floor` job landed in 0.7.0 — the
  job that then found this release's `set_socket()` bug, which no
  header check could have seen. The same pass corrected a stale portal
  verification date, `cancel()` arriving as a plain release rather than a
  no-op, `Client.pid` as socket-backend-only, the `PortalError` row, the
  number of places a version bump has to touch (five, counting the release
  tag CI checks the sdist against, not four), 1.5.0 in the ABI header loop,
  and US spellings throughout.

- **What these bindings are for, and what a portal can actually promise.**
  The README now names pyguitest as the project they serve, scopes the
  portal verification claim to the Linux/GNOME session it was measured on,
  promises only what a portal can on consent persistence, and links the
  glossary shared with that project. `tests/test_documentation_shape.py`
  now mints GitHub's own heading anchors — leading dashes, dash runs and
  duplicate-heading suffixes included — so a cross-page link that a
  forgiving renderer resolves and GitHub does not fails here instead of in
  a reader's browser.

## [0.8.3] - 2026-12-04

### Fixed

- **A second `set_fd()`/`set_socket()` no longer aborts the process.**
  Found by this round's pointer-lifetime audit, probing whether a failed
  transport setup leaks the fd the binding `dup()`s for a file object: the
  probe never got that far, because libei's `ei_setup_backend_fd()` and
  `ei_setup_backend_socket()` both open on `assert(!ei->backend)` — a
  second setup on one context is not an error return but a SIGABRT of the
  whole interpreter, reachable from pure Python through two public
  methods. Worse, each installs its backend object *before* anything that
  can fail, so a context whose setup merely *failed* (`set_socket()` with
  no `$LIBEI_SOCKET`, a refused connect) is spent the same way, and a
  retry aborts too. Both methods now refuse in Python — `RuntimeError`,
  the same family as using a released object — keyed on "was a setup
  attempted", not "did it succeed", and before the fd is touched, so a
  refused fd stays the caller's. The regression tests are their own bite
  check: without the guard they cannot fail, only kill the run. The
  original leak question answered itself in the C source along the way:
  the fd goes straight into a source whose destroy closes it, failure
  path included, so libei owns a handed-off fd in every outcome and the
  binding must *not* close it on error — that would double-close a
  possibly reused number.

## [0.8.2] - 2026-11-13

### Added

- **Round-trip coverage for the socket backend, `SEAT_BIND` and
  `scroll_stop`/`scroll_cancel`.** Three more groups of public names that
  no test reached, found the same way as 0.8.1's sweep.
  `create_for_socket()` on both sides is a whole *transport* the fd-backend
  tests never take, and the only one that can answer `eis.Client.pid` —
  `eis_backend_socket_get_client_pid` reads a live `SO_PEERCRED`
  credential, so with client and server in one process the reported pid has
  to be exactly `os.getpid()`. That symbol is libei 1.5+ while the
  transport itself is on the 1.0.0 floor, so the round trip runs
  everywhere and only the pid read is version-gated. `SEAT_BIND` exercises
  `eis_event_seat_has_capability` at the value level, with the offer and
  the bind each passing their capabilities in a different order so the
  asserted result can match neither by accident.
  `scroll_stop`/`scroll_cancel` set their two axes asymmetrically, so a
  getter wired to the wrong axis symbol disagrees with what was sent.

### Documented

- **`*_get_context()` is not quite as unbound as the docs said.** The
  "deliberately unbound" list in `docs/developers/architecture.md` and the
  matching bullet in `docs/vs-snegg.md` both claimed the whole
  `*_get_context()` family has nothing to hand back and is therefore not
  bound. The two *device* variants are in fact bound and used internally:
  when the caller gives `frame()` no `timestamp`, it reads the device's own
  context to get one, because `ei_now()` needs a context. What is true of
  all of them is that none is ever *surfaced* — a context only ever
  reaches Python through its own `create_for_*()`, never wrapped from a raw
  pointer — which is the claim the docs now make. The seat, keymap and
  client variants stay genuinely unbound.

- **There is no C-level logging for liboeffis.** `docs/recipes.md`'s
  Logging section listed `libei.oeffis` alongside `libei.ei` and
  `libei.eis` as a logger carrying routed C diagnostics. liboeffis exposes
  no log-handler entry point to hook, so nothing of the sort reaches it;
  that logger carries only this package's own messages. Named explicitly
  rather than quietly dropped from the list, since "no output on that
  logger" is otherwise indistinguishable from a library that has gone
  quiet.

### Fixed

- **The `version` property reply is checked before it is believed.** Both
  portals' version reads unpacked a `Properties.Get` reply on faith. As
  everywhere in this module, `_call_sync` is given no `reply_type`, so
  GDBus validates nothing about the shape that comes back — which is why
  every other reply-consuming site here checks the unpacked value first.
  These two did not: a reply that did not unpack to a single value raised
  `ValueError` out of the tuple assignment, and a non-numeric `version`
  raised `TypeError` from `int()`, both bare built-ins escaping the
  `except PortalError` that `docs/troubleshooting.md` promises covers the
  negotiation. They now raise `PortalProtocolError` with the reply as the
  payload, like the `Response` and fd-index faults beside them. A `True` is
  refused too rather than read as version 1 — `bool` is an `int`, so it
  would otherwise have been reported as a portal too old for
  `ConnectToEIS`, blaming the version for a reply that was nonsense.
  Verified against a live portal rather than a stub: on Ubuntu 26.10
  (GNOME/Wayland) the real `org.freedesktop.portal.Desktop` answered
  RemoteDesktop version 2 through this path, and six malformed shapes —
  two values, none, a non-tuple, a string, a `True` and a `None` — each
  arrived as a `PortalProtocolError` catchable as `PortalError`. With the
  check removed, the same six produced a bare `ValueError`/`TypeError` or
  silently returned the nonsense as a version. Reading a property needs no
  session and so no consent dialog, which is what makes this path
  reachable over a plain login.
- **A failed second signal subscription no longer leaks the first.**
  `_wait_for_signal` took its two `signal_subscribe()` handles into locals
  before the `try`/`finally` that unsubscribes them, so a failure in the
  second left the first registered for the life of the connection with
  nothing holding its handle. Collected into a list as they are made and
  unsubscribed from that list, which is what `_request` already does.

- **`ConnectToEIS`'s fd reply was trusted in three ways it should not have
  been, one of which handed out `-1` as the EIS fd.** The reply is `(h)` —
  an *index* into an fd list carried out-of-band — and `_call_for_fd()`
  passed the index straight to `g_unix_fd_list_get()`. Measured against
  GLib 2.90.1 and the Gio-2.0.gir contract, that is wrong three times
  over:

  - The out fd list is **nullable**. A well-formed reply that attached no
    fds arrives as `None`, and dereferencing it raised `AttributeError`
    ('NoneType' object has no attribute 'get') — a name no
    `except PortalError` catches.
  - A bad index is a **programmer error**, not a runtime failure.
    `g_unix_fd_list_get()` asserts `index >= 0 && index < nfd`, logs
    `GLib-GIO-CRITICAL`, and returns `-1` *without raising and without
    setting a `GError`*. So the previous attempt at hardening this — an
    `except GLib.Error` around the `get()`, reporting "no matching fd" —
    could never fire for the case it was written for. The `-1` flowed out
    as the session's `eis_fd` instead, into an
    `ei.Sender.create_for_fd()` that has no guard against a negative one,
    with `close()`'s `os.close(-1)` swallowing the resulting `EBADF` at
    debug level. The fix is the bounds check the GIR itself prescribes,
    against `get_length()` — `lookup()` would do it in one call but is
    GLib 2.90+ only.
  - The one failure `get()` *does* raise for is the dup it performs to
    hand back an owned fd, i.e. running out of file descriptors. That is
    still caught, and the message now says so rather than blaming the
    index.

  All three now raise `PortalProtocolError`, carrying the index as
  `.payload`, so a caller's `except PortalError` covers the fd leg of the
  negotiation as it already covered the signal payloads. The suite's
  `FakeUnixFDList` grew the real semantics to match — it holds a list of
  fds, returns `-1` for an out-of-range index and never raises — because
  the old one ignored its index entirely, which made every index valid and
  was why the gap went unnoticed.

## [0.8.1] - 2026-11-11

### Added

- **A socketpair round-trip covering the event accessors no test reached.**
  Found by asking which public names never appear in any test file: the
  scroll, button, absolute-motion and emulating-sequence accessors on
  `eis.Event`, `ei.Event.keyboard_xkb_modifiers`, and
  `eis.Device.device_type`/`height` were all unexercised. Each is a ctypes
  binding to a separate C symbol, so an unexercised one is where a wrong
  symbol name or a wrong `restype` hides -- a mistake reading cannot catch,
  only letting the library answer. Every binding was in fact correct, and
  on libei 1.6 every value round-trips exactly (button 272, scroll
  3.5/-2.0, discrete 120/-240, absolute 100/200, sequence 4242, modifiers
  4/0/2/0). Driven in one negotiation rather than one test apiece, because
  the handshake is the expensive part and the values then have to agree
  within the same frame.

  The absolute leg needed a region to be configured on the device. libei
  1.0.0's `ei_device_pointer_motion_absolute` ends in
  `if (!ei_device_in_region(device, x, y)) return;`, and with no region the
  list it walks is empty, so the event was *silently* dropped -- no log, no
  error, just an event that never arrived. Local libei 1.6 delivered it
  anyway, which is why this only showed up on the CI runners' 1.0.x.

### Documented

- **`eis.Event.emulating_sequence` reads 0 on every libei before 1.6, no
  matter what the client sent.** `eis_queue_device_start_emulating_event()`
  built the event and never copied the sequence into it, so the getter
  returned a zeroed struct field; upstream added the one missing
  assignment in libei 1.6.0 (commit `98cd152`) and in no earlier tag.
  Measured 0 on 1.2.1, 1.3.901 and 1.5.0, and 4242 on 1.6.0 -- which
  covers Ubuntu 24.04 and Debian 13, so it is what most users of this
  package will see. The accessor and its binding are correct; there is
  simply nothing in the event to read, and because the symbol is exported
  from the 1.0.0 floor up there is nothing to raise either, leaving a 0
  indistinguishable from a client that really sent 0. Now stated on the
  property and in the README beside `Event.touch_up_event`, the other
  accessor that degrades rather than raising. The client-side
  `ei.Event.emulating_sequence` is unaffected -- libei has always stored
  it -- so only the EIS leg of the new round-trip test is version-gated,
  and it asserts the 0 rather than skipping, which keeps the documented
  claim under test on an old library instead of merely unchallenged.
  `tests/conftest.py` grew `has_symbol()` for that branch: the existing
  `requires_symbol` mark cannot see this class of difference, where the
  symbol is present on every version and only its answer changed.

### Fixed

- **`ei_region_convert_point` was marked as needing libei 1.1, and does
  not.** It is declared in libei 1.0.0's own public header and implemented
  there; the marker put it alongside its genuine 1.1 neighbours
  `ei_region_get_mapping_id` and `ei_device_region_at`. The weekly
  declared-floor job is what caught it -- building libei 1.0.0 from source
  found the symbol present where the marker promised it would be absent --
  which is the job working as intended rather than a flake. The README's
  version table no longer tells a reader on a 1.0.x build that
  `Region.convert_point()` is out of reach, and every remaining marker was
  swept against 1.0.0's real headers: 17 `ei_` and 18 `eis_` markers, none
  of them contradicted.
- **A malformed `Response` reply to a portal request now raises the typed
  `PortalProtocolError` instead of a timeout or a crash.** Every
  Request-returning portal call waits on a `Response` specified as
  `(u response, a{sv} results)`, and `_request` unpacked it on faith: a
  wrong-arity payload raised inside the GLib signal callback -- where PyGI
  prints the traceback to stderr and swallows it, so the step silently
  degraded to a full-timeout `PortalTimeoutError` -- while a non-dict
  `results` slipped through to callers, whose `.get()` crashed with a raw
  `AttributeError` past `except PortalError`. The shape is now checked in
  the callback and any mismatch ends the wait with `PortalProtocolError`
  (the same hardening the session signals received in 0.8.0), so what
  `_request` returns is structurally guaranteed: an `int` code and a
  `dict` of results. `GetZones`' and `SetPointerBarriers`' result *values*
  are converted under the same kind of guard as the Activated signal's
  (`zone_set` and each zone's four coordinates as the spec's integers,
  `failed_barriers` as a list of them) -- and a `d` where the spec gives
  an integer is now rejected rather than silently truncated by `int()`, so
  a `0.9` coordinate or a `1.9` refused-barrier id cannot read back as a
  different, valid-looking value. And a `Response` landing in the same
  main-context iteration as
  the request's deadline now resolves to whichever outcome was recorded
  first, rather than the delivered reply being dropped for a timeout --
  the same simultaneous-dispatch fix `_wait_for_signal` already had.
- **Every event pulled from the dispatch queue leaked one C reference.**
  `ei_get_event()` and `eis_get_event()` transfer ownership of the
  returned event to the caller, but `ei.Context.events()` and
  `eis.Eis.events()` wrapped it with `wrap()`, which is for *borrowed*
  pointers and takes its own extra ref -- so the transferred reference was
  never released, leaking one `ei_event`/`eis_event` for every event the
  iterator yielded. They now `adopt()` the transferred reference, which
  takes no extra ref and lets the wrapper's finalizer balance the one the
  C API handed over.

## [0.8.0] - 2026-10-20

### Added

- **A malformed portal signal payload now raises the new typed
  `PortalProtocolError` instead of hanging or crashing the caller.** Every
  signal `wait_for_activation()` and `wait_for_deactivation()` wait on is
  specified as `(o session_handle, a{sv} options)`, and that shape used to
  be unpacked on faith, failing differently depending on how it was wrong:
  an empty tuple raised `IndexError` inside the GLib signal callback — where
  PyGI prints the traceback to stderr and swallows it, so the loop kept
  running and the wait hung (unboundedly, with `timeout=None`), the worst
  case because it was invisible; a wrong-length tuple or a non-dict options
  value instead slipped through to the caller and crashed it with
  `ValueError`/`AttributeError`. The shape is now checked in one place and
  any mismatch ends the wait with `PortalProtocolError`, naming the signal
  and the payload that arrived. The value level is covered too: every field
  the spec types — `activation_id` (`u`), `cursor_position` (`(dd)`, now
  checked for exactly two numeric components rather than any iterable),
  `barrier_id` (`u`) — is converted under one guard, so a non-conforming
  value in any of them raises the same typed error (including the
  `OverflowError` an infinite `activation_id` would otherwise throw past an
  `except PortalError`) rather than crashing the caller later doing
  arithmetic on a string. One `except PortalProtocolError` therefore covers
  every way a non-conforming portal can malform one of these signals. The
  error carries `.step` (the signal name, the attribute every sibling
  portal error uses), `.payload`, and `.detail` (`None` for a shape fault,
  a phrase naming the field for a value fault). Signals and the wait's
  deadline or a session close that become ready in the same GLib
  main-context iteration now resolve to whichever outcome was recorded
  first, rather than a delivered activation being dropped for a timeout.

## [0.7.0] - 2026-10-16

### Added

- **A portal session closed from the compositor's side now ends a wait
  instead of hanging it.** `InputCaptureSession.wait_for_activation()` and
  `wait_for_deactivation()` subscribe to the session object's own
  `org.freedesktop.portal.Session::Closed` signal alongside the signal they
  wait for, and raise the new typed `PortalSessionClosedError` when it
  fires — naming what was being waited for. Before this, a wait with
  `timeout=None` on a session the compositor or portal had ended (a
  compositor restart, the portal process dying, capture revoked from a
  settings panel) blocked forever, indistinguishable from a pointer barrier
  nobody had crossed yet. Note `Closed` really is emitted on the session's
  own object path — the opposite of `Activated`/`Deactivated`, which fire
  on the portal object.
- **A weekly CI job builds libei 1.0.0 and 1.1.0 from source and runs the
  suite against them.** The README's "libei 1.0.0 or newer" floor was a
  claim nothing executed — development tracks 1.6.x and CI's Ubuntu ships
  1.2.1 — so the declared floor now runs for real, with the version-gated
  tests skipping loudly as designed.

### Fixed

- **The ABI tests misread upstream's prerelease version numbers.** Debian 13
  ships libei 1.3.901 — a snapshot on the way to 1.4 that already exports
  the 1.4 symbols — and the "marked functions really are absent from a
  library that predates them" pin read 1.3.901 as predating every 1.4
  marker, failing on a library whose only sin was being packaged mid-cycle.
  A micro of 900 or more is now normalized to the next minor, matching what
  such a library actually contains. Found by running the suite across eight
  live machines; the binding itself was never wrong, only the test's
  reading of the version.

## [0.6.1] - 2026-10-01

### Changed

- **The package metadata and README now say `libei.portal` captures input, and
  the README counts its modules right.** `InputCaptureSession` -- receiving the
  user's real pointer and keyboard through the InputCapture portal -- was in the
  module docstring and nowhere a reader looks: not the PyPI description, not the
  keywords, and not the README's table of what to use for what. The description
  now names it, `input-capture` and `eis` join the keywords, and the table has a
  row that says, as `docs/developers/verification.md` does, that only its
  negotiation half has been run against a real desktop. Also the `POSIX`
  operating-system classifier the other two packages carry, a `documentation` URL
  and a link to pyguitest, its main consumer. The README said "Five modules"
  where there are four (`ei`, `eis`, `oeffis`, `portal`; the table has five rows).
  `InputCaptureSession`'s docstring said "Never live-tested", which the
  verification log contradicts for its negotiation half; it now says half.

### Fixed

- **Using a released event raised `ctypes.ArgumentError`, not the documented
  `RuntimeError`.** Each event is released as the loop moves on, and the README
  and `docs/recipes.md` promise a `RuntimeError` if one is used afterwards. What
  a caller actually got, from a real call, was
  `ArgumentError: argument 1: RuntimeError: Event has already been released` --
  ctypes wraps anything raised while converting an argument and keeps only its
  text, so `except RuntimeError` missed it. The unit test passed because it read
  `_as_parameter_` directly and never crossed ctypes; found by probing the real
  library for the README's claims. `LazyLibrary` now re-raises the original
  `RuntimeError` when an argument is a released object, and an ordinary bad
  argument is still ctypes' own error.

- **Six bindings named no libei version, so an old library read as a mystery.**
  `ei_touch_cancel`, `ei_event_touch_get_is_cancel`, `ei_event_pong_get_ping` and
  their libeis counterparts arrived in libei 1.4, and
  `eis_backend_socket_get_client_pid` in 1.5; none carried the `# libei X.Y+`
  marker the other gated declarations do. Found by checking every declaration
  against the headers of 1.0.0, 1.2.1, 1.4.0, 1.5.0 and 1.6.0. Behaviour was
  already right -- the README's version table had them correctly -- so this is
  the source catching up with it.

- **The docs said forgetting `frame()` means nothing happens, silently. It is
  only true without `stop_emulating()`.** Measured against libei 1.2.1 and 1.6.0:
  a motion queued and then followed by `stop_emulating()` is delivered, in a
  `FRAME` libei adds itself, and logged as an error --
  `Bug: ei_device_stop_emulating: missing call to ei_device_frame()`. Only a
  queue that is never stopped is dropped with no log line at all. The README,
  getting-started and troubleshooting now say so. The same probing corrected
  two more claims: an event sent to a device lacking the capability is dropped
  with a `Bug: ... device is not a keyboard` error log rather than "silently",
  and the wrong-accessor read libei answers with zeros is likewise logged at
  error level rather than "a line the caller never sees". The README's list of
  versions the suite has been run against named 1.5.0, which
  `docs/developers/verification.md` has no record of, and contradicted its own
  Status section on CI's 1.2.1; both now agree.

- **The test suite ran nothing at all off Linux and FreeBSD.** `tests/test_loader.py`
  raised at module level when `ctypes.util.find_library("c")` found no C library,
  which pytest reports as a *collection* error -- so on Windows `pytest -q -rs`
  stopped before any of the other 200-odd tests, including every pure-Python one.
  The four loader tests that need a real library now skip there instead, and the
  three tests that build a keymap with `os.memfd_create` skip where it does not
  exist. On Windows the suite now reports 212 passed, 18 skipped; on Linux nothing
  changes -- 230 passed against libei 1.6.0.
- **The count of unbound gesture/stylus functions was stale.** The README and
  `docs/developers/architecture.md` said libei's `main` adds 22; counted against
  1.6.0's headers on 2026-09-30 it is 46 in libei and 51 in libeis, now that the
  stylus protocol has landed there too. Still none of it is in a release, so still
  none of it is bound.

### Tests

- **The bindings are checked against the real headers and libraries.**
  `tests/test_abi.py` compares every declared function's argument count and
  argument and return classes (pointer, 4- or 8-byte int, double, bool, void)
  with the upstream prototype, every Python enum member with its C enumerator
  value, and every declaration with the installed library's exports, where a
  missing one must carry a version marker. There are no `ctypes.Structure`
  bindings, so there is no layout to check. It needs the headers, via
  `LIBEI_SOURCE_DIR`, and otherwise skips; see CONTRIBUTING.md. Clean against
  the public headers of 1.0.0, 1.2.1, 1.4.0, 1.5.0 and 1.6.0, and against the
  installed 1.6.0 (Fedora 45) and 1.2.1 (Ubuntu 24.04) libraries.
  `LazyLibrary` now records what is declared on it (`declared`, `soname`) for this.
- **Every event accessor against every event type.**
  `tests/test_event_accessors.py` reads the accessor list from the source, so a
  new one is covered automatically, and checks that each raises `TypeError`
  before any C accessor is called for every wrong type, on both the client and
  server side, and that an accessor added without a guard fails. Previously one
  wrong type per library was pinned.
- **Forgetting `frame()` and using a released event, against the real library.**
  `tests/test_integration_frame.py` pins the four behaviours above and
  `tests/test_integration_lifetime.py` the released-event error; the loader tests
  gain missing-symbol behaviour (named, repeatable, the rest still working) and
  one-open-under-concurrent-first-calls.

## [0.6.0] - 2026-09-22

### Added

- **`LibraryNotFoundError` is now part of `libei.ei`'s, `libei.eis`'s and
  `libei.oeffis`'s public surface.** It has always been raised from all
  three -- `_capi/loader.py` raises it the moment a `dlopen` fails, or an
  installed library turns out too old to export a bound function -- and
  `docs/troubleshooting.md` had been telling readers to write
  `from libei.ei import Error, LibraryNotFoundError` since its exceptions
  table went in. It was in no module's `__all__`, alone among the eight
  classes that table names: catching `ei.LibraryNotFoundError` worked, but
  `from libei.ei import *`, `pydoc`, an IDE's completion, and anything else
  reading a module's declared surface did not see it, and the only
  obviously public place to import it from was the private
  `libei._capi.loader` it is defined in. Two of the three modules come from
  the table; `libei.oeffis` was found while fixing those, `Oeffis.create()`
  on a machine with no liboeffis being the same failure one module over.
  Nothing moved to the package root either way: `libei/__init__.py` still
  carries only `__version__`, as that page says.

- **`docs/troubleshooting.md` now names the exceptions, having been the page
  for everything that *doesn't* raise.** Eight classes are raised from real
  paths and were named in no user-facing text: `ei.Error` and `eis.Error` (22
  raise sites between them, two classes sharing no ancestor, carrying
  `.errno` where libei reported one), `portal.PortalError` (18 sites,
  the "session is closed" path among them) with its three subclasses, and
  `oeffis.DisconnectedError`/`SessionClosedError` from a session that ends
  under the caller. Only the three portal subclasses appeared anywhere, and
  only inside one sentence of `recipes.md`; the two `Error` classes and both
  oeffis ones appeared on no page at all — so the names a caller writes in an
  `except` clause were exactly the names the docs did not carry. The new
  section gives what each is raised for and what nests under what:
  `except PortalError` covers its three, `except DisconnectedError` covers
  `SessionClosedError`, and `ei.Error`/`eis.Error` cover nothing but
  themselves.

- **`docs/recipes.md` pairs every event type with the getter that reads it.**
  The page listed twelve getters in a sentence and never said which event each
  one belongs to — the pairing the `TypeError` beside them exists to enforce,
  and the reason `keyboard_xkb_modifiers` reads oddly, being the only getter
  not named after the class it unwraps. Two more were missing from the
  sentence entirely: `pong`, which is used two paragraphs below it, and
  `emulating_sequence`. All fourteen are now a table with the fields each
  returns and the libei version where one is needed, followed by the
  connection and lifecycle events, which have no getter and are read through
  `event_type`.

- **CI, PyPI and license badges on the README.** The three things a reader
  checks before installing anything -- whether the suite is green on `main`,
  what the current release is, and under what license -- each took a click
  through to somewhere else. The PyPI badge is also the one version statement
  in the repository that reads what is actually *published*: the prose lines
  that `tests/test_documentation_shape.py` guards are held to this checkout's
  `libei.__version__`, which says nothing about what `pip install` would
  fetch.

- **`.coderabbit.yaml`**, turning the Docstring Coverage pre-merge check off
  and telling the reviewer not to ask for docstrings under `tests/`. That
  check scores a whole diff against a single percentage threshold and its
  schema offers no per-path option, so it cannot see that
  `[tool.ruff.lint.per-file-ignores]` ignores `D100`-`D104` and `D107` under
  `tests/*` deliberately -- matching both sibling repos, on the grounds that
  each test is named for the behaviour it pins -- and so it objected on every
  PR that adds tests, which is most of them. Coverage of `src/` is untouched:
  ruff's pydocstyle rules enforce it in `scripts/pre-commit-test.sh`, and
  those *are* path-aware. The same exclusion is repeated as a
  `path_instructions` entry, which is where it can be path-scoped, so it
  holds whether or not the check is ever switched back on.

### Changed

- **The docstring-completeness check now runs everywhere, and covers
  `libei.portal`.** It lived in `tests/test_documented_examples.py`, whose
  module-level `integration` mark skips the file where the native libraries
  are absent -- so a check that reads source with `ast` and needs nothing
  installed was skipping on exactly the machines where it was cheapest to
  run. It now sits in `tests/test_documentation_shape.py`, beside the other
  checks that need no native library, takes in classes as well as functions,
  and includes `libei.portal`, which was never checked. Nothing had to be
  written to make it pass: every public definition in all four modules
  already carries a docstring, so this is a guard rather than a cleanup.

- **A new check ties the exceptions table to the modules it names.**
  `tests/test_documentation_shape.py` now reads the table in
  `docs/troubleshooting.md` and asserts that every class it pairs with a
  module is both reachable from that module and listed in its `__all__` --
  and that a class shared between modules is one class in all of them, which
  is what makes one `except` clause cover every module that raises it. This
  is the check that would have caught `LibraryNotFoundError` when the table
  itself was written.

- **The documentation guards reach the files that were drifting.**
  `tests/test_documentation_shape.py` compared the README's version line
  against `libei.__version__` but not the developers page's, which is how
  0.5.1 sat there through a release; both pages are compared now. The
  module-docstring example check covered the two modules that used `::` and
  read nothing at all from the two that did not -- both are covered now, all
  four public modules. A new check reads every docstring in those modules
  for the two defects below, neither of which is visible anywhere but in the
  rendered text: a role split across a line break, and an unpaired backtick.
  And `tests/test_portal.py` now asserts what `verification.md` claimed it
  covered -- that `CreateSession` carries a `session_handle_token`, whose
  absence crashes xdg-desktop-portal 1.22.1 outright.

- **39 docstrings on the dunders and private helpers that had none.** No check
  asked for them: ruff's pydocstyle rules treat an underscore-prefixed name as
  non-public, and this repo's config ignores `D105` outright -- so `__init__`,
  `__eq__`, `__hash__`, `__repr__`, `__del__`, `__enter__`/`__exit__`,
  `__init_subclass__`, `_cobject.CObject._get_or_create()`,
  `LazyLibrary._ensure_loaded()` and both `_log_callback`s went undocumented
  while being the definitions whose behaviour is least guessable from the
  signature: pointer adoption and the per-hierarchy identity cache, a failed
  `dlopen` cached rather than retried, a C function resolved on first call
  rather than at bind time. `help()` and an IDE's hover show all of them, and
  neither cares that a name starts with an underscore.

### Fixed

- **The README's link to the developer pages landed on a file listing.**
  `docs/developers/` holds `architecture.md` and `verification.md` and has no
  README of its own, so the last entry of the documentation index sent a
  reader to a directory listing rather than to anything written -- the same
  defect the sibling recorder repo fixed in its own README, found by holding
  this one to that fix. The entry now names both pages, and
  `tests/test_documentation_shape.py` requires a linked directory to *have* a
  README rather than merely to exist, which is the distinction `exists()`
  cannot draw.

- **Three public names were documented nowhere.** `eis.Flag`,
  `eis.ConfigureRegion` and `portal.Activation` are in their modules' `__all__`
  -- the declared surface, the thing `from libei.eis import *`, `pydoc` and an
  IDE's completion read -- and appeared on no page of the README or `docs/`:
  the only way to learn they existed was to open the source that defines them.
  Each is now named where its subject is described: `Flag` and
  `ConfigureRegion` beside `Eis.set_flag()` and `Device.configure()` in the
  README's tour of the modules, with the region argument written out in the
  own-EIS-server recipe, and `Activation` in the sentence saying what `portal`
  is smaller than `ei` by. The guard runs the direction the existing checks
  never did -- every one of them went from a page to the source, and none from
  the declared surface back to the pages -- so a public name that ships with
  prose nowhere is a failing test rather than a discovery.

- **`scripts/pre-commit-test.sh` failed its `tests` check on any interpreter
  without the package installed.** The script runs `python -m pytest -q -rs`
  with no `PYTHONPATH`, deliberately: CI's install step is one of the two
  things it leaves to the runner. But `[tool.pytest.ini_options]` here had
  only `testpaths`, so nothing put `src` on the path, and `tests/conftest.py`'s
  `from libei import ei` died at collection -- reporting an ImportError for
  the whole suite where pyguitest and pyguitest-recorder both set
  `pythonpath = ["src"]` and just run. The other four checks passed, which is
  what made it look like a test failure rather than a path one. Same setting
  added here; a bare checkout now runs the suite with nothing installed, which
  is also what makes a copied tree testable anywhere.

- **Four documentation defects, each invisible from the page it is on.**
  `docs/developers/verification.md` opened with "the package is beta
  (`0.5.1`)" a release after 0.5.2 shipped, and nothing compared that prose
  to `pyproject.toml` the way the README's own version line is compared. The
  same page and `docs/vs-snegg.md` both pointed a reader at "the README's
  Troubleshooting section", which has never existed -- the GNOME 44
  explanation they mean is in `docs/troubleshooting.md`, and both links now
  go there. And `InputCaptureSession`'s own docstring broke a role across a
  line, so `:meth:`wait_for_activation`` rendered as the literal text
  ":meth:" and a name rather than as a link. The README's module table also
  promised that *each* module carries an `Error` exception and an
  `EventType`/`DeviceCapability` enum, which holds for `ei` and `eis` only:
  `oeffis` and `portal` raise their own classes and carry `DeviceType`
  instead, so a reader writing `except oeffis.Error` was chasing a class
  that does not exist. All four are corrected.

- **The two module docstrings that carry a usage example now mark it as
  one.** `oeffis` and `portal` wrote their examples as plain indented
  blocks, where `ei` and `eis` use the `::` a reST literal block needs --
  which is also why the example check had never read either of them, since
  the extractor looks for that marker. The blocks themselves were already
  valid Python and unaffected.

## [0.5.2] - 2026-09-12

### Added

- **`docs/install.md`**, a page for the half `pip` cannot do: the native
  `libei`/`libeis`/`liboeffis` libraries, which distribution provides them
  under which name, and the optional `[portal]` extra. The same information
  was spread across two README sections, and `troubleshooting.md` carried a
  Fedora-only `dnf` line with nothing to say for anyone else. Package names
  are listed only for the families they have actually been checked against —
  Fedora, Debian/Ubuntu (both exercised by this repo's own CI) and FreeBSD —
  with the rest pointed at the name to search for rather than a guess, which
  is the standard `hints.py` in pyguitest holds itself to as well.

### Changed

- **Ruff now enforces pydocstyle plus the same complexity/simplification/
  argument rules pyguitest and pyguitest-recorder already gate on** (`D`,
  `C4`, `SIM`, `RET`, `ARG`, `C901`, ceiling 15) -- this repo's config had
  never turned them on. Closing the gap surfaced two real things: eight
  `try`/`except OSError: pass` blocks (tests plus two `__del__` methods in
  `portal.py`) rewritten as `contextlib.suppress(OSError)`, and ~40 missing
  docstrings, mostly one-line additions to the per-event dataclasses in
  `ei.py`/`eis.py` naming the numbering scheme a field uses (e.g.
  `KeyEvent.key` is a Linux `KEY_*` code, matching `Device.keyboard_key()`)
  since that wasn't stated on the class itself.

- **CI now runs `ruff format --check`**, which this repo had never asked for,
  though pyguitest and pyguitest-recorder both gate on it. The tree was
  already formatted, so this is a guard rather than a cleanup — and it is the
  one repo of the three where formatting could previously have drifted in
  unnoticed.

### Fixed

- **`InputCaptureSession.wait_for_activation()`/`wait_for_deactivation()`
  now actually receive their signals.** Both subscribed to `Activated`/
  `Deactivated` with the *session handle* as the D-Bus object path, but the
  portal emits these on its own object (`/org/freedesktop/portal/desktop`),
  identifying the session by the signal's first argument instead. The
  subscription therefore matched nothing and the wait always ran to its
  timeout -- indistinguishable, from the caller's side, from a compositor
  that never activates capture, which is exactly how it was misdiagnosed:
  as a Mutter bug, across two GNOME versions, a standalone C reproducer and
  an upstream bug report, until an xdg-desktop-portal developer pointed out
  the mistake. Now subscribes on the portal object and filters on the
  payload's session handle, so a second concurrent session's signals are
  ignored rather than answered.

- **`_wait_for_signal` (used by `InputCaptureSession.wait_for_activation`/
  `wait_for_deactivation`) no longer double-removes its own GLib timeout
  source on timeout**, which logged a real GLib warning ("Source ID N was
  not found when attempting to remove it") on every timed-out wait.
  `GLib.timeout_add`'s callback returns `False`, which already deregisters
  the source; the cleanup `finally` block called `GLib.source_remove` on it
  again unconditionally. Caught live on the GNOME 50 box (this session's
  first real timeout run against a genuine GLib main loop) -- the unit
  tests' fake `GLib.source_remove` doesn't reproduce the warning, so it was
  invisible to the suite.

- **`_request` had the identical double-remove bug as its sibling above,
  never fixed alongside it.** `_request` backs every Request-returning
  RemoteDesktop/InputCapture call (`CreateSession`, `SelectDevices`,
  `Start`, `GetZones`, `SetPointerBarriers`) -- far more heavily used than
  `_wait_for_signal` -- so this covers the single most realistic timeout
  scenario in the module: a consent dialog nobody answers. Found by a
  self-review sweep after the `_wait_for_signal` fix, not live; fixed the
  same way, with a test mirroring `test_inputcapture.py`'s existing one for
  `_wait_for_signal`.

## [0.5.1] - 2026-09-08

### Fixed

- **`InputCaptureSession.negotiate()` now works against pre-v2 portals**, via
  the deprecated v1 `CreateSession`. Only `CreateSession2` and `Start` are
  version 2 additions to the interface -- `GetZones`, `SetPointerBarriers`,
  `Enable`, `Disable`, `Release` and `ConnectToEIS` are all v1 originals -- so
  just session creation forks and everything after negotiating is unchanged.
  On v1 a single `CreateSession` carries `capabilities` and raises the consent
  dialog itself; there is no `Start` to call.

  This turns out to matter on shipping systems, not just old ones:
  **xdg-desktop-portal-gnome 50 reports InputCapture version 0** -- it
  registers the complete impl interface (including `ConnectToEIS`, the
  `Activated`/`Deactivated` signals and `SupportedCapabilities = 15`) and
  simply never sets the `version` property, and the frontend derives its own
  version from the impl's. Previously that raised
  `PortalVersionError: InputCapture version 0 is too old for CreateSession2`
  and there was no way through. Live-validated on Fedora 44 / GNOME Shell 50.0
  (xdg-desktop-portal 1.21.1): negotiation returns a real EIS fd and `zones()`
  answers `(0, [(1920, 1080, 0, 0)])`.

  Note that such a portal's introspection XML advertises `CreateSession2`
  anyway -- that XML is static and says nothing about what the frontend will
  dispatch, which is why the `version` property is read first and believed.
  Calling `CreateSession2` there fails with `UnknownMethod`.

  The one thing v1 cannot do is persist: `persist_mode` and `restore_token`
  were added to `Start`, which does not exist. Passing either against a pre-v2
  portal now raises `PortalVersionError` explaining that, rather than being
  silently ignored and handing back a `restore_token` of `None`.

## [0.5.0] - 2026-09-08

### Added

- **`libei.portal.InputCaptureSession`**, the read direction: receiving real
  input from the user's own devices via `org.freedesktop.portal.InputCapture`,
  rather than injecting synthetic input the way `RemoteDesktopSession` and
  every other class in this package does. Mirrors `RemoteDesktopSession`'s
  own architecture closely -- `negotiate()` (`CreateSession2` -> `Start` ->
  `ConnectToEIS`), the same `PersistMode`/restore-token round trip, the same
  ownership rules for `eis_fd` and `close()` -- and reuses its private
  Request/Response plumbing directly rather than duplicating it; `_request()`
  gained an optional `trailing_args` parameter for `SetPointerBarriers`, the
  one Request-returning method in either portal whose `options` argument is
  not last.

  Adds `zones()`, `set_pointer_barriers()`, `enable()`/`disable()`/
  `release()`, and `wait_for_activation()`/`wait_for_deactivation()` --  new
  plumbing this needed and `RemoteDesktopSession` did not: capturing is
  triggered by the compositor deciding a pointer barrier was crossed, not by
  a call this module makes, so waiting for `Activated`/`Deactivated` is an
  ordinary signal subscription rather than the request-that-returns-a-handle
  pattern every other method here uses.

  **Never run against a real portal**, unlike every other class in this
  module -- see the class's own docstring for why: verifying it needs a
  developer to click through the consent dialog *and* accept that their
  pointer will be exclusively diverted from their own desktop for the
  length of the test, not something to trigger without asking first.
  Designed against the shipped portal spec
  (`/usr/share/dbus-1/interfaces/org.freedesktop.portal.InputCapture.xml`),
  not just the header, and unit-tested against a fake connection
  reproducing that spec's documented shapes -- see `tests/
  test_inputcapture.py`, including its own note on the one bug this caught:
  an early draft of one test omitted the "force PyGObject import to fail"
  patch its sibling in `test_portal.py` already used, which on a system
  where PyGObject really is installed reached the real session bus instead
  of a fake one and raised a real consent dialog. No pointer barriers had
  been set and `Enable()` was never reached, so nothing was actually
  captured -- but the test now forces the import failure explicitly, the
  way its sibling always did.

### Changed

- **The README no longer asks you to learn libei before you can use
  python-libei.** An external review put it exactly that way, and the shape of
  the file agreed: 812 lines, with the four-layer architecture, the release
  process and a full verification log sitting between a new reader and the
  code they needed. It is now 375 lines and leads with what a caller does.

  Added where they were missing: a **`frame()` callout in the opening lines**,
  since events queueing until a frame commits them is the one concept every
  user must hold and the commonest reason a first attempt appears to do
  nothing; and a **"Which API do I need?" table** — `ei.Sender` vs
  `ei.Receiver` vs `oeffis` vs `portal` vs `eis` — because the package exposes
  five modules and most callers need exactly two.

  **The `What's implemented` table is now two tables.** `GESTURES` and
  `STYLUS` are in no released libei, and a skimming reader could take a single
  table as saying otherwise. They now sit under their own heading that says
  binding them against a shipping library silently does nothing.

- **New `docs/`:** `getting-started.md` (install through a first real pointer
  motion), `recipes.md` (keyboards, touch, absolute positioning, consent
  persistence, receiver mode, EIS server, logging), `troubleshooting.md`, and
  an index. Troubleshooting is deliberately a **10-point "when nothing
  happens" checklist** rather than a list of error messages, because nearly
  every failure mode here — a missing `frame()`, emulating before
  `DEVICE_RESUMED`, an event the device lacks the capability for — is silent
  by design.

- **New `CONTRIBUTING.md`**, holding the setup, checks, old-libei
  reproduction and release process that were living in the README, matching
  the convention of the sibling projects. The architecture explanation moved
  to `docs/developers/architecture.md` and the per-path verification log to
  `docs/developers/verification.md`, with a short trust summary left in the
  README's Status section.

## [0.4.1] - 2026-09-05

### Fixed

- The test suite's own portability: `tests/test_loader.py` used
  `libc.so.6` as its stand-in "always available" shared library -- correct
  on glibc, wrong everywhere else. Confirmed on FreeBSD, whose libc is
  `libc.so.7`, where it made four otherwise-unrelated tests fail for a
  reason that had nothing to do with `LazyLibrary`, which was behaving
  correctly the whole time -- it was accurately reporting that a soname
  which doesn't exist on that platform isn't available. Resolved with
  `ctypes.util.find_library("c")` instead of a hardcoded soname.

- `[tool.mypy]`'s defaults broke on FreeBSD in two independent ways, only
  visible once `mypy` actually ran there rather than just installed.
  `sqlite_cache` (mypy's own default is on) imports `sqlite3`
  unconditionally, which crashes rather than falls back on a Python built
  without `_sqlite3` -- GhostBSD's python3.11 port is one such build. And
  once that was cleared, `os.memfd_create` failed type-checking on FreeBSD
  even though it works correctly there at runtime (confirmed directly:
  `hasattr` is true, and it round-trips real data) -- typeshed's stub for
  it is still gated to `sys.platform == "linux"`, and mypy's `--platform`
  defaults to whatever OS invokes it. `sqlite_cache = false` and
  `platform = "linux"` fix both; the second pins every run to check
  against Linux's stubs regardless of the contributor's own OS, so results
  stop depending on where `mypy` happens to execute.

## [0.4.0] - 2026-09-03

### Changed

- Development status is now Beta rather than Alpha. The API is still not
  frozen — expect renames before 1.0 — but nothing in the public surface
  has moved since 0.2.0, the injection path is exercised end to end against
  the real libraries on every CI run, and the one module that cannot be
  covered that way, `libei.portal`, has now been both hand-verified against
  a real GNOME session and hardened against the failure paths hand
  verification never reaches (see below).

### Fixed

- `libei.portal`: a negotiation that failed after `CreateSession` left the
  portal session it had just created open. Nothing could close it: no
  `RemoteDesktopSession` exists to own it until every step has succeeded,
  and the D-Bus connection it was created on is GLib's *shared*
  session-bus singleton, which outlives the failure rather than dropping
  the session with it — so a process that retried after a declined,
  timed-out or interrupted consent dialog accumulated live sessions inside
  xdg-desktop-portal. `negotiate()` now closes the session on the way out,
  including on `KeyboardInterrupt`: `Start` blocks on a user answering a
  dialog, so Ctrl-C during that wait is a routine exit and strands an
  approved session exactly as a decline does.

- `libei.portal`: the caller's `timeout` now bounds the D-Bus call that
  starts each round trip, not just the wait for the `Response` signal that
  answers it. Those calls were left on GDBus's `-1`, which is not "no
  timeout" (that is `G_MAXINT`) but GIO's own 25-second default — so the
  bound on a round trip was a number this module never chose and a caller
  could not see, and `ConnectToEIS`, which returns no `Request` at all, was
  bounded by nothing else. Both legs now draw on one deadline, so a slow
  first leg cannot double the wait a caller asked for, and GDBus's own
  reply timeout (`G_IO_ERROR_TIMED_OUT`, which is what it raises rather
  than an `org.freedesktop.DBus.Error.*` code) raises `PortalTimeoutError`
  like any other round trip that runs out of time, instead of a generic
  `PortalError`.

- `libei.portal`: `RemoteDesktopSession.close()` sent `Session.Close()` to
  the default portal bus name even when `negotiate(busname=...)` had used
  another one, so such a session was never actually closed. The session now
  remembers the name it was negotiated on, which
  `RemoteDesktopSession.__init__` takes as a new optional `busname`
  argument defaulting to the standard portal name — the one API addition
  in this release, and why it is a minor rather than a patch.

- `libei.portal`: a `CreateSession` that answered "approved" with no
  `session_handle` raised `KeyError` straight past a caller's
  `except PortalError`; it now raises `PortalError` like every other
  malformed reply.

## [0.3.0] - 2026-08-31

### Added

- `libei.portal`: negotiate `org.freedesktop.portal.RemoteDesktop` directly
  over D-Bus (via PyGObject, the new optional `portal` extra) instead of
  through `libei.oeffis`/liboeffis, exposing `persist_mode`/`restore_token`
  support that liboeffis's C API doesn't have —
  `oeffis_create_session()` takes only a device-type bitmask. Upstream's own
  docs say as much: liboeffis is "intentionally kept simple, any more
  complex needs should be handled by an application talking to DBus
  directly." `RemoteDesktopSession.negotiate()` is a synchronous port of a
  request/response sequence (including two hard-won fixes: a
  subscribe-before-call race, and a `session_handle_token` crash workaround
  for xdg-desktop-portal 1.22.1) that was already live-verified as the
  Wayland input backend of a separate GUI-automation project — this is that
  logic upstreamed into the library itself, so other consumers don't have to
  reimplement it. See the README's "Avoiding the consent dialog on every
  run".

  `RemoteDesktopSession` is a context manager and has an explicit `close()`,
  which ends the portal session (`Session.Close()`) and closes the EIS fd if
  it was never claimed. Both matter: `Gio.bus_get_sync()` returns GLib's
  *shared* connection, so dropping the object tears nothing down, and the fd
  arrives dup'd and owned by the receiver. Each portal round trip is bounded
  by a `timeout` (60s default, `PortalTimeoutError` on expiry) so a portal
  that accepts a call and then dies cannot wedge the caller forever. GDBus
  failures — no session bus, no portal implementation — are wrapped in
  `PortalError` rather than escaping as raw `GLib.Error`. Passing
  `restore_token` without a `persist_mode` raises `ValueError`, since the
  portal answers that combination with no token at all and a caller storing
  what came back would write `None` over the one it just spent. And
  `DeviceType.ALL_DEVICES`, which is liboeffis's sentinel and literally `0`,
  is translated to every device type the portal defines — sent raw it would
  mean *no* device types, yielding a session on which no device ever
  appears.

  Two further details the portal makes you get right: the `Response` is
  awaited on the handle the call actually returned as well as on the path
  derived from our own `handle_token`, because the spec says those match
  but a portal is free to hand back something else — watching only the
  derived path means such a reply is never seen. And the main loop only
  runs when no reply is already in hand: `quit()` on a loop that is not
  running yet does not stop a later `run()`, so a Response delivered
  synchronously during the call would otherwise block forever on a result
  already collected.

## [0.2.0]

No changelog entry recorded before this file was created; see git history
and PyPI release notes.

## [0.1.0]

Initial release.
