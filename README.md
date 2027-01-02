# python-libei

[![Contributing](https://img.shields.io/badge/contributions-welcome-brightgreen.svg)](https://github.com/ctrondlp/python-libei/blob/main/CONTRIBUTING.md)
[![CI](https://github.com/ctrondlp/python-libei/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/ctrondlp/python-libei/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/python-libei)](https://pypi.org/project/python-libei/)
[![License](https://img.shields.io/pypi/l/python-libei)](https://github.com/ctrondlp/python-libei/blob/main/LICENSE)

Python bindings for [libei, libeis and liboeffis](https://libinput.pages.freedesktop.org/libei/) —
the Wayland input-emulation libraries. Use this to **move the pointer, click,
type, or scroll on a Wayland desktop** from Python, the way `xdotool` did on
X11.

Pure ctypes, no build step, no dependencies.

```python
device.start_emulating().pointer_motion(5, 0).frame().stop_emulating()
```

**The one concept:** events queue up, and **`frame()` is what sends them** as
one logical hardware event. Forget it and the motion is usually lost — no
exception, no warning, no movement. (Ending the chain with `stop_emulating()`
makes libei frame the queue for you, but it logs an error-level `Bug:` line
when it does; see [Things that will bite you](#things-that-will-bite-you).) Fill
the package, then post it.

New here? [docs/getting-started.md](https://github.com/ctrondlp/python-libei/blob/main/docs/getting-started.md) is install
through a first real pointer motion, in five minutes.

## What it's for

Driving a Wayland desktop from Python, when you need real input events rather
than a widget-tree back door:

- **GUI test automation** — click and type at an application the way a user
  does, against the real compositor.
- **Remote desktop and screen sharing** — inject the remote user's input into
  the local session.
- **Accessibility tooling** — on-screen keyboards, dwell clicking, alternative
  pointing devices.
- **Macros and scripting** — the `xdotool`-shaped jobs that stopped working
  when the desktop moved off X11.
- **Compositor and protocol work** — `libei.eis` is the server half of the
  protocol, so an EIS server (or a test double for one) can be written in
  Python too.

### What it isn't

- **Not an X11 tool.** This speaks the EI/EIS protocol to a compositor that
  implements it. On an X server there is nothing to talk to, and nothing here
  falls back to XTEST — despite the `xdotool` comparison above, it is not a
  drop-in replacement for one.
- **Keyboard input is key positions, not characters.** `keyboard_key()`
  takes Linux evdev *keycodes*, and what character one produces is the
  compositor's layout to decide. `text_utf8()` does send characters
  directly, but only against libei 1.6 with a TEXT-capable device — see
  [Keys are positions, not characters](https://github.com/ctrondlp/python-libei/blob/main/docs/recipes.md#keyboard-positions-not-characters).
- **Not a screen-reading library.** libei is input only. Pair it with the
  ScreenCast portal and PipeWire if you also need pixels.
- **Not a way around user consent.** A real session goes through the portal's
  consent dialog, by design. Input that must bypass that prompt belongs at the
  kernel layer (`/dev/uinput`) instead — a different tool and a different
  trust model.

## Which API do I need?

Four modules (`ei`, `eis`, `oeffis`, `portal`), and most callers need exactly
two of them: `oeffis` or `portal` to get permission, then `ei` to inject.

| You want to… | Use | Notes |
| --- | --- | --- |
| **Inject input** into a desktop | `libei.ei` → `Sender` | The automation case. This is what the quick start below does |
| **Consume input** from a compositor | `libei.ei` → `Receiver` | Compositor-side or input-capture code; same connection dance |
| **Get permission**, simply | `libei.oeffis` | One call, pollable fd, no dependencies. The consent dialog appears on **every** run |
| **Get permission once**, and reuse it across runs | `libei.portal` | Same handshake over D-Bus directly, with `persist_mode` / `restore_token` — the desktop can still revoke or re-prompt. Needs PyGObject |
| **Capture the user's real input** | `libei.portal` → `InputCaptureSession` | The read direction, through the InputCapture portal: once the compositor decides to, the user's pointer and keyboard are diverted to you over EIS. Exclusive while active, so hold it briefly. Only its negotiation half has been run against a real desktop — see [verification](https://github.com/ctrondlp/python-libei/blob/main/docs/developers/verification.md) |
| **Be the server**, for tests or a compositor | `libei.eis` | Drives your client code with no real compositor and no consent dialog |

Each module has `is_available()`. `ei` and `eis` share the shapes around them:
an `Error` exception, an `EventType` and `DeviceCapability` enum, and `Device`,
`Seat`, `Region`, `Keymap`, `Touch`, `Ping`, `Event` with the frozen dataclasses
its accessors return. `oeffis` and `portal` are smaller — `DeviceType`, no
`EventType` or `DeviceCapability`, `Activation` as the one frozen result a
portal wait hands back, and their own exception classes rather than an `Error`.
[docs/troubleshooting.md](https://github.com/ctrondlp/python-libei/blob/main/docs/troubleshooting.md) names every class they raise.
The package ships `py.typed`, so callers type-check against real
annotations rather than `Any`.

## What's implemented

Injection covers the input types most automation needs.

| `DeviceCapability` | What you get |
| --- | --- |
| `POINTER` | `pointer_motion()` |
| `POINTER_ABSOLUTE` | `pointer_motion_absolute()`, `device.regions` |
| `BUTTON` | `button()` |
| `KEYBOARD` | `keyboard_key()`, `device.keymap`, `KEYBOARD_MODIFIERS` events |
| `SCROLL` | `scroll_delta()`, `scroll_discrete()`, `scroll_stop()`, `scroll_cancel()` |
| `TOUCH` | `device.touch_new()` → `down()` / `motion()` / `up()` |
| `TEXT` | `text_utf8()`, `text_keysym()`, `TEXT_UTF8` / `TEXT_KEYSYM` events (libei 1.6+) |

### Recognized, but not in any released libei

| `DeviceCapability` | State |
| --- | --- |
| `GESTURES` | Exists on libei's `main` branch only. **Binding it against a shipping library silently does nothing** — no error, no device, no events |
| `STYLUS` | Same |

These are a different case from the table above, and worth stating separately
because a skimming reader could otherwise take them as supported. 1.6.0's own
`enum ei_device_capability` stops at `TEXT`, and its `enum ei_event_type`
stops at `EI_EVENT_TEXT_UTF8` — so the swipe/pinch/hold/stylus members of
`EventType` cannot arrive either. The values here match upstream `main`
exactly, so they are ready for whatever release adds them. The gesture
and stylus functions `main` adds -- 46 in libei and 51 in libeis against
1.6.0's headers, counted 2026-09-30 -- are deliberately not bound:
nothing that ships today exports them, so nothing here could be verified
against a real library, which is the bar every other binding in this package
was held to.

`EventType` otherwise mirrors libei's enum in full, and any event type can be
*identified* and released safely whether or not it has an accessor.

Beyond sending input, the wrapper also covers ping/pong round trips
(`Context.new_ping()`), touch cancellation (`Touch.cancel()`), keymap transfer
(`Device.keymap`), region mapping ids and coordinate conversion,
`Context.disconnect()`, `Context.peek_event_type()`, and
`Seat.request_device()`. On the server side, `libei.eis` mirrors all of it and
adds `Eis.set_flag()` (with the `Flag` values it takes), `Client.pid`, and
`Device.configure()` with the `ConfigureRegion` descriptions it accepts.
Underneath, the ctypes layer binds 250
of the 302 functions the three libraries export as of 1.6.0; what is left out,
and why, is in
[docs/developers/architecture.md](https://github.com/ctrondlp/python-libei/blob/main/docs/developers/architecture.md#what-is-bound-and-what-is-deliberately-not).

## Status

Beta (`0.10.0`), published on [PyPI](https://pypi.org/project/python-libei/)
since `0.1.0`, and **the API is not frozen** — expect renames before 1.0.

The injection path is exercised end to end against the real libraries by the
integration tests, and is in use as the Wayland input backend of
[pyguitest](https://github.com/ctrondlp/pyguitest), a cross-platform
GUI-automation library — its
[input guide](https://github.com/ctrondlp/pyguitest/blob/main/docs/input.md)
is where these bindings meet a full desktop API. Both portal paths can only
ever be verified by hand,
since they need a consent dialog nothing can drive automatically; both have
been, most recently `libei.portal`'s InputCapture v2 negotiation against a
real Fedora 45 / GNOME 51 session on 2026-10-04. All portal verification so
far is Linux/GNOME: on FreeBSD the injection path has the full suite green,
while the portal paths await a hand run against a desktop there.
Development is against libei
1.6.0; CI runs the suite against Ubuntu's 1.2.1, and a weekly `libei-floor`
job builds 1.0.0, 1.1.0, 1.3.901 and 1.4.0 from source and runs the suite
against each — the declared floor exercised on a real old build rather than
asserted, and the two refused releases exercised refusing.

Exactly what was run, when, and against which versions:
[docs/developers/verification.md](https://github.com/ctrondlp/python-libei/blob/main/docs/developers/verification.md).

### What the API raises

Three independent exception families, by the layer that raises them, so a
caller can catch at the granularity they need — plus one that sits before
all of them:

- **`LibraryNotFoundError`** (a `RuntimeError`, exported by `libei.ei`,
  `libei.eis` and `libei.oeffis` alike) — the native library could not be
  loaded. Importing never raises it; the first call that needs the library
  does, and every later call after that. `is_available()` asks the same
  question without raising.
- **`libei.ei.Error`** (and `libei.eis.Error`) — the native library reported
  a failure through its own return codes. One base class per module;
  subclasses are added as distinct failure modes earn them rather than up
  front.
- **`libei.oeffis.DisconnectedError`**, with `SessionClosedError` under it —
  the EIS connection is gone. `dispatch()` raises the subclass when the
  portal closed the session and the base class when the connection dropped
  or the fd could not be obtained; `eis_fd` raises the base class whenever
  no connection is up yet, so it is `dispatch()` that tells the two apart.
- **`libei.portal.PortalError`**, with `PortalVersionError`,
  `PortalTimeoutError`, `PortalDeniedError`, `PortalProtocolError` and
  `PortalSessionClosedError` under it — each a *different* thing the portal
  round trip can do, kept separate on purpose: a timeout (no answer), a
  denial (answered no), a protocol surprise (answered malformed) and a
  version mismatch are not interchangeable, and collapsing them would make a
  caller guess. These are the ones worth catching individually.

Argument mistakes that are the caller's and not the desktop's —
no capabilities, the wrong value kind — raise the stock `ValueError` /
`TypeError`, never a library exception. The hierarchy is stable in shape; as
with the rest of the API, names may still change before 1.0.

## Alternatives

| Instead of this | Why you might |
| --- | --- |
| [snegg](https://gitlab.freedesktop.org/whot/snegg) | The reference bindings, by libei's own author — closer to upstream, and first to get new API. Self-described as for "rapid prototyping" with an explicitly unstable API, and `import snegg.ei` fails outright where libei isn't installed. [`docs/vs-snegg.md`](https://github.com/ctrondlp/python-libei/blob/main/docs/vs-snegg.md) covers the differences in detail. |
| The RemoteDesktop portal's own D-Bus API directly (`NotifyPointerMotion`, `NotifyKeyboardKeycode`, …), bypassing libei/EI entirely | `libei.portal` already gets you the D-Bus session and its `persist_mode`/`restore_token` handling — reach past libei entirely only if you don't want the EI protocol at all. The catch if you do: `NotifyPointerMotionAbsolute` needs a PipeWire stream id, which only exists after a second, separate ScreenCast consent dialog. libei has no such requirement. |
| `ydotool` and other `/dev/uinput` tools | Kernel-level, so they work under any compositor and need no portal session — at the cost of a privileged daemon, and of sidestepping the consent model that EI exists to enforce. |

## Requirements

- Linux or FreeBSD with a Wayland compositor that implements libei (GNOME,
  KDE, …).
  Nothing here is kernel-specific -- it is pure ctypes over the native
  libraries, with no syscall the C library doesn't already abstract. The
  portal paths are the part likeliest to come up short off Linux, since
  they need an xdg-desktop-portal RemoteDesktop backend to talk to.
- CPython 3.10 or newer (CI covers 3.10–3.15)
- The native `libei`, `libeis` and `liboeffis` libraries, which `pip` cannot
  supply. Which package provides them on your distribution — and what to do
  when the name does not match — is in [docs/install.md](https://github.com/ctrondlp/python-libei/blob/main/docs/install.md).
- `libei.portal` only: PyGObject, via the `portal` extra, plus whatever
  GObject-introspection libraries your distribution needs for `Gio`, since
  PyPI's PyGObject wheel supplies the Python side only. Not needed for
  `libei.ei`, `libei.eis` or `libei.oeffis`.
- libei 1.0.0 or newer for the core: connecting, binding a seat, and
  sending pointer, button, keyboard, scroll and touch input all use symbols
  that have existed with a stable signature since 1.0.0, and upstream keeps
  API/ABI back-compatible within the 1.x series. The one exception is the
  **1.3.901/1.4.0** pair, whose teardown can segfault the process:
  `Sender`/`Receiver` creation refuses those two outright — and Debian 13
  (trixie) ships 1.3.901 — with the refusal, its reasoning and the override
  environment variable documented in
  [docs/troubleshooting.md](https://github.com/ctrondlp/python-libei/blob/main/docs/troubleshooting.md#runtimeerror-saying-this-libei-segfaults-on-a-teardown)
  and probed without an exception per
  [docs/install.md §3](https://github.com/ctrondlp/python-libei/blob/main/docs/install.md#3-checking-what-you-have). The version
  comes from the library's file name; where that cannot be read, nothing is
  refused and an affected libei can still crash. The suite has been run
  against 1.2.1 (Ubuntu 24.04, in CI) and 1.6.0 -- the latter on Fedora 44 and
  45 and FreeBSD 15, where the injection path passes the full suite with
  nothing skipped. Every binding's name, argument types and return type, and
  every enum value, is also checked against the upstream headers of 1.0.0,
  1.2.1, 1.4.0, 1.5.0 and 1.6.0 (`tests/test_abi.py`). 1.0.0, 1.1.0, 1.3.901
  and 1.4.0 additionally get the whole suite run against them from source by
  CI's weekly `libei-floor` job — the refused pair proving they are refused;
  1.5.0 is not in that job, and passed the full suite by hand on Fedora and
  Ubuntu desktops.

  Newer libei buys you more, per feature:

  | Needs | For |
  | --- | --- |
  | 1.1 | `Region.mapping_id`, `Device.region_at()` |
  | 1.4 | ping/pong round trips (`Context.new_ping()`), `Context.disconnect()`, touch cancellation (`Touch.cancel()`) |
  | 1.5 | `eis.Client.pid` (socket backend only) |
  | 1.6 | `Device.text_utf8()` / `text_keysym()` and TEXT events, `Seat.request_device()`, `Eis.set_flag()` |

  Nothing is resolved until it is called, so a build without one of these
  costs you only that call — it raises `LibraryNotFoundError` naming the
  missing symbol, while the rest of the package keeps working. Two
  accessors degrade instead of raising, because every supported version
  exports the symbol and only the answer changed — so there is nothing to
  resolve and nothing to report:

  - `Event.touch_up_event` reports `is_cancel=False` on libei older than
    1.4, since a library with no notion of cancellation genuinely never
    sends one.
  - `eis.Event.emulating_sequence` reads 0 on libei older than 1.6
    whatever the client sent: libeis queued the start_emulating event
    without ever copying the sequence into it, until 1.6.0 added the
    missing assignment. A 0 on an older build is indistinguishable from a
    client that really sent 0. The client-side
    `ei.Event.emulating_sequence` is unaffected.

  These versions were established by building libei 1.2.1 and diffing its
  exported symbols against every binding here, not by reading `@since`
  annotations — three of them are missing upstream, and taking their
  absence to mean 1.0 got touch cancellation wrong by four releases.

## Install

```sh
pip install python-libei
```

From a checkout instead, to track `main` or to work on the package:

```sh
git clone https://github.com/ctrondlp/python-libei.git
cd python-libei
pip install .          # or `pip install -e '.[dev]'` to develop
```

That is the half `pip` can do. The native `libei`/`libeis`/`liboeffis`
libraries it cannot supply, the `portal` extra, and how to check what actually
loaded are all in [docs/install.md](https://github.com/ctrondlp/python-libei/blob/main/docs/install.md) — see
[Requirements](#requirements) above for the version floors. Importing is safe
without any of it: those libraries are loaded on first *use*, not at import.

## Concepts

Five terms are enough to read the rest of this file:

| Term | Meaning |
| --- | --- |
| **Sender** | A client that *injects* input. This is what you want for automation. |
| **Receiver** | A client that *consumes* input. For compositor-side code. |
| **Seat** | A group of input devices, offered by the compositor. You ask it for the capabilities you need. |
| **Capability** | What kind of input you want: `POINTER`, `KEYBOARD`, `TOUCH`, `SCROLL`, `BUTTON`, … |
| **Device** | What you actually send events through, handed to you after you bind a capability. |

The flow is always the same: **connect → bind a capability on a seat → wait
for a device → send events through it.**

## Quick start

Getting an EI connection means asking the desktop portal, which shows the user
a consent dialog. After that you have a fd, and everything else is the same
regardless of how you got it.

**The dialog comes back every run** with `libei.oeffis`, which exposes no way
to persist an approval. If being prompted once per launch is unacceptable for
what you're building, use `libei.portal` instead —
[Avoiding the consent dialog on every run](https://github.com/ctrondlp/python-libei/blob/main/docs/recipes.md#avoiding-the-consent-dialog-on-every-run).

```python
import select
import time

from libei import ei, oeffis

# 1. Ask the portal for permission. The user sees a consent dialog.
# The deadline is set before the loop, not per wait: a timeout handed to
# select() afresh each pass is restarted by any event that is not the one
# being waited for, so a steady trickle of others would wait for ever.
session = oeffis.Oeffis.create(devices=oeffis.DeviceType.POINTER)
deadline = time.monotonic() + 30
while True:
    left = deadline - time.monotonic()
    if left <= 0 or not select.select([session.fd], [], [], left)[0]:
        raise TimeoutError("portal request timed out")
    if session.dispatch():
        break  # session.eis_fd is now valid

# 2. Connect as a sender.
sender = ei.Sender.create_for_fd(session.eis_fd, name="my-app")

# 3. Ask for a pointer, and wait for the compositor to hand one over.
device = None
deadline = time.monotonic() + 30
while device is None:
    left = deadline - time.monotonic()
    if left <= 0 or not select.select([sender.fd], [], [], left)[0]:
        raise TimeoutError("the compositor offered no pointer")
    sender.dispatch()  # events stays empty until dispatch() reads the socket
    for event in sender.events:
        if event.event_type is ei.EventType.SEAT_ADDED:
            event.seat.bind((ei.DeviceCapability.POINTER,))
        elif event.event_type is ei.EventType.DEVICE_RESUMED:
            device = event.device
        elif event.event_type is ei.EventType.DISCONNECT:
            raise ConnectionError("the compositor closed the connection")

# 4. Send input.
device.start_emulating().pointer_motion(5, 0).frame().stop_emulating()
```

Wait for `DEVICE_RESUMED`, not `DEVICE_ADDED` — a device arrives paused, and
libei calls sending events before it resumes "a client bug".

This loop takes the first device to resume, which is fine here because only
`POINTER` was bound. Bind more than one capability and a seat may resume
several devices — see
[Picking the right device](https://github.com/ctrondlp/python-libei/blob/main/docs/recipes.md#picking-the-right-device-when-several-resume)
before reusing this pattern.

## Sending input

Every burst of input is wrapped in `start_emulating()` … `frame()` …
`stop_emulating()`. `frame()` is what actually commits the queued events as one
logical hardware event; without it nothing is delivered. Each method returns
the device, so they chain.

The quick start bound only `POINTER`, which covers the first example here. The
others need `BUTTON`, `KEYBOARD` or `SCROLL` in the seat's `bind()`, and the
keyboard one also needs `DeviceType.KEYBOARD` in the portal's `devices=`.

```python
# Move the pointer 10px right, 5px down
device.start_emulating().pointer_motion(10, 5).frame().stop_emulating()

# Left click (BTN_LEFT; codes are Linux input codes, from
# <linux/input-event-codes.h>)
BTN_LEFT = 0x110
device.start_emulating()
device.button(BTN_LEFT, True).frame()
device.button(BTN_LEFT, False).frame()
device.stop_emulating()

# Press the A key (KEY_A -- a key *position*, not the character "a")
KEY_A = 30
device.start_emulating()
device.keyboard_key(KEY_A, True).frame()
device.keyboard_key(KEY_A, False).frame()
device.stop_emulating()

# Scroll: smooth (logical pixels) or discrete (one detent is 120)
device.start_emulating().scroll_delta(0, 20).frame().stop_emulating()
device.start_emulating().scroll_discrete(0, 120).frame().stop_emulating()
```

Keyboards need care, because a keycode is a key *position* and the character
it produces is the layout's business — `KEY_A = 30` types something else under
AZERTY. Absolute positioning needs the `POINTER_ABSOLUTE` capability and
coordinates inside one of `device.regions`, and binding it alongside `POINTER`
is what produces two devices where order cannot be trusted. Touch has its own
short-lived object rather than going through the device.

All four, with working code:
[docs/recipes.md](https://github.com/ctrondlp/python-libei/blob/main/docs/recipes.md#pointer-buttons-and-scrolling).

## Things that will bite you

- **`dispatch()` before `events`.** `events` drains only what is already
  queued; it yields nothing until `dispatch()` has read from the socket.
- **Don't keep an event past its loop iteration.** Each event is released as
  soon as the loop moves on, and using it afterwards raises `RuntimeError`.
  Objects you pull *off* an event (`event.device`, `event.seat`) are safe to
  keep — copy out `event.pointer_event` and friends rather than the event.
- **`frame()` or the input is lost.** Events queue up until a `frame()` commits
  them, and queued events that are never framed are dropped without an
  exception or a log line. The one exception is a chain that ends in
  `stop_emulating()`: libei frames what is queued, delivers it, and logs
  `Bug: ei_device_stop_emulating: missing call to ei_device_frame()` at error
  level. Measured against libei 1.2.1 and 1.6.0; don't rely on it.
- **`bind()` needs at least one capability.** Binding an empty set sends
  nothing, so the device you are waiting for never arrives; this raises
  `ValueError` rather than hanging.
- **Capabilities are per-seat.** A seat only offers some; check
  `seat.capabilities` before binding.
- **One seat can resume several devices.** Bind both `POINTER` and
  `POINTER_ABSOLUTE` and GNOME gives you two, relative first. Taking
  whichever resumes first is a coin flip — select on `device.capabilities`
  instead. Sending an event the device lacks the capability for is dropped with
  no exception — libei only logs an error-level `Bug: ... device is not a
  keyboard` line — which makes this look like the injection simply not working.
- **Read the accessor that matches the event type.** `event.key_event` on a
  `POINTER_MOTION` event raises `TypeError` naming both types. libei itself
  would have returned `KeyEvent(key=0, is_press=False)` — a real-looking
  value — and raised nothing, only logging a `Bug:` line at error level, so
  branch on `event_type` first. `TOUCH_UP` has its own `touch_up_event`, since it
  carries no coordinates.
- **`GESTURES` and `STYLUS` are not in any released libei.** They match
  upstream `main` and are here ready for it, but 1.6.0's capability enum
  stops at `TEXT`. Binding them against a shipping library silently does
  nothing — no error, no device, no events.

Nearly all of these fail without raising — some only log an error-level `Bug:`
line, some not even that — which is why
[docs/troubleshooting.md](https://github.com/ctrondlp/python-libei/blob/main/docs/troubleshooting.md) is a checklist rather than
a list of error messages. Start there when nothing happens.

## Documentation

- [docs/getting-started.md](https://github.com/ctrondlp/python-libei/blob/main/docs/getting-started.md) — install through a first
  pointer motion, in five minutes
- [docs/recipes.md](https://github.com/ctrondlp/python-libei/blob/main/docs/recipes.md) — keyboards, touch, absolute positioning,
  consent persistence, receiver mode, running your own EIS server, logging
- [docs/troubleshooting.md](https://github.com/ctrondlp/python-libei/blob/main/docs/troubleshooting.md) — the "when nothing
  happens" checklist
- [docs/vs-snegg.md](https://github.com/ctrondlp/python-libei/blob/main/docs/vs-snegg.md) — how this differs from the reference
  bindings, and two signature issues found by cross-checking the C source
- [docs/developers/architecture.md](https://github.com/ctrondlp/python-libei/blob/main/docs/developers/architecture.md) and
  [docs/developers/verification.md](https://github.com/ctrondlp/python-libei/blob/main/docs/developers/verification.md) — the
  four-layer architecture, and what has actually been verified against which
  libei versions
- [CONTRIBUTING.md](https://github.com/ctrondlp/python-libei/blob/main/CONTRIBUTING.md) — setup, checks, testing against an old
  libei, releasing

## License

MIT.
