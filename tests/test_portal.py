"""Unit tests for libei.portal's RemoteDesktop negotiation.

All D-Bus calls are faked -- there is deliberately no live-portal
integration test here, for the same reason test_oeffis.py has none: driving
a real xdg-desktop-portal RemoteDesktop session needs an interactive
consent dialog nothing here can click through. Manually verified working
against a real portal (see the module docstring), but manual verification
isn't automated coverage -- treat this as the least *automatically* verified
part of this package, same caveat as libei.oeffis.

FakeConnection deliberately fires the Response signal from inside
call_sync() itself, simulating a response that arrives synchronously (no
consent dialog involved, e.g. SelectDevices). That is what proves the
raceless subscribe-before-call pattern in _request() actually works: a
naive "call first, subscribe after" implementation would deadlock against
this fake, since the response would already be gone by the time it
subscribed.
"""

from __future__ import annotations

import contextlib
import os
import sys
import time
import types
from collections.abc import Iterator
from typing import Any
from unittest import mock

import pytest

from libei import portal


class FakeVariant:
    def __init__(self, signature: str, value: Any) -> None:
        self.signature = signature
        self.value = value


class FakeReply:
    def __init__(self, value: Any) -> None:
        self._value = value

    def unpack(self) -> Any:
        return self._value


class FakeUnixFDList:
    """Stands in for `Gio.UnixFDList`, with its real index semantics.

    `g_unix_fd_list_get()` treats a bad index as a *programmer error*: it
    asserts `index >= 0 && index < nfd`, logs `GLib-GIO-CRITICAL` and
    returns **-1**, without raising and without setting a `GError`
    (measured on GLib 2.90.1). An earlier version of this fake ignored its
    index and always handed back the one fd it held, which made every
    index equally valid and hid exactly the bug `_call_for_fd`'s bounds
    check exists for. `get_length()` is what that check reads -- the
    portable alternative to `lookup()`, which is GLib 2.90+ only.
    """

    def __init__(self, *fds: int) -> None:
        self._fds = list(fds)

    def get_length(self) -> int:
        return len(self._fds)

    def get(self, index: int) -> int:
        if index < 0 or index >= len(self._fds):
            return -1
        return self._fds[index]


class FakeGLibError(Exception):
    """Stands in for `GLib.Error`, which every GDBus failure arrives as.

    `domain` and `code` are what portal._is_reply_timeout reads to tell
    GDBus's own reply timeout from every other D-Bus failure. They default
    to values that match nothing, so a bare FakeGLibError still stands for
    "some other failure" as it did before.
    """

    def __init__(self, message: str = "", domain: str = "", code: int = 0) -> None:
        super().__init__(message)
        self.domain = domain
        self.code = code


class FailingDupUnixFDList(FakeUnixFDList):
    """A list that holds the fd but cannot dup it: EMFILE/ENFILE.

    The *only* way a real `g_unix_fd_list_get()` raises `GLib.Error` for an
    in-range index -- it dups the fd to hand back an owned one, and that
    dup can fail when the process is out of descriptors. Kept separate from
    FakeUnixFDList so the common fake stays honest about never raising.
    """

    def get(self, index: int) -> int:
        raise FakeGLibError("Too many open files")


_OPEN_PIPES: list[tuple[int, int]] = []


def _fresh_fd() -> int:
    """A real, closeable fd for the fake `ConnectToEIS` to hand back.

    It has to be real. `close()` calls `os.close()` on whatever it was
    given, so a fabricated number (this fake used a hardcoded 12 first)
    either raises EBADF or -- far worse, and how it went unnoticed ---
    silently closes one of the *test runner's* descriptors, because under
    pytest that number is usually a live fd. The tests passed by corrupting
    the process running them.
    """
    read_fd, write_fd = os.pipe()
    _OPEN_PIPES.append((read_fd, write_fd))
    return read_fd


@pytest.fixture(autouse=True)
def _close_fake_fds() -> Iterator[None]:
    yield
    while _OPEN_PIPES:
        for fd in _OPEN_PIPES.pop():
            # already closed by the code under test, which is the point
            with contextlib.suppress(OSError):
                os.close(fd)


class FakeMainLoop:
    """quit() is normally called synchronously, before run() is reached.

    `pending_timeout` is the escape hatch for the timeout tests: a loop
    whose quit() was never called fires whatever `GLib.timeout_add`
    registered, standing in for real GLib firing the source once the wall
    clock passes it. Without that, a fake that simply raised on an unquit
    run() could not distinguish "hung" from "timed out".
    """

    pending_timeout: Any = None
    # What GLib.timeout_add was asked to wait, so a test can check the
    # Response leg got only the time the call leg left of the deadline.
    pending_timeout_msec: int | None = None
    # A callable a test can set to model real GLib dispatching several
    # sources ready in one iteration: it runs just before the stashed
    # timeout callback, so a signal it delivers and the timeout both fire in
    # the same `run()`. Left None, `run()` behaves exactly as before.
    inject_before_timeout: Any = None

    def __init__(self) -> None:
        self._quit = False

    @classmethod
    def new(cls, _context: Any, _is_running: bool) -> FakeMainLoop:
        """The constructor that names a context."""
        return cls()

    def run(self) -> None:
        if self._quit:
            return
        callback = FakeMainLoop.pending_timeout
        if callback is not None:
            FakeMainLoop.pending_timeout = None
            inject = FakeMainLoop.inject_before_timeout
            if inject is not None:
                FakeMainLoop.inject_before_timeout = None
                inject()
            callback()
            return
        raise AssertionError("run() called before a synchronous quit()")

    def quit(self) -> None:
        self._quit = True


