"""Negotiate an EIS connection by driving a portal directly over D-Bus.

Not through :mod:`libei.oeffis` -- see that module instead for the simpler,
liboeffis-backed path.

Two portals, two directions. :class:`RemoteDesktopSession` negotiates
``org.freedesktop.portal.RemoteDesktop`` to *inject* input; below it,
:class:`InputCaptureSession` negotiates the separate
``org.freedesktop.portal.InputCapture`` to *receive* real input from the
user's own devices instead -- see its own class docstring, including why
it has never been run against a real portal. Everything in this module
docstring up to :class:`InputCaptureSession`'s own section is about
``RemoteDesktopSession`` specifically.

:mod:`libei.oeffis` wraps liboeffis, whose C API
(``oeffis_create_session()``) takes only a device-type bitmask -- it exposes
neither ``persist_mode`` nor the ``restore_token`` a caller needs to avoid
re-prompting the user on every run. Upstream's own documentation is explicit
about why: liboeffis is "intentionally kept simple, any more complex needs
should be handled by an application talking to DBus directly"
(https://libinput.pages.freedesktop.org/libei/api/group__liboeffis.html).
This module is that: the ``CreateSession`` -> ``SelectDevices`` -> ``Start``
-> ``ConnectToEIS`` sequence driven directly, with ``persist_mode`` and
``restore_token`` exposed as real parameters::

    with RemoteDesktopSession.negotiate(
        devices=DeviceType.POINTER | DeviceType.KEYBOARD,
        persist_mode=PersistMode.UNTIL_REVOKED,
        restore_token=saved_token,  # None on the first run
    ) as session:
        save_somewhere(session.restore_token)  # for next time
        sender = ei.Sender.create_for_fd(session.eis_fd, name="my-app")
        ...  # inject input for as long as the session is needed

Three things worth knowing before building on this:

* **Blocking, not event-driven.** Unlike :class:`libei.oeffis.Oeffis`
  (poll ``fd``, call ``dispatch()`` until it returns ``True``),
  :meth:`RemoteDesktopSession.negotiate` runs its own nested
  ``GLib.MainLoop`` per D-Bus round trip and returns only once the whole
  sequence has resolved, or raises. liboeffis is itself event-driven, which
  is why ``Oeffis`` is; a caller driving GDBus directly already has
  ``GLib.MainLoop`` available to it, and there is no equivalent requirement
  here to expose an async surface -- so this doesn't. Each round trip is
  bounded by ``timeout`` (:class:`PortalTimeoutError` when it expires),
  since a blocking call with no escape hatch is the one thing ``Oeffis``'s
  pollable fd would otherwise buy you.
* **Close it when done.** The portal session outlives this object unless
  ``Session.Close()`` is called, and the EIS fd is owned by whoever
  received it. :meth:`RemoteDesktopSession.close` (and the context-manager
  form above) does both; see that method for what it does and does not
  clean up.
* **Least automatically verified path in this package**, same caveat
  :mod:`libei.oeffis` carries: nothing in CI can click through a real
  consent dialog, so ``tests/test_portal.py`` exercises the
  request/response orchestration against a fake D-Bus connection only.

  Verified by hand 2026-09-01 against a real GNOME Wayland session
  (xdg-desktop-portal, ``RemoteDesktop`` v2), end to end: a first run
  raised the consent dialog and was approved with "Remember" checked
  (5.4s), and a second run replaying the ``restore_token`` was granted
  with no dialog at all (0.2s) -- which is the whole point of
  ``persist_mode``, and is also what proves the first run was a genuine
  first-time authorisation rather than a pre-existing grant. Three devices
  resumed on the returned fd: relative pointer, keyboard, then absolute
  pointer -- in that order, which is exactly the device race ``ei``-side
  callers have to handle. ``Session.Close()`` was exercised too. No input
  was injected: emulation is ``libei.ei``'s job and is not what this
  module does.
"""

from __future__ import annotations

import contextlib
import enum
import logging
import os
import time
import uuid
from typing import Any, NamedTuple

from .oeffis import DeviceType

logger = logging.getLogger("libei.portal")

__all__ = [
    "DeviceType",
    "PersistMode",
    "PortalError",
    "PortalVersionError",
    "PortalDeniedError",
    "PortalTimeoutError",
    "PortalSessionClosedError",
    "PortalProtocolError",
    "RemoteDesktopSession",
    "Activation",
    "InputCaptureSession",
    "is_available",
]

_BUS_NAME = "org.freedesktop.portal.Desktop"
_OBJECT_PATH = "/org/freedesktop/portal/desktop"
_REMOTE_DESKTOP = "org.freedesktop.portal.RemoteDesktop"
_INPUT_CAPTURE = "org.freedesktop.portal.InputCapture"
_REQUEST_INTERFACE = "org.freedesktop.portal.Request"
_SESSION_INTERFACE = "org.freedesktop.portal.Session"

_MIN_REMOTE_DESKTOP_VERSION = 2  # ConnectToEIS needs v2+
_MIN_INPUT_CAPTURE_VERSION = 2  # CreateSession2 is a v2-only method

_DEFAULT_TIMEOUT = 60.0
"""Seconds to wait for one portal round trip. Generous, because a user has
to see and answer the consent dialog `Start` raises -- but bounded, because
the alternative is a caller wedged forever if the portal dies after
accepting the call and before sending its `Response`."""

_GIO_DEFAULT_TIMEOUT_MSEC = 25_000
"""What GDBus's ``-1`` reply timeout actually is.

``call_sync(..., -1, ...)`` does not mean "wait forever" -- that is
``G_MAXINT`` -- it means GIO's own default, which is 25 seconds. Only used
to report the right number when a call left on that default runs out of
time; see `_call_sync`."""

_G_IO_ERROR_DOMAIN = "g-io-error-quark"
"""The GLib error domain GDBus reports its own reply timeout in.

Not one of the ``org.freedesktop.DBus.Error.*`` codes, as one might expect:
a ``call_sync()`` whose reply never arrives raises ``G_IO_ERROR_TIMED_OUT``
in this domain with the message "Timeout was reached" (checked against a
service that accepts a call and then deliberately never answers). See
`_is_reply_timeout`."""

_ALL_DEVICE_TYPES = DeviceType.KEYBOARD | DeviceType.POINTER | DeviceType.TOUCHSCREEN
"""Every bit the RemoteDesktop `types` bitmask defines.

`DeviceType.ALL_DEVICES` is liboeffis's own sentinel and is literally 0,
which the portal reads as *no* device types rather than all of them -- a
session that negotiates fine and then never resumes a single device. The
sentinel is translated to this before it reaches `SelectDevices`."""


class PersistMode(enum.IntEnum):
    """``SelectDevices``'s ``persist_mode`` option, per the RemoteDesktop XML."""

    NONE = 0
    WHILE_RUNNING = 1
    UNTIL_REVOKED = 2


class PortalError(Exception):
    """Base class for this module's failures."""


class PortalVersionError(PortalError):
    """The compositor's RemoteDesktop portal is too old for ConnectToEIS."""


class PortalTimeoutError(PortalError):
    """A portal request did not answer within the timeout.

    Distinct from a decline: the portal accepted the call and then never
    sent its ``Response`` signal. Most often the consent dialog is simply
    still waiting for a user, so raise the timeout rather than treating
    this as a failure if that is expected.
    """

    def __init__(self, step: str, timeout: float) -> None:
        """Name which step timed out and after how long."""
        super().__init__(f"{step} did not answer within {timeout:g}s")
        self.step = step
        self.timeout = timeout


class PortalDeniedError(PortalError):
    """``CreateSession``, ``SelectDevices`` or ``Start`` was not approved.

    Covers both an explicit user decline and any other non-zero portal
    response code -- the portal spec does not guarantee a code means
    "the user said no" versus some other failure, so this does not either.
    """

    def __init__(self, step: str, message: str | None = None) -> None:
        """Name which step was refused and, where the portal gave one, why."""
        super().__init__(message or f"{step} was not approved")
        self.step = step
        self.message = message


class PortalProtocolError(PortalError):
    """A portal signal arrived with a payload that does not match the spec.

    Every signal :func:`_wait_for_signal` waits on is specified as
    ``(o session_handle, a{sv} options)``, and two kinds of mismatch used
    to fail in two different, equally unhelpful ways. The *shape* being
    wrong -- an empty tuple, a non-string handle, a wrong-length tuple, a
    non-dict options -- either raised ``IndexError`` *inside* the GLib
    signal callback, where PyGI prints the traceback to stderr and
    swallows it so the wait hung invisibly (unboundedly, with
    ``timeout=None``), or slipped through to the caller and crashed it with
    ``ValueError``/``AttributeError``. A *value* inside a correctly-shaped
    options being wrong -- an ``activation_id`` that is not an integer, a
    ``cursor_position`` that is not two numbers -- crashed the caller later
    still, doing arithmetic on it. Both now end the wait with this error.

    ``detail`` distinguishes the two: ``None`` for a shape fault (the
    default message names the expected shape), a phrase for a value fault
    (naming the field). ``payload`` is whatever best shows the fault -- the
    whole signal tuple for a shape fault, the options dict for a value one.

    :func:`_request` raises it the same way for a ``Request``'s
    ``Response`` reply that does not match its own ``(u response, a{sv}
    results)`` shape, and :meth:`InputCaptureSession.zones` for a result
    value that is not the type the spec gives it -- always with a
    ``detail`` phrase, since the default shape message above is specific
    to the session signals. ``step`` is then the method name, matching the
    sibling errors raised from the same call.

    :func:`_call_for_fd` -- both portals' ``ConnectToEIS``, whose reply is
    an *index* into a separate out fd list -- raises it for
    the three ways that pair can disagree: no fd list attached at all
    (the out list is nullable), an index outside the list, and the dup
    ``g_unix_fd_list_get()`` does failing on fd exhaustion. ``payload`` is
    the index in each case. Those used to reach the caller as an
    ``AttributeError``, a silent ``-1`` fd, and a raw ``GLib.Error``
    respectively -- none of them catchable as a ``PortalError``.
    """

    def __init__(self, step: str, payload: object, detail: str | None = None) -> None:
        """Name the signal, what arrived, and -- for a value fault -- which."""
        reason = detail or (
            "the portal spec gives it the shape (session_handle, options dict)"
        )
        super().__init__(
            f"{step} arrived with a malformed payload: {reason}, got {payload!r}"
        )
        # `step` mirrors the attribute every sibling portal error raised
        # from the same `_wait_for_signal` call site carries
        # (PortalTimeoutError, PortalSessionClosedError), so a caller that
        # catches PortalError and reads `.step` works across all of them.
        self.step = step
        self.payload = payload
        self.detail = detail


