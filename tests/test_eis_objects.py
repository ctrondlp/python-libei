"""Unit tests for libei.eis's Python object model.

Focuses on the pieces that don't just mirror libei.ei: the fd-backend
add_client() return-value handling (the exact shape of bug this project
exists to avoid -- see _capi/libeis.py's module docstring) and
Device.configure()'s region/capability setup, which has no equivalent on
the client side.
"""

from __future__ import annotations

import contextlib
import itertools
import os

import pytest

from libei import _capi, ei, eis


@pytest.fixture(autouse=True)
def _isolated_instance_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    for cls in (
        eis.Eis,
        eis.Event,
        eis.Client,
        eis.Seat,
        eis.Device,
        eis.Region,
        eis.Keymap,
        eis.Touch,
        eis.Ping,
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
    # Eis.__init__ always calls these two on construction. Tests below
    # construct Eis with fake pointers (0x1) that were never returned by
    # the real library -- letting a real, installed libeis dereference one
    # of those as a `struct eis *` would be a genuine crash risk, not just
    # a wrong test result.
    monkeypatch.setattr(_capi.libeis, "log_set_handler", lambda p, h: None)
    monkeypatch.setattr(_capi.libeis, "log_set_priority", lambda p, prio: None)


def test_event_type_enum_matches_protocol_values() -> None:
    assert eis.EventType.CLIENT_CONNECT.value == 1
    assert eis.EventType.SEAT_BIND.value == 3
    assert eis.EventType.FRAME.value == 100
    assert eis.EventType.POINTER_MOTION.value == 300
    assert eis.EventType.KEYBOARD_KEY.value == 700
    assert eis.EventType.PONG.value == 90
    assert eis.EventType.SYNC.value == 91


def test_event_type_handles_a_value_outside_the_known_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_capi.libeis, "event_get_type", lambda p: 123456)
    event = eis.Event.wrap(0x1)
    assert event is not None
    assert event.event_type == 123456
    assert not isinstance(event.event_type, eis.EventType)


def test_add_client_returns_the_new_fd(monkeypatch: pytest.MonkeyPatch) -> None:
    # eis_backend_fd_add_client() *returns* the client fd; it does not
    # take one -- see _capi/libeis.py's module docstring.
    monkeypatch.setattr(_capi.libeis, "backend_fd_add_client", lambda p: 42)
    server = eis.Eis(0x1)
    assert server.add_client() == 42


def test_add_client_raises_on_negative_errno(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_capi.libeis, "backend_fd_add_client", lambda p: -1)
    server = eis.Eis(0x1)
    with pytest.raises(eis.Error):
        server.add_client()


def test_create_for_fd_calls_setup_backend_fd_with_only_the_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Eis.create_for_fd() passes `server` itself (relying on CObject's
    # _as_parameter_ to convert it to the raw pointer inside real ctypes
    # marshalling); a plain-function mock bypasses that conversion and
    # receives the object as-is, so check identity rather than the pointer
    # value.
    captured: dict[str, object] = {}

    def fake_setup(pointer: object) -> int:
        captured["pointer"] = pointer
        return 0

    monkeypatch.setattr(_capi.libeis, "new", lambda userdata: 0x1)
    monkeypatch.setattr(_capi.libeis, "setup_backend_fd", fake_setup)

    server = eis.Eis.create_for_fd()

    assert captured["pointer"] is server


def test_create_for_fd_raises_on_setup_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_capi.libeis, "new", lambda userdata: 0x1)
    monkeypatch.setattr(_capi.libeis, "setup_backend_fd", lambda p: -13)  # EACCES

    with pytest.raises(eis.Error):
        eis.Eis.create_for_fd()


