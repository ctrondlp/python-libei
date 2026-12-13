"""An event used after its loop iteration, through the real library.

Each event is released as the loop moves on, and the docs promise a
``RuntimeError`` afterwards. test_ei_objects.py checks ``_as_parameter_`` in
isolation, which is not the path a caller takes: a real call converts its
arguments inside ctypes, and ctypes re-raises whatever that conversion raised as
``ctypes.ArgumentError`` carrying only the text. So the promise is checked here,
with a real event and a real C call.
"""

from __future__ import annotations

import os
import select
import socket
from pathlib import Path

import pytest

from conftest import (
    requires_a_safe_pre_handshake_teardown,
    requires_libei,
    requires_usable_ei_context,
)
from libei import ei, eis
from test_integration_extras import Pair

pytestmark = [pytest.mark.integration, requires_libei, requires_usable_ei_context]


def test_a_released_event_raises_runtime_error_from_a_real_call() -> None:
    pair = Pair((eis.DeviceCapability.POINTER,))
    kept: list[eis.Event] = []

    def on_server_event(event: eis.Event) -> None:
        if event.event_type is eis.EventType.POINTER_MOTION:
            kept.append(event)

    def on_device(device: ei.Device) -> None:
        device.start_emulating().pointer_motion(7, 3).frame().stop_emulating()

    pair.run(lambda: bool(kept), on_server_event=on_server_event, on_device=on_device)
    # The loop has moved on, so the event has been released.
    if select.select([pair.server.fd], [], [], 0.2)[0]:
        pair.server.dispatch()
    list(pair.server.events)

    def event_type(event: eis.Event) -> object:
        return event.event_type

    def pointer_event(event: eis.Event) -> object:
        return event.pointer_event

    for read in (event_type, pointer_event):
        with pytest.raises(RuntimeError, match="already been released"):
            read(kept[0])


@requires_a_safe_pre_handshake_teardown
def test_a_second_transport_setup_is_refused_in_python_not_an_abort() -> None:
    # ei_setup_backend_fd() and ei_setup_backend_socket() both open on
    # assert(!ei->backend): a second setup reaching C does not fail, it
    # SIGABRTs the interpreter. That makes this test its own bite check --
    # without the Python-side refusal it cannot merely fail, it kills the
    # whole run.
    server = eis.Eis.create_for_fd()
    client_fd = server.add_client()
    sender = ei.Sender.create_for_fd(client_fd, name="setup-twice-probe")
    first, second = socket.socketpair()
    with first, second:
        spare = os.dup(first.fileno())
        try:
            with pytest.raises(RuntimeError, match="already has a transport"):
                sender.set_fd(spare)
        finally:
            # Refused before the pointer ever reached C, so the fd was not
            # handed off and is still the caller's to close.
            os.close(spare)
        with pytest.raises(RuntimeError, match="already has a transport"):
            sender.set_socket(None)


def test_a_failed_socket_setup_spends_the_context_too() -> None:
    # The C setup installs its backend object before any of its failure
    # returns, so a context whose setup failed hits the same abort on a
    # retry: the refusal has to key on "was setup attempted", not "did it
    # succeed". Built the way create_for_socket() builds it, because the
    # public constructor raises away its context on exactly this failure.
    context = ei.Sender(ei.Sender._new())
    with pytest.raises(ei.Error):
        context.set_socket(Path("/nonexistent-libei-test") / "no-such-socket")
    first, second = socket.socketpair()
    with first, second:
        spare = os.dup(first.fileno())
        try:
            with pytest.raises(RuntimeError, match="already has a transport"):
                context.set_fd(spare)
        finally:
            os.close(spare)
