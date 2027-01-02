"""Unit tests for libei.portal's InputCaptureSession.

All D-Bus calls are faked, for the same reason test_portal.py's
RemoteDesktopSession tests are: nothing here can click through a real
consent dialog, and unlike RemoteDesktop, InputCapture additionally cannot
be triggered at all without a user physically crossing a pointer barrier
-- there is no synthetic way to fire Activated for real, which is exactly
why negotiate() and the barrier/activation methods are unit-tested here but
have never been run against a live portal. See InputCaptureSession's own
class docstring.

Reuses test_portal.py's generic fakes (FakeVariant, FakeReply,
FakeUnixFDList, FakeGLibError, FakeMainLoop, install_fake_gi, _fresh_fd)
rather than duplicating them -- none of those are RemoteDesktop-specific.
FakeConnection is not reused: its call_sync assumes every non-Get call is
Request-shaped with options as the last positional argument, which
CreateSession2 (a plain call) and SetPointerBarriers (options is not last)
both break. FakeInputCaptureConnection below models InputCapture's actual
shapes instead.
"""

from __future__ import annotations

import contextlib
import gc
import os
import sys
import types
from typing import Any, ClassVar
from unittest import mock

import pytest

from libei import portal
from test_portal import (
    FakeGLibError,
    FakeMainLoop,
    FakeReply,
    FakeUnixFDList,
    FakeVariant,
    _fresh_fd,
    install_fake_gi,
)

__all__: list[str] = []


class FakeInputCaptureConnection:
    """Stands in for a Gio.DBusConnection bound to the session bus.

    Three call shapes, told apart by method name: `Get` (the version
    property), `CreateSession2`/`Enable`/`Disable`/`Release` (plain calls,
    no Request/Response), and `CreateSession` (v1)/`Start`/`GetZones`/
    `SetPointerBarriers` (Request-shaped, exactly like RemoteDesktop's -- the
    `handle_token` lives in whichever positional argument is a dict, found
    by type rather than by a fixed index, since SetPointerBarriers's
    options argument is not last).

    `Activated`/`Deactivated` are ordinary signals, not Request/Response --
    nothing calls them into being. `pending_activated`/`pending_deactivated`
    simulate the compositor already having decided to fire one: delivered
    the moment something subscribes to the matching (interface, signal,
    path), which is while the session is being built, so before any wait. A
    test that needs a signal at some later point fires it with
    `_emit_capture`. One that wants the *timeout* path leaves both at their
    default of None; FakeMainLoop.pending_timeout picks up from there
    exactly as it does for every other timeout test in this package.

    Both fire on the **portal's** object path, carrying the session handle
    as the signal's first argument, because that is what a real portal
    does -- see `InputCaptureSession._subscribe`'s docstring for what
    modelling this wrongly hid. `signal_session_handle` overrides that first argument
    alone, so a test can deliver a *different* session's activation to a
    subscriber and prove it is ignored.
    """

    def __init__(
        self,
        responses: dict[str, tuple[int, dict[str, Any]]] | None = None,
        version: int = 2,
        fd_responses: dict[str, int] | None = None,
        unique_name: str = ":1.99",
        session_handle: str = "/session/1",
        pending_activated: dict[str, Any] | None = None,
        pending_deactivated: dict[str, Any] | None = None,
        signal_session_handle: str | None = None,
        pending_closed: bool = False,
        pending_activated_raw: tuple[Any, ...] | None = None,
        pending_deactivated_raw: tuple[Any, ...] | None = None,
    ) -> None:
        self.session_handle = session_handle
        self.signal_session_handle = signal_session_handle or session_handle
        self.responses = responses or {
            "Start": (0, {"capabilities": 3}),
            # v1 CreateSession is Request-shaped too, and answers with the
            # handle CreateSession2 returns directly.
            "CreateSession": (0, {"session_handle": session_handle}),
            "GetZones": (0, {"zone_set": 1, "zones": [(1920, 1080, 0, 0)]}),
            "SetPointerBarriers": (0, {"failed_barriers": []}),
        }
        self.version = version
        self.fd_responses = fd_responses or {"ConnectToEIS": _fresh_fd()}
        self.calls: list[tuple[str, Any]] = []
        self.unanswered: list[tuple[str, str, str]] = []
        # The flags each no-reply call was sent with, in `unanswered` order --
        # how a test tells a NO_AUTO_START Close from a plain one.
        self.unanswered_flags: list[Any] = []
        self.call_targets: list[tuple[str, Any, Any, Any]] = []
        self._unique_name = unique_name
        self._subscriptions: dict[tuple[str, str, str], Any] = {}
        self._subscription_paths: dict[int, tuple[str, str, str]] = {}
        self._next_subscription_id = 0
        self._pending_reply: tuple[str, int, dict[str, Any]] | None = None
        self._pending_activated = pending_activated
        self._pending_deactivated = pending_deactivated
        self._pending_closed = pending_closed
        # Delivered VERBATIM as the signal's whole parameter tuple, unlike
        # pending_activated, which is an options dict the fake wraps in the
        # correct (session_handle, options) shape -- this is how a test
        # hands the waiter a payload a spec-conforming portal cannot send.
        self._pending_activated_raw = pending_activated_raw
        self._pending_deactivated_raw = pending_deactivated_raw
        # A permanent log, unlike _subscriptions: signal_unsubscribe removes
        # an entry from that (correctly -- see its own docstring), so a test
        # checking *what was subscribed to* after the fact needs a record
        # that survives cleanup.
        self.signal_subscriptions: list[tuple[str, str, str]] = []
        # The arg0 filter each signal was subscribed with, by signal name.
        self.arg0_filters: dict[str, Any] = {}

    def get_unique_name(self) -> str:
        return self._unique_name

    def _escaped_sender(self) -> str:
        return self._unique_name[1:].replace(".", "_")

    def call(self, *args: Any) -> None:
        """Log a call sent without waiting for its reply.

        (interface, method, object path) -- the same triple test_portal's
        FakeConnection records, so an assertion here can say WHICH request
        a Close was addressed to, not only that one was sent.
        """
        self.unanswered.append((args[2], args[3], args[1]))
        self.unanswered_flags.append(args[6] if len(args) > 6 else None)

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
            return FakeReply(())  # Session.Close(), which takes no arguments
        if method == "Get":
            return FakeReply((self.version,))
        if method == "CreateSession2":
            return FakeReply(({"session_handle": self.session_handle},))
        if method in ("Enable", "Disable", "Release"):
            return FakeReply(())
        # Request-shaped: Start, GetZones, SetPointerBarriers. The options
        # dict is found by type, not by position -- see the class docstring.
        options = next(v for v in parameters.value if isinstance(v, dict))
        token = options["handle_token"].value
        sender = self._escaped_sender()
        path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
        code, results = self.responses.get(method, (0, {}))
        key = (portal._REQUEST_INTERFACE, "Response", path)
        callback = self._subscriptions.get(key)
        if callback is not None:
            callback(None, None, path, None, "Response", FakeReply((code, results)))
        else:
            self._pending_reply = (path, code, results)
        return FakeReply((path,))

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
        key = (iface, signal, path)
        self.signal_subscriptions.append(key)
        self.arg0_filters[signal] = arg0
        self._subscriptions[key] = callback
        self._next_subscription_id += 1
        self._subscription_paths[self._next_subscription_id] = key
        if iface == portal._REQUEST_INTERFACE:
            pending = self._pending_reply
            if pending is not None and pending[0] == path:
                self._pending_reply = None
                _path, code, results = pending
                callback(None, None, path, None, "Response", FakeReply((code, results)))
        elif signal == "Activated" and self._pending_activated_raw is not None:
            raw = self._pending_activated_raw
            self._pending_activated_raw = None
            callback(None, None, portal._OBJECT_PATH, None, "Activated", FakeReply(raw))
        elif signal == "Activated" and self._pending_activated is not None:
            payload = self._pending_activated
            self._pending_activated = None
            self._emit_session_signal(callback, "Activated", payload)
        elif signal == "Deactivated" and self._pending_deactivated_raw is not None:
            raw = self._pending_deactivated_raw
            self._pending_deactivated_raw = None
            callback(
                None, None, portal._OBJECT_PATH, None, "Deactivated", FakeReply(raw)
            )
        elif signal == "Deactivated" and self._pending_deactivated is not None:
            payload = self._pending_deactivated
            self._pending_deactivated = None
            self._emit_session_signal(callback, "Deactivated", payload)
        elif (
            signal == "Closed" and self._pending_closed and path == self.session_handle
        ):
            # Closed fires on the session object's own path, not the
            # portal's -- the opposite of Activated/Deactivated above -- so
            # it is only delivered to a subscription made there.
            self._pending_closed = False
            callback(None, None, path, None, "Closed", FakeReply(({},)))
        return self._next_subscription_id

    def _emit_session_signal(
        self, callback: Any, signal: str, payload: dict[str, Any]
    ) -> None:
        callback(
            None,
            None,
            portal._OBJECT_PATH,
            None,
            signal,
            FakeReply((self.signal_session_handle, payload)),
        )

    def signal_unsubscribe(self, subscription_id: int) -> None:
        key = self._subscription_paths.pop(subscription_id, None)
        # A later subscription to the same signal outlives this one.
        if key is not None and key not in self._subscription_paths.values():
            self._subscriptions.pop(key, None)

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