class FakeConnection:
    """Stands in for a Gio.DBusConnection bound to the session bus.

    signal_subscribe happens *before* call_sync in the raceless pattern
    _request() uses -- so call_sync itself computes the request path from
    the handle_token in its own parameters and fires whichever subscription
    is already registered for it, rather than the other way around.
    """

    def __init__(
        self,
        responses: dict[str, tuple[int, dict[str, Any]]] | None = None,
        version: int = 2,
        fd_responses: dict[str, int] | None = None,
        unique_name: str = ":1.99",
        handle_path: str | None = None,
    ) -> None:
        self.handle_path = handle_path
        self.responses = responses or {
            "CreateSession": (0, {"session_handle": "/session/1"}),
            "SelectDevices": (0, {}),
            "Start": (0, {"devices": 2}),
        }
        self.version = version
        self.fd_responses = fd_responses or {"ConnectToEIS": _fresh_fd()}
        self.calls: list[tuple[str, Any]] = []
        # Kept separate from `calls`, whose two-tuple shape several tests
        # compare against exactly: (method, bus name, object path, timeout).
        self.call_targets: list[tuple[str, Any, Any, Any]] = []
        # Calls made through call() rather than call_sync().
        self.unanswered: list[tuple[str, str, str]] = []
        # The Gio.DBusCallFlags each call() carried, in the same order.
        self.unanswered_flags: list[Any] = []
        self._unique_name = unique_name
        self._subscriptions: dict[str, Any] = {}
        self._pending_reply: tuple[str, int, dict[str, Any]] | None = None
        self._subscription_paths: dict[int, str] = {}
        self._next_subscription_id = 0

    def get_unique_name(self) -> str:
        return self._unique_name

    def _escaped_sender(self) -> str:
        return self._unique_name[1:].replace(".", "_")

    def call_sync(
        self,
        bus_name: Any,
        object_path: Any,
        interface: Any,
        method: str,
        parameters: FakeVariant | None,
        reply_type: Any,
        flags: Any,
        timeout: Any,
        cancellable: Any,
    ) -> FakeReply:
        # `parameters` is None for a method that takes no arguments, which
        # is exactly what real Gio expects and what Session.Close() sends.
        self.calls.append((method, None if parameters is None else parameters.value))
        self.call_targets.append((method, bus_name, object_path, timeout))
        if parameters is None:
            return FakeReply(())
        if method == "Get":
            return FakeReply((self.version,))
        *_leading, options = parameters.value
        token = options["handle_token"].value
        path = (
            f"/org/freedesktop/portal/desktop/request/{self._escaped_sender()}/{token}"
        )
        code, results = self.responses.get(method, (0, {}))
        # `handle_path` lets a test make the portal answer on a path other
        # than the one derived from handle_token -- which the spec says it
        # should not do, but real portals are free to, so the caller has to
        # listen on the returned handle too.
        answer_on = self.handle_path or path
        callback = self._subscriptions.get(answer_on)
        if callback is not None:
            callback(
                None, None, answer_on, None, "Response", FakeReply((code, results))
            )
        else:
            # Nothing is watching that path yet: _request() subscribes to
            # the returned handle only after this call returns. Stash the
            # reply so that subscription collects it, which is the order a
            # real portal's asynchronous Response arrives in anyway.
            self._pending_reply = (answer_on, code, results)
        # A Request-returning method replies with its request object path.
        return FakeReply((answer_on,))

    def call(
        self,
        bus_name: Any,
        object_path: Any,
        interface: Any,
        method: str,
        *_a: Any,
    ) -> None:
        """Log a call sent without waiting for its reply."""
        self.unanswered.append((interface, method, object_path))
        # (parameters, reply_type, flags, ...) follow the method name.
        self.unanswered_flags.append(_a[2] if len(_a) > 2 else None)

    def signal_subscribe(
        self,
        bus_name: Any,
        iface: Any,
        signal: Any,
        path: str,
        arg0: Any,
        flags: Any,
        callback: Any,
        user_data: Any,
    ) -> int:
        self._subscriptions[path] = callback
        self._next_subscription_id += 1
        self._subscription_paths[self._next_subscription_id] = path
        pending = self._pending_reply
        if pending is not None and pending[0] == path:
            self._pending_reply = None
            _path, code, results = pending
            callback(None, None, path, None, "Response", FakeReply((code, results)))
        return self._next_subscription_id

    def signal_unsubscribe(self, subscription_id: int) -> None:
        # Really removes it, as GLib does. A no-op here left each request's
        # callback registered for the next one, which then fired a stale
        # closure bound to an already-finished loop -- and the live request
        # waited out its whole timeout for a reply that had been handed to
        # its predecessor.
        path = self._subscription_paths.pop(subscription_id, None)
        if path is not None:
            self._subscriptions.pop(path, None)

    def call_with_unix_fd_list_sync(
        self,
        bus_name: Any,
        object_path: Any,
        interface: Any,
        method: str,
        parameters: FakeVariant,
        reply_type: Any,
        flags: Any,
        timeout: Any,
        fd_list: Any,
        cancellable: Any,
    ) -> tuple[FakeReply, FakeUnixFDList]:
        self.calls.append((method, parameters.value))
        self.call_targets.append((method, bus_name, object_path, timeout))
        # Index 0 against a one-fd list: the only in-range pair, and now it
        # has to be, since FakeUnixFDList models the real -1-on-bad-index.
        return FakeReply((0,)), FakeUnixFDList(self.fd_responses[method])


# `connection` is anything that quacks like a Gio.DBusConnection -- this
# module's FakeConnection and its subclasses, but also the unrelated
# FakeInputCaptureConnection in test_inputcapture.py, which implements a
# different call_sync() rather than deriving from this one's. It is only
# ever handed back out of bus_get_sync(), which is untyped either way.
def install_fake_gi(connection: Any = None) -> Any:
    gi = types.ModuleType("gi")
    gi.require_version = lambda *a, **kw: None  # type: ignore[attr-defined]
    repository = types.ModuleType("gi.repository")

    Gio = types.ModuleType("gi.repository.Gio")
    Gio.BusType = types.SimpleNamespace(SESSION=1)  # type: ignore[attr-defined]
    Gio.DBusCallFlags = types.SimpleNamespace(NONE=0, NO_AUTO_START=2)  # type: ignore[attr-defined]
    Gio.DBusSignalFlags = types.SimpleNamespace(NONE=0)  # type: ignore[attr-defined]
    # 24 is G_IO_ERROR_TIMED_OUT, the code a real call_sync() raises in the
    # g-io-error-quark domain when its reply never comes.
    Gio.IOErrorEnum = types.SimpleNamespace(TIMED_OUT=24)  # type: ignore[attr-defined]
    Gio.bus_get_sync = (  # type: ignore[attr-defined]
        lambda *a, **kw: connection or FakeConnection()
    )

    GLib = types.ModuleType("gi.repository.GLib")
    GLib.Variant = FakeVariant  # type: ignore[attr-defined]
    GLib.MainLoop = FakeMainLoop  # type: ignore[attr-defined]
    GLib.Error = FakeGLibError  # type: ignore[attr-defined]
    GLib.MainContext = types.SimpleNamespace(  # type: ignore[attr-defined]
        get_thread_default=lambda: None
    )
    GLib.VariantType = types.SimpleNamespace(  # type: ignore[attr-defined]
        new=lambda sig: sig
    )

    # timeout_add stashes the callback rather than scheduling it; only the
    # timeout tests, which never quit() the loop, actually let it fire.
    FakeMainLoop.inject_before_timeout = None

    def timeout_add(ms: int, callback: Any) -> int:
        FakeMainLoop.pending_timeout = callback
        FakeMainLoop.pending_timeout_msec = ms
        return 1

    def source_remove(_id: int) -> None:
        # Mirrors real GLib: a removed source cannot fire afterwards. Since
        # _request() always removes in a finally, this also stops a stashed
        # callback leaking from one test into the next.
        FakeMainLoop.pending_timeout = None

    GLib.timeout_add = timeout_add  # type: ignore[attr-defined]
    GLib.source_remove = source_remove  # type: ignore[attr-defined]

    repository.Gio = Gio  # type: ignore[attr-defined]
    repository.GLib = GLib  # type: ignore[attr-defined]
    gi.repository = repository  # type: ignore[attr-defined]
    return mock.patch.dict(
        sys.modules,
        {
            "gi": gi,
            "gi.repository": repository,
            "gi.repository.Gio": Gio,
            "gi.repository.GLib": GLib,
        },
    )


def test_is_available_true_when_pygobject_imports() -> None:
    with install_fake_gi():
        assert portal.is_available() is True


def test_is_available_false_when_pygobject_is_missing() -> None:
    with mock.patch.dict(sys.modules, {"gi": None}):
        assert portal.is_available() is False


def test_negotiate_without_pygobject_raises_portal_error() -> None:
    with mock.patch.dict(sys.modules, {"gi": None}):
        with pytest.raises(portal.PortalError, match="PyGObject"):
            portal.RemoteDesktopSession.negotiate()


def test_successful_negotiation_calls_every_step_in_order() -> None:
    connection = FakeConnection()
    with install_fake_gi(connection):
        session = portal.RemoteDesktopSession.negotiate(connection=connection)
    methods = [c[0] for c in connection.calls]
    assert methods == ["Get", "CreateSession", "SelectDevices", "Start", "ConnectToEIS"]
    assert session.eis_fd == connection.fd_responses["ConnectToEIS"]


