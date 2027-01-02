"""Unit tests for libei.ei's Python object model.

Every native call is monkeypatched to a fake at the ``_capi.libei`` function
level, so these test the wrapper logic (property mapping, dataclass
construction, method chaining, bitmask math) in complete isolation from the
real library -- they run the same with or without libei installed.
"""

from __future__ import annotations

import contextlib
import gc
import itertools
import logging
import os
from ctypes import c_int
from pathlib import Path

import pytest

from libei import _capi, ei, eis
from libei._capi.loader import LibraryNotFoundError


@pytest.fixture(autouse=True)
def _isolated_instance_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    # Each CObject subclass keeps a class-level weak-value cache keyed by
    # pointer value; tests reuse small fake pointer values like 0x1, so
    # without isolation a leftover entry from one test could leak into the
    # next and return the wrong wrapper.
    #
    # ref/unref are also stubbed out here: these tests wrap fake pointers
    # like 0x1 that were never returned by the real library. If libei
    # happens to be installed on the machine running the tests, a real
    # weakref-triggered ei_*_unref() call on such a pointer at GC time would
    # dereference garbage -- a real crash risk, not just a wrong result.
    for cls in (
        ei.Context,
        ei.Event,
        ei.Seat,
        ei.Device,
        ei.Region,
        ei.Keymap,
        ei.Touch,
    ):
        monkeypatch.setattr(cls, "_instances", type(cls._instances)())
        # staticmethod() matters, not just style: a plain function stored
        # as a class attribute is a descriptor, so `self._ref_func` would
        # bind it and silently pass `self` as an extra argument -- which is
        # exactly the class of bug this project exists to avoid. Skipping
        # the wrapper here reintroduces it in the test fixture itself.
        if cls._ref_func is not None:
            monkeypatch.setattr(cls, "_ref_func", staticmethod(lambda p: None))
        if cls._unref_func is not None:
            monkeypatch.setattr(cls, "_unref_func", staticmethod(lambda p: None))
        if cls._keep_func is not None:
            monkeypatch.setattr(cls, "_keep_func", staticmethod(lambda p: None))
        if cls._parent_getter is not None:
            monkeypatch.setattr(cls, "_parent_getter", staticmethod(lambda p: 0x1))


def test_event_type_enum_matches_protocol_values() -> None:
    # These integers are the actual wire values libei uses; a typo here
    # would silently misclassify every event of that type.
    assert ei.EventType.CONNECT.value == 1
    assert ei.EventType.DEVICE_ADDED.value == 5
    assert ei.EventType.KEYBOARD_MODIFIERS.value == 9
    assert ei.EventType.FRAME.value == 100
    assert ei.EventType.POINTER_MOTION.value == 300
    assert ei.EventType.POINTER_MOTION_ABSOLUTE.value == 400
    assert ei.EventType.BUTTON_BUTTON.value == 500
    assert ei.EventType.KEYBOARD_KEY.value == 700
    assert ei.EventType.TOUCH_DOWN.value == 800
    # PONG=90/SYNC=91 sit between KEYBOARD_MODIFIERS and FRAME in the real
    # protocol; a live GNOME/Mutter session sent a SYNC event during normal
    # connection setup even though nothing called ei_ping() explicitly,
    # which is what caught this table being incomplete in the first place.
    assert ei.EventType.PONG.value == 90
    assert ei.EventType.SYNC.value == 91


def test_event_type_handles_a_value_outside_the_known_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # libei's own docs: "this enum is not exhaustive, future versions of
    # this library may add new event types" -- a value this table doesn't
    # know about must not crash the caller, per that documented contract.
    monkeypatch.setattr(_capi.libei, "event_get_type", lambda p: 123456)
    event = ei.Event.wrap(0x1)
    assert event is not None
    assert event.event_type == 123456
    assert not isinstance(event.event_type, ei.EventType)


def test_device_capability_flags_are_distinct_bits() -> None:
    flags = list(ei.DeviceCapability)
    values = [f.value for f in flags]
    assert len(values) == len(set(values)), "capability flags must not overlap"
    combined = 0
    for v in values:
        combined |= v
    assert combined == sum(values), "flags must each be a single bit"


def test_event_get_type_wraps_result_in_enum(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_capi.libei, "event_get_type", lambda p: 300)
    event = ei.Event.wrap(0x1)
    assert event is not None
    assert event.event_type is ei.EventType.POINTER_MOTION


def test_pointer_event_reads_dx_dy(monkeypatch: pytest.MonkeyPatch) -> None:
    # event_get_type has to be stubbed too: every data accessor checks the
    # event's type before reading, so an event whose type is unstubbed
    # would reach the real C call with a fake pointer.
    monkeypatch.setattr(
        _capi.libei, "event_get_type", lambda p: ei.EventType.POINTER_MOTION
    )
    monkeypatch.setattr(_capi.libei, "event_pointer_get_dx", lambda p: 1.5)
    monkeypatch.setattr(_capi.libei, "event_pointer_get_dy", lambda p: -2.5)
    event = ei.Event.wrap(0x1)
    assert event is not None
    assert event.pointer_event == ei.PointerEvent(dx=1.5, dy=-2.5)