class PortalSessionClosedError(PortalError):
    """The portal session ended while something was still waiting on it.

    The ``org.freedesktop.portal.Session`` interface emits ``Closed`` when
    the compositor or the portal ends a session from its side -- a
    compositor restart, the portal process dying, a session revoked from a
    settings panel. Distinct from :class:`PortalTimeoutError` (the session
    is fine, the signal just has not come) and from
    :class:`PortalDeniedError` (a request was answered, negatively): here
    there is no session left to answer anything, so the wait that raised
    this can never be satisfied by waiting longer.
    """

    def __init__(self, step: str) -> None:
        """Name what was being waited for when the session went away."""
        super().__init__(
            f"the portal session was closed while waiting for {step}; "
            "the compositor or portal ended it from its side"
        )
        self.step = step


def _gio() -> tuple[Any, Any] | None:
    """Import Gio and GLib, or return None.

    Deferred so importing this module never requires PyGObject -- the same
    "zero hard dependencies, probed at runtime" rule the rest of this
    package follows. See is_available().
    """
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
    except Exception:  # noqa: BLE001 - any failure here means "not installed"
        return None
    return Gio, GLib


def is_available() -> bool:
    """Whether PyGObject (Gio) can be imported on this system.

    Does not check for a running session bus or a portal implementation --
    only whether the Python side this module needs is installed. A missing
    session bus or portal surfaces as a `PortalError` from `negotiate()`.
    """
    return _gio() is not None


def _glib_error(GLib: Any) -> Any:
    """``GLib.Error``, or a tuple that catches nothing where it is absent.

    Every GDBus failure -- no session bus, no portal implementation behind
    the name, a method that returns a D-Bus error -- arrives as this one
    exception type. It is looked up rather than imported so that a test
    double standing in for ``GLib`` need not define it: `except ()` catches
    nothing, which is the right behaviour when there is no real GLib whose
    errors could be raised in the first place.
    """
    return getattr(GLib, "Error", ())


def _is_reply_timeout(Gio: Any, exc: Exception) -> bool:
    """Whether a GDBus failure is its own reply timeout expiring.

    Worth telling apart from every other ``GLib.Error``, because it means
    exactly what the nested loop's own timeout means -- nobody answered in
    the time allowed -- and so should raise the `PortalTimeoutError` a
    caller is documented to catch for that, not a generic `PortalError`.

    Defensive throughout: a test double standing in for ``Gio`` need not
    define ``IOErrorEnum``, and one standing in for ``GLib.Error`` need not
    carry a domain or a code. An attribute that isn't there just means
    "not a timeout", which is the safe answer -- the failure still reaches
    the caller, only as the more general error.
    """
    timed_out = getattr(getattr(Gio, "IOErrorEnum", None), "TIMED_OUT", None)
    if timed_out is None:
        return False
    return (
        getattr(exc, "domain", None) == _G_IO_ERROR_DOMAIN
        and getattr(exc, "code", None) == timed_out
    )


def _msec_until(deadline: float) -> int:
    """Milliseconds left before ``deadline``, never negative.

    Both legs of a round trip -- the call that returns the request handle,
    then the wait for its ``Response`` signal -- draw down the same
    deadline, so ``timeout`` bounds the round trip rather than each half of
    it separately, which would let a slow first leg quietly double the wait
    a caller asked for. Zero is a legitimate answer: GLib fires a 0ms
    timeout on the next main-loop iteration, which is the right thing for a
    deadline that has already passed.
    """
    return max(0, int((deadline - time.monotonic()) * 1000))


def _call_sync(
    connection: Any,
    Gio: Any,
    GLib: Any,
    busname: str,
    object_path: str,
    interface: str,
    method: str,
    parameters: Any,
    reply_type: Any,
    timeout_msec: int = -1,
) -> Any:
    """``call_sync``, with GDBus failures translated to `PortalError`.

    Without this a `GLib.Error` propagates raw, so the no-session-bus and
    no-portal-backend cases -- exactly the ones `is_available()` documents
    as surfacing here, since it deliberately checks neither -- escape a
    caller's `except PortalError`.

    ``timeout_msec`` is GDBus's own reply timeout, and defaults to its
    ``-1`` -- GIO's 25 seconds (see `_GIO_DEFAULT_TIMEOUT_MSEC`), which is
    what `RemoteDesktopSession.close` leaves it at, having no caller-facing
    timeout to honour. Anything reached from `negotiate` passes the
    caller's own ``timeout`` instead, so that the bound on a round trip is
    the documented one rather than a number this module never chose.
    """
    try:
        return connection.call_sync(
            busname,
            object_path,
            interface,
            method,
            parameters,
            reply_type,
            Gio.DBusCallFlags.NONE,
            timeout_msec,
            None,
        )
    except _glib_error(GLib) as exc:
        if _is_reply_timeout(Gio, exc):
            expired = timeout_msec if timeout_msec >= 0 else _GIO_DEFAULT_TIMEOUT_MSEC
            raise PortalTimeoutError(method, expired / 1000) from exc
        raise PortalError(f"{method} failed on the D-Bus: {exc}") from exc


def _close_session(
    connection: Any,
    Gio: Any,
    GLib: Any,
    busname: str,
    session_handle: str,
) -> None:
    """Call ``Session.Close()``, logging rather than raising on failure.

    Shared by `RemoteDesktopSession.close` and `negotiate`'s failure path,
    which need the same thing of it: the session may already be gone (the
    portal restarted, the user revoked the grant), and neither a caller
    tidying up nor an exception already unwinding is helped by a second
    failure thrown over the top of the first.
    """
    try:
        _call_sync(
            connection,
            Gio,
            GLib,
            busname,
            session_handle,
            _SESSION_INTERFACE,
            "Close",
            None,
            None,
        )
    except PortalError as exc:
        logger.debug("closing the portal session failed: %s", exc)


def _returned_handle(reply: Any) -> str | None:
    """The request object path a Request-returning call replied with.

    Every such portal method answers ``(o)``, but this stays defensive and
    returns ``None`` on anything else: the value is only ever used as a
    *second* path to listen on alongside the one derived from our own
    handle_token, so a reply shaped unexpectedly is a reason to fall back to
    that derived path, never to fail the negotiation outright.
    """
    try:
        unpacked = reply.unpack()
    except Exception:  # noqa: BLE001 - fall back to the derived path, never fail
        return None
    if isinstance(unpacked, tuple) and len(unpacked) == 1:
        handle = unpacked[0]
        if isinstance(handle, str):
            return handle
    return None