def test_old_remote_desktop_version_is_refused() -> None:
    connection = FakeConnection(version=1)
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalVersionError):
            portal.RemoteDesktopSession.negotiate(connection=connection)
    # Refused before ever calling CreateSession.
    assert connection.calls == [
        ("Get", ("org.freedesktop.portal.RemoteDesktop", "version"))
    ]


def test_a_non_numeric_version_property_raises_a_portal_error() -> None:
    # `_call_sync` is given no reply_type -- as everywhere in this module --
    # so GDBus validates nothing about the shape that comes back, and every
    # other reply-consuming site checks the unpacked value before trusting
    # it. These two did not: `int(version)` on a string raised a bare
    # TypeError/ValueError, escaping the `except PortalError` that
    # docs/troubleshooting.md promises covers the negotiation.
    connection = FakeConnection(version="three")  # type: ignore[arg-type]
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            portal.RemoteDesktopSession.negotiate(connection=connection)
    assert "non-numeric version" in str(excinfo.value)
    assert excinfo.value.step == "Get"


def test_a_version_reply_of_the_wrong_shape_raises_a_portal_error() -> None:
    # The other half: a reply that does not unpack to a one-element tuple
    # raised ValueError out of the tuple assignment itself.
    class WrongShape(FakeConnection):
        def call_sync(self, *args: Any, **kwargs: Any) -> FakeReply:
            if args[3] == "Get":
                self.calls.append(("Get", None))
                return FakeReply(())
            return super().call_sync(*args, **kwargs)

    connection = WrongShape()
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            portal.RemoteDesktopSession.negotiate(connection=connection)
    assert "not that shape" in str(excinfo.value)


def test_a_bool_is_not_accepted_as_a_version() -> None:
    # bool is an int subclass, so a `True` would otherwise read as version 1
    # and be refused with the wrong error -- a version check that says "too
    # old" about a portal that answered nonsense.
    connection = FakeConnection(version=True)
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalProtocolError):
            portal.RemoteDesktopSession.negotiate(connection=connection)


def test_declined_create_session_raises_portal_denied_error() -> None:
    connection = FakeConnection(responses={"CreateSession": (1, {})})
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalDeniedError) as excinfo:
            portal.RemoteDesktopSession.negotiate(connection=connection)
    assert excinfo.value.step == "CreateSession"


def test_declined_start_raises_portal_denied_error() -> None:
    connection = FakeConnection(
        responses={
            "CreateSession": (0, {"session_handle": "/session/1"}),
            "SelectDevices": (0, {}),
            "Start": (1, {}),  # 1 == user cancelled, per the portal spec
        }
    )
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalDeniedError) as excinfo:
            portal.RemoteDesktopSession.negotiate(connection=connection)
    assert excinfo.value.step == "Start"


def test_no_persist_options_are_sent_by_default() -> None:
    connection = FakeConnection()
    with install_fake_gi(connection):
        session = portal.RemoteDesktopSession.negotiate(connection=connection)
    select = next(c for c in connection.calls if c[0] == "SelectDevices")
    assert "persist_mode" not in select[1][-1]
    assert "restore_token" not in select[1][-1]
    assert session.restore_token is None


def test_persist_mode_and_restore_token_round_trip() -> None:
    connection = FakeConnection(
        responses={
            "CreateSession": (0, {"session_handle": "/session/1"}),
            "SelectDevices": (0, {}),
            "Start": (0, {"devices": 2, "restore_token": "tok-next"}),
        }
    )
    with install_fake_gi(connection):
        session = portal.RemoteDesktopSession.negotiate(
            connection=connection,
            restore_token="tok-old",
            persist_mode=portal.PersistMode.UNTIL_REVOKED,
        )
    select = next(c for c in connection.calls if c[0] == "SelectDevices")
    assert select[1][-1]["persist_mode"].value == 2
    assert select[1][-1]["restore_token"].value == "tok-old"
    # Single-use: the fresh token replaces the one that was presented.
    assert session.restore_token == "tok-next"


@pytest.mark.parametrize("bad", [123, True, ("tok",)])
def test_a_non_string_restore_token_raises_typed_and_closes_the_session(
    bad: Any,
) -> None:
    # restore_token is annotated `str | None` and documented as the thing a
    # caller stores and hands back next run, so a non-string from the
    # portal either crashed that later negotiation (packing the `s`
    # variant) or poisoned the caller's token store -- the one
    # portal-supplied value still stored unvalidated. It now raises the
    # family's typed error, from inside the region whose failures close
    # the approved session.
    connection = FakeConnection(
        responses={
            "CreateSession": (0, {"session_handle": "/session/1"}),
            "SelectDevices": (0, {}),
            "Start": (0, {"devices": 2, "restore_token": bad}),
        }
    )
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            portal.RemoteDesktopSession.negotiate(
                connection=connection,
                persist_mode=portal.PersistMode.UNTIL_REVOKED,
            )
    assert excinfo.value.step == "Start"
    assert excinfo.value.detail is not None
    assert _closed_sessions(connection) == ["/session/1"]


def test_devices_bitmask_is_forwarded_to_select_devices() -> None:
    connection = FakeConnection()
    with install_fake_gi(connection):
        portal.RemoteDesktopSession.negotiate(
            connection=connection,
            devices=portal.DeviceType.POINTER,
        )
    select = next(c for c in connection.calls if c[0] == "SelectDevices")
    assert select[1][-1]["types"].value == int(portal.DeviceType.POINTER)


def test_no_screencast_source_is_ever_requested() -> None:
    connection = FakeConnection()
    with install_fake_gi(connection):
        portal.RemoteDesktopSession.negotiate(connection=connection)
    methods = [c[0] for c in connection.calls]
    assert "SelectSources" not in methods
    assert "OpenPipeWireRemote" not in methods


def test_a_response_on_the_returned_handle_is_still_seen() -> None:
    # The spec says the handle a call returns matches the path derived from
    # our own handle_token, but a portal is free to hand back something
    # else. Listening only on the derived path means such a Response is
    # never seen and the request burns its whole timeout for nothing.
    connection = FakeConnection(
        handle_path="/org/freedesktop/portal/desktop/request/x/y"
    )
    with install_fake_gi(connection):
        session = portal.RemoteDesktopSession.negotiate(
            connection=connection, timeout=5
        )
    methods = [c[0] for c in connection.calls]
    assert methods == ["Get", "CreateSession", "SelectDevices", "Start", "ConnectToEIS"]
    assert session.eis_fd == connection.fd_responses["ConnectToEIS"]


def test_a_synchronous_response_does_not_deadlock_the_loop() -> None:
    # quit() on a loop that is not running yet does not stop the later
    # run(). A Response delivered during call_sync -- which is exactly what
    # this fake does -- would therefore block forever on a reply already in
    # hand, were the loop not guarded by `if not result`. The fake's run()
    # raises rather than blocking, so an unguarded loop fails loudly here.
    connection = FakeConnection()
    with install_fake_gi(connection):
        session = portal.RemoteDesktopSession.negotiate(connection=connection)
    assert session.restore_token is None


def test_default_devices_asks_for_every_type_not_zero() -> None:
    # ALL_DEVICES is liboeffis's sentinel and is literally 0, which the
    # portal reads as *no* device types -- a session that negotiates fine
    # and then never resumes a device. It must be translated on the way out.
    connection = FakeConnection()
    with install_fake_gi(connection):
        portal.RemoteDesktopSession.negotiate(connection=connection)
    select = next(c for c in connection.calls if c[0] == "SelectDevices")
    types = select[1][-1]["types"].value
    assert types != 0
    assert types == (
        portal.DeviceType.KEYBOARD
        | portal.DeviceType.POINTER
        | portal.DeviceType.TOUCHSCREEN
    )