def test_device_configure_sets_name_type_size_and_capabilities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        _capi.libeis,
        "device_configure_name",
        lambda p, name: calls.append(("name", name)),
    )
    monkeypatch.setattr(
        _capi.libeis,
        "device_configure_type",
        lambda p, t: calls.append(("type", t)),
    )
    monkeypatch.setattr(
        _capi.libeis,
        "device_configure_size",
        lambda p, w, h: calls.append(("size", w, h)),
    )
    monkeypatch.setattr(
        _capi.libeis,
        "device_configure_capability",
        lambda p, cap: calls.append(("capability", cap)),
    )

    device = eis.Device.wrap(0x1)
    assert device is not None
    device.configure(
        name="test-pointer",
        size=(1920, 1080),
        capabilities=(eis.DeviceCapability.POINTER,),
    )

    assert ("name", b"test-pointer") in calls
    assert ("type", eis.DeviceType.VIRTUAL) in calls
    assert ("size", 1920, 1080) in calls
    assert ("capability", eis.DeviceCapability.POINTER) in calls


def test_configuring_an_ord_composite_announces_each_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # libeis switches on each exact value, so an OR'd pair matched no case and
    # the seat or device was offered to the client with no capability at all.
    configured: list[tuple[str, eis.DeviceCapability]] = []
    monkeypatch.setattr(_capi.libeis, "device_configure_type", lambda p, t: None)
    for kind in ("device", "seat"):
        monkeypatch.setattr(
            _capi.libeis,
            f"{kind}_configure_capability",
            lambda p, cap, kind=kind: configured.append((kind, cap)),
        )
    device, seat = eis.Device.wrap(0x1), eis.Seat.wrap(0x2)
    assert device is not None
    assert seat is not None
    pointer, keyboard = eis.DeviceCapability.POINTER, eis.DeviceCapability.KEYBOARD

    device.configure(capabilities=(pointer | keyboard,))
    seat.configure_capabilities((pointer | keyboard,))
    assert configured == [
        ("device", pointer),
        ("device", keyboard),
        ("seat", pointer),
        ("seat", keyboard),
    ]

    with pytest.raises(TypeError, match=r"configure\(\) takes an iterable"):
        device.configure(capabilities=pointer)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="0x8000"):
        seat.configure_capabilities((eis.DeviceCapability(0x8000),))
    assert len(configured) == 4


@pytest.mark.parametrize(
    "event_type", [eis.EventType.SEAT_BIND, eis.EventType.SEAT_DEVICE_REQUESTED]
)
def test_seat_capabilities_answers_for_a_bind_and_a_device_request(
    event_type: eis.EventType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_capi.libeis, "event_get_type", lambda p: event_type)
    monkeypatch.setattr(
        _capi.libeis,
        "event_seat_has_capability",
        lambda p, cap: cap == eis.DeviceCapability.SCROLL,
    )
    event = eis.Event.wrap(0x1)
    assert event is not None
    assert event.seat_capabilities == (eis.DeviceCapability.SCROLL,)


def test_device_configure_adds_a_region(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[object, ...]] = []
    # configure() always calls device_configure_type(), regardless of which
    # optional parameters the caller passes.
    monkeypatch.setattr(_capi.libeis, "device_configure_type", lambda p, t: None)
    monkeypatch.setattr(_capi.libeis, "device_new_region", lambda p: 0xABC)
    monkeypatch.setattr(
        _capi.libeis,
        "region_set_size",
        lambda p, w, h: calls.append(("size", w, h)),
    )
    monkeypatch.setattr(
        _capi.libeis,
        "region_set_offset",
        lambda p, x, y: calls.append(("offset", x, y)),
    )
    monkeypatch.setattr(
        _capi.libeis,
        "region_set_physical_scale",
        lambda p, s: calls.append(("scale", s)),
    )
    monkeypatch.setattr(_capi.libeis, "region_add", lambda p: calls.append(("add",)))

    device = eis.Device.wrap(0x1)
    assert device is not None
    device.configure(
        regions=(
            eis.ConfigureRegion(offset=(0, 0), size=(800, 600), physical_scale=1.0),
        )
    )

    assert calls == [
        ("size", 800, 600),
        ("offset", 0, 0),
        ("scale", 1.0),
        ("add",),
    ]