# -- negotiate() -------------------------------------------------------------


def test_successful_negotiation_calls_every_step_in_order() -> None:
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
    methods = [c[0] for c in connection.calls]
    assert methods == ["Get", "CreateSession2", "Start", "ConnectToEIS"]
    assert session.eis_fd == connection.fd_responses["ConnectToEIS"]
    assert session.session_handle == connection.session_handle


@pytest.mark.parametrize("version", [1, 0])
def test_pre_v2_portal_negotiates_through_v1_create_session(version: int) -> None:
    """v1 has no CreateSession2 and no Start -- one call does both jobs.

    version 0 takes the same path: xdg-desktop-portal-gnome 50 registers the
    whole impl interface and never sets the property, so 0 reaches us from a
    portal that speaks v1 perfectly well.
    """
    connection = FakeInputCaptureConnection(version=version)
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
    assert [c[0] for c in connection.calls] == [
        "Get",
        "CreateSession",
        "ConnectToEIS",
    ]
    assert session.session_handle == connection.session_handle
    assert session.eis_fd == connection.fd_responses["ConnectToEIS"]
    # v1 can never issue one: restore_token is a v2 addition to Start.
    assert session.restore_token is None
    # capabilities ride on CreateSession here, not on Start.
    options = next(v for v in connection.calls[1][1] if isinstance(v, dict))
    assert options["capabilities"].value == int(portal._ALL_DEVICE_TYPES)


def test_the_granted_capabilities_are_read_off_start() -> None:
    """v2 answers in Start with the device types it actually granted."""
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
    assert session.capabilities == int(
        portal.DeviceType.KEYBOARD | portal.DeviceType.POINTER
    )