def test_explicit_all_devices_is_translated_too() -> None:
    connection = FakeConnection()
    with install_fake_gi(connection):
        portal.RemoteDesktopSession.negotiate(
            connection=connection, devices=portal.DeviceType.ALL_DEVICES
        )
    select = next(c for c in connection.calls if c[0] == "SelectDevices")
    assert select[1][-1]["types"].value != 0


def test_create_session_carries_a_session_handle_token() -> None:
    # Omitting it crashes xdg-desktop-portal 1.22.1 outright -- SIGABRT,
    # "assertion failed: (session->token != NULL)" -- and it is a *different*
    # token from the handle_token _request() injects on its own, so a
    # CreateSession that carries one and not the other still looks right.
    connection = FakeConnection()
    with install_fake_gi(connection):
        portal.RemoteDesktopSession.negotiate(connection=connection)
    create = next(c for c in connection.calls if c[0] == "CreateSession")
    options = create[1][-1]
    assert options["session_handle_token"].value
    assert options["handle_token"].value


def test_restore_token_without_persist_mode_is_refused() -> None:
    # The portal consumes a restore token on use and only mints a new one
    # when persistence was asked for, so this combination would spend the
    # caller's saved token and hand back None -- silently ending the
    # persistence they plainly meant to keep.
    connection = FakeConnection()
    with install_fake_gi(connection):
        with pytest.raises(ValueError, match="persist_mode"):
            portal.RemoteDesktopSession.negotiate(
                connection=connection, restore_token="tok-old"
            )
    # Refused before touching the bus at all.
    assert connection.calls == []


def test_dbus_failure_is_wrapped_in_portal_error() -> None:
    # No session bus, or no portal implementation behind the name, both
    # arrive as GLib.Error -- which must not escape `except PortalError`.
    class ExplodingConnection(FakeConnection):
        def call_sync(self, *a: Any, **kw: Any) -> FakeReply:
            raise FakeGLibError("org.freedesktop.DBus.Error.ServiceUnknown")

    connection = ExplodingConnection()
    with install_fake_gi(connection):
        with pytest.raises(
            portal.PortalError, match=r"ServiceUnknown.*xdg-desktop-portal"
        ):
            portal.RemoteDesktopSession.negotiate(connection=connection)


def test_request_that_never_answers_times_out() -> None:
    # A portal that accepts the call and then dies sends no Response and no
    # error. Without a bounded loop the calling thread waits forever, with
    # nothing to poll -- the one thing Oeffis's pollable fd would avoid.
    class SilentConnection(FakeConnection):
        def call_sync(
            self,
            bus_name: Any,
            object_path: Any,
            interface: Any,
            method: str,
            parameters: FakeVariant | None,
            reply_type: Any,
            flags: Any,
            timeout: Any,
            cancellable: Any,
        ) -> FakeReply:
            self.calls.append(
                (method, None if parameters is None else parameters.value)
            )
            if method == "Get":
                return FakeReply((self.version,))
            return FakeReply(())  # accepted, but no Response ever fires

    connection = SilentConnection()
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalTimeoutError) as excinfo:
            portal.RemoteDesktopSession.negotiate(connection=connection, timeout=0.01)
    assert excinfo.value.step == "CreateSession"
    assert excinfo.value.timeout == 0.01


def test_request_does_not_double_remove_the_timeout_source_on_timeout() -> None:
    # The same bug already fixed in _wait_for_signal (see
    # test_inputcapture.py's test of the same name): on_timeout() returning
    # False already deregisters a one-shot GLib timeout source, so calling
    # GLib.source_remove on it again logs a real "Source ID N was not found
    # when attempting to remove it" warning. _request() had this fixed only
    # in its sibling, never here, even though _request is the far more
    # heavily used of the two (CreateSession, SelectDevices, Start, GetZones,
    # SetPointerBarriers all go through it) -- so this is the single most
    # realistic timeout scenario in the module: a consent dialog nobody
    # answers. The fake source_remove doesn't model an already-deregistered
    # source (it just clears pending_timeout either way), so only asserting
    # the call was never made catches this.
    class SilentConnection(FakeConnection):
        def call_sync(
            self,
            bus_name: Any,
            object_path: Any,
            interface: Any,
            method: str,
            parameters: FakeVariant | None,
            reply_type: Any,
            flags: Any,
            timeout: Any,
            cancellable: Any,
        ) -> FakeReply:
            self.calls.append(
                (method, None if parameters is None else parameters.value)
            )
            if method == "Get":
                return FakeReply((self.version,))
            return FakeReply(())  # accepted, but no Response ever fires

    connection = SilentConnection()
    with install_fake_gi(connection):
        glib = sys.modules["gi.repository.GLib"]
        with mock.patch.object(glib, "source_remove") as source_remove:
            with pytest.raises(portal.PortalTimeoutError):
                portal.RemoteDesktopSession.negotiate(
                    connection=connection, timeout=0.01
                )
    source_remove.assert_not_called()