def test_seat_new_device_raises_on_null(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_capi.libeis, "seat_new_device", lambda p: 0)
    seat = eis.Seat.wrap(0x1)
    assert seat is not None
    with pytest.raises(eis.Error):
        seat.new_device()


def test_client_new_seat_encodes_name_and_wraps_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = {}

    def fake_new_seat(pointer: int, name: bytes) -> int:
        captured["name"] = name
        return 0x99

    monkeypatch.setattr(_capi.libeis, "client_new_seat", fake_new_seat)
    client = eis.Client.wrap(0x1)
    assert client is not None
    seat = client.new_seat("default")

    assert captured["name"] == b"default"
    assert seat is not None
    assert seat._as_parameter_ == 0x99


def test_client_name_is_none_for_a_client_that_never_announced_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The handshake name is optional in the protocol, and libeis stores a
    # straight strdup of whatever arrived (checked in its source) -- so a
    # foreign client that never sent one reads back as NULL, which the old
    # unconditional .decode() turned into AttributeError out of repr().
    # This package's own clients cannot trigger it: ei's create_for_fd and
    # siblings force "unnamed" -- which is exactly why only a fake can
    # exercise the NULL here.
    monkeypatch.setattr(_capi.libeis, "client_get_name", lambda p: None)
    monkeypatch.setattr(_capi.libeis, "client_is_sender", lambda p: True)
    client = eis.Client.wrap(0x1)
    assert client is not None
    assert client.name is None
    assert "None" in repr(client)
    # A named client still decodes; the guard changes nothing for it.
    monkeypatch.setattr(_capi.libeis, "client_get_name", lambda p: b"some-client")
    assert client.name == "some-client"


def test_keymap_fd_dups_so_it_can_be_closed_independently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # See test_ei_objects.py's equivalent: eis_keymap_get_fd() is a plain
    # field read, not a duped/transferred fd.
    real_fd, write_fd = os.pipe()
    try:
        monkeypatch.setattr(_capi.libeis, "keymap_get_fd", lambda p: real_fd)

        keymap = eis.Keymap.wrap(0x1)
        assert keymap is not None

        f1 = keymap.fd
        f2 = keymap.fd
        try:
            assert f1.fileno() != real_fd
            assert f2.fileno() != real_fd
            assert f1.fileno() != f2.fileno()

            f1.close()
            os.fstat(real_fd)
            f2.close()
            os.fstat(real_fd)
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
    sequences: list[int] = []
    monkeypatch.setattr(
        _capi.libeis,
        "device_start_emulating",
        lambda p, seq: sequences.append(seq),
    )
    monkeypatch.setattr(_capi.libeis, "device_stop_emulating", lambda p: None)

    device = eis.Device.wrap(0x1)
    assert device is not None
    device.start_emulating()
    device.stop_emulating()
    device.start_emulating()
    device.start_emulating()

    # Only the climb is contractual; the counter is process-wide, so
    # absolute values depend on what else has run.
    assert all(b > a for a, b in itertools.pairwise(sequences)), sequences


def test_device_start_emulating_explicit_sequence_is_passed_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sequences: list[int] = []
    monkeypatch.setattr(
        _capi.libeis,
        "device_start_emulating",
        lambda p, seq: sequences.append(seq),
    )

    device = eis.Device.wrap(0x1)
    assert device is not None
    device.start_emulating(sequence=100)

    assert sequences == [100]


