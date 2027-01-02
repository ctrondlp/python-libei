# Troubleshooting

Nearly every failure here is silent. libei's design is to drop what it cannot
deliver rather than raise, so "nothing happened" is the symptom for a dozen
different causes — which is why this page is a checklist rather than a list of
error messages.

## When nothing happens: the checklist

Work down it in order. The first three account for most cases.

1. **Did you call `frame()`?** Events queue until a frame commits them.
   Without one they are never sent, with no exception and no warning — unless
   you then called `stop_emulating()`, when libei frames them itself and logs
   `Bug: ei_device_stop_emulating: missing call to ei_device_frame()` at error
   level. If you see that line, add the `frame()`.

2. **Did you wait for `DEVICE_RESUMED`, not `DEVICE_ADDED`?** A device arrives
   paused. libei calls sending events before it resumes "a client bug", and
   handles it by discarding them.

3. **Did you call `dispatch()` before reading `events`?** `events` drains only
   what is already queued; it yields nothing until `dispatch()` has read from
   the socket. A loop that reads `events` without dispatching spins forever on
   an empty list.

4. **Does the device actually have the capability you are using?** Sending an
   event a device lacks the capability for is *silently ignored*. This is the
   one that looks most like a broken library. Check
   `device.capabilities`.

5. **Did you take the wrong device?** A seat can resume several. On GNOME,
   binding both `POINTER` and `POINTER_ABSOLUTE` gives you two devices,
   relative first — so "first resumed wins" hands you the relative one, and
   `pointer_motion_absolute()` on it does nothing at all. Select on
   `device.capabilities` instead;
   [recipes.md](recipes.md#picking-the-right-device-when-several-resume) has
   the loop.

6. **Does the seat offer the capability you bound?** Capabilities are
   per-seat, and a seat only offers some. Check `seat.capabilities` before
   binding. If the loop hangs waiting for a device, this is usually why.

7. **Did you bind an empty set?** Binding no capabilities sends nothing, so
   the device you are waiting for never arrives. This one *does* raise —
   `ValueError` — rather than hanging.

8. **Are you binding `GESTURES` or `STYLUS`?** They are in no released libei.
   The values here match upstream `main` and are ready for whatever release
   adds them, but 1.6.0's capability enum stops at `TEXT`. Binding them
   against a shipping library silently does nothing — no error, no device, no
   events.

9. **Is your libei new enough for the call?** Nothing is resolved until it is
   called, so a build without a symbol costs you only that call: it raises
   `LibraryNotFoundError` naming the missing symbol. `Region.mapping_id` needs
   1.1, ping/pong and touch cancellation 1.4, `eis.Client.pid` 1.5, and
   `text_utf8()`/`request_device()`/`set_flag()` 1.6.

10. **Turn on logging and look.** This is how you see libei's own complaints,
    which are otherwise invisible:

    ```python
    import logging
    logging.basicConfig(level=logging.DEBUG)
    logging.getLogger("libei").setLevel(logging.DEBUG)
    ```

    `WARNING` gets you just the complaints (`device is not an absolute
    pointer` among them); `DEBUG` is a full protocol trace, a few hundred
    lines for one connect and one motion, and it is the right tool when a
    negotiation stalls rather than fails.

## When it does raise: which name you are catching

Everything above is about calls that fail without saying anything. This is the
other half — the names to put in an `except` clause. None of them is exported
from the package root (`libei/__init__.py` exports only `__version__`), so
import each from the module that raises it.

| Module | Class | Raised for |
| --- | --- | --- |
| `libei.ei` | `Error` | A native call failed: a constructor returned NULL, or `set_fd()`/`set_socket()` returned a negative errno. Carries `.message` and `.errno`, the latter `None` for a bare NULL |
| `libei.eis` | `Error` | The same, on the server side. A separate class, not a subclass of the above |
| `libei.oeffis` | `DisconnectedError` | The portal session ended under the caller — an error, or the request being denied. `.message` holds libei's own wording, and is `None` where it had none |
| `libei.oeffis` | `SessionClosedError` | The portal closed the session deliberately. A `DisconnectedError` subclass, with the message fixed at `Session closed` |
| `libei.portal` | `PortalVersionError` | A portal is too old for what was asked of it. Two cases today: the RemoteDesktop portal below v2 has no `ConnectToEIS`, so `RemoteDesktopSession.negotiate()` refuses it outright; and the InputCapture portal below v2 still negotiates (through its v1 `CreateSession`) but has no `Start`, so `InputCaptureSession.negotiate()` raises this for `persist_mode`/`restore_token` against one rather than silently dropping them |
| `libei.portal` | `PortalTimeoutError` | A step was accepted and never answered. Carries `.step` and `.timeout` |
| `libei.portal` | `PortalDeniedError` | A portal request came back non-zero — an explicit decline, or any other code the spec does not distinguish from one. Any Request-shaped step of either portal can raise it, the consent-dialog steps and the quiet post-negotiation calls (`GetZones`, `SetPointerBarriers`) alike; `.step` names which. Carries `.step` and `.message` |
| `libei.portal` | `PortalSessionClosedError` | The session has ended — from the compositor's side (a restart, the portal dying, capture revoked from a settings panel), or through your own `close()`. Raised by the wait it interrupts, or by the next one if none was outstanding. Carries `.step` |
| `libei.portal` | `PortalProtocolError` | What the portal sent back does not match the spec. Either a signal's payload — the `(session_handle, options)` shape, or a value inside it (`activation_id`, `cursor_position`, `barrier_id`) — or a method's reply, in its shape or in a value such as `restore_token` — or `ConnectToEIS`'s fd reply: no fd list attached to it at all, an fd index outside the list it did attach, or the dup of that fd failing because the process is out of descriptors. Carries `.step`, `.payload` (the fd index, for the fd-reply cases), and `.detail` (`None` for a signal-shape fault, a phrase naming the field or the fd fault otherwise) |
| `libei.portal` | `PortalError` | Raised in its own right as well as being the family's base: PyGObject not installed, the session bus unreachable, a D-Bus call failing outright, or the EIS fd asked for after `close()` |
| `libei.ei`, `libei.eis`, `libei.oeffis` | `LibraryNotFoundError` | The native library is missing or too old to export the function being called. A `RuntimeError`, and raised at the first *call* — see below |

Which of those to catch depends on the families, because they do not nest under
a single base:

- **`except PortalError`** covers `PortalVersionError`, `PortalTimeoutError`,
  `PortalDeniedError`, `PortalSessionClosedError` and `PortalProtocolError`.
  `PortalTimeoutError` is the one to think about before treating it as a
  failure: by far the most common cause is a consent dialog a user has not
  answered yet. The unanswered request is withdrawn, dialog included, so an
  answer given later goes nowhere: allow more time with `timeout=`, or
  negotiate again to ask again. A `wait_for_activation()` that times out ends
  only that wait — the session is still good, and you can wait again.
- **`except DisconnectedError`** covers `SessionClosedError` too. That one is
  not an error in libei's view — the session ended normally — which is why it
  has its own class rather than reusing its base.
- **`ei.Error` and `eis.Error` have no common ancestor**, so "catch anything
  libei raises" is a tuple, not one name:

  ```python
  from libei.ei import Error, LibraryNotFoundError
  from libei.oeffis import DisconnectedError
  from libei.portal import PortalError

  try:
      ...
  except (Error, PortalError, DisconnectedError, LibraryNotFoundError):
      ...
  ```

  A receiver, or a process implementing both sides, wants `libei.eis.Error` in
  that tuple as well.

## `LibraryNotFoundError`

The native library is not installed, or is too old to export a function this
package binds. Check with `ei.is_available()`, or `oeffis.is_available()` for
a missing liboeffis; the package name for your distribution, and what to do
when it does not match, is in [install.md](install.md).

Because loading is lazy, this is raised at the first *call*, not at import —
so an application can import this package, discover the libraries are absent,
and fall back to something else without ever handling an ImportError.

## `RuntimeError` saying this libei segfaults on a teardown

Creating a `Sender` or `Receiver` raises it on libei **1.3.901** and **1.4.0**,
the two releases where `ei_disconnect()` dereferences a connection that does
not exist yet: any context torn down before the server's handshake arrives
takes the process down with it, and libei reaches that code from inside its own
`ei_dispatch()` too, when the connection drops first. Debian trixie ships
1.3.901. Refusing the context is the only honest answer — a crash is not
something a caller can catch.

What to do, in order of preference: install libei **1.5.0 or newer** (upstream's
fix, and what every other distribution this has been run on carries), or fall
back to another input path for the duration. If your server always completes
the handshake and never goes away mid-connect, set
`PYTHON_LIBEI_ALLOW_PRE_HANDSHAKE_CRASH=1` to use it anyway; the warning that
prints then is the whole of the safety net.

To decide this without provoking the exception — a harness picking an input
backend, rather than a program that just wants a context — call
`ei.unusable_reason()`, which returns that same sentence or `None`;
`ei.installed_version()` gives the version it read. Both are described in
[install.md](install.md#3-checking-what-you-have).

The version comes from the library's file name, so where that cannot be read
(`installed_version()` is `None`) nothing is refused, and an affected libei
can still crash. Ask your package manager for the version in that case.

The measurement and the upstream reasoning are in
[developers/verification.md](developers/verification.md#libei-13901-and-140-crash-on-a-teardown-before-the-handshake).

## The portal dialog appears, I approve it, and nothing happens

Earlier testing on GNOME 44 saw the round trip hang indefinitely even after
clicking through the dialog, and it went unroot-caused for a while.

Revisited 2026-08-25 on GNOME 50.4 with a `busctl monitor` trace on the real
portal: `CreateSession → SelectDevices → Start → ConnectToEIS` completed
cleanly in a few seconds, 3/3 consecutive attempts, with `Start()`'s
`Response` signal arriving only after a multi-second gap consistent with a
real dialog being answered. The code was correctly waiting the whole time —
`dispatch()` returning `False` just means no `Response` has arrived yet.

The likely explanation for the earlier hangs: `RemoteDesktop.Start()` can
involve more than one prompt (an access-request dialog, then a device-sharing
confirmation), and dismissing or missing one leaves `Start()` never returning
— indistinguishable from a hang on the caller's side. Not independently
confirmed by watching the dialogs themselves, only inferred from this trace
plus which step it stalled at previously. **If you hit this, check whether a
second prompt is waiting before assuming it is this library.**

`libei.eis` remains the right fallback for anything that does not need the
portal at all, tests especially.

## The consent dialog appears on every single run

Expected with `libei.oeffis`, which cannot do otherwise. Use `libei.portal`
with `persist_mode` and a saved `restore_token` —
[recipes.md](recipes.md#avoiding-the-consent-dialog-on-every-run).

## `TypeError` reading an event accessor

You read the accessor for a different event type than the one you have —
`event.key_event` on a `POINTER_MOTION` event, say. The message names both
types.

This is deliberate. libei itself would have returned `KeyEvent(key=0,
is_press=False)` — a real-looking value — while logging a `Bug:` line the
caller never sees. Branch on `event_type` first. Note `TOUCH_UP` has its own
`touch_up_event`, since it carries no coordinates.

## `RuntimeError` using an event

You kept an event past its loop iteration. Each one is released as soon as the
loop moves on. Objects pulled *off* an event (`event.device`, `event.seat`)
are safe to keep, and they keep their connection open until you drop them or
call `release()` on the context. Copy out `event.pointer_event` and friends
rather than the event itself.

## The typed characters are wrong

`keyboard_key()` takes a key *position*, not a character. `KEY_A = 30` is "the
key where A sits on US QWERTY", and under another layout the compositor turns
that into something else — this package does no keysym mapping.

Either resolve characters through the keymap the compositor handed you, or use
`text_utf8()` on libei 1.6, which hands the compositor characters and lets it
work out the keys. Both routes are in
[recipes.md](recipes.md#keyboard-positions-not-characters).

## A long-running process accumulates portal sessions

The portal session lives in xdg-desktop-portal and outlives the Python object
unless `Session.Close()` is called. `Gio.bus_get_sync()` hands back GLib's
*shared* connection, so dropping the session tears nothing down.

Use `libei.portal.RemoteDesktopSession.negotiate()` as a context manager, or
call `session.close()` yourself.