def _request(
    connection: Any,
    Gio: Any,
    GLib: Any,
    busname: str,
    interface: str,
    method: str,
    signature: str,
    leading_args: tuple[Any, ...],
    options: dict[str, Any],
    timeout: float,
    trailing_args: tuple[Any, ...] = (),
) -> tuple[int, Any]:
    """Call a Request-returning portal method, racelessly.

    Subscribing to the ``Response`` signal only *after* the call that
    returns its request handle is a real race, not a hypothetical one: a
    fast, non-interactive response (no consent dialog involved, e.g.
    ``SelectDevices``) can arrive and be delivered before the subscription
    is registered, hanging forever on a signal that already came and went.
    Reproduced live (intermittent hangs at both ``SelectDevices`` and
    ``SelectSources`` in the code this was ported from). Fixed by choosing
    the ``handle_token`` ourselves, computing the resulting request object
    path up front, and subscribing to that exact path *before* making the
    call at all -- the pattern xdg-desktop-portal's own documentation
    describes.

    Raises :class:`PortalTimeoutError` if the whole round trip -- the call
    that returns the request handle, then the ``Response`` that answers it
    -- exceeds ``timeout``. The nested loop is otherwise unbounded, and a
    portal that dies after accepting the call sends no ``Response`` and no
    error, leaving the caller wedged with nothing to poll and no way out.
    Both legs share one deadline (see `_msec_until`), since a caller asking
    for 60 seconds means the answer arrives inside 60 seconds, not inside
    however many 60-second waits the sequence happens to be built from.

    A ``Response`` whose payload does not match the spec's ``(u response,
    a{sv} results)`` shape raises :class:`PortalProtocolError` rather than
    being unpacked on faith -- the same hardening `_wait_for_signal`
    applies to the signals it waits on, and for the same two reasons: a
    wrong-arity payload used to raise inside the GLib callback, where PyGI
    swallows it, degrading the step to a full-timeout
    :class:`PortalTimeoutError`; a non-dict ``results`` instead slipped
    through to the caller, whose ``.get()`` crashed with a raw
    ``AttributeError`` past ``except PortalError``. The guarantee callers
    rely on is therefore structural: what this returns is always an
    ``int`` code and a ``dict`` of results.

    ``trailing_args``, appended after ``options`` in the call's parameter
    tuple, exists for ``InputCapture.SetPointerBarriers`` -- the one
    Request-returning method in either portal whose ``options`` is not its
    last positional argument (``barriers`` and ``zone_set`` follow it).
    Every RemoteDesktop call leaves this at its default, reproducing the
    exact parameter tuple this function always built.
    """
    deadline = time.monotonic() + timeout
    unique_name = connection.get_unique_name()
    escaped_sender = unique_name[1:].replace(".", "_")
    token = uuid.uuid4().hex
    options = dict(options)
    options["handle_token"] = GLib.Variant("s", token)
    expected_path = f"/org/freedesktop/portal/desktop/request/{escaped_sender}/{token}"

    loop = GLib.MainLoop()
    result: dict[str, Any] = {}
    malformed: dict[str, Any] = {}
    subscriptions: list[Any] = []
    # Set inside the timeout callback rather than inferred from an empty
    # `result` afterwards: a Response carrying no results is legitimate
    # (SelectDevices answers with an empty dict), so "did the loop end
    # because it timed out" has to be recorded, not deduced.
    timed_out = False
    # Distinct from `timed_out`: whether `on_timeout` ran at all, either
    # path -- the flag the cleanup below keys "already removed?" on. See
    # the matching pair in `_wait_for_signal`.
    timeout_fired = False

    def _settled() -> bool:
        """Whether some terminal outcome has already been recorded.

        Same role as in `_wait_for_signal`: GLib dispatches every source
        ready in one main-context iteration regardless of an earlier
        ``loop.quit()``, so a Response and the deadline can both fire in
        the same poll -- the first recorded outcome wins, and a delivered
        reply is never dropped for a timeout (or vice versa).
        """
        return bool(result) or bool(malformed) or timed_out

    def on_response(
        _conn: Any,
        _sender: Any,
        _path: Any,
        _iface: Any,
        _signal: Any,
        params: Any,
        *_a: Any,
    ) -> None:
        """Record the first reply and quit the loop; later replies are ignored."""
        if _settled():  # both subscriptions may fire; the first reply wins
            return
        args = params.unpack()
        # Checked here, raised only after the loop: this runs inside a
        # GLib callback, where PyGI prints an exception to stderr and
        # swallows it -- a bare raise on a malformed Response would leave
        # the loop running until the full timeout, misreported as
        # PortalTimeoutError; a non-dict `results` let through instead
        # crashed the caller's `.get()` with a raw AttributeError past
        # `except PortalError`. Same hardening `_wait_for_signal` applies
        # to the signals it waits on.
        if (
            not isinstance(args, tuple)
            or len(args) != 2
            or isinstance(args[0], bool)
            or not isinstance(args[0], int)
            or not isinstance(args[1], dict)
        ):
            malformed["args"] = args
            loop.quit()
            return
        result["code"], result["results"] = args
        loop.quit()

    def on_timeout() -> bool:
        """Stop the loop and record that it timed out rather than finished."""
        nonlocal timed_out, timeout_fired
        # Set first, before the early return: GLib removes the source the
        # moment this returns False (which both paths do), so the finally
        # block keys "already removed" on this, not on `timed_out` -- see
        # the same dance in `_wait_for_signal`.
        timeout_fired = True
        if _settled():
            # A Response delivered in the same poll as the deadline has
            # already recorded its outcome; do not overwrite it.
            return False
        timed_out = True
        loop.quit()
        return False  # one-shot; GLib removes the source when this is False

    def subscribe(path: str) -> None:
        """Subscribe to Response on one path, keeping the handle alive."""
        subscriptions.append(
            connection.signal_subscribe(
                busname,
                _REQUEST_INTERFACE,
                "Response",
                path,
                None,
                Gio.DBusSignalFlags.NONE,
                on_response,
                None,
            )
        )

    subscribe(expected_path)
    try:
        parameters = GLib.Variant(signature, (*leading_args, options, *trailing_args))
        reply = _call_sync(
            connection,
            Gio,
            GLib,
            busname,
            _OBJECT_PATH,
            interface,
            method,
            parameters,
            None,
            _msec_until(deadline),
        )
        # The spec says the handle the call returns matches the path derived
        # from our own handle_token, but a portal is free to hand back
        # something else -- and some do. Listening on both is strictly safer
        # than trusting either alone: watching only the derived path means a
        # Response delivered to the returned handle is never seen, and the
        # wait below then runs out the full timeout for no reason.
        handle = _returned_handle(reply)
        if handle is not None and handle != expected_path:
            subscribe(handle)
        # `if not _settled()` because a synchronous answer (a fast
        # non-interactive Response, or a test double) can arrive during the
        # call above, before run() is reached -- and quit() on a loop that
        # is not running yet does not stop the later run(), so running it
        # then would block with the reply already delivered. A malformed
        # synchronous reply counts: it too has already quit a loop that
        # was not running yet.
        if not _settled():
            timeout_source = GLib.timeout_add(_msec_until(deadline), on_timeout)
            try:
                loop.run()
            finally:
                # on_timeout() returns False, which is GLib's own signal to
                # deregister a fired one-shot source -- removing it again
                # here trips a real "Source ID N was not found when
                # attempting to remove it" warning, the same bug already
                # fixed for _wait_for_signal below. Only remove it when the
                # *Response* woke the loop instead; leaving a live source in
                # that case holds a reference to this closure and fires it
                # into a dead loop on some later request. Keyed on
                # `timeout_fired` (did on_timeout run), not `timed_out` (did
                # the wait time out): a Response landing in the same poll as
                # the deadline runs on_timeout down its `_settled` early
                # return, which removes the source yet leaves `timed_out`
                # False.
                if not timeout_fired:
                    GLib.source_remove(timeout_source)
    finally:
        for subscription in subscriptions:
            connection.signal_unsubscribe(subscription)
    # Mirrors `_signal_outcome`: only one of these is ever set (every
    # callback checks `_settled()` first), so the order here only decides
    # between genuinely simultaneous dispatches.
    if malformed:
        raise PortalProtocolError(
            method,
            malformed["args"],
            "the Request's Response signal is specified as "
            "(uint response, results dict)",
        )
    if timed_out:
        raise PortalTimeoutError(method, timeout)
    return result["code"], result["results"]


def _call_for_fd(
    connection: Any,
    Gio: Any,
    GLib: Any,
    busname: str,
    interface: str,
    method: str,
    session_handle: str,
    timeout: float,
) -> int:
    """Call a method that returns a fd via a GUnixFDList index.

    The fd that comes back is *owned* -- `g_unix_fd_list_get()` dups it --
    so whoever receives it has to close it. See
    :meth:`RemoteDesktopSession.close`.

    ``ConnectToEIS`` returns no `Request`, so there is no ``Response`` to
    wait on and nothing here beyond the call itself -- but it is a call to
    the same portal that just made the caller wait on a consent dialog, so
    it is bounded by the same ``timeout`` rather than by GIO's default.

    The reply carries only an *index* into a separate out fd list, and both
    halves have to be checked before the index is used, because
    `g_unix_fd_list_get()` will not check them for us:

    * The out fd list is **nullable** -- ``call_with_unix_fd_list_sync()``
      is specified to hand back ``NULL`` for it, so a well-formed ``(h)``
      reply with no fds attached arrives here as ``None``. Dereferencing
      that raised ``AttributeError`` at the caller, outside every
      ``except PortalError``.
    * A bad index is a **programmer error**, not a runtime failure:
      ``g_unix_fd_list_get()`` asserts ``index >= 0 && index < nfd``,
      logs ``GLib-GIO-CRITICAL`` and **returns -1 without raising and
      without setting a GError** (measured on GLib 2.90.1). So an
      out-of-range index cannot be caught by an ``except GLib.Error``; the
      -1 just flows out as the EIS fd. Gio-2.0.gir says as much and names
      the two fixes: ``lookup()``, which is GLib 2.90+ only, or a bounds
      check against ``get_length()`` -- the portable one, used below.

    The one real ``GLib.Error`` from ``get()`` is the dup itself failing on
    an fd the list does hold, i.e. EMFILE/ENFILE.
    """
    try:
        reply, fd_list = connection.call_with_unix_fd_list_sync(
            busname,
            _OBJECT_PATH,
            interface,
            method,
            GLib.Variant("(oa{sv})", (session_handle, {})),
            GLib.VariantType.new("(h)"),
            Gio.DBusCallFlags.NONE,
            int(timeout * 1000),
            None,
            None,
        )
    except _glib_error(GLib) as exc:
        if _is_reply_timeout(Gio, exc):
            raise PortalTimeoutError(method, timeout) from exc
        raise PortalError(f"{method} failed on the D-Bus: {exc}") from exc
    (handle_index,) = reply.unpack()
    # Each of the three checks below turns something that used to escape a
    # caller's `except PortalError` -- an AttributeError, a silent -1, a raw
    # GLib.Error -- into the same typed protocol error _request() raises for a
    # malformed Response. See this function's docstring for the GLib contract
    # they are reading.
    if fd_list is None:
        raise PortalProtocolError(
            method,
            handle_index,
            "it returned an fd index but attached no fd list to the reply",
        )
    length = fd_list.get_length()
    if handle_index < 0 or handle_index >= length:
        raise PortalProtocolError(
            method,
            handle_index,
            "the fd index it returned is out of range for the reply's fd list "
            f"(index {handle_index}, {length} fd(s) attached)",
        )
    try:
        fd = fd_list.get(handle_index)
    except _glib_error(GLib) as exc:
        # The index is in range, so this is not a lookup failure: the only
        # thing left for g_unix_fd_list_get() to fail at is the dup() it does
        # to hand back an owned fd.
        raise PortalProtocolError(
            method,
            handle_index,
            "duplicating the fd it returned failed -- this process is out of "
            f"file descriptors ({exc})",
        ) from exc
    if fd < 0:
        # Unreachable via the bounds check above, which is the only documented
        # way to get the -1 sentinel; kept so a future GLib that returns it for
        # some other reason surfaces as a typed error rather than as a negative
        # fd handed to ei.Sender.create_for_fd(), which does not check for one.
        raise PortalProtocolError(
            method,
            handle_index,
            f"its fd list returned no usable fd for index {handle_index} (got {fd})",
        )
    return fd


def _portal_version(reply: Any, interface: str) -> int:
    """The ``version`` property out of a `Properties.Get` reply, as an int.

    `_call_sync` is given no ``reply_type``, here as everywhere else in this
    module, so GDBus validates nothing about the shape of what comes back --
    which is why every other reply-consuming site checks the unpacked value
    before trusting it. These two did not: a reply that unpacked to anything
    but a one-element tuple raised `ValueError`, and a ``version`` that was
    not a number raised `TypeError`, both bare built-ins escaping the
    `except PortalError` that `docs/troubleshooting.md` promises covers the
    negotiation.
    """
    unpacked = reply.unpack()
    try:
        (version,) = unpacked
    except (ValueError, TypeError) as exc:
        raise PortalProtocolError(
            "Get",
            unpacked,
            f"{interface}'s version property is specified as a single "
            f"value, and this reply is not that shape",
        ) from exc
    # bool before int, because bool *is* an int: a True would otherwise read
    # as version 1 and be refused as "too old", blaming the portal's version
    # for a reply that was nonsense.
    if isinstance(version, bool) or not isinstance(version, int):
        raise PortalProtocolError(
            "Get",
            unpacked,
            f"{interface} reported a non-numeric version {version!r}",
        )
    return version


def _remote_desktop_version(
    connection: Any, Gio: Any, GLib: Any, busname: str, timeout: float
) -> int:
    """Read the RemoteDesktop portal's ``version`` property."""
    reply = _call_sync(
        connection,
        Gio,
        GLib,
        busname,
        _OBJECT_PATH,
        "org.freedesktop.DBus.Properties",
        "Get",
        GLib.Variant("(ss)", (_REMOTE_DESKTOP, "version")),
        None,
        int(timeout * 1000),
    )
    return _portal_version(reply, _REMOTE_DESKTOP)