def test_key_event_reads_key_and_press_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        _capi.libei, "event_get_type", lambda p: ei.EventType.KEYBOARD_KEY
    )
    monkeypatch.setattr(_capi.libei, "event_keyboard_get_key", lambda p: 30)
    monkeypatch.setattr(_capi.libei, "event_keyboard_get_key_is_press", lambda p: 1)
    event = ei.Event.wrap(0x1)
    assert event is not None
    assert event.key_event == ei.KeyEvent(key=30, is_press=True)


def test_device_capabilities_filters_by_has_capability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    granted = {ei.DeviceCapability.POINTER, ei.DeviceCapability.BUTTON}
    monkeypatch.setattr(
        _capi.libei,
        "device_has_capability",
        lambda p, cap: ei.DeviceCapability(cap) in granted,
    )
    device = ei.Device.wrap(0x1)
    assert device is not None
    assert set(device.capabilities) == granted


def test_device_method_chain_returns_self(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        _capi.libei,
        "device_start_emulating",
        lambda p, seq: calls.append(("start_emulating", seq)),
    )
    monkeypatch.setattr(
        _capi.libei,
        "device_pointer_motion",
        lambda p, dx, dy: calls.append(("pointer_motion", dx, dy)),
    )
    monkeypatch.setattr(
        _capi.libei, "device_frame", lambda p, ts: calls.append(("frame", ts))
    )
    monkeypatch.setattr(
        _capi.libei, "device_stop_emulating", lambda p: calls.append(("stop",))
    )

    device = ei.Device.wrap(0x1)
    assert device is not None
    result = (
        device.start_emulating(sequence=42)
        .pointer_motion(3, 4)
        .frame(timestamp=100)
        .stop_emulating()
    )

    assert result is device
    assert calls == [
        ("start_emulating", 42),
        ("pointer_motion", 3, 4),
        ("frame", 100),
        ("stop",),
    ]


def test_seat_bind_passes_one_capability_per_vararg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ei_seat_bind_capabilities() is variadic: the C side reads one
    # capability at a time with va_arg and switches on each *exact* value,
    # sentinel-terminated with 0. An earlier version of this binding OR'd
    # the capabilities into a single mask and passed that as one vararg --
    # POINTER|KEYBOARD matches no case in the C switch, so it silently
    # bound nothing at all. The real call passes ctypes.c_int instances
    # (see ei.py's Seat.bind); a plain-function mock bypasses ctypes
    # marshalling entirely, so it receives those c_int objects as-is --
    # unwrap with `.value`, not `int(...)` (which goes through c_int's
    # buffer protocol instead and raises a confusing ValueError).
    captured_args: tuple[c_int, ...] = ()

    def fake_bind(pointer: int, *args: c_int) -> None:
        nonlocal captured_args
        captured_args = args

    monkeypatch.setattr(_capi.libei, "seat_bind_capabilities", fake_bind)

    seat = ei.Seat.wrap(0x1)
    assert seat is not None
    seat.bind((ei.DeviceCapability.POINTER, ei.DeviceCapability.KEYBOARD))

    values = [arg.value for arg in captured_args]
    assert values == [
        ei.DeviceCapability.POINTER,
        ei.DeviceCapability.KEYBOARD,
        0,
    ]


def test_seat_bind_decomposes_an_ord_composite_into_individual_varargs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The companion hole to the one the test above pins: the *binding* no
    # longer ORs anything, but DeviceCapability is an IntFlag, so a caller
    # writing bind((POINTER | KEYBOARD,)) is writing the most natural thing
    # the type invites -- and that single composite vararg matched no case
    # in the C side's switch, silently bound nothing, and left the caller
    # hanging forever for DEVICE_ADDED. Composites are decomposed into one
    # member per vararg before the call instead.
    captured: list[int] = []
    monkeypatch.setattr(
        _capi.libei,
        "seat_bind_capabilities",
        lambda p, *args: captured.extend(a.value for a in args),
    )
    seat = ei.Seat.wrap(0x1)
    assert seat is not None
    seat.bind((ei.DeviceCapability.POINTER | ei.DeviceCapability.KEYBOARD,))
    assert captured == [
        ei.DeviceCapability.POINTER,
        ei.DeviceCapability.KEYBOARD,
        0,
    ]


def test_request_device_and_unbind_decompose_composites_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Same variadic contract, same shared helper -- all three seat calls
    # must send individual members, or the composite silently asks for (or
    # releases) nothing.
    captured: dict[str, list[int]] = {"request": [], "unbind": []}
    monkeypatch.setattr(
        _capi.libei,
        "seat_request_device_with_capabilities",
        lambda p, *args: captured["request"].extend(a.value for a in args),
    )
    monkeypatch.setattr(
        _capi.libei,
        "seat_unbind_capabilities",
        lambda p, *args: captured["unbind"].extend(a.value for a in args),
    )
    seat = ei.Seat.wrap(0x1)
    assert seat is not None
    composite = (ei.DeviceCapability.TOUCH | ei.DeviceCapability.SCROLL,)
    seat.request_device(composite)
    seat.unbind(composite)
    expected = [ei.DeviceCapability.TOUCH, ei.DeviceCapability.SCROLL, 0]
    assert captured["request"] == expected
    assert captured["unbind"] == expected