class RawResponseConnection(FakeConnection):
    """Fires every Request's Response with a verbatim payload tuple.

    FakeConnection always answers in the spec's ``(u response, a{sv}
    results)`` shape; this is how a test hands `_request()` a Response a
    spec-conforming portal cannot send -- the same job
    ``pending_activated_raw`` does for the session signals in
    test_inputcapture.py's FakeInputCaptureConnection.
    """

    def __init__(self, raw: tuple[Any, ...], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._raw = raw

    def call_sync(
        self,
        bus_name: Any,
        object_path: Any,
        interface: Any,
        method: str,
        parameters: FakeVariant | None,
        reply_type: Any,
        flags: Any,
        timeout: Any,
        cancellable: Any,
    ) -> FakeReply:
        self.calls.append((method, None if parameters is None else parameters.value))
        self.call_targets.append((method, bus_name, object_path, timeout))
        if parameters is None:
            return FakeReply(())
        if method == "Get":
            return FakeReply((self.version,))
        *_leading, options = parameters.value
        token = options["handle_token"].value
        path = (
            f"/org/freedesktop/portal/desktop/request/{self._escaped_sender()}/{token}"
        )
        # The subscribe-before-call pattern guarantees this is registered.
        callback = self._subscriptions[path]
        callback(None, None, path, None, "Response", FakeReply(self._raw))
        return FakeReply((path,))


def test_a_wrong_arity_response_raises_a_typed_error() -> None:
    # Before the shape check, unpacking this raised ValueError *inside* the
    # GLib signal callback -- where PyGI prints the traceback to stderr and
    # swallows it, so no reply was ever recorded and the step silently
    # degraded to a full-timeout PortalTimeoutError. Same hardening the
    # session signals got in _wait_for_signal (see test_inputcapture.py's
    # test_a_malformed_activated_payload_raises_a_typed_error).
    connection = RawResponseConnection((0,))
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            portal.RemoteDesktopSession.negotiate(connection=connection, timeout=0.01)
    # `.step` is the method name, matching the PortalTimeoutError and
    # PortalDeniedError raised for the same call.
    assert excinfo.value.step == "CreateSession"
    assert excinfo.value.payload == (0,)
    # The default shape message names the *signal* payload shape, which
    # would misdescribe a Response -- _request always passes its own.
    assert excinfo.value.detail is not None


def test_a_non_integer_response_code_raises_a_typed_error() -> None:
    # Arity-valid, but the response code is not the spec's `u`. Letting it
    # through would misreport the step: `code != 0` on a string is simply
    # True, which reads as PortalDeniedError -- "the user declined" -- for
    # what is actually a non-conforming portal.
    connection = RawResponseConnection(("denied", {}))
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            portal.RemoteDesktopSession.negotiate(connection=connection, timeout=0.01)
    assert excinfo.value.step == "CreateSession"
    assert excinfo.value.payload == ("denied", {})


def test_a_non_dict_response_results_raises_a_typed_error() -> None:
    # The other failure mode of unpacking on faith: a two-element payload
    # whose `results` is not a dict sailed through _request and crashed the
    # *caller's* results.get() with a raw AttributeError -- past `except
    # PortalError`. FakeConnection fires whatever `responses` holds, so no
    # raw-payload subclass is needed for this one.
    responses: dict[str, Any] = {"CreateSession": (0, "not-a-dict")}
    connection = FakeConnection(responses=responses)
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            portal.RemoteDesktopSession.negotiate(connection=connection, timeout=0.01)
    assert excinfo.value.step == "CreateSession"
    assert excinfo.value.payload == (0, "not-a-dict")


def test_a_response_and_the_deadline_in_one_poll_return_the_reply() -> None:
    # GLib dispatches every source ready in one main-context iteration
    # regardless of an earlier loop.quit(), so a Response can land in the
    # same poll as the request's deadline. on_response records the reply
    # and quits; on_timeout still runs, must see the wait already settled
    # rather than overwrite a delivered reply with PortalTimeoutError, and
    # must not have the finally block remove the source its own False
    # return already deregistered. The same race _wait_for_signal already
    # handles -- see test_inputcapture.py's
    # test_a_signal_and_the_deadline_in_one_poll_do_not_double_remove_the_source.
    class FirstRequestSilentConnection(FakeConnection):
        """Leaves the first Request unanswered, for the test to deliver."""

        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.race_path: str | None = None
            self.race_reply: tuple[int, dict[str, Any]] | None = None

        def call_sync(
            self,
            bus_name: Any,
            object_path: Any,
            interface: Any,
            method: str,
            parameters: FakeVariant | None,
            reply_type: Any,
            flags: Any,
            timeout: Any,
            cancellable: Any,
        ) -> FakeReply:
            if self.race_path is not None or parameters is None or method == "Get":
                return super().call_sync(
                    bus_name,
                    object_path,
                    interface,
                    method,
                    parameters,
                    reply_type,
                    flags,
                    timeout,
                    cancellable,
                )
            self.calls.append((method, parameters.value))
            self.call_targets.append((method, bus_name, object_path, timeout))
            *_leading, options = parameters.value
            token = options["handle_token"].value
            sender = self._escaped_sender()
            self.race_path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
            self.race_reply = self.responses.get(method, (0, {}))
            return FakeReply((self.race_path,))

    connection = FirstRequestSilentConnection()

    def deliver_response() -> None:
        assert connection.race_path is not None
        assert connection.race_reply is not None
        code, results = connection.race_reply
        connection._subscriptions[connection.race_path](
            None,
            None,
            connection.race_path,
            None,
            "Response",
            FakeReply((code, results)),
        )

    with install_fake_gi(connection):
        glib = sys.modules["gi.repository.GLib"]
        FakeMainLoop.inject_before_timeout = deliver_response
        with mock.patch.object(glib, "source_remove") as source_remove:
            session = portal.RemoteDesktopSession.negotiate(
                connection=connection, timeout=5.0
            )
    # The delivered reply wins -- negotiation ran every step to completion
    # instead of raising PortalTimeoutError at CreateSession -- and the
    # source the firing on_timeout already removed is not removed again.
    assert session is not None
    methods = [c[0] for c in connection.calls]
    assert methods == ["Get", "CreateSession", "SelectDevices", "Start", "ConnectToEIS"]
    source_remove.assert_not_called()


def test_close_closes_an_unclaimed_eis_fd() -> None:
    # The fd arrives dup'd and owned. If nobody ever reads `eis_fd` (so it
    # was never handed to a Sender, which would close it itself), nothing
    # else will -- close() must, or a reconnect loop leaks to EMFILE.
    read_fd, write_fd = os.pipe()
    connection = FakeConnection(fd_responses={"ConnectToEIS": read_fd})
    try:
        with install_fake_gi(connection):
            session = portal.RemoteDesktopSession.negotiate(connection=connection)
            session.close()
        with pytest.raises(OSError):
            os.fstat(read_fd)
    finally:
        # expected: close() should already have closed it
        with contextlib.suppress(OSError):
            os.close(read_fd)
        os.close(write_fd)


def test_close_leaves_a_claimed_eis_fd_alone() -> None:
    # The mirror image: once `eis_fd` has been read, ownership passed to the
    # caller (typically straight into Sender.create_for_fd, which closes it
    # itself), so close() must not double-close it.
    read_fd, write_fd = os.pipe()
    connection = FakeConnection(fd_responses={"ConnectToEIS": read_fd})
    try:
        with install_fake_gi(connection):
            session = portal.RemoteDesktopSession.negotiate(connection=connection)
            assert session.eis_fd == read_fd
            session.close()
        os.fstat(read_fd)  # still open -- proves close() left it alone
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_close_ends_the_portal_session() -> None:
    # The portal session lives in xdg-desktop-portal and outlives this
    # object; without Session.Close() a long-running process accumulates
    # live sessions. The shared bus connection does not clean them up.
    connection = FakeConnection()
    with install_fake_gi(connection):
        session = portal.RemoteDesktopSession.negotiate(connection=connection)
        session.close()
    assert ("Close", None) in [(c[0], c[1]) for c in connection.calls]


def test_close_is_idempotent() -> None:
    connection = FakeConnection()
    with install_fake_gi(connection):
        session = portal.RemoteDesktopSession.negotiate(connection=connection)
        session.close()
        session.close()
    closes = [c for c in connection.calls if c[0] == "Close"]
    assert len(closes) == 1


def test_a_failing_close_of_the_eis_fd_does_not_raise_out_of_cleanup() -> None:
    """The sender-side twin of the InputCapture test of the same name.

    `close()` runs from `__exit__`, so an `OSError` from `os.close` escaping
    here would replace whatever exception was already unwinding through the
    `with` block. Injected, because neither a portal nor a real fd produces
    it on this path.
    """
    connection = FakeConnection()
    with install_fake_gi(connection):
        session = portal.RemoteDesktopSession.negotiate(connection=connection)
        with mock.patch("os.close", side_effect=OSError(9, "Bad file descriptor")):
            session.close()  # must not raise
    # The portal half of cleanup still ran: a failed fd close is not allowed
    # to abandon the Session.Close() that ends the portal's own session.
    assert "Close" in [c[0] for c in connection.calls]
    with pytest.raises(portal.PortalError):
        _ = session.eis_fd


def test_an_unreachable_session_bus_is_reported_as_a_portal_error() -> None:
    """`negotiate()` with no connection asks the bus for itself, and that can fail.

    Every other test hands a connection in, which is why this was uncovered.
    The failure must arrive as this package's own `PortalError`, not as a Gio
    type a caller would need gi imported to catch.
    """
    connection = FakeConnection()
    with install_fake_gi(connection):
        sys.modules["gi.repository.Gio"].bus_get_sync = mock.Mock(  # type: ignore[attr-defined]
            side_effect=FakeGLibError("no session bus in this environment")
        )
        with pytest.raises(portal.PortalError) as caught:
            portal.RemoteDesktopSession.negotiate()
    assert "cannot reach the session bus" in str(caught.value)


def test_context_manager_closes_on_exit() -> None:
    connection = FakeConnection()
    with install_fake_gi(connection):
        with portal.RemoteDesktopSession.negotiate(connection=connection) as session:
            assert session.restore_token is None
        methods = [c[0] for c in connection.calls]
    assert "Close" in methods


def test_eis_fd_after_close_raises() -> None:
    connection = FakeConnection()
    with install_fake_gi(connection):
        session = portal.RemoteDesktopSession.negotiate(connection=connection)
        session.close()
        with pytest.raises(portal.PortalError, match="closed"):
            _ = session.eis_fd


def test_a_failed_session_close_does_not_propagate() -> None:
    # close() runs during cleanup, often on a session the portal has already
    # dropped. There is nothing a caller could do with the failure.
    class CloseFailsConnection(FakeConnection):
        def call_sync(
            self,
            bus_name: Any,
            object_path: Any,
            interface: Any,
            method: str,
            parameters: Any,
            reply_type: Any,
            flags: Any,
            timeout: Any,
            cancellable: Any,
        ) -> FakeReply:
            if method == "Close":
                raise FakeGLibError("session already gone")
            return super().call_sync(
                bus_name,
                object_path,
                interface,
                method,
                parameters,
                reply_type,
                flags,
                timeout,
                cancellable,
            )

    connection = CloseFailsConnection()
    with install_fake_gi(connection):
        session = portal.RemoteDesktopSession.negotiate(connection=connection)
        session.close()  # must not raise


def _closed_sessions(connection: FakeConnection) -> list[Any]:
    """Object paths ``Session.Close()`` was called on, in order."""
    return [call[2] for call in connection.call_targets if call[0] == "Close"]


class _SilentAfterCreateConnection(FakeConnection):
    """Answers CreateSession, then accepts Start and never responds.

    Stands in for a portal that dies (or a compositor whose dialog never
    returns) after a session already exists -- the case where a caller is
    left holding nothing at all, since `negotiate` raises rather than
    returning the object whose `close()` would clean up.
    """

    def call_sync(
        self,
        bus_name: Any,
        object_path: Any,
        interface: Any,
        method: str,
        parameters: FakeVariant | None,
        reply_type: Any,
        flags: Any,
        timeout: Any,
        cancellable: Any,
    ) -> FakeReply:
        if method == "Start":
            self.calls.append((method, parameters.value if parameters else None))
            self.call_targets.append((method, bus_name, object_path, timeout))
            return FakeReply(())  # accepted, but no Response ever fires
        return super().call_sync(
            bus_name,
            object_path,
            interface,
            method,
            parameters,
            reply_type,
            flags,
            timeout,
            cancellable,
        )


def test_a_declined_select_devices_closes_the_portal_session() -> None:
    # CreateSession has already created a session inside xdg-desktop-portal
    # by this point, and nothing else will ever close it: negotiate() raises
    # instead of returning the object whose close() would, and the session
    # outlives the failure on the shared session-bus connection.
    connection = FakeConnection(
        responses={
            "CreateSession": (0, {"session_handle": "/session/1"}),
            "SelectDevices": (1, {}),
        }
    )
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalDeniedError):
            portal.RemoteDesktopSession.negotiate(connection=connection)
    assert _closed_sessions(connection) == ["/session/1"]