def test_device_start_emulating_shares_one_counter_with_the_ei_side(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Both modules draw from the same process-wide source, so a client and
    # a server in one process can never hand out the same sequence.
    #
    # This test reaches across into ei.Device, which the autouse fixture
    # above doesn't cover -- stub its ref/unref too, or a real installed
    # libei would dereference the fake 0x1 pointer and segfault.
    monkeypatch.setattr(ei.Device, "_instances", type(ei.Device._instances)())
    monkeypatch.setattr(ei.Device, "_ref_func", staticmethod(lambda p: None))
    monkeypatch.setattr(ei.Device, "_unref_func", staticmethod(lambda p: None))

    seen: list[int] = []
    monkeypatch.setattr(
        _capi.libeis, "device_start_emulating", lambda p, seq: seen.append(seq)
    )
    monkeypatch.setattr(
        _capi.libei, "device_start_emulating", lambda p, seq: seen.append(seq)
    )

    eis_device = eis.Device.wrap(0x1)
    ei_device = ei.Device.wrap(0x1)
    assert eis_device is not None and ei_device is not None

    eis_device.start_emulating()
    ei_device.start_emulating()
    eis_device.start_emulating()

    assert len(set(seen)) == len(seen), seen


def test_event_accessor_rejects_the_wrong_event_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Same silent-zero problem as on the client side: libeis returns
    # PointerEvent(dx=0.0, dy=0.0) rather than reporting the mismatch.
    monkeypatch.setattr(
        _capi.libeis, "event_get_type", lambda p: eis.EventType.KEYBOARD_KEY
    )
    reached = []
    monkeypatch.setattr(
        _capi.libeis, "event_pointer_get_dx", lambda p: reached.append(p)
    )
    event = eis.Event.wrap(0x1)
    assert event is not None

    with pytest.raises(TypeError, match=r"pointer_event.*POINTER_MOTION.*KEYBOARD_KEY"):
        _ = event.pointer_event
    assert not reached


def test_touch_up_event_carries_the_cancel_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        _capi.libeis, "event_get_type", lambda p: eis.EventType.TOUCH_UP
    )
    monkeypatch.setattr(_capi.libeis, "event_touch_get_id", lambda p: 3)
    monkeypatch.setattr(_capi.libeis, "event_touch_get_is_cancel", lambda p: False)
    event = eis.Event.wrap(0x1)
    assert event is not None
    assert event.touch_up_event == eis.TouchUpEvent(touchid=3, is_cancel=False)


@pytest.mark.parametrize("text", ["", "a" * 255, "a\0b"])
def test_text_utf8_refuses_what_libeis_would_drop(text: str) -> None:
    # The rule is ei's; see test_text_utf8_refuses_what_libei_would_drop.
    device = eis.Device.wrap(0x1)
    assert device is not None
    with pytest.raises(ValueError, match="text_utf8"):
        device.text_utf8(text)


def test_text_events_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        _capi.libeis, "event_get_type", lambda p: eis.EventType.TEXT_UTF8
    )
    monkeypatch.setattr(_capi.libeis, "event_text_get_utf8", lambda p: "héllo".encode())
    event = eis.Event.wrap(0x1)
    assert event is not None
    assert event.text_utf8_event == eis.TextUtf8Event(text="héllo")

    # A NULL string is not an error -- it means no text, not a broken event.
    monkeypatch.setattr(_capi.libeis, "event_text_get_utf8", lambda p: None)
    assert event.text_utf8_event == eis.TextUtf8Event(text="")


def test_region_mapping_id_round_trips(monkeypatch: pytest.MonkeyPatch) -> None:
    stored: list[bytes] = []
    monkeypatch.setattr(
        _capi.libeis, "region_set_mapping_id", lambda p, v: stored.append(v)
    )
    monkeypatch.setattr(
        _capi.libeis, "region_get_mapping_id", lambda p: stored[-1] if stored else None
    )
    region = eis.Region.wrap(0x1)
    assert region is not None
    assert region.mapping_id is None
    assert region.set_mapping_id("screen-0") is region
    assert region.mapping_id == "screen-0"


@pytest.mark.skipif(
    not hasattr(os, "memfd_create"),
    reason="os.memfd_create is Linux/FreeBSD only",
)
def test_keymap_fd_is_rewound(monkeypatch: pytest.MonkeyPatch) -> None:
    fd = os.memfd_create("keymap")
    try:
        os.write(fd, b"xkb_keymap {};")
        monkeypatch.setattr(_capi.libeis, "keymap_get_fd", lambda p: fd)
        keymap = eis.Keymap.wrap(0x1)
        assert keymap is not None
        with keymap.fd as f:
            assert f.read() == b"xkb_keymap {};"
    finally:
        os.close(fd)