class RemoteDesktopSession:
    """A negotiated ``org.freedesktop.portal.RemoteDesktop`` session.

    Two things here need releasing, and neither happens on its own when
    this object is dropped:

    * **The portal session.** It lives in xdg-desktop-portal, not in this
      process, and persists until ``Session.Close()`` is called or the D-Bus
      connection that created it drops. That connection is *not* owned here
      -- ``Gio.bus_get_sync()`` hands back GLib's shared session-bus
      singleton, which outlives any one session -- so a long-running process
      that negotiates repeatedly accumulates live portal sessions until it
      exits. :meth:`close` is what ends one.
    * **The EIS fd**, which arrives dup'd and owned. Reading :attr:`eis_fd`
      hands that ownership on (typically straight to
      :meth:`libei.ei.Sender.create_for_fd`, which closes it itself); if it
      is never read, :meth:`close` closes it rather than leaking it.

    Use it as a context manager, or call :meth:`close` when done.
    """

    def __init__(
        self,
        connection: Any,
        eis_fd: int,
        restore_token: str | None,
        session_handle: str | None = None,
        busname: str = _BUS_NAME,
    ) -> None:
        """Hold a negotiated session's handle, connection and EIS fd.

        Not for direct use -- built by :meth:`negotiate` once ``Start`` and
        ``ConnectToEIS`` have both already succeeded.
        """
        self._connection = connection
        self._eis_fd: int | None = eis_fd
        self._session_handle = session_handle
        # Whichever bus name negotiate() used, not the default: a session
        # created on an alternate portal name has to be closed on that same
        # name, or Session.Close() goes to a portal that never heard of it.
        self._busname = busname
        # Mirrors libei.oeffis.Oeffis's ownership rule: reading `eis_fd`
        # hands the fd to the caller, so close() must not also close it once
        # that has happened -- but nothing else will ever close it if the
        # session dies before anyone reads it, so close() must in that case.
        self._eis_fd_claimed = False
        self._closed = False
        self.restore_token = restore_token
        """The token to pass as ``restore_token=`` on the next call to
        avoid re-prompting, or ``None`` if the portal issued none -- either
        because no ``persist_mode`` was requested, or the portal declined
        to grant persistence.

        Save whatever comes back on *every* run rather than only the first:
        the portal is free to hand back a different token each time, and a
        caller that keeps only the original would eventually present a stale
        one. (Observed 2026-09-01 on GNOME: the same token comes back on
        each restore. That is this portal's behaviour, not a guarantee --
        the interface permits a new one.)

        Nothing is written to disk here: a token is a standing grant of
        input injection, so storing it is the caller's decision."""

    @property
    def eis_fd(self) -> int:
        """The fd to pass to :meth:`libei.ei.Sender.create_for_fd`.

        Reading this transfers ownership of the fd to the caller -- after
        that, closing it is the caller's job (or, far more usually, the
        `Sender`'s, which takes ownership and closes it itself).
        """
        if self._eis_fd is None:
            raise PortalError("the session is closed; its EIS fd is gone")
        self._eis_fd_claimed = True
        return self._eis_fd

    def close(self) -> None:
        """End the portal session, and close the EIS fd if unclaimed.

        Idempotent. ``Session.Close()`` failures are logged and swallowed:
        the session may already be gone (the portal restarted, the user
        revoked the grant), and there is nothing a caller could usefully do
        about it during cleanup either way.

        Note that this does *not* disturb an `ei.Sender` already built on
        the fd -- closing the portal session is what tears the EIS
        connection down, so do it when finished injecting, not before.
        """
        if self._closed:
            return
        self._closed = True
        if self._eis_fd is not None and not self._eis_fd_claimed:
            try:
                os.close(self._eis_fd)
            except OSError as exc:
                # Nothing a caller could do about a failed close during
                # cleanup, and raising here would mask whatever exception
                # was already unwinding through a `with` block.
                logger.debug("closing the EIS fd failed: %s", exc)
        self._eis_fd = None
        if self._session_handle is None or self._connection is None:
            return
        gio_modules = _gio()
        if gio_modules is None:  # pragma: no cover - unreachable once negotiated
            return
        Gio, GLib = gio_modules
        try:
            _close_session(
                self._connection,
                Gio,
                GLib,
                self._busname,
                self._session_handle,
            )
        finally:
            self._session_handle = None
            self._connection = None

    def __enter__(self) -> RemoteDesktopSession:
        """Return self: entering performs no action of its own."""
        return self

    def __exit__(self, *_exc: Any) -> None:
        """Close the session on the way out, whatever happened."""
        self.close()

    def __del__(self) -> None:
        """Close the fd only: __del__ can run during interpreter shutdown.

        A synchronous D-Bus round trip there may hang or fail with nothing
        left able to report it, so the D-Bus half of close() is deliberately
        not attempted.
        """
        # Deliberately only the fd, not the D-Bus half of close(): __del__
        # can run during interpreter shutdown, where a synchronous D-Bus
        # round trip may hang or fail in ways nothing can report. Closing an
        # unclaimed fd is the part that is always safe and always necessary
        # -- nothing else will ever close it. getattr() with defaults
        # because __init__ can raise before these exist, and a bare
        # attribute access would then raise AttributeError inside __del__,
        # which Python only prints to stderr.
        if getattr(self, "_eis_fd_claimed", True):
            return
        eis_fd = getattr(self, "_eis_fd", None)
        if eis_fd is not None:
            # an exception here is only printed to stderr anyway
            with contextlib.suppress(OSError):
                os.close(eis_fd)

    @classmethod
    def negotiate(
        cls,
        *,
        connection: Any = None,
        devices: DeviceType = DeviceType.ALL_DEVICES,
        persist_mode: PersistMode = PersistMode.NONE,
        restore_token: str | None = None,
        busname: str = _BUS_NAME,
        timeout: float = _DEFAULT_TIMEOUT,
    ) -> RemoteDesktopSession:
        """Negotiate a RemoteDesktop portal session and connect it to EIS.

        Blocks until the whole ``CreateSession`` -> ``SelectDevices`` ->
        ``Start`` -> ``ConnectToEIS`` sequence resolves, prompting the user
        for consent along the way unless ``restore_token`` lets the portal
        skip that. Raises :class:`PortalVersionError` if the compositor's
        RemoteDesktop portal is too old for ``ConnectToEIS`` (needs v2+),
        :class:`PortalDeniedError` if any step is declined, and
        :class:`PortalTimeoutError` if any one round trip exceeds
        ``timeout`` seconds (60 by default -- generous, since ``Start``
        waits on a human answering a dialog). Any of those raised after
        ``CreateSession`` has succeeded closes the session it created on
        the way out; nothing else could, since no `RemoteDesktopSession`
        exists yet to own it and the portal would keep it alive for the
        life of the bus connection.

        ``devices`` selects what to ask for. ``DeviceType.ALL_DEVICES`` is
        liboeffis's sentinel for "everything" and is literally ``0``, which
        the portal would read as *nothing*; it is translated here to every
        type the portal defines.

        ``persist_mode`` and ``restore_token`` are how a caller avoids
        being prompted on every launch: ask for persistence, read
        :attr:`restore_token` afterwards, store it, and hand it back next
        time. Passing ``restore_token`` *without* a ``persist_mode`` raises
        :class:`ValueError`: the portal answers such a request with no
        token at all, so a caller following the store-what-comes-back rule
        would write ``None`` over the token it just spent -- silently
        ending the persistence it plainly meant to keep.

        ``connection`` can be injected (a `Gio.DBusConnection`, or a
        test double matching its subset of methods this module calls) to
        reuse an existing bus connection, or to test this against a fake
        one without a real portal -- see ``tests/test_portal.py``. Left as
        ``None``, this opens a new session-bus connection itself.

        No ScreenCast source is ever requested here: an absolute-pointer
        EIS device carries its own region, and asking for ScreenCast too
        would make the user grant screen-recording permission for nothing
        an EIS-only caller needs.
        """
        if restore_token is not None and persist_mode == PersistMode.NONE:
            raise ValueError(
                "restore_token was given with persist_mode=NONE: the portal "
                "consumes a restore token on use and only issues a new one "
                "when persistence is requested, so this would spend the "
                "saved token and hand back None. Pass a persist_mode too."
            )

        gio_modules = _gio()
        if gio_modules is None:
            raise PortalError(
                "PyGObject is not installed; libei.portal needs it to "
                "negotiate a RemoteDesktop portal session "
                "(pip install 'python-libei[portal]')"
            )
        Gio, GLib = gio_modules

        if connection is None:
            try:
                connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            except _glib_error(GLib) as exc:
                raise PortalError(f"cannot reach the session bus: {exc}") from exc

        version = _remote_desktop_version(connection, Gio, GLib, busname, timeout)
        if version < _MIN_REMOTE_DESKTOP_VERSION:
            raise PortalVersionError(
                f"RemoteDesktop version {version} is too old for "
                f"ConnectToEIS (need {_MIN_REMOTE_DESKTOP_VERSION}+)"
            )

        # session_handle_token is a *different* token from the handle_token
        # _request() injects itself: omitting it crashes xdg-desktop-portal
        # 1.22.1 outright (SIGABRT, "assertion failed:
        # (session->token != NULL)") -- not optional.
        code, results = _request(
            connection,
            Gio,
            GLib,
            busname,
            _REMOTE_DESKTOP,
            "CreateSession",
            "(a{sv})",
            (),
            {"session_handle_token": GLib.Variant("s", uuid.uuid4().hex)},
            timeout,
        )
        if code != 0:
            raise PortalDeniedError("CreateSession")
        session_handle = results.get("session_handle")
        if not isinstance(session_handle, str):
            # Approved, but with no handle to address the rest of the
            # sequence to. `results` is portal-supplied data like any other
            # reply, so a malformed one fails the way the rest of this
            # module's do -- rather than as the KeyError a direct index
            # would raise straight past a caller's `except PortalError`.
            raise PortalError("CreateSession returned no session_handle")

        # Past this point a session exists inside xdg-desktop-portal, and
        # nothing else can close it: no RemoteDesktopSession owns it yet,
        # and the connection it was created on is GLib's shared session-bus
        # singleton, which outlives this failure rather than taking the
        # session down with it. So every exit from here closes it.
        try:
            return cls._connect_devices(
                connection,
                Gio,
                GLib,
                busname,
                session_handle,
                devices=devices,
                persist_mode=persist_mode,
                restore_token=restore_token,
                timeout=timeout,
            )
        except BaseException:
            # BaseException, not Exception: `Start` blocks on a user
            # answering a consent dialog, so Ctrl-C during that wait is a
            # routine way out of this function -- and it strands an
            # approved session exactly as a decline does.
            _close_session(connection, Gio, GLib, busname, session_handle)
            raise

    @classmethod
    def _connect_devices(
        cls,
        connection: Any,
        Gio: Any,
        GLib: Any,
        busname: str,
        session_handle: str,
        *,
        devices: DeviceType,
        persist_mode: PersistMode,
        restore_token: str | None,
        timeout: float,
    ) -> RemoteDesktopSession:
        """``SelectDevices`` -> ``Start`` -> ``ConnectToEIS``, given a session.

        Split out of :meth:`negotiate` only so that the caller can wrap the
        whole of it in one ``try`` -- every step here can fail, and every
        one of those failures leaves the same session behind to be closed.
        """
        # ALL_DEVICES is 0, which SelectDevices reads as "no device types"
        # rather than "every device type" -- see _ALL_DEVICE_TYPES.
        types = _ALL_DEVICE_TYPES if devices == DeviceType.ALL_DEVICES else devices
        options: dict[str, Any] = {"types": GLib.Variant("u", int(types))}
        if persist_mode != PersistMode.NONE:
            options["persist_mode"] = GLib.Variant("u", int(persist_mode))
        if restore_token is not None:
            options["restore_token"] = GLib.Variant("s", restore_token)
        code, _results = _request(
            connection,
            Gio,
            GLib,
            busname,
            _REMOTE_DESKTOP,
            "SelectDevices",
            "(oa{sv})",
            (session_handle,),
            options,
            timeout,
        )
        if code != 0:
            raise PortalDeniedError("SelectDevices")

        code, results = _request(
            connection,
            Gio,
            GLib,
            busname,
            _REMOTE_DESKTOP,
            "Start",
            "(osa{sv})",
            (session_handle, ""),
            {},
            timeout,
        )
        if code != 0:
            raise PortalDeniedError(
                "Start", "the user declined the remote-control consent dialog"
            )
        new_restore_token = results.get("restore_token")

        eis_fd = _call_for_fd(
            connection,
            Gio,
            GLib,
            busname,
            _REMOTE_DESKTOP,
            "ConnectToEIS",
            session_handle,
            timeout,
        )
        return cls(
            connection,
            eis_fd,
            new_restore_token,
            session_handle,
            busname,
        )