def test_a_declined_start_closes_the_portal_session() -> None:
    # The most likely failure of the lot: the user says no to the consent
    # dialog. An approved-then-declined session left open is a grant the
    # portal keeps listing for a process that gave up on it.
    connection = FakeConnection(
        responses={
            "CreateSession": (0, {"session_handle": "/session/1"}),
            "SelectDevices": (0, {}),
            "Start": (1, {}),
        }
    )
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalDeniedError):
            portal.RemoteDesktopSession.negotiate(connection=connection)
    assert _closed_sessions(connection) == ["/session/1"]


def test_a_timed_out_request_closes_the_portal_session() -> None:
    connection = _SilentAfterCreateConnection()
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalTimeoutError) as excinfo:
            portal.RemoteDesktopSession.negotiate(connection=connection, timeout=0.01)
    assert excinfo.value.step == "Start"
    # Sent, not waited for: this portal has just failed to answer, and a
    # blocking Close would add GDBus's 25 seconds to the caller's timeout.
    assert _closed_sessions(connection) == []
    assert (portal._SESSION_INTERFACE, "Close", "/session/1") in connection.unanswered


def _closed_requests(connection: FakeConnection) -> list[str]:
    """The request paths Request.Close() was sent to."""
    return [
        path
        for interface, method, path in connection.unanswered
        if (interface, method) == (portal._REQUEST_INTERFACE, "Close")
    ]


def _start_request_path(connection: FakeConnection) -> str:
    """The request path Start's own handle_token gives."""
    parameters = next(c[1] for c in connection.calls if c[0] == "Start")
    token = parameters[-1]["handle_token"].value
    sender = connection._escaped_sender()
    return f"/org/freedesktop/portal/desktop/request/{sender}/{token}"


@pytest.mark.parametrize("ending", [None, KeyboardInterrupt])
def test_an_unanswered_request_is_cancelled(
    ending: type[BaseException] | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Closing the session is not enough: the request is an object of its own,
    # and the dialog it put up could still be approved by a user looking at
    # it after the caller had given up.
    connection = _SilentAfterCreateConnection()
    if ending is not None:

        def interrupted(_loop: Any) -> None:
            raise ending

        monkeypatch.setattr(FakeMainLoop, "run", interrupted)
    # CreateSession is answered during the call, so only Start reaches run().
    with install_fake_gi(connection):
        with pytest.raises(ending or portal.PortalTimeoutError):
            portal.RemoteDesktopSession.negotiate(connection=connection, timeout=0.01)
    assert _closed_requests(connection) == [_start_request_path(connection)]
    # NO_AUTO_START: the Close goes to the portal's well-known name, and a
    # plain call would respawn a portal that had died rather than merely
    # failing to deliver.
    assert set(connection.unanswered_flags) == {2}


def test_a_request_whose_call_times_out_is_cancelled_too() -> None:
    # No reply means no handle, but the portal may have taken the call all
    # the same, so the path the handle_token gives is the one to close.
    class StartNeverReplies(_SilentAfterCreateConnection):
        def call_sync(self, *args: Any) -> FakeReply:
            reply = super().call_sync(*args)
            if args[3] == "Start":
                raise FakeGLibError(
                    "Timeout was reached", domain="g-io-error-quark", code=24
                )
            return reply

    connection = StartNeverReplies()
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalTimeoutError):
            portal.RemoteDesktopSession.negotiate(connection=connection)
    assert _closed_requests(connection) == [_start_request_path(connection)]


def test_an_answered_request_is_not_cancelled() -> None:
    # The portal removes a request once it has answered; closing it then
    # would only earn an error reply.
    connection = FakeConnection(responses={"CreateSession": (1, {})})
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalDeniedError):
            portal.RemoteDesktopSession.negotiate(connection=connection)
        answered = FakeConnection()
        portal.RemoteDesktopSession.negotiate(connection=answered)
    assert connection.unanswered == []
    # The success path closes nothing either: every one of its requests was
    # answered. Asserted on its own connection, so a Close sneaking into the
    # happy path cannot hide behind the denied one's bookkeeping.
    assert answered.unanswered == []