def test_capabilities_with_bits_matching_no_member_are_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The other half of decomposition: silently dropping an unknown bit
    # would send less than the caller asked for and recreate the hang one
    # bit at a time, so it raises instead, naming the bits. All three seat
    # calls share the helper; the C fakes prove none of them was reached.
    called: list[object] = []
    for function in (
        "seat_bind_capabilities",
        "seat_request_device_with_capabilities",
        "seat_unbind_capabilities",
    ):
        monkeypatch.setattr(_capi.libei, function, lambda p, *a: called.append(a))
    seat = ei.Seat.wrap(0x1)
    assert seat is not None
    beyond_every_member = ei.DeviceCapability(1 << 12)
    for method in (seat.bind, seat.request_device, seat.unbind):
        with pytest.raises(ValueError, match=hex(1 << 12)):
            method((ei.DeviceCapability.POINTER | beyond_every_member,))
    assert called == []


def test_a_bare_device_capability_is_refused_the_same_on_every_python(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # bind(POINTER) without the tuple: iterating an IntFlag instance only
    # arrived in Python 3.11, so left to iteration this would quietly work
    # there and TypeError on 3.10 -- the same call meaning two different
    # things across supported interpreters. Refused explicitly instead,
    # with the fix in the message.
    called: list[object] = []
    monkeypatch.setattr(
        _capi.libei, "seat_bind_capabilities", lambda p, *a: called.append(a)
    )
    seat = ei.Seat.wrap(0x1)
    assert seat is not None
    with pytest.raises(TypeError, match="wrap it in a tuple"):
        seat.bind(ei.DeviceCapability.POINTER)  # type: ignore[arg-type]
    # The sibling module's identically named enum is just as bare: a harness
    # driving both ends has both imported, and a guard checking only this
    # module's class would let the twin fall through into iteration -- the
    # exact cross-interpreter divergence being refused.
    with pytest.raises(TypeError, match="wrap it in a tuple"):
        seat.bind(eis.DeviceCapability.KEYBOARD)  # type: ignore[arg-type]
    assert called == []


def test_a_zero_capability_decomposes_to_nothing_and_hits_the_empty_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # DeviceCapability(0) has no members to decompose into -- and sent
    # as-is it would *be* the vararg sentinel, terminating the list before
    # anything was bound: the same silent hang as the empty tuple, caught
    # by the same refusal now that decomposition runs first.
    called: list[object] = []
    monkeypatch.setattr(
        _capi.libei, "seat_bind_capabilities", lambda p, *a: called.append(a)
    )
    seat = ei.Seat.wrap(0x1)
    assert seat is not None
    with pytest.raises(ValueError, match="at least one capability"):
        seat.bind((ei.DeviceCapability(0),))
    assert called == []


def test_seat_name_is_none_when_the_server_never_sent_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The protocol's seat name event is optional and libei fills in no
    # default for a seat (unlike a device, which it names "unnamed device"
    # at creation -- both checked in upstream's source), so against a
    # server that skips the event ei_seat_get_name() answers NULL. The old
    # unconditional .decode() turned that into AttributeError -- out of
    # repr(), of all places.
    monkeypatch.setattr(_capi.libei, "seat_get_name", lambda p: None)
    monkeypatch.setattr(_capi.libei, "seat_has_capability", lambda p, c: False)
    seat = ei.Seat.wrap(0x1)
    assert seat is not None
    assert seat.name is None
    assert "None" in repr(seat)
    # And a named seat still decodes, so the guard costs the common case
    # nothing.
    monkeypatch.setattr(_capi.libei, "seat_get_name", lambda p: b"seat0")
    assert seat.name == "seat0"


def test_context_events_stops_at_null_and_wraps_pointers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = [0x10, 0x20, 0]

    def fake_get_event(pointer: int) -> int:
        return queue.pop(0)

    monkeypatch.setattr(_capi.libei, "get_event", fake_get_event)
    monkeypatch.setattr(_capi.libei, "event_unref", lambda p: None)
    monkeypatch.setattr(_capi.libei, "log_set_handler", lambda p, h: None)
    monkeypatch.setattr(_capi.libei, "log_set_priority", lambda p, prio: None)

    ctx = ei.Context(0x1)
    # Read _as_parameter_ inside the comprehension body, i.e. before the
    # generator resumes and releases that event -- events.events releases
    # each event right after yielding it (see the next test), so
    # collecting events into a list first and inspecting them afterward
    # would be reading already-released objects.
    pointers_seen = [e._as_parameter_ for e in ctx.events]
    assert pointers_seen == [0x10, 0x20]


def test_context_events_releases_each_event_after_yielding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = [0x10, 0]
    unreffed: list[int] = []

    def fake_get_event(pointer: int) -> int:
        return queue.pop(0)

    monkeypatch.setattr(_capi.libei, "get_event", fake_get_event)
    # Event._unref_func is captured once, at Event.__init__ time, as
    # whatever the class attribute currently is -- not a live lookup of
    # _capi.libei.event_unref on every call. Patching that module
    # attribute after the fact (as the autouse fixture above already does,
    # for safety) wouldn't affect it; patch the class attribute directly
    # to observe what release() actually calls.
    monkeypatch.setattr(ei.Event, "_unref_func", staticmethod(unreffed.append))
    monkeypatch.setattr(_capi.libei, "log_set_handler", lambda p, h: None)
    monkeypatch.setattr(_capi.libei, "log_set_priority", lambda p, prio: None)

    ctx = ei.Context(0x1)
    events = list(ctx.events)

    assert unreffed == [0x10]
    with pytest.raises(RuntimeError, match="already been released"):
        _ = events[0]._as_parameter_


def test_context_events_releases_on_early_break(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # try/finally around the yield: breaking out of a `for` loop throws
    # GeneratorExit in at the yield point, which would skip a bare
    # `event.release()` placed after it.
    queue = [0x10, 0x20, 0]
    unreffed: list[int] = []

    def fake_get_event(pointer: int) -> int:
        return queue.pop(0)

    monkeypatch.setattr(_capi.libei, "get_event", fake_get_event)
    monkeypatch.setattr(ei.Event, "_unref_func", staticmethod(unreffed.append))
    monkeypatch.setattr(_capi.libei, "log_set_handler", lambda p, h: None)
    monkeypatch.setattr(_capi.libei, "log_set_priority", lambda p, prio: None)

    ctx = ei.Context(0x1)
    for _event in ctx.events:
        break

    assert unreffed == [0x10]


def test_keymap_fd_dups_so_it_can_be_closed_independently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ei_keymap_get_fd() is a plain field read -- the keymap still owns
    # that fd and will close it itself. Keymap.fd must hand out a
    # duplicate each time, not the original, or closing one returned file
    # object (or reading the property twice) would close a fd libei still
    # needs, or later close an unrelated, since-recycled fd number.
    real_fd, write_fd = os.pipe()
    try:
        monkeypatch.setattr(_capi.libei, "keymap_get_fd", lambda p: real_fd)

        keymap = ei.Keymap.wrap(0x1)
        assert keymap is not None

        f1 = keymap.fd
        f2 = keymap.fd
        try:
            assert f1.fileno() != real_fd
            assert f2.fileno() != real_fd
            assert f1.fileno() != f2.fileno()

            f1.close()
            os.fstat(real_fd)  # still open: closing the dup didn't touch it
            f2.close()
            os.fstat(real_fd)  # still open after closing the second dup too
        finally:
            for f in (f1, f2):
                with contextlib.suppress(OSError):
                    f.close()
    finally:
        os.close(real_fd)
        os.close(write_fd)


def test_device_start_emulating_default_sequence_increases_monotonically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # libei.h: the sequence "must go up by at least 1 on each call".
    # Absolute values aren't part of the contract (the counter is
    # process-wide, so other tests advance it) -- only that it climbs.
    sequences: list[int] = []
    monkeypatch.setattr(
        _capi.libei,
        "device_start_emulating",
        lambda p, seq: sequences.append(seq),
    )
    monkeypatch.setattr(_capi.libei, "device_stop_emulating", lambda p: None)

    device = ei.Device.wrap(0x1)
    assert device is not None
    device.start_emulating()
    device.stop_emulating()
    device.start_emulating()
    device.start_emulating()

    assert all(b > a for a, b in itertools.pairwise(sequences)), sequences


def test_device_start_emulating_survives_wrapper_garbage_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The counter used to live on the Python wrapper, so dropping the last
    # reference and re-wrapping the *same* C pointer restarted it at 1 and
    # replayed sequence numbers for a device that was still very much
    # alive. A process-wide counter has no such lifetime coupling.
    sequences: list[int] = []
    monkeypatch.setattr(
        _capi.libei,
        "device_start_emulating",
        lambda p, seq: sequences.append(seq),
    )

    device = ei.Device.wrap(0x1)
    assert device is not None
    device.start_emulating()
    device.start_emulating()

    del device
    gc.collect()

    revived = ei.Device.wrap(0x1)
    assert revived is not None
    revived.start_emulating()

    assert all(b > a for a, b in itertools.pairwise(sequences)), sequences


def test_device_start_emulating_explicit_sequence_is_passed_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sequences: list[int] = []
    monkeypatch.setattr(
        _capi.libei,
        "device_start_emulating",
        lambda p, seq: sequences.append(seq),
    )

    device = ei.Device.wrap(0x1)
    assert device is not None
    device.start_emulating(sequence=100)

    assert sequences == [100]


def test_device_start_emulating_never_repeats_across_devices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One shared counter, so no two start_emulating() calls anywhere in
    # the process can collide -- which satisfies the per-device
    # requirement for free.
    calls: list[int] = []
    monkeypatch.setattr(
        _capi.libei,
        "device_start_emulating",
        lambda p, seq: calls.append(seq),
    )

    device_a = ei.Device.wrap(0x1)
    device_b = ei.Device.wrap(0x2)
    assert device_a is not None
    assert device_b is not None

    device_a.start_emulating()
    device_b.start_emulating()
    device_a.start_emulating()

    assert len(set(calls)) == len(calls), calls


def test_set_fd_dups_a_file_object_before_handing_it_to_libei(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ei_setup_backend_fd() takes ownership of whatever fd it's given. A
    # Python file object still believes it owns its own fd and will close
    # it later -- handing over the original (rather than a dup) means that
    # close() would fight libei for the same fd, and could end up closing
    # a completely unrelated, since-recycled fd number.
    real_fd, write_fd = os.pipe()
    f = os.fdopen(real_fd, "rb")
    captured: dict[str, int] = {}
    try:
        monkeypatch.setattr(_capi.libei, "log_set_handler", lambda p, h: None)
        monkeypatch.setattr(_capi.libei, "log_set_priority", lambda p, prio: None)

        def fake_setup(pointer: int, fd: int) -> int:
            captured["fd"] = fd
            return 0

        monkeypatch.setattr(_capi.libei, "setup_backend_fd", fake_setup)

        ctx = ei.Context(0x1)
        ctx.set_fd(f)

        assert captured["fd"] != f.fileno()
        os.fstat(f.fileno())  # f's own fd is untouched, safe to close normally
        os.close(captured["fd"])
    finally:
        f.close()
        os.close(write_fd)


def test_set_fd_passes_a_raw_int_through_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A plain int is assumed to already be a fd the caller is handing off
    # (matching what eis.Eis.add_client()/oeffis.eis_fd return) -- no dup.
    captured: dict[str, int] = {}
    monkeypatch.setattr(_capi.libei, "log_set_handler", lambda p, h: None)
    monkeypatch.setattr(_capi.libei, "log_set_priority", lambda p, prio: None)

    def fake_setup(pointer: int, fd: int) -> int:
        captured["fd"] = fd
        return 0

    monkeypatch.setattr(_capi.libei, "setup_backend_fd", fake_setup)

    ctx = ei.Context(0x1)
    ctx.set_fd(42)

    assert captured["fd"] == 42


def test_keymap_fd_reports_a_useful_error_when_the_fd_is_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # os.dup(-1) raises a bare EBADF that names nothing; callers could not
    # tell which object failed or why.
    monkeypatch.setattr(_capi.libei, "keymap_get_fd", lambda p: -1)
    keymap = ei.Keymap.wrap(0x1)
    assert keymap is not None
    with pytest.raises(ei.Error, match="keymap_get_fd"):
        _ = keymap.fd


def test_seat_bind_rejects_an_empty_capability_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An empty tuple sends only the sentinel, so libei binds nothing and
    # the caller waits forever for a DEVICE_ADDED that cannot arrive --
    # the same silent hang as the OR'd-mask bug.
    called: list[object] = []
    monkeypatch.setattr(
        _capi.libei, "seat_bind_capabilities", lambda p, *a: called.append(a)
    )
    monkeypatch.setattr(
        _capi.libei, "seat_unbind_capabilities", lambda p, *a: called.append(a)
    )

    seat = ei.Seat.wrap(0x1)
    assert seat is not None

    with pytest.raises(ValueError, match="at least one capability"):
        seat.bind(())
    with pytest.raises(ValueError, match="at least one capability"):
        seat.unbind(())

    assert not called, "nothing should reach the C library"


def test_context_fd_is_not_memoized(monkeypatch: pytest.MonkeyPatch) -> None:
    # fd used to be cached on first read. A read taken before the backend
    # was set up -- reachable now that Context can be obtained via wrap()
    # -- would pin libei's pre-setup -1 for the object's whole life.
    values = iter([-1, 7, 7])
    monkeypatch.setattr(_capi.libei, "get_fd", lambda p: next(values))
    monkeypatch.setattr(_capi.libei, "log_set_handler", lambda p, h: None)
    monkeypatch.setattr(_capi.libei, "log_set_priority", lambda p, prio: None)

    ctx = ei.Context(0x1)
    assert ctx.fd == -1  # before setup
    assert ctx.fd == 7  # after setup, the new value is visible


def test_set_socket_detects_the_silent_connect_failure_of_old_libei(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # libei 1.0.x and 1.1.x return success from ei_setup_backend_socket()
    # when connect() fails -- their xconnect() breaks out of its
    # signal-blocking block and the `sockfd == -1` error test cannot see a
    # failed connect on a valid fd (util-io.h on both tags; rewritten to
    # return -errno in 1.2.0). What they cannot hide: the handshake write
    # fails inside the same call, so the context comes back with
    # DISCONNECT already queued. Measured against the real 1.1.0
    # libraries; this fake supplies that measured shape because CI's own
    # libei (1.2.1 and newer) can only produce it in the weekly floor
    # builds, which is exactly where the gap went unnoticed.
    monkeypatch.setattr(_capi.libei, "log_set_handler", lambda p, h: None)
    monkeypatch.setattr(_capi.libei, "log_set_priority", lambda p, prio: None)
    monkeypatch.setattr(_capi.libei, "setup_backend_socket", lambda p, s: 0)
    monkeypatch.setattr(_capi.libei, "peek_event", lambda p: 0x2)
    monkeypatch.setattr(
        _capi.libei, "event_get_type", lambda p: int(ei.EventType.DISCONNECT)
    )
    unreffed: list[int] = []
    monkeypatch.setattr(_capi.libei, "event_unref", unreffed.append)

    ctx = ei.Context(0x1)
    with pytest.raises(ei.Error, match="already disconnected"):
        ctx.set_socket(Path("/nonexistent-libei-test") / "no-such-socket")
    assert unreffed == [0x2], "the peeked event must be dropped, not held"
    # The failed attempt still spends the context, exactly like a failure
    # the C library did report -- the second-setup abort does not care why
    # the first attempt failed.
    with pytest.raises(RuntimeError, match="already has a transport"):
        ctx.set_socket(None)


# --- a libei whose pre-handshake teardown segfaults --------------------------


def _pretend_libei_version(
    monkeypatch: pytest.MonkeyPatch, version: tuple[int, int, int] | None
) -> None:
    """Answer installed_version() with ``version`` instead of reading maps."""
    monkeypatch.setattr(_capi.libei.lib, "installed_version", lambda: version)


@pytest.mark.parametrize("factory", ["Sender", "Receiver"])
def test_a_libei_that_crashes_on_a_pre_handshake_teardown_creates_no_context(
    monkeypatch: pytest.MonkeyPatch, factory: str
) -> None:
    # 1.3.901 (which reads as 1.4.0) and 1.4.0 segfault inside
    # ei_disconnect() for a context whose handshake never completed, so the
    # refusal has to come before the context exists -- a context that cannot
    # be freed is worse than no context.
    _pretend_libei_version(monkeypatch, (1, 4, 0))
    # A developer who exported the override to get work done on an affected
    # library would otherwise see this test fail for an unrelated reason:
    # the guard would let the fake allocator through and `_new()` would
    # raise ei.Error on its NULL instead of refusing.
    monkeypatch.delenv(ei._ALLOW_CRASHING_TEARDOWN_ENV, raising=False)
    created: list[object] = []
    for name in ("new_sender", "new_receiver"):
        monkeypatch.setattr(_capi.libei, name, lambda u, _n=name: created.append(_n))

    with pytest.raises(RuntimeError, match=r"1\.5\.0") as raised:
        getattr(ei, factory)._new()

    assert ei._ALLOW_CRASHING_TEARDOWN_ENV in str(raised.value), (
        "the refusal must name the way past it"
    )
    assert not created, "the C context must not be allocated before refusing"


@pytest.mark.parametrize(
    "version",
    [
        (1, 0, 0),
        (1, 2, 1),
        (1, 3, 0),  # the last release before the crashing call landed
        (1, 5, 0),  # where upstream widened the guard
        (1, 6, 0),
        None,  # unreadable: unknown is not evidence of broken
    ],
)
def test_other_libei_versions_are_left_alone(
    monkeypatch: pytest.MonkeyPatch, version: tuple[int, int, int] | None
) -> None:
    _pretend_libei_version(monkeypatch, version)
    assert ei._teardown_crashes_before_handshake() is False
    ei._refuse_a_crashing_libei()  # no exception


def test_the_opt_in_lets_an_affected_libei_through_with_one_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # For a caller whose server always completes the handshake: the crash is
    # real but not reachable in their shape, and they say so themselves.
    _pretend_libei_version(monkeypatch, (1, 4, 0))
    monkeypatch.setenv(ei._ALLOW_CRASHING_TEARDOWN_ENV, "1")
    monkeypatch.setattr(ei, "_warned_about_crashing_teardown", False)

    with caplog.at_level(logging.WARNING, logger="libei.ei"):
        ei._refuse_a_crashing_libei()
        ei._refuse_a_crashing_libei()

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1, "the warning is once per process, not per context"
    assert ei._ALLOW_CRASHING_TEARDOWN_ENV in warnings[0].getMessage()


def test_unusable_reason_says_exactly_what_a_creation_would_raise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A caller that probes and a caller that tries must be told the same
    # thing: the probe exists so a backend can decline without constructing
    # anything, and two wordings would be two different stories.
    _pretend_libei_version(monkeypatch, (1, 4, 0))
    monkeypatch.delenv(ei._ALLOW_CRASHING_TEARDOWN_ENV, raising=False)
    monkeypatch.setattr(_capi.libei, "new_sender", lambda u: 0)

    reason = ei.unusable_reason()
    assert reason is not None
    with pytest.raises(RuntimeError) as raised:
        ei.Sender._new()
    assert str(raised.value) == reason


def test_unusable_reason_is_none_when_a_context_can_be_created(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pretend_libei_version(monkeypatch, (1, 6, 0))
    assert ei.unusable_reason() is None
    # And on an affected library the override is part of the answer, because
    # it is part of what creation will do.
    _pretend_libei_version(monkeypatch, (1, 4, 0))
    monkeypatch.setenv(ei._ALLOW_CRASHING_TEARDOWN_ENV, "1")
    assert ei.unusable_reason() is None


def test_installed_version_reports_what_the_loader_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pretend_libei_version(monkeypatch, (1, 3, 0))
    assert ei.installed_version() == (1, 3, 0)
    _pretend_libei_version(monkeypatch, None)
    assert ei.installed_version() is None


# --- accessor type checking -------------------------------------------------


def test_event_accessor_rejects_the_wrong_event_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # libei's own accessors don't report a mismatch: reading key_event off a
    # POINTER_MOTION event returns KeyEvent(key=0, is_press=False), which is
    # indistinguishable from a real key 0. Verified against the real library
    # before this check existed -- see test_integration_extras.py.
    monkeypatch.setattr(
        _capi.libei, "event_get_type", lambda p: ei.EventType.POINTER_MOTION
    )
    reached = []
    monkeypatch.setattr(
        _capi.libei, "event_keyboard_get_key", lambda p: reached.append(p)
    )
    event = ei.Event.wrap(0x1)
    assert event is not None

    with pytest.raises(TypeError, match=r"key_event.*KEYBOARD_KEY.*POINTER_MOTION"):
        _ = event.key_event
    assert not reached, "the C accessor must not be called for the wrong type"


def test_event_accessor_accepts_either_valid_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # SCROLL_STOP and SCROLL_CANCEL share one accessor pair.
    monkeypatch.setattr(_capi.libei, "event_scroll_get_stop_x", lambda p: True)
    monkeypatch.setattr(_capi.libei, "event_scroll_get_stop_y", lambda p: False)
    for event_type in (ei.EventType.SCROLL_STOP, ei.EventType.SCROLL_CANCEL):
        monkeypatch.setattr(_capi.libei, "event_get_type", lambda p, t=event_type: t)
        event = ei.Event.wrap(0x1)
        assert event is not None
        assert event.scroll_stop_event == ei.ScrollStopEvent(stop_x=True, stop_y=False)


def test_touch_accessors_split_by_event_type(monkeypatch: pytest.MonkeyPatch) -> None:
    # TOUCH_UP carries no coordinates, so it gets its own accessor rather
    # than sharing one that would read two meaningless zeros.
    monkeypatch.setattr(_capi.libei, "event_touch_get_id", lambda p: 42)
    monkeypatch.setattr(_capi.libei, "event_touch_get_is_cancel", lambda p: True)
    monkeypatch.setattr(_capi.libei, "event_touch_get_x", lambda p: 1.0)
    monkeypatch.setattr(_capi.libei, "event_touch_get_y", lambda p: 2.0)

    monkeypatch.setattr(_capi.libei, "event_get_type", lambda p: ei.EventType.TOUCH_UP)
    event = ei.Event.wrap(0x1)
    assert event is not None
    assert event.touch_up_event == ei.TouchUpEvent(touchid=42, is_cancel=True)
    with pytest.raises(TypeError, match="touch_event"):
        _ = event.touch_event

    monkeypatch.setattr(
        _capi.libei, "event_get_type", lambda p: ei.EventType.TOUCH_DOWN
    )
    with pytest.raises(TypeError, match="touch_up_event"):
        _ = event.touch_up_event


def test_unknown_event_type_names_the_raw_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A type outside the enum still has to produce a usable message rather
    # than blowing up in the error path itself.
    monkeypatch.setattr(_capi.libei, "event_get_type", lambda p: 12345)
    event = ei.Event.wrap(0x1)
    assert event is not None
    with pytest.raises(TypeError, match="not 12345"):
        _ = event.pointer_event


# --- text, touch cancel, ping, regions --------------------------------------


def test_text_utf8_counts_bytes_not_characters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[bytes, int]] = []
    monkeypatch.setattr(
        _capi.libei,
        "device_text_utf8_with_length",
        lambda p, data, length: calls.append((data, length)),
    )
    device = ei.Device.wrap(0x1)
    assert device is not None

    longest = "é" * 127
    assert device.text_utf8("héllo") is device
    device.text_utf8(longest)
    assert calls == [("héllo".encode(), 6), (longest.encode(), 254)]


@pytest.mark.parametrize(
    ("text", "message"),
    [
        pytest.param("", "not 0", id="empty"),
        pytest.param("a" * 255, "not 255", id="too-long"),
        pytest.param("é" * 128, "not 256", id="too-long-in-bytes"),
        pytest.param("a\0b", "NUL", id="nul"),
    ],
)
def test_text_utf8_refuses_what_libei_would_drop(text: str, message: str) -> None:
    # libei logs the length faults and sends nothing, and a NUL ends the C
    # string it copies the text into. Neither reaches the caller, who sees a
    # call that worked and characters that never arrived. No library call is
    # stubbed: the refusal has to come before one.
    device = ei.Device.wrap(0x1)
    assert device is not None
    with pytest.raises(ValueError, match=message):
        device.text_utf8(text)


def test_text_keysym_and_touch_cancel_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, tuple[object, ...]]] = []
    monkeypatch.setattr(
        _capi.libei,
        "device_text_keysym",
        lambda p, k, press: calls.append(("keysym", (k, press))),
    )
    monkeypatch.setattr(
        _capi.libei, "touch_cancel", lambda p: calls.append(("cancel", ()))
    )
    device = ei.Device.wrap(0x1)
    touch = ei.Touch.wrap(0x2)
    assert device is not None and touch is not None

    assert device.text_keysym(0x61, True) is device
    assert touch.cancel() is touch
    assert calls == [("keysym", (0x61, True)), ("cancel", ())]


def test_region_convert_point_reads_back_the_out_parameters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake(region: object, x: object, y: object) -> bool:
        # byref() objects expose the c_double they point at as ._obj.
        x._obj.value = 10.0  # type: ignore[attr-defined]
        y._obj.value = 20.0  # type: ignore[attr-defined]
        return True

    monkeypatch.setattr(_capi.libei, "region_convert_point", fake)
    region = ei.Region.wrap(0x1)
    assert region is not None
    assert region.convert_point(110.0, 220.0) == (10.0, 20.0)


def test_region_convert_point_returns_none_outside_the_region(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # libei leaves x/y untouched when the point is outside, so the return
    # value is the only thing that says whether they mean anything.
    monkeypatch.setattr(_capi.libei, "region_convert_point", lambda r, x, y: False)
    region = ei.Region.wrap(0x1)
    assert region is not None
    assert region.convert_point(1.0, 2.0) is None


def test_region_mapping_id_decodes_or_none(monkeypatch: pytest.MonkeyPatch) -> None:
    region = ei.Region.wrap(0x1)
    assert region is not None
    monkeypatch.setattr(_capi.libei, "region_get_mapping_id", lambda p: b"screen-0")
    assert region.mapping_id == "screen-0"
    monkeypatch.setattr(_capi.libei, "region_get_mapping_id", lambda p: None)
    assert region.mapping_id is None


def test_ping_send_and_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ei.Ping, "_instances", type(ei.Ping._instances)())
    monkeypatch.setattr(ei.Ping, "_ref_func", staticmethod(lambda p: None))
    monkeypatch.setattr(ei.Ping, "_unref_func", staticmethod(lambda p: None))
    sent: list[int] = []
    monkeypatch.setattr(_capi.libei, "ping_get_id", lambda p: 7)
    monkeypatch.setattr(_capi.libei, "ping", lambda p: sent.append(p))

    ping = ei.Ping.wrap(0x1)
    assert ping is not None
    assert ping.id == 7
    assert ping.send() is ping
    # The wrapper itself is what reaches ctypes; _as_parameter_ unwraps it.
    assert sent == [ping]
    assert repr(ping) == "<Ping 7>"


def test_request_device_rejects_an_empty_capability_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: list[tuple[c_int, ...]] = []
    monkeypatch.setattr(
        _capi.libei,
        "seat_request_device_with_capabilities",
        lambda p, *a: called.append(a),
    )
    seat = ei.Seat.wrap(0x1)
    assert seat is not None
    with pytest.raises(ValueError, match="at least one capability"):
        seat.request_device(())
    assert not called

    seat.request_device((ei.DeviceCapability.POINTER,))
    # One vararg per capability plus the NULL sentinel -- never an OR'd mask.
    assert [c.value for c in called[0]] == [ei.DeviceCapability.POINTER.value, 0]


def test_peek_event_type_releases_the_peeked_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # libei calls ei_get_event() while holding a peeked reference undefined
    # behavior, so peek_event_type() must drop it before returning.
    unrefs: list[int] = []
    monkeypatch.setattr(_capi.libei, "peek_event", lambda p: 0x99)
    monkeypatch.setattr(_capi.libei, "event_get_type", lambda p: 300)
    monkeypatch.setattr(_capi.libei, "event_unref", lambda p: unrefs.append(p))
    monkeypatch.setattr(_capi.libei, "log_set_handler", lambda p, h: None)
    monkeypatch.setattr(_capi.libei, "log_set_priority", lambda p, prio: None)

    ctx = ei.Context(0x1)
    assert ctx.peek_event_type() is ei.EventType.POINTER_MOTION
    assert unrefs == [0x99]
    # And the peeked pointer must not have been cached as a wrapper.
    assert 0x99 not in ei.Event._instances


def test_peek_event_type_is_none_on_an_empty_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_capi.libei, "peek_event", lambda p: None)
    monkeypatch.setattr(_capi.libei, "log_set_handler", lambda p, h: None)
    monkeypatch.setattr(_capi.libei, "log_set_priority", lambda p, prio: None)
    ctx = ei.Context(0x1)
    assert ctx.peek_event_type() is None


@pytest.mark.skipif(
    not hasattr(os, "memfd_create"),
    reason="os.memfd_create is Linux/FreeBSD only",
)
def test_keymap_fd_is_rewound(monkeypatch: pytest.MonkeyPatch) -> None:
    # dup(2) shares the file offset, and libei leaves its own fd at EOF --
    # without a rewind the caller reads zero bytes and no error, which looks
    # exactly like an empty keymap.
    fd = os.memfd_create("keymap")
    try:
        os.write(fd, b"xkb_keymap {};")
        assert os.lseek(fd, 0, os.SEEK_CUR) != 0, "fixture should start at EOF"
        monkeypatch.setattr(_capi.libei, "keymap_get_fd", lambda p: fd)

        keymap = ei.Keymap.wrap(0x1)
        assert keymap is not None
        with keymap.fd as f:
            assert f.read() == b"xkb_keymap {};"
    finally:
        os.close(fd)


def test_version_gated_methods_surface_the_missing_symbol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The README promises that on a libei too old for a feature, only that
    # call fails -- with LibraryNotFoundError naming the symbol -- while the
    # rest of the package keeps working. Symbols resolve on first use, so
    # this is what an old install actually looks like from the caller's side.
    def missing(name: str) -> object:
        def call(*args: object) -> object:
            raise LibraryNotFoundError(
                f"libei.so.1 does not export {name!r} "
                "(installed version may be too old)"
            )

        return call

    monkeypatch.setattr(
        _capi.libei, "device_text_utf8_with_length", missing("ei_device_text_utf8")
    )
    monkeypatch.setattr(_capi.libei, "new_ping", missing("ei_new_ping"))
    monkeypatch.setattr(_capi.libei, "region_get_mapping_id", missing("ei_region_..."))
    monkeypatch.setattr(_capi.libei, "log_set_handler", lambda p, h: None)
    monkeypatch.setattr(_capi.libei, "log_set_priority", lambda p, prio: None)

    device = ei.Device.wrap(0x1)
    region = ei.Region.wrap(0x2)
    ctx = ei.Context(0x3)
    assert device is not None and region is not None

    for call in (
        lambda: device.text_utf8("hi"),  # 1.6
        lambda: ctx.new_ping(),  # 1.4
        lambda: region.mapping_id,  # 1.1
    ):
        with pytest.raises(LibraryNotFoundError, match="may be too old"):
            call()

    # ...and an ungated call on the same objects still works.
    monkeypatch.setattr(_capi.libei, "device_get_name", lambda p: b"still-fine")
    assert device.name == "still-fine"
