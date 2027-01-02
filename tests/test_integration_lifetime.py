"""An event used after its loop iteration, through the real library.

Each event is released as the loop moves on, and the docs promise a
``RuntimeError`` afterwards. test_ei_objects.py checks ``_as_parameter_`` in
isolation, which is not the path a caller takes: a real call converts its
arguments inside ctypes, and ctypes re-raises whatever that conversion raised as
``ctypes.ArgumentError`` carrying only the text. So the promise is checked here,
with a real event and a real C call.
"""

from __future__ import annotations

import gc
import os
import select
import socket
import subprocess
import sys
import textwrap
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


def test_an_event_left_over_from_the_loop_does_not_hold_the_connection() -> None:
    server = eis.Eis.create_for_fd()
    sender = ei.Sender.create_for_fd(server.add_client())
    last = None
    seen: list[int] = []

    def serve() -> None:
        if select.select([server.fd], [], [], 0.05)[0]:
            server.dispatch()
        for event in server.events:
            seen.append(event.event_type)
            if event.event_type is eis.EventType.CLIENT_CONNECT:
                event.client.connect()

    for _ in range(40):
        serve()
        if select.select([sender.fd], [], [], 0.05)[0]:
            sender.dispatch()
        for event in sender.events:
            last = event
        if last is not None:
            break
    assert last is not None
    del sender, event
    gc.collect()
    for _ in range(40):
        serve()
        if eis.EventType.CLIENT_DISCONNECT in seen:
            break
    assert eis.EventType.CLIENT_DISCONNECT in seen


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


def _run_in_a_child(body: str) -> subprocess.CompletedProcess[str]:
    """Run `body` in its own interpreter, since a failure here is a crash."""
    setup = textwrap.dedent(
        """
        import gc
        from libei import ei, eis
        from test_integration_extras import Pair

        held = {}
        def on_device(device):
            held["device"] = device
        pair = Pair((eis.DeviceCapability.POINTER,))
        pair.run(lambda: "device" in held, on_device=on_device)
        """
    )
    return subprocess.run(
        [sys.executable, "-X", "faulthandler", "-c", setup + textwrap.dedent(body)],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )


def test_a_server_device_keeps_its_context_alive() -> None:
    # Without that, the context is freed under the device and the next call
    # on it reads freed memory: a segfault, measured.
    result = _run_in_a_child(
        """
        device = pair.server_device
        del pair, held
        gc.collect()
        device.start_emulating().frame()
        print(device.seat.client.name)
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "test-sender"


def test_a_client_device_and_what_it_leads_to_keep_the_context_alive() -> None:
    result = _run_in_a_child(
        """
        device = held.pop("device")
        del pair
        gc.collect()
        seat = device.seat
        del device
        gc.collect()
        print(seat.name, len(seat.capabilities))
        """
    )
    assert result.returncode == 0, result.stderr


def test_a_context_and_its_device_collected_together_do_not_crash() -> None:
    result = _run_in_a_child(
        """
        import weakref
        gone = weakref.ref(pair.sender)
        cycle = [pair, held]
        cycle.append(cycle)
        del pair, held, cycle
        gc.collect()
        assert gone() is None, "the context was never released"
        """
    )
    assert result.returncode == 0, result.stderr


def test_a_device_whose_context_was_released_raises() -> None:
    result = _run_in_a_child(
        """
        device = held.pop("device")
        pair.sender.release()
        try:
            device.name
        except RuntimeError as exc:
            print(exc)
        """
    )
    assert result.returncode == 0, result.stderr
    assert "has already been released" in result.stdout


def test_a_device_stored_on_its_own_context_does_not_keep_the_connection() -> None:
    result = _run_in_a_child(
        """
        import weakref
        pair.sender.device = held.pop("device")
        gone = weakref.ref(pair.sender)
        del pair
        gc.collect()
        assert gone() is None, "the context was never released"
        """
    )
    assert result.returncode == 0, result.stderr


def test_releasing_a_context_ends_the_connection_with_a_device_still_held() -> None:
    result = _run_in_a_child(
        """
        import time
        device = held.pop("device")
        seat = device.seat
        pair.sender.release()
        server, seen = pair.server, []
        for _ in range(100):
            server.dispatch()
            seen += [event.event_type.name for event in server.events]
            if "CLIENT_DISCONNECT" in seen:
                break
            time.sleep(0.01)
        print(seen)
        """
    )
    assert result.returncode == 0, result.stderr
    assert "CLIENT_DISCONNECT" in result.stdout


def test_a_server_device_outlives_the_client_it_belonged_to() -> None:
    # Its seat and client were freed under it, so the name read back was
    # whatever had been written there since.
    result = _run_in_a_child(
        """
        import time
        device = pair.server_device
        name = device.seat.name
        held.clear()
        pair.sender.release()
        for _ in range(20):
            pair.server.dispatch()
            for event in pair.server.events:
                pass
            time.sleep(0.01)
        pair.server_device = None
        gc.collect()
        device.stop_emulating()
        print(name == device.seat.name)
        """
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "True"


def test_a_failed_fd_setup_closes_the_fd_it_was_given(tmp_path: Path) -> None:
    # A regular file cannot be polled, so libei refuses it -- and leaves it
    # open, which leaked one descriptor per failed call.
    target = tmp_path / "not-a-socket"
    target.write_bytes(b"")
    fd = os.open(target, os.O_RDONLY)
    with pytest.raises(ei.Error):
        ei.Sender(ei.Sender._new()).set_fd(fd)
    with pytest.raises(OSError):
        os.fstat(fd)
    # The caller's own file object is duplicated, and stays open.
    with open(target, "rb") as handle:
        with pytest.raises(ei.Error):
            ei.Sender(ei.Sender._new()).set_fd(handle)
        os.fstat(handle.fileno())


def test_with_closes_both_ends() -> None:
    with eis.Eis.create_for_fd() as server:
        with ei.Sender.create_for_fd(server.add_client()) as sender:
            # Past the handshake: some libei versions crash on an earlier end.
            for _ in range(50):
                select.select([server.fd, sender.fd], [], [], 0.05)
                server.dispatch()
                connects = [
                    event.client
                    for event in server.events
                    if event.event_type is eis.EventType.CLIENT_CONNECT
                ]
                for client in connects:
                    assert client is not None
                    client.connect()
                sender.dispatch()
                if any(e.event_type is ei.EventType.CONNECT for e in sender.events):
                    break
            else:
                pytest.fail("the client never connected")
        with pytest.raises(RuntimeError, match="already been released"):
            sender.dispatch()
        sender.close()
    with pytest.raises(RuntimeError, match="already been released"):
        server.dispatch()