def test_a_failed_request_call_sends_no_close() -> None:
    # ServiceUnknown and friends mean the method call itself failed: no
    # request object was ever created, so there is nothing to close -- and
    # a Close fired anyway, addressed to the portal's well-known name,
    # could D-Bus-activate a portal that has just died.
    class FailingStartConnection(FakeConnection):
        def call_sync(self, *args: Any, **kwargs: Any) -> FakeReply:
            if args[3] == "Start":
                raise FakeGLibError("The name is not activatable")
            return super().call_sync(*args, **kwargs)

    connection = FailingStartConnection()
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalError):
            portal.RemoteDesktopSession.negotiate(connection=connection)
    assert _closed_requests(connection) == []
    # The approved session itself is still cleaned up, as ever.
    assert _closed_sessions(connection)


def test_a_failed_connect_to_eis_closes_the_portal_session() -> None:
    # The last step, and the one with no Request of its own: a session that
    # was fully approved and then failed to hand back an EIS fd is still a
    # session, and still has to be closed.
    class NoEisConnection(FakeConnection):
        def call_with_unix_fd_list_sync(
            self, *args: Any, **kwargs: Any
        ) -> tuple[FakeReply, FakeUnixFDList]:
            raise FakeGLibError("org.freedesktop.DBus.Error.Failed")

    connection = NoEisConnection()
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalError, match="D-Bus"):
            portal.RemoteDesktopSession.negotiate(connection=connection)
    assert _closed_sessions(connection) == ["/session/1"]


class _FixedFdReplyConnection(FakeConnection):
    """A FakeConnection whose ConnectToEIS reply is dictated per test.

    `ConnectToEIS` is specified as returning `(h)` -- an *index* into an fd
    list the reply carries out-of-band -- and the three ways that pair can
    disagree are what the tests below drive. Each subclass fixes
    `reply_index` and `out_fd_list` (`None` modelling the nullable out
    list) and changes nothing else about the negotiation, so what the
    assertion sees is only the fd-reply handling.
    """

    reply_index: int = 0
    out_fd_list: Any = None

    def call_with_unix_fd_list_sync(
        self,
        bus_name: Any,
        object_path: Any,
        interface: Any,
        method: str,
        parameters: FakeVariant,
        reply_type: Any,
        flags: Any,
        timeout: Any,
        fd_list: Any,
        cancellable: Any,
    ) -> tuple[FakeReply, Any]:
        self.calls.append((method, parameters.value))
        self.call_targets.append((method, bus_name, object_path, timeout))
        return FakeReply((self.reply_index,)), self.out_fd_list


def test_connect_to_eis_with_no_out_fd_list_raises_typed() -> None:
    # GDBusProxy/GDBusConnection's out fd list is nullable: a well-formed
    # `(h)` reply that attached no fds at all arrives as None. Dereferencing
    # that used to raise AttributeError ('NoneType' object has no attribute
    # 'get') from inside negotiate(), which no `except PortalError` catches.
    class NoFdListConnection(_FixedFdReplyConnection):
        out_fd_list = None

    connection = NoFdListConnection()
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            portal.RemoteDesktopSession.negotiate(connection=connection)
    assert excinfo.value.step == "ConnectToEIS"
    assert excinfo.value.payload == 0
    assert "attached no fd list" in str(excinfo.value)
    # The session was approved before this failed, so it still has to be
    # closed on the way out.
    assert _closed_sessions(connection) == ["/session/1"]


def test_connect_to_eis_with_an_out_of_range_fd_index_raises_typed() -> None:
    # The case the previous version of this test got wrong. An out-of-range
    # index is a *programmer error* to g_unix_fd_list_get(): it logs
    # GLib-GIO-CRITICAL and returns -1 without raising and without setting a
    # GError (measured, GLib 2.90.1). So nothing is thrown to catch -- the -1
    # simply flowed out as the EIS fd, and ei.Sender.create_for_fd() has no
    # guard against a negative one. Only a bounds check against get_length()
    # catches this, which is why this test fails against the pre-fix
    # _call_for_fd: it returned -1 and negotiate() succeeded.
    class OutOfRangeConnection(_FixedFdReplyConnection):
        reply_index = 1  # one past the end of the one-fd list below

    connection = OutOfRangeConnection()
    connection.out_fd_list = FakeUnixFDList(_fresh_fd())
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            portal.RemoteDesktopSession.negotiate(connection=connection)
    assert excinfo.value.step == "ConnectToEIS"
    assert excinfo.value.payload == 1
    # The message has to name both numbers: an index alone does not say
    # whether it was one past the end or wildly wrong.
    assert "index 1, 1 fd(s) attached" in str(excinfo.value)
    assert _closed_sessions(connection) == ["/session/1"]


def test_connect_to_eis_raises_typed_when_duplicating_the_fd_fails() -> None:
    # The one real GLib.Error from an *in-range* get(): the function dups the
    # fd to hand back an owned one, and the dup fails at EMFILE/ENFILE. Left
    # bare it would reach the caller as the raw GLib type, past every
    # `except PortalError`. The message must say what it is -- fd exhaustion
    # -- and not "no matching fd", which is the case the bounds check above
    # already took.
    class ExhaustedFdConnection(_FixedFdReplyConnection):
        reply_index = 0

    connection = ExhaustedFdConnection()
    connection.out_fd_list = FailingDupUnixFDList(_fresh_fd())
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            portal.RemoteDesktopSession.negotiate(connection=connection)
    assert excinfo.value.step == "ConnectToEIS"
    assert excinfo.value.payload == 0
    assert "out of file descriptors" in str(excinfo.value)
    assert _closed_sessions(connection) == ["/session/1"]


def test_connect_to_eis_resolves_the_index_against_the_fd_list() -> None:
    # The happy path, with the index doing real work: two fds attached and
    # the reply naming the *second*, so an implementation that bounds-checked
    # and then returned the wrong element -- or hardcoded index 0, which
    # every other test in this file would still pass -- is caught.
    wanted = _fresh_fd()

    class TwoFdConnection(_FixedFdReplyConnection):
        reply_index = 1

    connection = TwoFdConnection()
    connection.out_fd_list = FakeUnixFDList(_fresh_fd(), wanted)
    with install_fake_gi(connection):
        session = portal.RemoteDesktopSession.negotiate(connection=connection)
        assert session.eis_fd == wanted
        session.close()
    assert _closed_sessions(connection) == ["/session/1"]


def test_an_interrupted_consent_dialog_closes_the_portal_session() -> None:
    # Why the cleanup catches BaseException: Start blocks on a user, so
    # Ctrl-C during that wait is a routine way out of negotiate() -- and it
    # strands an approved session exactly as a decline does.
    class InterruptedConnection(FakeConnection):
        def call_sync(
            self,
            bus_name: Any,
            object_path: Any,
            interface: Any,
            method: str,
            parameters: FakeVariant | None,
            reply_type: Any,
            flags: Any,
            timeout: Any,
            cancellable: Any,
        ) -> FakeReply:
            if method == "Start":
                raise KeyboardInterrupt
            return super().call_sync(
                bus_name,
                object_path,
                interface,
                method,
                parameters,
                reply_type,
                flags,
                timeout,
                cancellable,
            )

    connection = InterruptedConnection()
    with install_fake_gi(connection):
        with pytest.raises(KeyboardInterrupt):
            portal.RemoteDesktopSession.negotiate(connection=connection)
    assert _closed_sessions(connection) == ["/session/1"]