def test_a_partial_grant_is_reported_as_granted_not_as_requested() -> None:
    """The point of reading the field: asked for everything, given a pointer.

    A caller that trusted its own request would advertise keyboard capture
    on a session the portal will never deliver one through.
    """
    connection = FakeInputCaptureConnection(
        responses={
            "Start": (0, {"capabilities": int(portal.DeviceType.POINTER)}),
            "CreateSession": (0, {"session_handle": "/session/1"}),
        }
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
    assert session.capabilities == int(portal.DeviceType.POINTER)
    assert not session.capabilities & portal.DeviceType.KEYBOARD


def test_a_portal_that_grants_nothing_is_not_mistaken_for_silence() -> None:
    """Zero and None mean opposite things and must not collapse."""
    connection = FakeInputCaptureConnection(
        responses={
            "Start": (0, {"capabilities": 0}),
            "CreateSession": (0, {"session_handle": "/session/1"}),
        }
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
    assert session.capabilities == 0
    assert session.capabilities is not None


def test_a_response_without_the_field_reports_unknown() -> None:
    """An implementation that never mentions capabilities has said nothing."""
    connection = FakeInputCaptureConnection(
        responses={
            "Start": (0, {}),
            "CreateSession": (0, {"session_handle": "/session/1"}),
        }
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
    assert session.capabilities is None


@pytest.mark.parametrize(
    "value",
    [
        pytest.param("pointer please", id="non-numeric"),
        # int(0.9) is 0, and 0 is not "unreadable" here -- it is the portal
        # explicitly granting nothing. Truncating a malformed double into
        # that would report a refusal the portal never made.
        pytest.param(0.9, id="fractional"),
        # int(inf) raises OverflowError rather than returning anything, and
        # on the v1 path this parse happens before the cleanup region, so an
        # escaping exception would leave the portal session open.
        pytest.param(float("inf"), id="infinite"),
        pytest.param(float("nan"), id="nan"),
    ],
)
def test_an_off_spec_capabilities_value_reports_unknown(value: Any) -> None:
    """Anything but an integer is "the portal said nothing", not a refusal."""
    connection = FakeInputCaptureConnection(
        responses={
            "Start": (0, {"capabilities": value}),
            "CreateSession": (0, {"session_handle": "/session/1"}),
        }
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
    assert session.capabilities is None


@pytest.mark.parametrize("value", [0.9, float("inf")])
def test_an_off_spec_grant_on_v1_still_closes_nothing_it_opened(value: Any) -> None:
    """The v1 parse sits before the cleanup region: it must not raise.

    `_create_input_capture_session_v1` reads the grant from CreateSession's
    own response, which happens before the try/except that closes a session
    on failure -- so an exception there would strand an approved portal
    session with nothing left holding its handle.
    """
    connection = FakeInputCaptureConnection(
        version=1,
        responses={
            "CreateSession": (
                0,
                {"session_handle": "/session/1", "capabilities": value},
            ),
        },
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
    assert session.capabilities is None
    assert "Close" not in [call[0] for call in connection.calls]


def test_an_unreadable_capabilities_value_reports_unknown() -> None:
    """Garbage in that field is not worth failing a negotiated session over."""
    connection = FakeInputCaptureConnection(
        responses={
            "Start": (0, {"capabilities": "pointer please"}),
            "CreateSession": (0, {"session_handle": "/session/1"}),
        }
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
    assert session.capabilities is None


def test_v1_reads_the_grant_off_create_session_instead() -> None:
    """v1 has no Start, so the same field rides on CreateSession."""
    connection = FakeInputCaptureConnection(
        version=1,
        responses={
            "CreateSession": (
                0,
                {
                    "session_handle": "/session/1",
                    "capabilities": int(portal.DeviceType.TOUCHSCREEN),
                },
            ),
        },
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
    assert session.capabilities == int(portal.DeviceType.TOUCHSCREEN)


def test_v1_portal_refuses_persistence_rather_than_ignoring_it() -> None:
    """persist_mode/restore_token are v2 additions to a method v1 lacks."""
    connection = FakeInputCaptureConnection(version=1)
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalVersionError, match="cannot persist"):
            portal.InputCaptureSession.negotiate(
                connection=connection, persist_mode=portal.PersistMode.UNTIL_REVOKED
            )
    # Refused before creating anything that would need cleaning up.
    assert connection.calls == [
        ("Get", ("org.freedesktop.portal.InputCapture", "version"))
    ]


def test_declined_v1_create_session_raises_denied_error() -> None:
    """v1 raises its consent dialog in CreateSession, so that is the step."""
    connection = FakeInputCaptureConnection(
        version=1,
        responses={"CreateSession": (1, {})},  # 1 == user cancelled
    )
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalDeniedError) as excinfo:
            portal.InputCaptureSession.negotiate(connection=connection)
    assert excinfo.value.step == "CreateSession"
    # No session handle came back, so there is nothing to Close.
    assert [c[0] for c in connection.calls] == ["Get", "CreateSession"]


def test_a_missing_session_handle_raises_portal_error() -> None:
    class NoHandleConnection(FakeInputCaptureConnection):
        def call_sync(self, *args: Any, **kwargs: Any) -> FakeReply:
            if args[3] == "CreateSession2":
                return FakeReply(({},))  # approved, but nothing to address
            return super().call_sync(*args, **kwargs)

    connection = NoHandleConnection()
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalError, match="session_handle"):
            portal.InputCaptureSession.negotiate(connection=connection)


def test_declined_start_raises_portal_denied_error() -> None:
    connection = FakeInputCaptureConnection(
        responses={"Start": (1, {})}  # 1 == user cancelled, per the portal spec
    )
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalDeniedError) as excinfo:
            portal.InputCaptureSession.negotiate(connection=connection)
    assert excinfo.value.step == "Start"


def test_declined_start_closes_the_portal_session() -> None:
    connection = FakeInputCaptureConnection(responses={"Start": (1, {})})
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalDeniedError):
            portal.InputCaptureSession.negotiate(connection=connection)
    assert ("Close", None) in [(c[0], c[1]) for c in connection.calls]


def test_capabilities_bitmask_is_forwarded_to_start() -> None:
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        portal.InputCaptureSession.negotiate(
            connection=connection, capabilities=portal.DeviceType.POINTER
        )
    start = next(c for c in connection.calls if c[0] == "Start")
    _session_handle, _parent, options = start[1]
    assert options["capabilities"].value == int(portal.DeviceType.POINTER)


def test_default_capabilities_asks_for_every_type_not_zero() -> None:
    # DeviceType.ALL_DEVICES is 0, which the portal would read as "no
    # capabilities" rather than "everything" -- see _ALL_DEVICE_TYPES.
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        portal.InputCaptureSession.negotiate(connection=connection)
    start = next(c for c in connection.calls if c[0] == "Start")
    _session_handle, _parent, options = start[1]
    assert options["capabilities"].value == int(portal._ALL_DEVICE_TYPES)
    assert options["capabilities"].value != 0


def test_no_persist_options_are_sent_by_default() -> None:
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
    start = next(c for c in connection.calls if c[0] == "Start")
    _session_handle, _parent, options = start[1]
    assert "persist_mode" not in options
    assert "restore_token" not in options
    assert session.restore_token is None


def test_persist_mode_and_restore_token_round_trip() -> None:
    connection = FakeInputCaptureConnection(
        responses={"Start": (0, {"capabilities": 3, "restore_token": "tok-next"})}
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(
            connection=connection,
            restore_token="tok-old",
            persist_mode=portal.PersistMode.UNTIL_REVOKED,
        )
    start = next(c for c in connection.calls if c[0] == "Start")
    _session_handle, _parent, options = start[1]
    assert options["persist_mode"].value == 2
    assert options["restore_token"].value == "tok-old"
    assert session.restore_token == "tok-next"


@pytest.mark.parametrize(
    "failure",
    [
        portal.PortalError("refused"),
        portal.PortalTimeoutError("ConnectToEIS", 1.0),
    ],
)
def test_a_token_issued_before_connect_to_eis_failed_is_not_lost(
    failure: portal.PortalError, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_args: Any) -> None:
        raise failure

    monkeypatch.setattr(portal, "_call_for_fd", fail)
    connection = FakeInputCaptureConnection(
        responses={"Start": (0, {"capabilities": 3, "restore_token": "new"})}
    )
    with install_fake_gi(connection):
        with pytest.raises(type(failure)) as excinfo:
            portal.InputCaptureSession.negotiate(
                connection=connection, persist_mode=portal.PersistMode.UNTIL_REVOKED
            )
    assert excinfo.value.restore_token == "new"


def test_restore_token_without_persist_mode_is_refused() -> None:
    with pytest.raises(ValueError, match="persist_mode"):
        portal.InputCaptureSession.negotiate(
            connection=FakeInputCaptureConnection(), restore_token="tok"
        )


def test_negotiate_without_pygobject_raises_portal_error() -> None:
    # Must force the import to fail, not merely omit install_fake_gi(): on
    # any system where PyGObject really is installed (this one included),
    # omitting it does not simulate "not installed" -- it reaches the real
    # session bus and the real portal instead. Confirmed the hard way: an
    # earlier, broken version of this test that skipped this patch raised a
    # real consent dialog on the developer's own desktop. No barriers were
    # ever set and Enable() was never reached, so nothing was actually
    # captured, but the lesson stands regardless.
    with mock.patch.dict(sys.modules, {"gi": None}):
        with pytest.raises(portal.PortalError, match="PyGObject"):
            portal.InputCaptureSession.negotiate()


def test_an_interrupted_consent_dialog_closes_the_portal_session() -> None:
    # Start blocks on a user answering the dialog; Ctrl-C during that wait
    # is a routine way out, and it strands an approved session exactly like
    # a decline does unless this closes it on the way out too.
    class RaisingConnection(FakeInputCaptureConnection):
        def call_sync(self, *args: Any, **kwargs: Any) -> FakeReply:
            method = args[3]
            if method == "Start":
                raise KeyboardInterrupt
            return super().call_sync(*args, **kwargs)

    connection = RaisingConnection()
    with install_fake_gi(connection):
        with pytest.raises(KeyboardInterrupt):
            portal.InputCaptureSession.negotiate(connection=connection)
    assert ("Close", None) in [(c[0], c[1]) for c in connection.calls]
    [(interface, method, path)] = connection.unanswered
    assert (interface, method) == (portal._REQUEST_INTERFACE, "Close")
    # Addressed to the interrupted Start's own request path -- a Close sent
    # to any other handle would leave the real dialog standing.
    assert path.startswith(
        f"/org/freedesktop/portal/desktop/request/{connection._escaped_sender()}/"
    )


# -- zones() / set_pointer_barriers() ----------------------------------------


def test_zones_returns_width_height_x_y_in_wire_order() -> None:
    connection = FakeInputCaptureConnection(
        responses={
            "GetZones": (
                0,
                {"zone_set": 7, "zones": [(1920, 1080, 0, 0), (1280, 1024, 1920, 0)]},
            )
        }
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        zone_set, zones = session.zones()
    assert zone_set == 7
    assert zones == [(1920, 1080, 0, 0), (1280, 1024, 1920, 0)]


def test_a_declined_get_zones_raises_portal_denied_error() -> None:
    connection = FakeInputCaptureConnection(responses={"GetZones": (1, {})})
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalDeniedError) as excinfo:
            session.zones()
    assert excinfo.value.step == "GetZones"


def test_a_non_dict_get_zones_results_raises_a_typed_error() -> None:
    # _request's shape check, seen from a consumer: zones() used to call
    # .get() on whatever the Response carried, so a non-dict `results`
    # crashed it with a raw AttributeError past `except PortalError`. The
    # check lives in _request, which is why `step` names the method.
    responses: dict[str, Any] = {"GetZones": (0, ["not", "a", "dict"])}
    connection = FakeInputCaptureConnection(responses=responses)
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            session.zones()
    assert excinfo.value.step == "GetZones"
    assert excinfo.value.payload == (0, ["not", "a", "dict"])


def test_a_non_integer_zone_set_raises_a_typed_error() -> None:
    # Shape-valid results (a dict), but zone_set is not the `u` the spec
    # promises -- this passes _request's shape check and used to crash the
    # caller with ValueError on int(). Now the same typed error as a shape
    # violation, with a value-level detail, exactly like a malformed
    # activation_id (test_a_non_integer_activation_id_raises_a_typed_error).
    connection = FakeInputCaptureConnection(
        responses={"GetZones": (0, {"zone_set": "seven", "zones": []})}
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            session.zones()
    assert excinfo.value.step == "GetZones"
    assert excinfo.value.detail is not None
    assert "shape" not in str(excinfo.value)


def test_a_malformed_zone_entry_raises_a_typed_error() -> None:
    # A zone that is not the spec's (uuii) quadruple used to be handed
    # back verbatim -- `tuple(z)` kept whatever arity arrived, quietly
    # violating the annotated (int, int, int, int) -- while a `zones`
    # value that is not a list of sequences at all escaped as a raw
    # TypeError. Both are now the same typed error.
    connection = FakeInputCaptureConnection(
        responses={"GetZones": (0, {"zone_set": 1, "zones": [(1920, 1080)]})}
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            session.zones()
    assert excinfo.value.step == "GetZones"
    assert excinfo.value.detail is not None


def test_a_fractional_zone_value_is_rejected_not_truncated() -> None:
    # The quiet case int() would hide: a `d` where the spec gives an `i`.
    # int(0.9) == 0 silently, so a zone whose x started at 0.9 would read
    # back as a different, valid-looking rectangle. _spec_int refuses it on
    # the same footing as a non-numeric value rather than truncating.
    connection = FakeInputCaptureConnection(
        responses={"GetZones": (0, {"zone_set": 1, "zones": [(1920, 1080, 0.9, 0)]})}
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            session.zones()
    assert excinfo.value.step == "GetZones"
    assert excinfo.value.detail is not None


def test_set_pointer_barriers_sends_barrier_id_and_position() -> None:
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        session.set_pointer_barriers([(1, 0, 0, 1919, 0)], zone_set=7)
    call = next(c for c in connection.calls if c[0] == "SetPointerBarriers")
    session_handle, _options, barriers, zone_set = call[1]
    assert session_handle == connection.session_handle
    assert zone_set == 7
    (barrier,) = barriers
    assert barrier["barrier_id"].value == 1
    assert barrier["position"].value == (0, 0, 1919, 0)


def test_set_pointer_barriers_reports_the_failed_ones() -> None:
    connection = FakeInputCaptureConnection(
        responses={"SetPointerBarriers": (0, {"failed_barriers": [2]})}
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        failed = session.set_pointer_barriers(
            [(1, 0, 0, 1919, 0), (2, 1920, 0, 1920, 1079)], zone_set=7
        )
    assert failed == [2]


def test_a_malformed_failed_barriers_value_raises_a_typed_error() -> None:
    # `failed_barriers` is an `au`; a non-iterable (or non-integer element)
    # there used to crash the caller with a raw TypeError/ValueError past
    # `except PortalError`, the same value-level hole zones() closed. Now a
    # typed PortalProtocolError.
    connection = FakeInputCaptureConnection(
        responses={"SetPointerBarriers": (0, {"failed_barriers": 7})}
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            session.set_pointer_barriers([(1, 0, 0, 1919, 0)], zone_set=7)
    assert excinfo.value.step == "SetPointerBarriers"
    assert excinfo.value.detail is not None


def test_a_fractional_failed_barrier_is_rejected_not_truncated() -> None:
    # int(1.9) == 1 would hand the caller a *different* armed barrier's id
    # as the refused one -- a silent mis-identification rather than an
    # error. _spec_int rejects the off-spec `d` instead of truncating it.
    connection = FakeInputCaptureConnection(
        responses={"SetPointerBarriers": (0, {"failed_barriers": [1.9]})}
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            session.set_pointer_barriers(
                [(1, 0, 0, 1919, 0), (2, 1920, 0, 1920, 1079)], zone_set=7
            )
    assert excinfo.value.step == "SetPointerBarriers"
    assert excinfo.value.detail is not None


def test_partially_refused_barriers_are_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A partial refusal is returned but nothing forces a caller to look at
    # it, and the symptom -- one edge that never triggers -- is silent. The
    # log line is what makes it visible without reading the return value.
    connection = FakeInputCaptureConnection(
        responses={"SetPointerBarriers": (0, {"failed_barriers": [2]})}
    )
    with install_fake_gi(connection), caplog.at_level("DEBUG", logger="libei.portal"):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        session.set_pointer_barriers(
            [(1, 0, 0, 1919, 0), (2, 1920, 0, 1920, 1079)], zone_set=7
        )
    assert "refused: [2]" in caplog.text


def test_an_empty_barrier_list_clears_every_barrier() -> None:
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        session.set_pointer_barriers([], zone_set=7)
    call = next(c for c in connection.calls if c[0] == "SetPointerBarriers")
    _session_handle, _options, barriers, _zone_set = call[1]
    assert barriers == []


# -- enable() / disable() / release() ----------------------------------------


def test_enable_and_disable_are_plain_calls() -> None:
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        session.enable()
        session.disable()
    methods = [c[0] for c in connection.calls]
    assert methods[-2:] == ["Enable", "Disable"]
    enable_call = next(c for c in connection.calls if c[0] == "Enable")
    assert enable_call[1] == (connection.session_handle, {})


def test_release_sends_the_activation_id() -> None:
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        session.release(activation_id=5)
    call = next(c for c in connection.calls if c[0] == "Release")
    session_handle, options = call[1]
    assert session_handle == connection.session_handle
    assert options["activation_id"].value == 5
    assert "cursor_position" not in options


def test_release_forwards_an_optional_cursor_position() -> None:
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        session.release(activation_id=5, cursor_position=(12.5, 34.5))
    call = next(c for c in connection.calls if c[0] == "Release")
    _session_handle, options = call[1]
    assert options["cursor_position"].value == (12.5, 34.5)


# -- wait_for_activation() / wait_for_deactivation() -------------------------


def test_wait_for_activation_returns_the_full_payload() -> None:
    connection = FakeInputCaptureConnection(
        pending_activated={
            "activation_id": 5,
            "cursor_position": (100.5, 200.25),
            "barrier_id": 2,
        }
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        activation = session.wait_for_activation(timeout=1.0)
    assert activation == portal.Activation(
        activation_id=5, cursor_position=(100.5, 200.25), barrier_id=2
    )


def test_wait_for_activation_tolerates_a_missing_barrier_id() -> None:
    # "If the id is missing, the input capture was not triggered by a
    # pointer barrier" -- per the portal spec.
    connection = FakeInputCaptureConnection(
        pending_activated={"activation_id": 9, "cursor_position": (1.0, 2.0)}
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        activation = session.wait_for_activation(timeout=1.0)
    assert activation.barrier_id is None


def test_a_malformed_activated_payload_raises_a_typed_error() -> None:
    # An empty payload cannot even be matched to a session, so it is broken
    # for every possible waiter. Before the shape checks this was an
    # IndexError *inside* the GLib callback -- which PyGI prints and
    # swallows, so the wait hung (timeout=None) or timed out, both
    # indistinguishable from a compositor that never fired.
    connection = FakeInputCaptureConnection(pending_activated_raw=())
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            session.wait_for_activation(timeout=1.0)
    # `.step` is the attribute every sibling portal error raised from the
    # same call site carries, so a caller that catches PortalError and reads
    # `.step` works for this one too (PortalTimeoutError/SessionClosedError).
    assert excinfo.value.step == "Activated"
    assert excinfo.value.payload == ()
    # A shape fault, so no value-level detail.
    assert excinfo.value.detail is None


def test_a_malformed_deactivated_payload_raises_a_typed_error() -> None:
    # Same shape check, the other signal: wait_for_deactivation goes through
    # the identical _wait_for_signal, and nothing else exercises its
    # malformed branch (the timeout/closed paths test both signals, so this
    # one should too).
    connection = FakeInputCaptureConnection(pending_deactivated_raw=("/session/1",))
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            session.wait_for_deactivation(timeout=1.0)
    assert excinfo.value.step == "Deactivated"
    assert excinfo.value.payload == ("/session/1",)


def test_a_non_integer_activation_id_raises_a_typed_error() -> None:
    # Shape-valid payload (a dict), but activation_id is not the `u` the
    # spec promises -- this passes _wait_for_signal's shape check and used
    # to crash the caller with ValueError on int(). It is now the same
    # typed error as a shape violation, and carries a value-level detail so
    # its message does not misdiagnose a correct shape.
    connection = FakeInputCaptureConnection(
        pending_activated={"activation_id": "not-a-number"}
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            session.wait_for_activation(timeout=1.0)
    assert excinfo.value.step == "Activated"
    assert excinfo.value.detail is not None
    assert "shape" not in str(excinfo.value)


def test_a_non_iterable_cursor_position_raises_a_typed_error() -> None:
    # cursor_position is `(dd)`; a scalar here would crash the caller with
    # TypeError unpacking it. Guarded into PortalProtocolError too.
    connection = FakeInputCaptureConnection(
        pending_activated={"activation_id": 1, "cursor_position": 5}
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalProtocolError):
            session.wait_for_activation(timeout=1.0)


def test_a_wrong_arity_cursor_position_raises_a_typed_error() -> None:
    # (dd) is exactly two: tuple("ab") would not raise, so the old guard let
    # a wrong-arity or stringly-typed cursor through as a bad Activation.
    # The explicit two-element unpack rejects it.
    for bad in ("ab", (1.0,), (1.0, 2.0, 3.0)):
        connection = FakeInputCaptureConnection(
            pending_activated={"activation_id": 1, "cursor_position": bad}
        )
        with install_fake_gi(connection):
            session = portal.InputCaptureSession.negotiate(connection=connection)
            with pytest.raises(portal.PortalProtocolError):
                session.wait_for_activation(timeout=1.0)


def test_a_non_numeric_cursor_component_raises_a_typed_error() -> None:
    connection = FakeInputCaptureConnection(
        pending_activated={"activation_id": 1, "cursor_position": ("x", "y")}
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalProtocolError):
            session.wait_for_activation(timeout=1.0)


def test_a_non_integer_barrier_id_raises_a_typed_error() -> None:
    # barrier_id is a `u` the caller compares against the ids it armed; a
    # string here used to pass straight through into a type-violating
    # Activation that mismatched silently or crashed on arithmetic later.
    connection = FakeInputCaptureConnection(
        pending_activated={"activation_id": 1, "barrier_id": "b-3"}
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalProtocolError):
            session.wait_for_activation(timeout=1.0)


def test_a_fractional_barrier_id_is_rejected_not_truncated() -> None:
    # The Activated signal's `u` barrier_id, same hazard as the zones and
    # failed-barriers values: int(2.9) == 2 would silently name a different
    # armed barrier as the one that triggered. _spec_int refuses the float.
    connection = FakeInputCaptureConnection(
        pending_activated={"activation_id": 1, "barrier_id": 2.9}
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalProtocolError):
            session.wait_for_activation(timeout=1.0)


def test_an_infinite_activation_id_raises_a_typed_error() -> None:
    # A non-finite float is still a float, so _spec_int rejects it before
    # int() is reached -- int(float('inf')) would raise OverflowError, which
    # the original (ValueError, TypeError) guard missed and a caller's
    # `except PortalError` would not have caught.
    connection = FakeInputCaptureConnection(
        pending_activated={"activation_id": float("inf")}
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalProtocolError):
            session.wait_for_activation(timeout=1.0)


def test_a_non_integer_deactivation_id_raises_a_typed_error() -> None:
    connection = FakeInputCaptureConnection(
        pending_deactivated={"activation_id": "not-a-number"}
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            session.wait_for_deactivation(timeout=1.0)
    assert excinfo.value.step == "Deactivated"


def test_an_options_payload_that_is_not_a_dict_raises_a_typed_error() -> None:
    # The right session's signal, but options is not the a{sv} the spec
    # promises -- before the shape checks this surfaced wherever the caller
    # happened to poke the payload (an AttributeError on .get here).
    connection = FakeInputCaptureConnection(pending_activated_raw=("/session/1", 42))
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            session.wait_for_activation(timeout=1.0)
    assert "Activated" in str(excinfo.value)
    assert excinfo.value.payload == ("/session/1", 42)


def test_a_non_string_session_handle_raises_a_typed_error() -> None:
    connection = FakeInputCaptureConnection(pending_activated_raw=(7, {}))
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalProtocolError):
            session.wait_for_activation(timeout=1.0)


def test_a_payload_with_an_extra_trailing_field_raises_a_typed_error() -> None:
    # The right session and a valid options dict, but a third field the
    # spec's (o, a{sv}) shape has no room for -- pins the `len(args) != 2`
    # clause on its own, which the not-a-dict case above does not reach.
    connection = FakeInputCaptureConnection(
        pending_activated_raw=("/session/1", {}, "extra")
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            session.wait_for_activation(timeout=1.0)
    assert excinfo.value.payload == ("/session/1", {}, "extra")


def test_wait_for_activation_times_out_with_no_signal() -> None:
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalTimeoutError) as excinfo:
            session.wait_for_activation(timeout=0.01)
    assert excinfo.value.step == "Activated"
    assert excinfo.value.timeout == 0.01


def test_wait_for_activation_does_not_double_remove_the_timeout_source_on_timeout() -> (
    None
):
    # Live-caught 2026-09-08: GLib.timeout_add's callback returning False
    # (as on_timeout does) already deregisters the source, so calling
    # GLib.source_remove on it again logs a real GLib warning ("Source ID N
    # was not found when attempting to remove it"). The fake source_remove
    # in install_fake_gi doesn't model that -- it just clears
    # pending_timeout either way -- so only asserting the call itself was
    # never made catches this; a fake that raised on double-removal would
    # have caught it long ago, but reproducing that faithfully needs real
    # GLib, which nothing here has.
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        glib = sys.modules["gi.repository.GLib"]
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with mock.patch.object(glib, "source_remove") as source_remove:
            with pytest.raises(portal.PortalTimeoutError):
                session.wait_for_activation(timeout=0.01)
    source_remove.assert_not_called()


def test_a_signal_and_the_deadline_in_one_poll_do_not_double_remove_the_source() -> (
    None
):
    # The harder half of the same bug: GLib dispatches every source ready in
    # one iteration, so a real Activated can land in the *same poll* as the
    # timeout deadline. on_signal records the activation and quits; on_timeout
    # still runs, sees the wait already settled, and returns False -- which
    # GLib treats as "remove this source". The finally block must not remove
    # it a second time. Keyed on `timed_out` (which this early return leaves
    # False) rather than on "did on_timeout fire", it did -- tripping the
    # "Source ID N was not found" critical that is fatal under
    # G_DEBUG=fatal-criticals. The fake delivers the signal in the same run()
    # as the timeout via inject_before_timeout to model the race.
    connection = FakeInputCaptureConnection()  # nothing fires on subscribe

    def deliver_activation() -> None:
        key = (portal._INPUT_CAPTURE, "Activated", portal._OBJECT_PATH)
        connection._subscriptions[key](
            None,
            None,
            portal._OBJECT_PATH,
            None,
            "Activated",
            FakeReply((connection.session_handle, {"activation_id": 7})),
        )

    with install_fake_gi(connection):
        glib = sys.modules["gi.repository.GLib"]
        session = portal.InputCaptureSession.negotiate(connection=connection)
        FakeMainLoop.inject_before_timeout = deliver_activation
        with mock.patch.object(glib, "source_remove") as source_remove:
            activation = session.wait_for_activation(timeout=5.0)
    # The delivered signal wins -- not a timeout -- and the source the firing
    # on_timeout already removed is not removed again.
    assert activation.activation_id == 7
    source_remove.assert_not_called()


def test_wait_for_activation_subscribes_on_the_portal_not_the_session() -> None:
    # The bug that made this whole feature look like a compositor gap: the
    # portal emits Activated on its own object, never on the session's, so
    # a subscription filtered to the session handle hears nothing at all --
    # identical, from the caller's side, to a compositor that never fires.
    # See InputCaptureSession._subscribe's docstring.
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalTimeoutError):
            session.wait_for_activation(timeout=0.01)
    subscribed = {
        key[2] for key in connection.signal_subscriptions if key[1] == "Activated"
    }
    assert subscribed == {portal._OBJECT_PATH}
    assert connection.session_handle not in subscribed


def test_wait_for_deactivation_subscribes_on_the_portal_not_the_session() -> None:
    # Same fix, second call site -- the original bug was in both.
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalTimeoutError):
            session.wait_for_deactivation(timeout=0.01)
    subscribed = {
        key[2] for key in connection.signal_subscriptions if key[1] == "Deactivated"
    }
    assert subscribed == {portal._OBJECT_PATH}


def test_wait_for_activation_ignores_another_sessions_activation() -> None:
    # Subscribing on the shared portal object means hearing every session's
    # signals, so the session handle in the payload is now what tells them
    # apart. A foreign one must leave the wait running -- here, until it
    # times out.
    connection = FakeInputCaptureConnection(
        pending_activated={"activation_id": 5, "cursor_position": (1.0, 2.0)},
        signal_session_handle="/session/someone-else",
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalTimeoutError):
            session.wait_for_activation(timeout=0.01)


def test_ignoring_another_sessions_activation_says_so_at_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The point of the log line, not incidental coverage: dropping a signal
    # here is invisible from outside and looks identical to a compositor
    # that never fired one -- which is the mistake this whole code path is
    # being fixed for. A silent filter would just move that trap.
    connection = FakeInputCaptureConnection(
        pending_activated={"activation_id": 5},
        signal_session_handle="/session/someone-else",
    )
    with install_fake_gi(connection), caplog.at_level("DEBUG", logger="libei.portal"):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalTimeoutError):
            session.wait_for_activation(timeout=0.01)
    assert "/session/someone-else" in caplog.text
    assert connection.session_handle in caplog.text


def test_wait_for_deactivation_ignores_another_sessions_deactivation() -> None:
    connection = FakeInputCaptureConnection(
        pending_deactivated={"activation_id": 5},
        signal_session_handle="/session/someone-else",
    )
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalTimeoutError):
            session.wait_for_deactivation(timeout=0.01)


def test_wait_for_deactivation_returns_the_activation_id() -> None:
    connection = FakeInputCaptureConnection(pending_deactivated={"activation_id": 5})
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        assert session.wait_for_deactivation(timeout=1.0) == 5


def test_wait_for_deactivation_times_out_with_no_signal() -> None:
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalTimeoutError) as excinfo:
            session.wait_for_deactivation(timeout=0.01)
    assert excinfo.value.step == "Deactivated"


# -- close() / eis_fd / session_handle ----------------------------------------


def test_close_closes_an_unclaimed_eis_fd() -> None:
    read_fd, write_fd = os.pipe()
    connection = FakeInputCaptureConnection(fd_responses={"ConnectToEIS": read_fd})
    try:
        with install_fake_gi(connection):
            session = portal.InputCaptureSession.negotiate(connection=connection)
            session.close()
        with pytest.raises(OSError):
            os.fstat(read_fd)
    finally:
        with contextlib.suppress(OSError):
            os.close(read_fd)
        os.close(write_fd)


def test_close_leaves_a_claimed_eis_fd_alone() -> None:
    read_fd, write_fd = os.pipe()
    connection = FakeInputCaptureConnection(fd_responses={"ConnectToEIS": read_fd})
    try:
        with install_fake_gi(connection):
            session = portal.InputCaptureSession.negotiate(connection=connection)
            assert session.eis_fd == read_fd
            session.close()
        os.fstat(read_fd)  # still open -- proves close() left it alone
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_close_ends_the_portal_session() -> None:
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        session.close()
    assert ("Close", None) in [(c[0], c[1]) for c in connection.calls]


def test_a_failing_close_of_the_eis_fd_does_not_raise_out_of_cleanup() -> None:
    """The one residual `docs/validation.md` called fault-injection-only.

    `close()` runs from `__exit__` as well as by hand, so an `OSError` from
    `os.close` escaping here would replace whatever exception was already
    unwinding through the `with` block -- and there is nothing a caller could
    do about a failed close during teardown anyway. Injected, because no
    portal and no real fd produces it: `os.close` fails on a descriptor that
    is already gone, which is the double-close a caller never makes.
    """
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with mock.patch("os.close", side_effect=OSError(9, "Bad file descriptor")):
            session.close()  # must not raise
    # It still ended the portal session: the failed close is not allowed to
    # abandon the half of cleanup that talks to the portal.
    assert "Close" in [c[0] for c in connection.calls]
    # And the session is genuinely closed afterwards: reading the fd raises
    # the documented error rather than handing back the one that would not
    # close. A failed close must not leave a half-closed session readable.
    with pytest.raises(portal.PortalError):
        _ = session.eis_fd


def test_an_unreachable_session_bus_is_reported_as_a_portal_error() -> None:
    """`negotiate(connection=None)` asks the bus for itself, and that can fail.

    Every other test here hands in a connection, which is why this line was
    the other uncovered one: the failure is a GLib error out of
    `bus_get_sync`, and it must arrive as this package's own `PortalError`
    rather than as a Gio type a caller would have to import gi to catch.
    """
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        # install_fake_gi patches sys.modules, so the fake Gio is reached
        # there rather than through the context manager's own value.
        sys.modules["gi.repository.Gio"].bus_get_sync = mock.Mock(  # type: ignore[attr-defined]
            side_effect=FakeGLibError("no session bus in this environment")
        )
        with pytest.raises(portal.PortalError) as caught:
            portal.InputCaptureSession.negotiate()
    assert "cannot reach the session bus" in str(caught.value)


def test_close_is_idempotent() -> None:
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        session.close()
        session.close()
    closes = [c for c in connection.calls if c[0] == "Close"]
    assert len(closes) == 1


def test_context_manager_closes_on_exit() -> None:
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        with portal.InputCaptureSession.negotiate(connection=connection) as session:
            assert session.restore_token is None
        methods = [c[0] for c in connection.calls]
    assert "Close" in methods


def test_eis_fd_after_close_raises() -> None:
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        session.close()
        with pytest.raises(portal.PortalError, match="closed"):
            _ = session.eis_fd


def test_session_handle_after_close_raises() -> None:
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        session.close()
        with pytest.raises(portal.PortalError, match="closed"):
            _ = session.session_handle


def test_a_failed_session_close_does_not_propagate() -> None:
    class CloseFailsConnection(FakeInputCaptureConnection):
        def call_sync(self, *args: Any, **kwargs: Any) -> FakeReply:
            method = args[3]
            if method == "Close":
                raise FakeGLibError("the portal is gone")
            return super().call_sync(*args, **kwargs)

    connection = CloseFailsConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        session.close()  # must not raise


# -- the session Closed signal ------------------------------------------------


def test_a_closed_session_ends_wait_for_activation_rather_than_hanging() -> None:
    # The compositor-disconnect case: Session.Closed fires when the portal
    # or compositor ends the session from its side. Before anything
    # subscribed to Closed, a wait with timeout=None on such a session
    # blocked forever -- indistinguishable from a barrier nobody had
    # crossed yet. (The fake delivers this one at subscribe time, i.e.
    # during negotiation, so what this now exercises is the entry check on
    # the recorded flag; the mid-loop delivery has its own test below.)
    connection = FakeInputCaptureConnection(pending_closed=True)
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalSessionClosedError) as excinfo:
            session.wait_for_activation(timeout=None)
    assert excinfo.value.step == "Activated"


def test_a_closed_session_ends_wait_for_deactivation_too() -> None:
    connection = FakeInputCaptureConnection(pending_closed=True)
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalSessionClosedError) as excinfo:
            session.wait_for_deactivation(timeout=None)
    assert excinfo.value.step == "Deactivated"


def test_closed_is_subscribed_on_the_session_path_not_the_portal() -> None:
    # The mirror image of the Activated-path bug: Closed is the one signal
    # that really does fire on the session object's own path, so the
    # subscription has to go there.
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        with pytest.raises(portal.PortalTimeoutError):
            session.wait_for_activation(timeout=0.01)
    subscribed = {
        key[2] for key in connection.signal_subscriptions if key[1] == "Closed"
    }
    assert subscribed == {connection.session_handle}


def _emit_capture(
    connection: FakeInputCaptureConnection, signal: str, activation_id: int
) -> None:
    """Fire Activated or Deactivated into the session's subscription."""
    key = (portal._INPUT_CAPTURE, signal, portal._OBJECT_PATH)
    connection._emit_session_signal(
        connection._subscriptions[key], signal, {"activation_id": activation_id}
    )


def test_waiting_adds_no_subscription_and_close_removes_every_one() -> None:
    # They live in GLib's shared session-bus singleton: one per wait would
    # pile up over a long capture loop, and one left by close() would be
    # dispatched into for the life of the process.
    connection = FakeInputCaptureConnection(pending_activated={"activation_id": 1})
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        standing = dict(connection._subscriptions)
        session.wait_for_activation(timeout=1.0)
        with pytest.raises(portal.PortalTimeoutError):
            session.wait_for_deactivation(timeout=1.0)
        assert connection._subscriptions == standing
        assert session._listeners == []
        session.close()
    assert connection._subscriptions == {}


def test_repeated_activation_cycles_each_get_their_own_signal() -> None:
    connection = FakeInputCaptureConnection()
    seen = []
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        for activation_id in (1, 2):
            _emit_capture(connection, "Activated", activation_id)
            seen.append(session.wait_for_activation(timeout=1.0).activation_id)
            _emit_capture(connection, "Deactivated", activation_id)
            seen.append(session.wait_for_deactivation(timeout=1.0))
    assert seen == [1, 1, 2, 2]


@pytest.mark.parametrize(
    ("arrived", "waits"),
    [
        pytest.param("A1", {"A": 1, "D": None}, id="activated-before-the-wait"),
        pytest.param("A1 D1", {"A": 1, "D": 1}, id="over-before-the-wait"),
        pytest.param("A1 D1 A2", {"A": 2, "D": None}, id="superseded-and-active"),
        pytest.param("A1 D1 A2 D2", {"A": 2, "D": 2}, id="superseded-and-over"),
        pytest.param("D1 A2", {"D": 1, "A": 2}, id="ended-and-another-began"),
        pytest.param("D1 A2 D2", {"D": 2, "A": None}, id="another-came-and-went"),
    ],
)
def test_signals_that_arrive_between_waits_are_not_lost(
    arrived: str, waits: dict[str, int | None]
) -> None:
    # Each wait used to subscribe for itself, so anything the compositor sent
    # while the caller was busy -- between enable() and the wait, or while it
    # was still reading the captured input -- reached nobody, and the next
    # wait blocked on something that had already happened. `waits` is the
    # order the caller waits in, and None is a wait that times out: a
    # deactivation left over from an earlier capture must not end this one.
    names = {"A": "Activated", "D": "Deactivated"}
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        for event in arrived.split():
            _emit_capture(connection, names[event[0]], int(event[1]))
        for kind, expected in waits.items():
            try:
                if kind == "A":
                    got = session.wait_for_activation(timeout=1.0).activation_id
                else:
                    got = session.wait_for_deactivation(timeout=1.0)
            except portal.PortalTimeoutError:
                got = None
            assert got == expected, kind


@pytest.mark.parametrize(
    "stop",
    [
        pytest.param(lambda s: s.disable(), id="disable"),
        pytest.param(lambda s: s.set_pointer_barriers([], 1), id="barriers"),
    ],
)
def test_stopping_capture_forgets_an_activation_nobody_waited_for(stop: Any) -> None:
    # Handed to the first wait after the next enable(), it read as the new
    # barriers being crossed, and no Deactivated ever followed it.
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        session.enable()
        _emit_capture(connection, "Activated", 1)
        standing = set(connection._subscriptions)
        before = set(connection._subscription_paths)
        stop(session)
        # One still queued inside GLib is dropped with the subscription it
        # matched, so that one has to have been replaced.
        assert len(before - set(connection._subscription_paths)) == 1
        assert len(connection._subscription_paths) == len(before)
        assert set(connection._subscriptions) == standing
        session.enable()
        with pytest.raises(portal.PortalTimeoutError):
            session.wait_for_activation(timeout=1.0)
        _emit_capture(connection, "Activated", 2)
        assert session.wait_for_activation(timeout=1.0).activation_id == 2
        session.close()
    assert connection._subscriptions == {}


def test_stopping_capture_from_a_callback_reaches_the_wait_in_flight() -> None:
    # The wait has its own copy of the activation by the time the callback
    # stops capture, and must go on waiting rather than answer with it.
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)

        def stopped() -> None:
            _emit_capture(connection, "Activated", 1)
            session.disable()

        FakeMainLoop.inject_before_timeout = stopped
        with pytest.raises(portal.PortalTimeoutError):
            session.wait_for_activation(timeout=5.0)
        assert session._waiting == []

        def restarted() -> None:
            stopped()
            _emit_capture(connection, "Activated", 2)

        FakeMainLoop.inject_before_timeout = restarted
        assert session.wait_for_activation(timeout=5.0).activation_id == 2


def test_stopping_capture_keeps_a_deactivation() -> None:
    # It may be the end of the capture the caller is reading right now.
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        _emit_capture(connection, "Activated", 1)
        session.wait_for_activation(timeout=1.0)
        _emit_capture(connection, "Deactivated", 1)
        session.disable()
        assert session.wait_for_deactivation(timeout=1.0) == 1


@pytest.mark.parametrize("inner", ["wait_for_activation", "wait_for_deactivation"])
def test_a_wait_inside_another_does_not_take_its_signal(inner: str) -> None:
    # A GLib callback that waits on the session the outer wait is for.
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)

        def nested() -> None:
            _emit_capture(connection, "Activated", 7)
            _emit_capture(connection, "Deactivated", 7)
            getattr(session, inner)(timeout=1.0)

        FakeMainLoop.inject_before_timeout = nested
        assert session.wait_for_activation(timeout=5.0).activation_id == 7


def test_an_activation_payload_without_an_id_defaults_to_zero() -> None:
    # The spec says activation_id is always sent; a portal that omits it
    # anyway gets the same 0 a compositor that "could not determine" sends,
    # rather than a KeyError mid-wait.
    connection = FakeInputCaptureConnection(pending_activated={})
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        activation = session.wait_for_activation(timeout=1.0)
    assert activation == portal.Activation(
        activation_id=0, cursor_position=None, barrier_id=None
    )


def _emit_closed(connection: FakeInputCaptureConnection) -> None:
    """Fire Session.Closed into the session's standing subscription.

    What a real portal does when the compositor ends the session -- the
    emission reaches whatever is subscribed at that moment, which since the
    subscription became session-lifetime is exactly one callback, wait in
    flight or not.
    """
    key = (portal._SESSION_INTERFACE, "Closed", connection.session_handle)
    connection._subscriptions[key](
        None, None, connection.session_handle, None, "Closed", FakeReply(({},))
    )


def test_a_session_closed_between_waits_fails_the_next_wait_immediately() -> None:
    # The hole the standing subscription closes: the per-wait Closed
    # subscription existed only while a wait ran, and D-Bus replays nothing
    # to a late subscriber -- so a session closed *between* waits left the
    # next wait_for_activation(timeout=None) blocking forever on a session
    # that no longer existed, with no liveness check to catch it first.
    # timeout=None is safe to use here precisely because the check precedes
    # any loop: were it to regress, FakeMainLoop.run() raises its "run()
    # called before a synchronous quit()" AssertionError rather than
    # hanging the suite quietly.
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        _emit_closed(connection)  # no wait is outstanding
        with pytest.raises(portal.PortalSessionClosedError) as activated:
            session.wait_for_activation(timeout=None)
        with pytest.raises(portal.PortalSessionClosedError) as deactivated:
            session.wait_for_deactivation(timeout=None)
    assert activated.value.step == "Activated"
    assert deactivated.value.step == "Deactivated"


def test_a_closed_dispatched_on_the_waits_first_iteration_ends_it() -> None:
    # The real-GLib shape of the between-waits case: GDBus matches the
    # standing subscription when the message *arrives* (in its worker
    # thread), but the callback is dispatched only when something iterates
    # the default main context -- which, with no wait in flight, is the
    # next wait's own loop. The fake models exactly that by delivering the
    # emission inside run(), just before the timeout source would fire: the
    # wait must end session-closed, not timed out, which is what the
    # listener registered by the wait is for.
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        FakeMainLoop.inject_before_timeout = lambda: _emit_closed(connection)
        with pytest.raises(portal.PortalSessionClosedError) as excinfo:
            session.wait_for_activation(timeout=5.0)
    assert excinfo.value.step == "Activated"


def test_closing_the_session_during_a_wait_ends_the_wait() -> None:
    # close() from a GLib callback, which the wait's own loop dispatches. The
    # portal answers a Session.Close() with no Closed of its own, so the wait
    # used to run on to its timeout -- forever, by default.
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        FakeMainLoop.inject_before_timeout = session.close
        with pytest.raises(portal.PortalSessionClosedError):
            session.wait_for_activation(timeout=5.0)
        with pytest.raises(portal.PortalSessionClosedError):
            session.wait_for_deactivation(timeout=5.0)


def test_a_portal_that_leaves_the_bus_ends_the_wait() -> None:
    # A portal that crashes sends no Closed; only the bus says it is gone.
    connection = FakeInputCaptureConnection()
    path = "/org/freedesktop/DBus"
    key = ("org.freedesktop.DBus", "NameOwnerChanged", path)

    def crash() -> None:
        connection._subscriptions[key](
            None, None, path, None, key[1], FakeReply((portal._BUS_NAME, ":1.7", ""))
        )

    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        # Unfiltered, any program leaving the bus would end the session.
        assert connection.arg0_filters["NameOwnerChanged"] == portal._BUS_NAME
        FakeMainLoop.inject_before_timeout = crash
        with pytest.raises(portal.PortalSessionClosedError):
            session.wait_for_activation(timeout=5.0)


def test_close_unsubscribes_the_standing_closed_subscription() -> None:
    # The subscription lives in GLib's shared session-bus singleton, so one
    # left behind would be dispatched into for the life of the process.
    # close() ends it with the session it watches, and stays idempotent --
    # the second close must not unsubscribe (or fail on) an id already gone.
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        key = (portal._SESSION_INTERFACE, "Closed", connection.session_handle)
        assert key in connection._subscriptions
        session.close()
        assert key not in connection._subscriptions
        session.close()  # idempotent


# -- malformed CreateSession2 replies ------------------------------------------


class RawCreateSession2Connection(FakeInputCaptureConnection):
    """``CreateSession2`` answers with a verbatim payload the test dictates.

    The same job ``RawResponseConnection`` does in test_portal.py for
    Request Responses: hand ``negotiate()`` a reply a spec-conforming
    portal cannot send.
    """

    def __init__(self, raw: Any, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._raw = raw

    def call_sync(self, *args: Any, **kwargs: Any) -> FakeReply:
        if args[3] == "CreateSession2":
            self.calls.append((args[3], args[4].value))
            self.call_targets.append((args[3], args[0], args[1], args[7]))
            return FakeReply(self._raw)
        return super().call_sync(*args, **kwargs)


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param((), id="empty-tuple"),
        pytest.param(({}, {}), id="two-element"),
        pytest.param(("not-a-dict",), id="non-dict-results"),
        pytest.param(({},), id="missing-session-handle"),
        pytest.param(({"session_handle": 7},), id="non-str-session-handle"),
    ],
)
def test_a_malformed_create_session2_reply_raises_typed_and_closes(raw: Any) -> None:
    # CreateSession2's reply was the last one still unpacked on faith: a
    # wrong-arity tuple raised bare ValueError and a non-dict results bare
    # AttributeError, both past `except PortalError` -- and both *before*
    # the cleanup-guarded region, stranding the session the returned call
    # had already created server-side. Now the typed error of the family,
    # and the close goes out first.
    connection = RawCreateSession2Connection(raw)
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            portal.InputCaptureSession.negotiate(connection=connection)
    assert excinfo.value.step == "CreateSession2"
    assert excinfo.value.payload == raw
    # With the reply unreadable there is no returned handle to close by, so
    # the close is addressed to the session path the portal spec derives
    # from our own session_handle_token -- the one address that exists
    # independently of the reply.
    create = next(c for c in connection.calls if c[0] == "CreateSession2")
    (options,) = create[1]
    token = options["session_handle_token"].value
    closes = [t for t in connection.call_targets if t[0] == "Close"]
    assert [t[2] for t in closes] == [
        f"/org/freedesktop/portal/desktop/session/1_99/{token}"
    ]


# -- a malformed restore_token --------------------------------------------------


@pytest.mark.parametrize("bad", [123, True, ("tok",)])
def test_a_non_string_restore_token_raises_typed_and_closes(bad: Any) -> None:
    # restore_token is annotated `str | None` and documented as the thing a
    # caller stores and hands back on the next negotiation -- so an
    # off-spec value here either crashed that later run (packing the `s`
    # variant) or poisoned the caller's token store. It was the one
    # portal-supplied value still stored unvalidated; now it fails like the
    # other value-level checks, and inside the cleanup-guarded region, so
    # the approved session is still closed on the way out.
    connection = FakeInputCaptureConnection(
        responses={"Start": (0, {"capabilities": 3, "restore_token": bad})}
    )
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalProtocolError) as excinfo:
            portal.InputCaptureSession.negotiate(
                connection=connection,
                persist_mode=portal.PersistMode.UNTIL_REVOKED,
            )
    assert excinfo.value.step == "Start"
    assert excinfo.value.detail is not None
    assert ("Close", None) in [(c[0], c[1]) for c in connection.calls]


def test_an_abandoned_session_unsubscribes_when_collected() -> None:
    # The weak callbacks let a never-closed session be collected, and its
    # finalizer takes the subscriptions with it: left behind on GLib's
    # shared connection, the bus would dispatch every later capture signal
    # into dead closures for the life of the process, and each abandoned
    # session would hold four match rules against dbus-daemon's
    # per-connection quota.
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        os.close(session.eis_fd)  # claim the fd; __del__ then has nothing to do
        assert connection._subscriptions
        del session
        gc.collect()
    assert connection._subscriptions == {}


def test_a_timed_out_disable_still_forgets_the_unread_activation() -> None:
    # The portal can process a Disable whose reply misses the deadline, so
    # the forget must not be skipped on the raise: kept, the pre-disable
    # activation would be handed to the first wait after the next Enable as
    # if the new state had triggered it.
    class DisableTimesOut(FakeInputCaptureConnection):
        def call_sync(self, *args: Any, **kwargs: Any) -> FakeReply:
            if args[3] == "Disable":
                raise FakeGLibError(
                    "Timeout was reached", domain="g-io-error-quark", code=24
                )
            return super().call_sync(*args, **kwargs)

    connection = DisableTimesOut()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        session.enable()
        _emit_capture(connection, "Activated", 1)
        with pytest.raises(portal.PortalTimeoutError):
            session.disable(timeout=0.5)
        session.enable()
        with pytest.raises(portal.PortalTimeoutError):
            session.wait_for_activation(timeout=1.0)
        _emit_capture(connection, "Activated", 2)
        assert session.wait_for_activation(timeout=1.0).activation_id == 2
        session.close()


def test_a_failed_disable_keeps_the_unread_activation() -> None:
    # AccessDenied means the portal refused and changed nothing: capture
    # may well still be live, and the unread activation carries the
    # activation_id release() needs -- forgetting it would leave close()
    # as the only way to hand the input back. Only success and timeout
    # invalidate; a definite failure preserves.
    class DisableFails(FakeInputCaptureConnection):
        def call_sync(self, *args: Any, **kwargs: Any) -> FakeReply:
            if args[3] == "Disable":
                raise FakeGLibError(
                    "GDBus.Error:org.freedesktop.DBus.Error.AccessDenied: no",
                    domain="g-dbus-error-quark",
                    code=9,
                )
            return super().call_sync(*args, **kwargs)

    connection = DisableFails()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        session.enable()
        _emit_capture(connection, "Activated", 7)
        with pytest.raises(portal.PortalError) as failure:
            session.disable(timeout=0.5)
        assert not isinstance(failure.value, portal.PortalTimeoutError)
        assert session.wait_for_activation(timeout=1.0).activation_id == 7
        session.close()


def test_an_activation_arriving_after_a_timed_out_disable_is_flushed() -> None:
    # A Disable whose reply misses its deadline has no order anchor: a
    # pre-disable Activated can arrive AFTER that call's own forget, and
    # the replacement subscription stores it. The Enable reply is the
    # first moment provably ordered after every such signal -- the portal
    # emitted it before answering the Disable, and answered the Disable
    # before answering the Enable -- so enable() flushes again then, and
    # the wait after it answers only for a crossing after that Enable.
    class DisableTimesOut(FakeInputCaptureConnection):
        def call_sync(self, *args: Any, **kwargs: Any) -> FakeReply:
            if args[3] == "Disable":
                raise FakeGLibError(
                    "Timeout was reached", domain="g-io-error-quark", code=24
                )
            return super().call_sync(*args, **kwargs)

    connection = DisableTimesOut()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        session.enable()
        with pytest.raises(portal.PortalTimeoutError):
            session.disable(timeout=0.5)
        # The late pre-disable signal, landing on the replacement
        # subscription that disable()'s own forget installed.
        _emit_capture(connection, "Activated", 1)
        session.enable()
        with pytest.raises(portal.PortalTimeoutError):
            session.wait_for_activation(timeout=1.0)
        _emit_capture(connection, "Activated", 2)
        assert session.wait_for_activation(timeout=1.0).activation_id == 2
        session.close()


def test_a_timed_out_create_session2_closes_without_waiting() -> None:
    # The portal just spent the caller's whole deadline not answering
    # CreateSession2, so the cleanup Close must not wait on GDBus's own
    # 25-second default against the same stuck portal: it is sent with no
    # reply expected and with NO_AUTO_START, exactly like
    # _release_request's Request.Close -- same address, same reasons.
    class CreateSession2TimesOut(FakeInputCaptureConnection):
        def call_sync(self, *args: Any, **kwargs: Any) -> FakeReply:
            if args[3] == "CreateSession2":
                raise FakeGLibError(
                    "Timeout was reached", domain="g-io-error-quark", code=24
                )
            return super().call_sync(*args, **kwargs)

    connection = CreateSession2TimesOut()
    with install_fake_gi(connection):
        with pytest.raises(portal.PortalTimeoutError):
            portal.InputCaptureSession.negotiate(connection=connection, timeout=0.5)
    assert "Close" not in [method for method, _args in connection.calls]
    assert [
        (interface, method) for interface, method, _path in connection.unanswered
    ] == [(portal._SESSION_INTERFACE, "Close")]
    _interface, _method, path = connection.unanswered[0]
    # The token-derived session path: the only address there is when the
    # reply never came, under the fake's ":1.99" unique name.
    assert path.startswith("/org/freedesktop/portal/desktop/session/1_99/")
    assert connection.unanswered_flags == [2]  # Gio.DBusCallFlags.NO_AUTO_START


def test_a_malformed_payload_does_not_displace_an_unread_activation() -> None:
    # Garbage with no handle to match is malformed for every session at
    # once; arriving after a deliverable Activated nobody has waited for
    # yet, it must not overwrite it -- the real capture could never be
    # retrieved, with a PortalProtocolError in its place.
    connection = FakeInputCaptureConnection()
    with install_fake_gi(connection):
        session = portal.InputCaptureSession.negotiate(connection=connection)
        _emit_capture(connection, "Activated", 7)
        key = (portal._INPUT_CAPTURE, "Activated", portal._OBJECT_PATH)
        connection._subscriptions[key](
            None, None, portal._OBJECT_PATH, None, "Activated", FakeReply((123, {}))
        )
        assert session.wait_for_activation(timeout=1.0).activation_id == 7
        session.close()


def test_activations_are_resubscribed_in_the_context_the_waits_use() -> None:
    # disable() may be called after the caller pushed or popped a context;
    # a subscription made in the wrong one is never dispatched by a wait.
    pushed: list[Any] = []

    class Context:
        def push_thread_default(self) -> None:
            pushed.append(self)

        def pop_thread_default(self) -> None:
            pushed.pop()

    class Recording(FakeInputCaptureConnection):
        contexts: ClassVar[list[Any]] = []

        def signal_subscribe(self, *args: Any) -> Any:
            if args[2] == "Activated":
                self.contexts.append(pushed[-1] if pushed else None)
            return super().signal_subscribe(*args)

    connection = Recording()
    own = Context()
    with install_fake_gi(connection):
        sys.modules["gi.repository.GLib"].MainContext = types.SimpleNamespace(  # type: ignore[attr-defined]
            get_thread_default=lambda: pushed[-1] if pushed else None
        )
        pushed.append(own)
        session = portal.InputCaptureSession.negotiate(connection=connection)
        pushed.pop()
        session.disable()
        session.close()
    assert connection.contexts == [own, own]
    assert pushed == []