def _input_capture_version(
    connection: Any, Gio: Any, GLib: Any, busname: str, timeout: float
) -> int:
    """Read the InputCapture portal's ``version`` property."""
    reply = _call_sync(
        connection,
        Gio,
        GLib,
        busname,
        _OBJECT_PATH,
        "org.freedesktop.DBus.Properties",
        "Get",
        GLib.Variant("(ss)", (_INPUT_CAPTURE, "version")),
        None,
        int(timeout * 1000),
    )
    return _portal_version(reply, _INPUT_CAPTURE)


def _granted_capabilities(results: dict[str, Any]) -> int | None:
    """The ``capabilities`` a portal response carried, or ``None``.

    The InputCapture portal answers with the device types the session may
    actually capture, which is not necessarily what was requested: a
    compositor that cannot capture a keyboard will not grant one however
    politely it is asked. Version 1 carries this in ``CreateSession``'s
    response and version 2 in ``Start``'s, so both call sites hand their own
    results here rather than each re-deriving the rule.

    ``None`` rather than ``0`` when the field is absent, and the two mean
    opposite things: nothing was said, versus nothing was granted. A caller
    deciding whether to advertise capture needs to tell those apart --
    reading silence as a refusal would withhold a capability from a portal
    that simply never mentioned it.
    """
    value = results.get("capabilities")
    if value is None:
        return None
    try:
        return _spec_int(value)
    except (TypeError, ValueError, OverflowError):
        # A portal answering with something unreadable has, for this
        # purpose, said nothing -- the same case as the absent field, and
        # not worth failing a negotiated session over.
        #
        # `_spec_int` rather than a bare `int()`, for the reason that helper
        # exists: `int(0.9)` is 0, and 0 here is not "unreadable", it is the
        # portal explicitly granting nothing. Truncating a malformed `d`
        # into that would report a refusal the portal never made, and the
        # documented consumer treats a zero grant as exactly that. Rejecting
        # every float also keeps `inf` from reaching `int()`, which raises
        # OverflowError -- caught here too, since on the version-1 path this
        # parse happens *before* the cleanup region and an escaping
        # exception would leave the portal session open.
        return None


def _create_input_capture_session_v1(
    connection: Any,
    Gio: Any,
    GLib: Any,
    busname: str,
    types: int,
    timeout: float,
) -> tuple[str, int | None]:
    """Create an InputCapture session on a portal that predates v2.

    v1 has no ``Start`` at all -- that method, like ``CreateSession2``, was
    added in version 2. Here ``CreateSession`` itself carries
    ``capabilities`` and raises the consent dialog, and the session is ready
    for ``GetZones`` / ``SetPointerBarriers`` / ``Enable`` the moment its
    ``Response`` arrives. ``ConnectToEIS`` is a v1 original, so the rest of
    this class works against such a portal unchanged.

    Returns ``(session handle, granted capabilities)``, the second being the
    ``capabilities`` the portal answered with -- the device types this
    session may actually capture, which need not be everything that was
    asked for -- or ``None`` where the response carried no such field.
    ``persist_mode`` and ``restore_token`` have
    no v1 equivalent -- both are documented as version 2 additions to
    ``Start``, which does not exist here -- so the caller must reject them
    before getting this far rather than have them silently ignored.
    """
    code, results = _request(
        connection,
        Gio,
        GLib,
        busname,
        _INPUT_CAPTURE,
        "CreateSession",
        "(sa{sv})",
        ("",),
        {
            "session_handle_token": GLib.Variant("s", uuid.uuid4().hex),
            "capabilities": GLib.Variant("u", int(types)),
        },
        timeout,
    )
    if code != 0:
        raise PortalDeniedError(
            "CreateSession", "the user declined the input-capture consent dialog"
        )
    session_handle = results.get("session_handle")
    if not isinstance(session_handle, str):
        raise PortalError("CreateSession returned no session_handle")
    return session_handle, _granted_capabilities(results)


def _classify_signal_payload(
    args: tuple[Any, ...], session_handle: str, signal: str
) -> str:
    """How `_wait_for_signal` should treat one unpacked signal payload.

    ``"take"`` -- it is this session's, correctly shaped, record it.
    ``"drop"`` -- another session's; keep waiting (logged, since a dropped
    signal is otherwise indistinguishable from one that never fired).
    ``"malformed"`` -- not the ``(o session_handle, a{sv} options)`` shape
    the spec gives every signal here.

    Two shape checks with the session filter between them, so how a
    malformed payload is treated depends on how it is broken. A payload
    whose *options* are the wrong shape (the second check) is reached only
    after the filter has matched its handle, so another session's is already
    dropped before that check runs -- it is raised only for this session. A
    payload with no first element, or one that is not a string, cannot be
    matched to any session at all: there is no handle to compare it with, so
    it is malformed for every possible waiter and is raised here whichever
    session it might have been meant for -- the filter cannot run before it,
    only after. In the single-session process this almost always is, the
    distinction never arises.
    """
    if not args or not isinstance(args[0], str):
        return "malformed"
    if args[0] != session_handle:
        logger.debug(
            "ignoring %s for session %s while waiting for %s",
            signal,
            args[0],
            session_handle,
        )
        return "drop"
    if len(args) != 2 or not isinstance(args[1], dict):
        return "malformed"
    return "take"


def _spec_int(value: Any) -> int:
    """``int(value)`` for a spec ``u``/``i``, refusing a silent truncation.

    A portal integer field arrives as a Python ``int``. A malformed portal
    that put a ``d`` (double) there would still reach ``int()``, and
    ``int(0.9) == 0`` / ``int(1.9) == 1`` truncates it *silently* -- a zone
    coordinate or a refused barrier id quietly becomes a different,
    valid-looking value rather than an error. Reject any ``float``
    (``inf``/``nan`` included) with the ``ValueError`` the surrounding
    guards already turn into a :class:`PortalProtocolError`, so an off-spec
    fractional value is refused on the same footing as a non-numeric one.
    """
    if isinstance(value, float):
        raise ValueError("a fractional value where the spec gives an integer")
    return int(value)


def _deactivation_id(options: dict[str, Any], signal: str) -> int:
    """The ``activation_id`` from Deactivated's options, as the spec's ``u``.

    ``_wait_for_signal`` checks the payload's *shape* -- that options is a
    dict -- but not the types of the values in it. ``activation_id`` is a
    ``u``, and a non-conforming portal that put something else there would
    crash the caller with ``ValueError``/``TypeError``/``OverflowError``
    past the shape check. Converting it here turns that into the same typed
    :class:`PortalProtocolError` the shape check raises, so a caller that
    guards against malformed signals catches one error, not two.
    """
    try:
        return _spec_int(options.get("activation_id", 0))
    except (ValueError, TypeError, OverflowError) as exc:
        raise PortalProtocolError(
            signal, options, "activation_id is not an integer"
        ) from exc


def _activation_from_options(options: dict[str, Any], signal: str) -> Activation:
    """Build an :class:`Activation` from Activated's options, spec-typed.

    The companion to the shape check in ``_wait_for_signal`` for the value
    level: every field the portal spec types is converted here under one
    guard, so a non-conforming value in any of them -- an ``activation_id``
    that is not a ``u``, a ``cursor_position`` that is not two ``d``s, a
    ``barrier_id`` that is not a ``u`` -- becomes the same typed
    :class:`PortalProtocolError` rather than a crash in the caller later,
    doing arithmetic on a string. One guard rather than three means the
    next field added to the signal is validated by construction, not by a
    fourth hand-rolled check nobody remembers to write.
    """
    try:
        activation_id = _spec_int(options.get("activation_id", 0))
        cursor = options.get("cursor_position")
        if cursor is None:
            cursor_position = None
        else:
            cx, cy = cursor  # (dd): exactly two, or this unpacking raises
            cursor_position = (float(cx), float(cy))
        barrier = options.get("barrier_id")
        barrier_id = None if barrier is None else _spec_int(barrier)
    except (ValueError, TypeError, OverflowError) as exc:
        raise PortalProtocolError(
            signal, options, "an option value is not the type the spec gives it"
        ) from exc
    return Activation(
        activation_id=activation_id,
        cursor_position=cursor_position,
        barrier_id=barrier_id,
    )