def test_a_successful_negotiation_closes_nothing() -> None:
    # The other half of the cleanup: a session that negotiated fine belongs
    # to the caller until they close it.
    connection = FakeConnection()
    with install_fake_gi(connection):
        session = portal.RemoteDesktopSession.negotiate(connection=connection)
        assert _closed_sessions(connection) == []
        session.close()
    assert _closed_sessions(connection) == ["/session/1"]


def test_a_missing_session_handle_raises_portal_error_and_closes() -> None:
    # Approved, but with nothing to address the rest of the sequence to.
    # A direct index would raise KeyError straight past `except PortalError`.
    connection = FakeConnection(responses={"CreateSession": (0, {})})
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalError, match="session_handle"):
            portal.RemoteDesktopSession.negotiate(connection=connection)
    # This used to assert *nothing* was closed, on the reasoning that no
    # handle means no session. That was wrong: `code == 0` is the portal
    # saying the user approved and the session was created, so a reply
    # without a readable handle strands a live remote-control grant for the
    # rest of the login session. Closed by the path the spec derives from
    # our own session_handle_token, exactly as the CreateSession2 path does
    # for the same class of unreadable reply.
    create = next(call for call in connection.calls if call[0] == "CreateSession")
    token = create[1][-1]["session_handle_token"].value
    assert _closed_sessions(connection) == [
        f"/org/freedesktop/portal/desktop/session/1_99/{token}"
    ]


def test_the_session_is_closed_on_the_bus_name_it_was_negotiated_on() -> None:
    # A session created on an alternate portal name has to be closed on
    # that same name; sending Session.Close() to the default bus name
    # reaches a portal that never heard of this session.
    connection = FakeConnection()
    with install_fake_gi(connection):
        session = portal.RemoteDesktopSession.negotiate(
            connection=connection, busname="org.example.Portal"
        )
        session.close()
    closes = [call for call in connection.call_targets if call[0] == "Close"]
    assert [call[1] for call in closes] == ["org.example.Portal"]


def test_a_failed_negotiation_closes_on_the_bus_name_it_used() -> None:
    connection = FakeConnection(
        responses={
            "CreateSession": (0, {"session_handle": "/session/1"}),
            "SelectDevices": (1, {}),
        }
    )
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalDeniedError):
            portal.RemoteDesktopSession.negotiate(
                connection=connection, busname="org.example.Portal"
            )
    closes = [call for call in connection.call_targets if call[0] == "Close"]
    assert [call[1] for call in closes] == ["org.example.Portal"]


def test_every_negotiation_call_is_bounded_by_the_callers_timeout() -> None:
    # GDBus's -1 is not "no timeout" (that is G_MAXINT) but GIO's own 25s
    # default -- a number this module never chose and a caller cannot see.
    # Every leg carries the timeout the caller asked for instead, including
    # ConnectToEIS, which returns no Request and so has no Response leg of
    # its own for the nested loop to bound.
    connection = FakeConnection()
    with install_fake_gi(connection):
        portal.RemoteDesktopSession.negotiate(connection=connection, timeout=12.0)
    timeouts = {call[0]: call[3] for call in connection.call_targets}
    assert timeouts["Get"] == 12_000
    assert timeouts["ConnectToEIS"] == 12_000
    # The Request-returning legs draw on a shared deadline, so they get at
    # most the full timeout, never more, and never GIO's default.
    for method in ("CreateSession", "SelectDevices", "Start"):
        assert 0 < timeouts[method] <= 12_000


def test_the_response_wait_gets_only_what_the_call_leg_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One deadline covers the whole round trip. Bounding each leg by the
    # full timeout separately would let a request that spent 4s getting its
    # handle wait another 10s for the Response -- 14 seconds, asked for 10.
    class Clock:
        def __init__(self) -> None:
            self.now = 100.0

        def __call__(self) -> float:
            return self.now

    clock = Clock()

    class SlowCallConnection(_SilentAfterCreateConnection):
        """Takes 4s to answer Start, then never sends a Response."""

        def call_sync(self, *args: Any, **kwargs: Any) -> FakeReply:
            reply = super().call_sync(*args, **kwargs)
            if args[3] == "Start":
                clock.now += 4.0
            return reply

    # portal.py reads the stdlib clock directly, so this is the one to
    # replace -- and replacing it beats sleeping for the real 4 seconds.
    monkeypatch.setattr(time, "monotonic", clock)
    connection = SlowCallConnection()
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalTimeoutError):
            portal.RemoteDesktopSession.negotiate(connection=connection, timeout=10.0)
    assert FakeMainLoop.pending_timeout_msec == 6_000


def test_a_dbus_reply_timeout_raises_portal_timeout_error() -> None:
    # GDBus reports its own reply timeout as G_IO_ERROR_TIMED_OUT in the
    # g-io-error-quark domain -- not as an org.freedesktop.DBus.Error.*
    # code -- and it means what the nested loop's timeout means: nobody
    # answered in time. So it raises what a caller catches for that.
    class TimingOutConnection(FakeConnection):
        def call_sync(self, *args: Any, **kwargs: Any) -> FakeReply:
            raise FakeGLibError(
                "Timeout was reached", domain="g-io-error-quark", code=24
            )

    connection = TimingOutConnection()
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalTimeoutError) as excinfo:
            portal.RemoteDesktopSession.negotiate(connection=connection, timeout=30.0)
    assert excinfo.value.step == "Get"


# PyGObject itself warns on a Python that has deprecated event loop policies.
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_a_wait_runs_in_the_context_its_signals_arrive_in() -> None:
    # Against the real GLib: D-Bus signals go to the thread-default context,
    # and GLib.MainLoop() and GLib.timeout_add() only know the global one.
    GLib = pytest.importorskip("gi.repository.GLib")
    context = GLib.MainContext.new()
    fired: list[str] = []
    context.push_thread_default()
    try:
        loop = portal._main_loop(GLib, GLib.MainContext.get_thread_default())
        assert loop.get_context() == context

        def expire() -> bool:
            fired.append("expired")
            loop.quit()
            return False

        def never() -> bool:
            fired.append("cancelled one")
            return False

        cancel = portal._call_after(GLib, context, 0, never)
        cancel()
        portal._call_after(GLib, context, 10, expire)
        loop.run()
    finally:
        context.pop_thread_default()
    assert fired == ["expired"]


@pytest.mark.parametrize(
    ("results", "granted"),
    [
        ({"devices": 1}, portal.DeviceType.KEYBOARD),
        ({"devices": 0}, portal.DeviceType(0)),
        ({}, None),
        ({"devices": 1.5}, None),
    ],
)
def test_the_session_says_which_devices_were_granted(
    results: dict[str, Any], granted: portal.DeviceType | None
) -> None:
    connection = FakeConnection()
    connection.responses["Start"] = (0, results)
    with install_fake_gi(connection):
        session = portal.RemoteDesktopSession.negotiate(connection=connection)
    assert session.devices == granted


def test_a_token_issued_before_connect_to_eis_failed_is_not_lost() -> None:
    class NoFdListConnection(_FixedFdReplyConnection):
        out_fd_list = None

    connection = NoFdListConnection()
    connection.responses["Start"] = (0, {"devices": 3, "restore_token": "new"})
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalError) as excinfo:
            portal.RemoteDesktopSession.negotiate(
                connection=connection, persist_mode=portal.PersistMode.UNTIL_REVOKED
            )
    assert excinfo.value.restore_token == "new"
    assert portal.PortalError().restore_token is None
