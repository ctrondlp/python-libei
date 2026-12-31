"""Runs the examples from the README and module docstrings for real.

Both had drifted into shapes that raise as written -- an ``events`` loop
with no ``dispatch()`` call drains an empty queue, so a variable the
example goes on to use is never assigned. Nothing caught it, because
example code in a docstring is inert. These tests execute the real text
extracted from the real files, so it can't silently rot again.

Checks that need no native library (and so still run where libei is
absent) live in ``test_documentation_shape.py``.
"""

from __future__ import annotations

import re
import select
import textwrap
import threading
from pathlib import Path

import pytest

from conftest import requires_libei, requires_usable_ei_context
from libei import ei, eis

pytestmark = [pytest.mark.integration, requires_libei, requires_usable_ei_context]

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _docstring_example(module_doc: str) -> str:
    """Pull the ``::``-introduced literal block out of a module docstring."""
    _, _, after = module_doc.partition("::\n")
    lines: list[str] = []
    for line in after.splitlines():
        if line.strip() and not line.startswith("    "):
            break
        lines.append(line)
    return textwrap.dedent("\n".join(lines))


def test_ei_module_docstring_example_runs() -> None:
    source = _docstring_example(ei.__doc__ or "")
    assert "dispatch()" in source, (
        "the docstring example must pump dispatch(); without it "
        "Context.events yields nothing and the example cannot work"
    )

    server = eis.Eis.create_for_fd()
    eis_fd = server.add_client()

    # The example is written against bare names, as a reader would have
    # after `from libei.ei import ...`.
    namespace: dict[str, object] = {
        "Sender": ei.Sender,
        "EventType": ei.EventType,
        "DeviceCapability": ei.DeviceCapability,
        "eis_fd": eis_fd,
    }

    # Drive the server side far enough that the client's loop can finish,
    # by stepping it between the example's own dispatch() calls.
    original_dispatch = ei.Context.dispatch
    state = {"configured": False}

    def dispatch_and_step_server(self: ei.Context) -> None:
        original_dispatch(self)
        server.dispatch()
        for event in server.events:
            if event.event_type is eis.EventType.CLIENT_CONNECT:
                event.client.connect()
                seat = event.client.new_seat("example-seat")
                seat.configure_capabilities((eis.DeviceCapability.POINTER,))
                seat.add()
            elif (
                event.event_type is eis.EventType.SEAT_BIND and not state["configured"]
            ):
                state["configured"] = True
                assert event.seat is not None
                device = event.seat.new_device()
                device.configure(
                    name="example-pointer",
                    capabilities=(eis.DeviceCapability.POINTER,),
                )
                device.add()
                device.resume()
        original_dispatch(self)

    ei.Context.dispatch = dispatch_and_step_server  # type: ignore[method-assign]
    code = compile(source, "<ei module docstring>", "exec")
    try:
        exec(code, namespace)  # noqa: S102 - running the documented example IS the test
    finally:
        ei.Context.dispatch = original_dispatch  # type: ignore[method-assign]

    assert namespace["device"] is not None


def test_eis_module_docstring_example_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    # The identical rot was found and fixed in ei's example and guarded by
    # the test above -- while eis's example kept iterating `server.events`
    # with no dispatch() at all, running its loop body exactly zero times.
    # Same cure: execute the real text.
    source = _docstring_example(eis.__doc__ or "")
    assert "dispatch()" in source, (
        "the docstring example must pump dispatch(); without it "
        "Eis.events yields nothing and the example cannot work"
    )

    # The example is written against bare names, as a reader would have
    # after `from libei.eis import ...` -- except `ei`, which it names as
    # the module because that is the other side of the protocol.
    namespace: dict[str, object] = {
        "Eis": eis.Eis,
        "EventType": eis.EventType,
        "DeviceCapability": eis.DeviceCapability,
        "ei": ei,
    }

    # The example steps both ends itself, so it is run as it stands. A
    # handshake that stalls fails here rather than spinning forever.
    original_dispatch = eis.Eis.dispatch
    turns = 0

    def counted_dispatch(self: eis.Eis) -> None:
        nonlocal turns
        turns += 1
        assert turns < 1000, "the documented loop never saw the client connect"
        original_dispatch(self)

    monkeypatch.setattr(eis.Eis, "dispatch", counted_dispatch)
    code = compile(source, "<eis module docstring>", "exec")
    exec(code, namespace)  # noqa: S102 - running the documented example IS the test

    assert namespace["seat"] is not None


def test_the_receiver_recipe_receives(capsys: pytest.CaptureFixture[str]) -> None:
    # The recipe used to read events once, before any could have arrived, and
    # never bound a capability, so as written it could not receive anything.
    recipes = (_PROJECT_ROOT / "docs" / "recipes.md").read_text(encoding="utf-8")
    [source] = [
        block
        for block in re.findall(r"```python\n(.*?)```", recipes, re.DOTALL)
        if "ei.Receiver.create_for_fd" in block
    ]

    server = eis.Eis.create_for_fd()
    namespace: dict[str, object] = {"eis_fd": server.add_client()}

    # The recipe blocks in select() until the server hangs up, so the server
    # runs beside it rather than being stepped from within it. It hangs up
    # after its one motion, or when nothing has happened for a while -- either
    # way the recipe's loop ends. Until the recipe connects there is nobody to
    # hang up on, so that wait has no limit; a recipe that fails or returns
    # before connecting leaves the thread behind, which is why it is a daemon
    # and the join has one.
    clients: list[eis.Client] = []
    worker_failure: list[BaseException] = []

    def serve() -> None:
        try:
            moved = False
            while (
                not moved
                and select.select([server.fd], [], [], 5 if clients else None)[0]
            ):
                server.dispatch()
                for event in server.events:
                    if event.event_type is eis.EventType.CLIENT_CONNECT:
                        event.client.connect()
                        clients.append(event.client)
                        seat = event.client.new_seat("example-seat")
                        seat.configure_capabilities((eis.DeviceCapability.POINTER,))
                        seat.add()
                    elif event.event_type is eis.EventType.SEAT_BIND:
                        assert event.seat is not None
                        device = event.seat.new_device()
                        device.configure(
                            name="example-pointer",
                            capabilities=(eis.DeviceCapability.POINTER,),
                        )
                        device.add()
                        device.resume()
                        device.start_emulating().pointer_motion(3, 4).frame()
                        moved = True
        except BaseException as exc:  # noqa: BLE001 - reported after the join
            worker_failure.append(exc)
        finally:
            # In a finally so a worker that failed still hangs up: the
            # recipe below blocks in select() until the server does, so a
            # skipped disconnect left exec() waiting forever and the
            # bounded join was never even reached -- a worker failure must
            # end the test with an error, not hang the suite.
            for client in clients:
                client.disconnect()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    exec(compile(source, "<receiver recipe>", "exec"), namespace)  # noqa: S102
    thread.join(timeout=10)
    if worker_failure:
        raise AssertionError(
            f"the server worker failed: {worker_failure[0]!r}"
        ) from worker_failure[0]
    # The bound is there so a recipe that never connects cannot hang the
    # suite -- but a bound that simply expires would let such a run reach
    # the output assertion and pass or fail on its own terms, reporting
    # nothing about the server still sitting in select(). Said here instead.
    assert not thread.is_alive(), "the server thread never finished"

    assert capsys.readouterr().out == "3.0 4.0\n"