def _wait_for_signal(
    connection: Any,
    Gio: Any,
    GLib: Any,
    busname: str,
    interface: str,
    signal: str,
    session_handle: str,
    timeout: float | None,
) -> tuple[Any, ...]:
    """Block for one emission of ``signal`` for ``session_handle``, unpacked.

    Unlike `_request`, nothing here *triggers* the signal: ``Activated`` and
    ``Deactivated`` fire whenever the compositor decides a pointer barrier
    was crossed, which the caller has no control over and which may happen
    before this is even called (a long-enabled session, subscribed to
    late) or not for a long time. ``timeout=None`` waits indefinitely --
    the read a caller wants when there is nothing else useful to do but
    wait for a user to move the pointer.

    **These signals are emitted on the portal object, not on the session
    object.** Subscribing with the session handle as the D-Bus object path
    -- the obvious reading of "a signal for this session", and what this
    did until 2026-09-09 -- matches nothing, delivers nothing, and is
    indistinguishable from a compositor that never fires the signal at all:
    it cost this project a live investigation across two GNOME versions, a
    standalone C reproducer and an upstream Mutter bug report before an
    xdg-desktop-portal developer pointed out the mistake. The session is
    identified by the signal's own first argument instead (``o
    session_handle``, per the portal spec), so the subscription is on
    `_OBJECT_PATH` and the filtering happens here, on the payload. It is
    deliberately not done with ``signal_subscribe``'s ``arg0`` filter: the
    D-Bus specification restricts plain ``arg0=`` match rules to arguments
    of type STRING, and this one is an OBJECT_PATH, which is the same shape
    of silent non-delivery all over again.

    A payload that does not match the spec's ``(o session_handle, a{sv}
    options)`` shape raises :class:`PortalProtocolError` rather than being
    unpacked on faith -- see that class for why the alternative was not an
    exception but a hang.
    """
    loop = GLib.MainLoop()
    result: dict[str, Any] = {}
    malformed: dict[str, Any] = {}
    timed_out = False
    # Distinct from `timed_out`: whether `on_timeout` ran at all, either
    # path. `on_timeout` returns False whichever branch it takes, and False
    # is what makes GLib deregister the source -- so the finally block must
    # key its "already removed?" check on "did on_timeout fire", not on "did
    # the wait time out". When a signal and the deadline land in the same
    # poll, on_timeout takes the `_settled()` early return (leaving
    # `timed_out` False) yet its False return still removed the source;
    # keying on `timed_out` there would double-remove it and trip the very
    # "Source ID N was not found" critical the guard exists to avoid.
    timeout_fired = False
    session_closed = False

    def _settled() -> bool:
        """Whether some terminal outcome has already been recorded.

        GLib dispatches every source ready in one main-context iteration,
        regardless of an earlier ``loop.quit()``, so two outcomes -- a
        signal and the timeout, a signal and Closed -- can both fire in the
        same poll. Every callback checks this first so the *first* recorded
        outcome wins and the post-loop raise order is never handed a second
        one to misreport (a delivered activation dropped for a timeout, a
        protocol fault overwritten by session-closed).
        """
        return bool(result) or bool(malformed) or timed_out or session_closed

    def on_closed(*_args: Any) -> None:
        """End the wait: a closed session can never deliver the signal.

        ``Closed`` is emitted on the **session object's own path** (unlike
        ``Activated``/``Deactivated``, which fire on the portal object --
        see above), so the subscription below uses ``session_handle`` as
        the path and needs no payload filtering: any ``Closed`` there is
        this session's. Without this subscription, a wait with
        ``timeout=None`` on a session the compositor has ended -- a
        compositor restart, the portal dying, capture revoked from a
        settings panel -- blocked forever, indistinguishable from a signal
        that merely had not fired yet.
        """
        nonlocal session_closed
        if _settled():
            return
        logger.debug("session %s closed while waiting for %s", session_handle, signal)
        session_closed = True
        loop.quit()

    def on_signal(
        _conn: Any,
        _sender: Any,
        _path: Any,
        _iface: Any,
        _signal: Any,
        params: Any,
        *_a: Any,
    ) -> None:
        """Record the first matching signal; anything else is logged and dropped."""
        if _settled():  # a subscription outliving its wait fires twice
            return
        args = params.unpack()
        # The verdict is computed by `_classify_signal_payload`, but ACTED
        # on here and the error raised only after the loop, because this
        # runs inside a GLib callback: PyGI prints an exception raised here
        # to stderr and swallows it, so a bare raise on a malformed payload
        # would leave the loop running -- a timeout at best, an unbounded
        # hang with timeout=None, both indistinguishable from a compositor
        # that never fired.
        verdict = _classify_signal_payload(args, session_handle, signal)
        if verdict == "drop":
            return
        if verdict == "malformed":
            malformed["args"] = args
            loop.quit()
            return
        logger.debug("received %s for session %s", signal, session_handle)
        result["args"] = args
        loop.quit()

    def on_timeout() -> bool:
        """Stop the loop and record that it timed out rather than finished."""
        nonlocal timed_out, timeout_fired
        # Set first, before the early return: GLib removes the source the
        # moment this returns False (which both paths do), so the finally
        # block keys "already removed" on this, not on `timed_out`.
        timeout_fired = True
        if _settled():
            # A signal delivered in the same poll as the deadline has
            # already recorded its outcome; the timeout must not overwrite
            # a real activation with PortalTimeoutError.
            return False
        timed_out = True
        loop.quit()
        return False

    # Collected as they are made, and unsubscribed from the list, for
    # `_request`'s reason: taking them into two locals before the try meant
    # a failure in the second subscribe left the first one registered for
    # the life of the connection, with nothing holding a handle to it.
    subscriptions: list[Any] = []
    try:
        subscriptions.append(
            connection.signal_subscribe(
                busname,
                interface,
                signal,
                _OBJECT_PATH,
                None,
                Gio.DBusSignalFlags.NONE,
                on_signal,
                None,
            )
        )
        subscriptions.append(
            connection.signal_subscribe(
                busname,
                _SESSION_INTERFACE,
                "Closed",
                session_handle,
                None,
                Gio.DBusSignalFlags.NONE,
                on_closed,
                None,
            )
        )
        logger.debug(
            "waiting up to %s for %s.%s on %s for session %s",
            "forever" if timeout is None else f"{timeout:g}s",
            interface,
            signal,
            _OBJECT_PATH,
            session_handle,
        )
        if not result and not session_closed and not malformed:
            timeout_source = None
            if timeout is not None:
                timeout_source = GLib.timeout_add(int(timeout * 1000), on_timeout)
            try:
                loop.run()
            finally:
                # A fired timeout source has already deregistered itself --
                # on_timeout() returns False, which is GLib's signal to
                # remove it -- so only remove it here when the *signal*
                # woke the loop instead. Removing it unconditionally trips
                # a real GLib warning ("Source ID N was not found when
                # attempting to remove it"), confirmed live: it fired on
                # every real timeout this session hit, never against
                # test_portal.py's fake GLib.source_remove, which just
                # clears pending_timeout with no complaint either way.
                # Keyed on `timeout_fired` (did on_timeout run), not
                # `timed_out` (did the wait time out): a signal landing in
                # the same poll as the deadline runs on_timeout down its
                # `_settled` early return, which removes the source yet
                # leaves `timed_out` False.
                if timeout_source is not None and not timeout_fired:
                    GLib.source_remove(timeout_source)
    finally:
        for subscription in subscriptions:
            connection.signal_unsubscribe(subscription)
    return _signal_outcome(
        signal, timeout, result, malformed, timed_out, session_closed
    )


def _signal_outcome(
    signal: str,
    timeout: float | None,
    result: dict[str, Any],
    malformed: dict[str, Any],
    timed_out: bool,
    session_closed: bool,
) -> tuple[Any, ...]:
    """Raise for the terminal outcome `_wait_for_signal` recorded, or return it.

    Order is load-bearing and matches the callbacks' `_settled` guard:
    whichever outcome was recorded first is the only one set, so this order
    only ever decides between genuinely simultaneous dispatches, where a
    session that has closed or a payload that was malformed is the more
    useful answer than "timed out".
    """
    if session_closed:
        raise PortalSessionClosedError(signal)
    if malformed:
        raise PortalProtocolError(signal, malformed["args"])
    if timed_out:
        # timed_out is only ever set inside on_timeout, itself only ever
        # registered when timeout is not None -- so this always holds, but
        # not in a shape mypy can see across the closure.
        assert timeout is not None
        raise PortalTimeoutError(signal, timeout)
    return result["args"]


class Activation(NamedTuple):
    """One ``Activated`` signal's payload.

    See :meth:`InputCaptureSession.wait_for_activation`.
    """

    activation_id: int
    """Pass this back to :meth:`InputCaptureSession.release`. Wraps around;
    do not assume it only increases within one process's lifetime."""

    cursor_position: tuple[float, float] | None
    """Where the pointer was, in the coordinate space :meth:`
    InputCaptureSession.zones` reports -- usually *outside* every zone,
    since a barrier sits on a zone's own edge. None if the compositor sent
    none, which the spec permits."""

    barrier_id: int | None
    """The barrier that triggered, matching one passed to
    :meth:`InputCaptureSession.set_pointer_barriers` -- 0 if the compositor
    could not determine which, None if capture was not triggered by a
    barrier at all."""


class InputCaptureSession:
    """A negotiated ``org.freedesktop.portal.InputCapture`` session.

    The read half of what :class:`RemoteDesktopSession` is for the write
    direction: instead of injecting synthetic input, this receives real
    input from the user's own devices once the compositor decides to divert
    it here. That decision is the whole point of the protocol and is never
    this session's to make -- see :meth:`enable` and
    :meth:`wait_for_activation`.

    **Capturing is exclusive.** Once the compositor activates a capture,
    the events it captures stop reaching the desktop entirely and are sent
    only to this session over the EIS connection -- there is no
    "observe without diverting" mode. A caller holding this open across
    more than the moment it needs is holding the user's pointer or keyboard
    hostage from their own desktop; keep the enabled window as short as
    the caller can manage, and call :meth:`release` the instant the answer
    needed has been read.

    The same two things :class:`RemoteDesktopSession` has to release do not
    release themselves here either -- the portal session outlives this
    object, and the EIS fd is owned once read. :meth:`close` (or the
    context-manager form) does both. Unlike :class:`RemoteDesktopSession`,
    an *active* capture must additionally be handed back explicitly with
    :meth:`release` before :meth:`close` -- closing the session without it
    is exactly the failure mode the exclusivity paragraph above warns
    about, and this cannot release on a caller's behalf during cleanup
    without risking racing a capture that only just started.

    **Only half live-tested.** The negotiation -- consent dialog, EIS fd,
    zones, ``Session.Close()`` -- was run against a real GNOME session on
    libei's own hand-verification terms (see
    ``docs/developers/verification.md``); the *capture* half never has been,
    because verifying it means a developer accepting that their pointer will
    be diverted away from their own desktop for the length of the test -- not
    something to trigger without asking first, unlike everything else here. Designed
    against ``/usr/share/dbus-1/interfaces/org.freedesktop.portal.
    InputCapture.xml`` (the shipped portal spec, not the header alone) and
    unit-tested against a fake connection reproducing that spec's documented
    shapes; see ``tests/test_inputcapture.py``'s own module docstring for
    what that does and does not prove.
    """

    def __init__(
        self,
        connection: Any,
        session_handle: str,
        eis_fd: int,
        restore_token: str | None,
        busname: str = _BUS_NAME,
        capabilities: int | None = None,
    ) -> None:
        """Hold a negotiated capture session's handle, connection and EIS fd.

        Not for direct use -- built by :meth:`negotiate` once ``ConnectToEIS``
        has already succeeded.
        """
        self._connection = connection
        self._session_handle: str | None = session_handle
        self._eis_fd: int | None = eis_fd
        self._eis_fd_claimed = False
        self._busname = busname
        self._closed = False
        self.restore_token = restore_token
        """The token to pass as ``restore_token=`` on the next call to
        avoid re-prompting, or ``None`` -- see
        `RemoteDesktopSession.restore_token`, which this mirrors exactly."""
        self.capabilities = capabilities
        """The device types this session may actually capture, or ``None``.

        The portal answers with what it granted, which need not be what was
        requested -- a compositor that cannot capture a keyboard will not
        grant one however politely it is asked.

        ``None`` means the portal said nothing: an implementation without
        the field, or a response that omitted it. That is deliberately
        distinct from ``0``, which means it answered and granted nothing.
        A caller deciding whether to advertise capture at all has to tell
        "unknown" from "refused", because reading silence as a refusal
        would withhold the capability from a portal that works.

        A plain ``int``, not a :class:`DeviceType`, and that is the one
        place this module declines to reuse that enum: ``DeviceType`` is
        the *request* vocabulary, where ``ALL_DEVICES = 0`` means "ask for
        everything", and a granted mask of zero means the opposite --
        nothing. Wrapping it would print ``DeviceType.ALL_DEVICES`` for a
        session that may capture nothing at all. The flag members still
        test against it directly, which is all a caller needs::

            session = InputCaptureSession.negotiate(capabilities=DeviceType.POINTER)
            granted = session.capabilities
            if granted == 0:
                ...  # answered, and granted nothing
            elif granted is None or granted & DeviceType.POINTER:
                ...  # a pointer may be captured, or the portal did not say
        """

    @property
    def session_handle(self) -> str:
        """The object path this session is addressed by.

        Exposed (unlike `RemoteDesktopSession`, which has no reason to)
        because :meth:`wait_for_activation` and :meth:`wait_for_deactivation`
        are scoped to one session's own signals, and a caller building
        something this module does not -- watching several sessions on one
        `GLib.MainContext`, say -- needs it to tell them apart.
        """
        if self._session_handle is None:
            raise PortalError("the session is closed")
        return self._session_handle

    @property
    def eis_fd(self) -> int:
        """The fd to pass to a passive ``libei.ei.Receiver`` context.

        Reading this transfers ownership to the caller, exactly as
        `RemoteDesktopSession.eis_fd` does for the sender side -- see that
        property's docstring for the ownership rule this mirrors.
        """
        if self._eis_fd is None:
            raise PortalError("the session is closed; its EIS fd is gone")
        self._eis_fd_claimed = True
        return self._eis_fd

    def _plain_call(self, method: str, *, timeout: float = _DEFAULT_TIMEOUT) -> None:
        """Call ``Enable`` or ``Disable``: no options, no reply, no Request.

        Both take effect (or fail on the D-Bus itself) synchronously, with
        no consent dialog and so no ``Response`` signal to wait for --
        unlike ``Start``, ``GetZones`` and ``SetPointerBarriers``, which go
        through `_request`. ``Release`` is this same call shape but needs
        an options vardict of its own, so it is not built on this.
        """
        gio_modules = _gio()
        if gio_modules is None:  # pragma: no cover - unreachable once negotiated
            raise PortalError("PyGObject is not installed")
        Gio, GLib = gio_modules
        _call_sync(
            self._connection,
            Gio,
            GLib,
            self._busname,
            _OBJECT_PATH,
            _INPUT_CAPTURE,
            method,
            GLib.Variant("(oa{sv})", (self.session_handle, {})),
            None,
            int(timeout * 1000),
        )

    def enable(self, timeout: float = _DEFAULT_TIMEOUT) -> None:
        """Allow capture to be triggered from now on.

        Does not itself divert any input -- it only arms whatever pointer
        barriers :meth:`set_pointer_barriers` set up. The compositor decides
        if and when a barrier is actually crossed; :meth:`wait_for_activation`
        is how a caller finds out that it was.
        """
        self._plain_call("Enable", timeout=timeout)

    def disable(self, timeout: float = _DEFAULT_TIMEOUT) -> None:
        """Prevent capture from being triggered again until :meth:`enable`.

        Does not end a capture already in progress -- see :meth:`release`
        for that -- and, per the portal spec, emits no signal of its own
        even though it can leave a `Deactivated` still in flight for a
        capture that was already active when this was called.
        """
        self._plain_call("Disable", timeout=timeout)

    def release(
        self,
        activation_id: int,
        cursor_position: tuple[float, float] | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
    ) -> None:
        """Hand an active capture back to the desktop.

        Call this as soon as whatever the capture was opened to read has
        been read -- see the exclusivity paragraph on the class docstring.
        ``cursor_position`` is only ever a suggestion to the compositor for
        where to place the pointer on hand-back, in the coordinate space
        :meth:`zones` reports; omitted, the compositor decides on its own.
        """
        gio_modules = _gio()
        if gio_modules is None:  # pragma: no cover - unreachable once negotiated
            raise PortalError("PyGObject is not installed")
        Gio, GLib = gio_modules
        options: dict[str, Any] = {"activation_id": GLib.Variant("u", activation_id)}
        if cursor_position is not None:
            options["cursor_position"] = GLib.Variant("(dd)", cursor_position)
        _call_sync(
            self._connection,
            Gio,
            GLib,
            self._busname,
            _OBJECT_PATH,
            _INPUT_CAPTURE,
            "Release",
            GLib.Variant("(oa{sv})", (self.session_handle, options)),
            None,
            int(timeout * 1000),
        )

    def zones(
        self, timeout: float = _DEFAULT_TIMEOUT
    ) -> tuple[int, list[tuple[int, int, int, int]]]:
        """The session's current input zones, as ``(zone_set, zones)``.

        Each zone is ``(width, height, x, y)``, that exact order -- the
        wire order the spec documents, not the ``(x, y, width, height)``
        order `pyguitest.Screen` uses; a caller bridging the two must
        reorder, not assume they match. ``zone_set`` must be passed back to
        :meth:`set_pointer_barriers` unchanged, or the call fails: the
        portal uses it to detect a caller acting on a stale zone layout
        (a monitor unplugged since the last call, say).
        """
        gio_modules = _gio()
        if gio_modules is None:  # pragma: no cover - unreachable once negotiated
            raise PortalError("PyGObject is not installed")
        Gio, GLib = gio_modules
        code, results = _request(
            self._connection,
            Gio,
            GLib,
            self._busname,
            _INPUT_CAPTURE,
            "GetZones",
            "(oa{sv})",
            (self.session_handle,),
            {},
            timeout,
        )
        if code != 0:
            raise PortalDeniedError("GetZones")
        # `results` is a dict by `_request`'s own guarantee; the *values*
        # are still the portal's to malform. The spec types them --
        # `zone_set` is a `u`, `zones` an `a(uuii)` -- so convert them
        # under one guard, the same way `_activation_from_options` covers
        # the Activated signal's values: a non-conforming value becomes
        # the typed PortalProtocolError rather than a raw
        # TypeError/ValueError past `except PortalError` in the caller.
        try:
            zone_set = _spec_int(results.get("zone_set", 0))
            zones = [
                (_spec_int(w), _spec_int(h), _spec_int(x), _spec_int(y))
                for w, h, x, y in results.get("zones", [])
            ]
        except (ValueError, TypeError, OverflowError) as exc:
            raise PortalProtocolError(
                "GetZones",
                results,
                "a result value is not the type the spec gives it",
            ) from exc
        return zone_set, zones

    def set_pointer_barriers(
        self,
        barriers: list[tuple[int, int, int, int, int]],
        zone_set: int,
        timeout: float = _DEFAULT_TIMEOUT,
    ) -> list[int]:
        """Arm pointer barriers; returns the subset the compositor refused.

        Each barrier is ``(barrier_id, x1, y1, x2, y2)`` -- a non-zero id
        the caller chooses (it comes back on the `Activated` signal that
        the barrier triggered), then the line's endpoints, which must be
        purely horizontal (``y1 == y2``) or purely vertical (``x1 == x2``)
        and must sit on the outside edge of the zone union -- see the
        portal spec for the exact placement rules; this does not validate
        them, the compositor does, at this call.

        **Calling this suspends the session.** The spec is explicit: after
        this call the caller must call :meth:`enable` again, even if
        capture was already enabled before. Passing an empty list clears
        every barrier already set.
        """
        gio_modules = _gio()
        if gio_modules is None:  # pragma: no cover - unreachable once negotiated
            raise PortalError("PyGObject is not installed")
        Gio, GLib = gio_modules
        packed = [
            {
                "barrier_id": GLib.Variant("u", barrier_id),
                "position": GLib.Variant("(iiii)", (x1, y1, x2, y2)),
            }
            for barrier_id, x1, y1, x2, y2 in barriers
        ]
        code, results = _request(
            self._connection,
            Gio,
            GLib,
            self._busname,
            _INPUT_CAPTURE,
            "SetPointerBarriers",
            "(oa{sv}aa{sv}u)",
            (self.session_handle,),
            {},
            timeout,
            trailing_args=(packed, zone_set),
        )
        if code != 0:
            raise PortalDeniedError("SetPointerBarriers")
        # `results` is a dict by `_request`'s own guarantee; the *value* at
        # `failed_barriers` (an `au` per the spec) is not. A non-iterable
        # there would crash the caller with a raw TypeError past
        # `except PortalError` -- the same value-level hole `zones()` guards
        # -- so a malformed one becomes the typed PortalProtocolError.
        try:
            failed = [_spec_int(b) for b in results.get("failed_barriers", [])]
        except (ValueError, TypeError, OverflowError) as exc:
            raise PortalProtocolError(
                "SetPointerBarriers",
                results,
                "a result value is not the type the spec gives it",
            ) from exc
        # A partially-refused set is the quiet failure here: the call
        # succeeds, some barriers stand, and an edge the caller believes is
        # armed simply never triggers. Callers see only the returned list,
        # which they may or may not act on -- this says it either way.
        logger.debug(
            "SetPointerBarriers: %d requested %s, refused: %s",
            len(barriers),
            [b[0] for b in barriers],
            failed or "none",
        )
        return failed

    def wait_for_activation(self, timeout: float | None = None) -> Activation:
        """Block until the compositor activates capture, or ``timeout``.

        Only returns once a real barrier crossing has been reported --
        which, on hardware, means a user moved a physical pointer across
        one. There is no way to trigger this synthetically (see the class
        docstring's third paragraph), so this call can legitimately hang
        until someone does that, and `timeout=None` -- the default -- waits
        for exactly as long as that takes. Pass a real number for any
        caller that would rather fail than sit there.
        """
        gio_modules = _gio()
        if gio_modules is None:  # pragma: no cover - unreachable once negotiated
            raise PortalError("PyGObject is not installed")
        Gio, GLib = gio_modules
        _session_handle, options = _wait_for_signal(
            self._connection,
            Gio,
            GLib,
            self._busname,
            _INPUT_CAPTURE,
            "Activated",
            self.session_handle,
            timeout,
        )
        return _activation_from_options(options, "Activated")

    def wait_for_deactivation(self, timeout: float | None = None) -> int:
        """Block until the current capture ends, returning its activation_id."""
        gio_modules = _gio()
        if gio_modules is None:  # pragma: no cover - unreachable once negotiated
            raise PortalError("PyGObject is not installed")
        Gio, GLib = gio_modules
        _session_handle, options = _wait_for_signal(
            self._connection,
            Gio,
            GLib,
            self._busname,
            _INPUT_CAPTURE,
            "Deactivated",
            self.session_handle,
            timeout,
        )
        return _deactivation_id(options, "Deactivated")

    def close(self) -> None:
        """End the portal session, and close the EIS fd if unclaimed.

        Idempotent, and deliberately does not call :meth:`release` first --
        see the class docstring for why an *active* capture must be
        released explicitly before this, not folded into cleanup here.
        """
        if self._closed:
            return
        self._closed = True
        if self._eis_fd is not None and not self._eis_fd_claimed:
            try:
                os.close(self._eis_fd)
            except OSError as exc:
                logger.debug("closing the EIS fd failed: %s", exc)
        self._eis_fd = None
        if self._session_handle is None or self._connection is None:
            return
        gio_modules = _gio()
        if gio_modules is None:  # pragma: no cover - unreachable once negotiated
            return
        Gio, GLib = gio_modules
        try:
            _close_session(
                self._connection,
                Gio,
                GLib,
                self._busname,
                self._session_handle,
            )
        finally:
            self._session_handle = None
            self._connection = None

    def __enter__(self) -> InputCaptureSession:
        """Return self: entering performs no action of its own."""
        return self

    def __exit__(self, *_exc: Any) -> None:
        """Close the session on the way out, whatever happened."""
        self.close()

    def __del__(self) -> None:
        """Close the fd only, for the reason RemoteDesktopSession.__del__ gives."""
        # See RemoteDesktopSession.__del__ for why this closes only the fd.
        if getattr(self, "_eis_fd_claimed", True):
            return
        eis_fd = getattr(self, "_eis_fd", None)
        if eis_fd is not None:
            with contextlib.suppress(OSError):
                os.close(eis_fd)

    @classmethod
    def negotiate(
        cls,
        *,
        capabilities: DeviceType = DeviceType.ALL_DEVICES,
        connection: Any = None,
        persist_mode: PersistMode = PersistMode.NONE,
        restore_token: str | None = None,
        busname: str = _BUS_NAME,
        timeout: float = _DEFAULT_TIMEOUT,
    ) -> InputCaptureSession:
        """Negotiate an InputCapture portal session and connect it to EIS.

        Blocks until ``CreateSession2`` -> ``Start`` -> ``ConnectToEIS``
        resolves, prompting the user for consent along the way unless
        ``restore_token`` lets the portal skip that. Raises
        :class:`PortalDeniedError` if consent is declined, and
        :class:`PortalTimeoutError` if any one round trip exceeds ``timeout``
        seconds.

        A portal older than v2 has neither ``CreateSession2`` nor ``Start``,
        and is negotiated through the deprecated v1 ``CreateSession``
        instead -- one call that carries ``capabilities`` and raises the
        consent dialog itself. Everything after negotiation is identical;
        ``ConnectToEIS`` is a v1 original. The one thing v1 cannot do is
        persist: ``persist_mode`` and ``restore_token`` were added to
        ``Start``, so passing either against such a portal raises
        :class:`PortalVersionError` rather than being quietly ignored.

        Returns before anything is actually captured: :meth:`set_pointer_barriers`
        and :meth:`enable` still have to be called, and even then nothing
        happens until the compositor decides a barrier was crossed -- see
        :meth:`wait_for_activation`. Nothing about negotiating this session
        diverts input on its own.

        ``capabilities`` reuses :class:`DeviceType` -- the InputCapture
        portal's own bitmask documents the identical three bits
        (``KEYBOARD``, ``POINTER``, ``TOUCHSCREEN``) for the same purpose,
        selecting which device classes this session may ever capture.
        ``persist_mode`` and ``restore_token`` work exactly as they do for
        :meth:`RemoteDesktopSession.negotiate` -- see that method.
        """
        if restore_token is not None and persist_mode == PersistMode.NONE:
            raise ValueError(
                "restore_token was given with persist_mode=NONE: the portal "
                "consumes a restore token on use and only issues a new one "
                "when persistence is requested, so this would spend the "
                "saved token and hand back None. Pass a persist_mode too."
            )

        gio_modules = _gio()
        if gio_modules is None:
            raise PortalError(
                "PyGObject is not installed; libei.portal needs it to "
                "negotiate an InputCapture portal session "
                "(pip install 'python-libei[portal]')"
            )
        Gio, GLib = gio_modules

        if connection is None:
            try:
                connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            except _glib_error(GLib) as exc:
                raise PortalError(f"cannot reach the session bus: {exc}") from exc

        version = _input_capture_version(connection, Gio, GLib, busname, timeout)
        # A version below 2 is not a portal to give up on -- it is a portal
        # that speaks the older half of the same interface. Only
        # `CreateSession2` and `Start` are version 2 additions; `GetZones`,
        # `SetPointerBarriers`, `Enable`, `Disable`, `Release` and, crucially,
        # `ConnectToEIS` are all v1 originals, so everything this class does
        # after negotiation works either way and only session creation forks.
        #
        # This is not hypothetical. xdg-desktop-portal-gnome 50 reports
        # version 0 -- it registers the full impl interface and never sets the
        # property -- and calling `CreateSession2` against it fails with
        # `UnknownMethod`, while v1 `CreateSession` is dispatched normally.
        # Note that its introspection XML advertises `CreateSession2` anyway:
        # that XML is static, so it says nothing about what the frontend will
        # actually dispatch. The `version` property is the only usable signal,
        # which is why it is read first and believed.
        legacy = version < _MIN_INPUT_CAPTURE_VERSION

        if legacy and (persist_mode != PersistMode.NONE or restore_token is not None):
            raise PortalVersionError(
                f"InputCapture version {version} has no Start method, and "
                f"persist_mode/restore_token are version "
                f"{_MIN_INPUT_CAPTURE_VERSION} additions to it -- this portal "
                f"cannot persist a session. Retry with persist_mode=NONE and "
                f"no restore_token to negotiate a one-shot session."
            )

        if capabilities == DeviceType.ALL_DEVICES:
            types = _ALL_DEVICE_TYPES
        else:
            types = capabilities

        granted: int | None = None
        if legacy:
            session_handle, granted = _create_input_capture_session_v1(
                connection, Gio, GLib, busname, int(types), timeout
            )
        else:
            reply = _call_sync(
                connection,
                Gio,
                GLib,
                busname,
                _OBJECT_PATH,
                _INPUT_CAPTURE,
                "CreateSession2",
                GLib.Variant(
                    "(a{sv})",
                    ({"session_handle_token": GLib.Variant("s", uuid.uuid4().hex)},),
                ),
                None,
                int(timeout * 1000),
            )
            (results,) = reply.unpack()
            session_handle = results.get("session_handle")
            if not isinstance(session_handle, str):
                raise PortalError("CreateSession2 returned no session_handle")

        # Past this point a session exists inside xdg-desktop-portal, and
        # nothing else can close it -- see RemoteDesktopSession.negotiate's
        # identical reasoning, which this mirrors line for line.
        try:
            # v1 asked for consent and capabilities in CreateSession itself,
            # and has no Start to call; it can therefore never issue a
            # restore token either.
            new_restore_token = None
            if not legacy:
                options: dict[str, Any] = {
                    "capabilities": GLib.Variant("u", int(types))
                }
                if persist_mode != PersistMode.NONE:
                    options["persist_mode"] = GLib.Variant("u", int(persist_mode))
                if restore_token is not None:
                    options["restore_token"] = GLib.Variant("s", restore_token)
                code, start_results = _request(
                    connection,
                    Gio,
                    GLib,
                    busname,
                    _INPUT_CAPTURE,
                    "Start",
                    "(osa{sv})",
                    (session_handle, ""),
                    options,
                    timeout,
                )
                if code != 0:
                    raise PortalDeniedError(
                        "Start", "the user declined the input-capture consent dialog"
                    )
                new_restore_token = start_results.get("restore_token")
                # Version 2 answers here with what it granted, where v1
                # answered in CreateSession. Same field, same meaning, read
                # the same way -- see `_granted_capabilities`.
                granted = _granted_capabilities(start_results)

            eis_fd = _call_for_fd(
                connection,
                Gio,
                GLib,
                busname,
                _INPUT_CAPTURE,
                "ConnectToEIS",
                session_handle,
                timeout,
            )
        except BaseException:
            # BaseException, not Exception: Start blocks on a user
            # answering a consent dialog, so Ctrl-C during that wait is a
            # routine way out of this function -- and it strands an
            # approved session exactly as a decline does.
            _close_session(connection, Gio, GLib, busname, session_handle)
            raise

        return cls(
            connection,
            session_handle,
            eis_fd,
            new_restore_token,
            busname,
            capabilities=granted,
        )
