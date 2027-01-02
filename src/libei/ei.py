"""Pythonic wrapper around libei -- the EI *client* library.

An EI client is either a :class:`Sender` (injects input -- what a remote-
control or automation client wants) or a :class:`Receiver` (consumes input
-- what a compositor implementation wants). Both are :class:`Context`
subclasses.

Typical sender usage. Note the ``dispatch()`` call: :attr:`Context.events`
drains only what is already queued, so it yields nothing until
``dispatch()`` has read from the connection::

    ctx = Sender.create_for_fd(eis_fd, name="my-app")

    device = None
    while device is None:
        ctx.dispatch()
        for event in ctx.events:
            if event.event_type is EventType.SEAT_ADDED:
                event.seat.bind((DeviceCapability.POINTER,))
            elif event.event_type is EventType.DEVICE_RESUMED:
                device = event.device

    device.start_emulating().pointer_motion(5, 0).frame().stop_emulating()

Wait for ``DEVICE_RESUMED``, not ``DEVICE_ADDED``: a device arrives paused,
and libei calls sending events before it resumes "a client bug".

A real client should ``select()`` on :attr:`Context.fd` rather than
spinning, and give up after a timeout; see the README for that form.

Keys are raw Linux evdev keycodes -- key *positions*, not characters, and
no character or keysym mapping happens here. To type text under the user's
actual layout, either read :attr:`Device.keymap` and resolve through it
(e.g. with ``xkbcommon``), or use :meth:`Device.text_utf8` where libei 1.6
is available and the device has :attr:`DeviceCapability.TEXT`.
"""

from __future__ import annotations

import contextlib
import dataclasses
import enum
import errno
import itertools
import logging
import operator
import os
from collections.abc import Iterable, Iterator
from ctypes import byref, c_double, c_int, c_void_p
from pathlib import Path
from typing import IO, Any, TypeVar

from . import _capi
from ._capi.libei import log_handler_t
from ._capi.loader import LibraryNotFoundError
from ._cobject import INT32, KEY, UINT32, UINT64, CObject, in_range

logger = logging.getLogger("libei.ei")

# Process-wide rather than per-Device, deliberately. libei requires the
# emulation sequence to increase on every ei_device_start_emulating() call
# for a given device; a counter stored on the Python wrapper would restart
# at 1 whenever that wrapper was garbage-collected and later rebuilt from
# the same C pointer, repeating sequence numbers for a device that is very
# much still alive. Sharing one counter across all devices trivially
# satisfies the per-device requirement and has no such lifetime coupling.
# itertools.count().__next__ is atomic under CPython, so no lock is needed.
_emulating_sequence = itertools.count(1)


def _next_emulating_sequence() -> int:
    """The next emulating-event sequence number: 32-bit, and never 0."""
    # Masked into uint32 to match the C parameter. libei asks callers to
    # keep wraparound detection "reasonable"; skipping 0 keeps the value
    # away from anything that might read as unset.
    return (next(_emulating_sequence) % 0xFFFFFFFF) + 1


def is_available() -> bool:
    """Whether libei.so.1 can be loaded on this system.

    Loadable is not the same as usable: see :func:`unusable_reason`, which
    an installed-but-unusable libei is reported by.
    """
    return _capi.libei.lib.is_available()


def installed_version() -> tuple[int, int, int] | None:
    """The installed libei's version, or ``None`` where it cannot be read.

    Read from the mapped library's file name, because libei exports no
    runtime version accessor. ``None`` means unknown -- not old, and not
    broken: the library may not load, the process may not be on Linux, or
    the file may carry no version suffix. A prerelease micro (900 or more)
    reads as the next minor, since that is what such a snapshot carries;
    Debian 13's 1.3.901 answers ``(1, 4, 0)``.
    """
    return _capi.libei.lib.installed_version()


def unusable_reason() -> str | None:
    """Why :class:`Sender`/:class:`Receiver` cannot be created here, if so.

    ``None`` when a context can be created. Otherwise the sentence
    :meth:`Sender.create_for_fd` and its siblings would raise, so a caller
    that probes capabilities rather than catching exceptions -- a test
    harness choosing an input backend, say -- can decline for the same
    reason and say why, without constructing anything first.

    Today that is exactly one condition: the libei 1.3.901/1.4.0
    pre-handshake teardown crash described in
    ``docs/developers/verification.md``. The answer honours the override
    environment variable, so it reports what creation will actually do.
    """
    if not _teardown_crashes_before_handshake():
        return None
    if os.environ.get(_ALLOW_CRASHING_TEARDOWN_ENV):
        return None
    return _CRASHING_TEARDOWN_REASON


# libei 1.3.901 and 1.4.0 segfault when any ei context is torn down before
# its handshake finishes. ei_disconnect() calls
# ei_connection_remove_pending_callbacks(ei->connection) whenever the state
# is anything but EI_STATE_NEW -- but the connection object is created only
# when the *server's* handshake message arrives, so in EI_STATE_BACKEND
# (transport set up, nothing exchanged yet) the pointer is still NULL and
# that helper walks its list without checking. Upstream closed it in 1.5.0
# by widening the guard to `state != EI_STATE_NEW && state !=
# EI_STATE_BACKEND`; 1.2.1 and older never had the crashing call at all.
#
# Three paths reach it, which is why creating such a context is refused
# rather than the two reachable ones being patched over: disconnect(), the
# finalizer's ei_unref() -- and libei's own error handling inside
# ei_dispatch() when the server goes away before replying, which no
# binding can intercept. Measured against Debian trixie's 1.3.901; see
# docs/developers/verification.md.
#
# Asked as a version, not as a capability, for once: 1.5.0 added no public
# function at all (its only header change was ei_event_free giving way to a
# declared-but-never-exported ei_event_ref), so there is no symbol whose
# presence separates a fixed build from a crashing one. The file name behind
# the soname is the only evidence there is -- and 1.3.901 normalizes to
# 1.4.0, so the half-open range below names exactly the two releases.
_TEARDOWN_CRASH_FIRST = (1, 4, 0)
_TEARDOWN_CRASH_FIXED_IN = (1, 5, 0)

# Set to any non-empty value to use an affected libei anyway -- for a
# caller who knows their server always completes the handshake and never
# goes away mid-connect. An environment variable rather than an argument
# because it is a property of the installed library, not of one call.
_ALLOW_CRASHING_TEARDOWN_ENV = "PYTHON_LIBEI_ALLOW_PRE_HANDSHAKE_CRASH"

# One wording, two readers: the exception a creation raises and the reason
# unusable_reason() hands a caller that asked instead of tried. Keeping them
# literally the same string is the point -- a probe that declines and an
# exception that explains must not drift into two different stories.
_CRASHING_TEARDOWN_REASON = (
    "this libei (1.3.901 or 1.4.0) segfaults when an ei context is torn down "
    "before its handshake completes, including from inside its own "
    "ei_dispatch() when the server goes away first, so no context is created "
    "here. Upstream fixed it in 1.5.0; Debian trixie ships an affected "
    f"1.3.901. Set {_ALLOW_CRASHING_TEARDOWN_ENV}=1 to use it anyway."
)

_warned_about_crashing_teardown = False


def _teardown_crashes_before_handshake() -> bool:
    """Whether the installed libei segfaults on a pre-handshake teardown.

    False when the version cannot be read at all: an unreadable version is
    not evidence of a broken one, and refusing on a guess would deny a
    working library to anyone whose libei is installed under a name this
    cannot parse.
    """
    version = _capi.libei.lib.installed_version()
    if version is None:
        return False
    return _TEARDOWN_CRASH_FIRST <= version < _TEARDOWN_CRASH_FIXED_IN


def _refuse_a_crashing_libei() -> None:
    """Raise before allocating a context an affected libei cannot free.

    Checked at creation, not at teardown, because the crash is not
    confined to the calls this package makes: libei reaches the same code
    from inside ei_dispatch() when the connection drops before the
    handshake completes. A context that cannot be torn down safely is
    better refused than handed out.
    """
    global _warned_about_crashing_teardown
    reason = unusable_reason()
    if reason is not None:
        raise RuntimeError(reason)
    # Usable, but say so once if that is only because the override is set:
    # unusable_reason() answers None either way, and the difference between
    # "fine" and "you accepted this" belongs in the log.
    if _teardown_crashes_before_handshake() and not _warned_about_crashing_teardown:
        _warned_about_crashing_teardown = True
        logger.warning(
            "%s is set: using a libei (1.3.901/1.4.0) that segfaults when "
            "a context is torn down before its handshake completes",
            _ALLOW_CRASHING_TEARDOWN_ENV,
        )


class Error(Exception):
    """A libei call failed.

    ``errno`` is the positive errno where libei reported one (its setup
    functions return a negative errno rather than setting the global), and
    ``None`` where the failure was a NULL return with no code attached.
    """

    def __init__(self, message: str, errno: int | None = None) -> None:
        """Record the failure message and, where libei reported one, errno."""
        super().__init__(message)
        self.message = message
        self.errno = errno


class EventType(enum.IntEnum):
    """Mirrors ``enum ei_event_type`` from libei.h.

    libei's own docs say this enum "is not exhaustive, future versions of
    this library may add new event types" and that unknown events must
    still be released with ``ei_event_unref()``. :attr:`Event.event_type`
    honors that: a value not listed here is returned as a plain ``int``
    rather than raising.
    """

    CONNECT = 1
    DISCONNECT = 2
    SEAT_ADDED = 3
    SEAT_REMOVED = 4
    DEVICE_ADDED = 5
    DEVICE_REMOVED = 6
    DEVICE_PAUSED = 7
    DEVICE_RESUMED = 8
    KEYBOARD_MODIFIERS = 9
    PONG = 90
    SYNC = 91
    FRAME = 100
    DEVICE_START_EMULATING = 200
    DEVICE_STOP_EMULATING = 201
    POINTER_MOTION = 300
    POINTER_MOTION_ABSOLUTE = 400
    BUTTON_BUTTON = 500
    SCROLL_DELTA = 600
    SCROLL_STOP = 601
    SCROLL_CANCEL = 602
    SCROLL_DISCRETE = 603
    KEYBOARD_KEY = 700
    TOUCH_DOWN = 800
    TOUCH_UP = 801
    TOUCH_MOTION = 802
    TEXT_KEYSYM = 900
    TEXT_UTF8 = 901
    # Everything below exists on libei's main branch but in NO released
    # version -- 1.6.0's enum ei_event_type stops at EI_EVENT_TEXT_UTF8.
    # The values match upstream main exactly, so they are ready for the
    # release that adds them, but no shipping library can send these and
    # this package binds none of main's gesture/stylus accessors (nothing
    # released exports them to verify against). See docs/vs-snegg.md.
    SWIPE_BEGIN = 1000
    SWIPE_UPDATE = 1001
    SWIPE_END = 1002
    SWIPE_ABORTED = 1003
    PINCH_BEGIN = 1010
    PINCH_UPDATE = 1011
    PINCH_END = 1012
    PINCH_ABORTED = 1013
    HOLD_BEGIN = 1020
    HOLD_END = 1021
    HOLD_ABORTED = 1022
    STYLUS_PROXIMITY_IN = 1101
    STYLUS_PROXIMITY_OUT = 1102
    STYLUS_ERASE_START = 1103
    STYLUS_ERASE_STOP = 1104
    STYLUS_TIP_DOWN = 1105
    STYLUS_TIP_UP = 1106
    STYLUS_AXIS = 1107


class DeviceCapability(enum.IntFlag):
    """Mirrors ``enum ei_device_capability`` from libei.h.

    An :class:`enum.IntFlag` so callers can talk about sets of them. libei's
    own functions still never take an OR'd mask -- the variadic seat calls
    read one value per vararg -- so :meth:`Seat.bind` and its siblings
    decompose a composite such as ``POINTER | KEYBOARD`` into its members
    before calling, and refuse (with :class:`ValueError`) a value carrying
    bits that match no member here. See :func:`_individual_capabilities`
    for why both halves of that matter.
    """

    POINTER = 1 << 0
    POINTER_ABSOLUTE = 1 << 1
    KEYBOARD = 1 << 2
    TOUCH = 1 << 3
    SCROLL = 1 << 4
    BUTTON = 1 << 5
    TEXT = 1 << 6
    # On libei's main branch only: 1.6.0's enum ei_device_capability
    # stops at TEXT. Binding one of these against a released library is a
    # silent noop -- no error, no device.
    GESTURES = 1 << 7
    STYLUS = 1 << 8


_Capability = TypeVar("_Capability", bound=enum.IntFlag)


def _individual_capabilities(
    capabilities: Iterable[_Capability], method: str, kind: type[_Capability]
) -> tuple[_Capability, ...]:
    """``capabilities`` decomposed into single-bit members of ``kind``, order kept.

    ``kind`` is this module's :class:`DeviceCapability` or
    :class:`libei.eis.DeviceCapability`: the server's two configure calls
    take one value apiece rather than varargs, but switch on it the same
    way.

    The three variadic seat calls (:meth:`Seat.bind`,
    :meth:`Seat.request_device`, :meth:`Seat.unbind`) hand one *individual*
    capability per vararg to a C side that reads them with ``va_arg`` and
    switches on each exact value. A composite such as
    ``POINTER | KEYBOARD`` -- which :class:`DeviceCapability` being an
    :class:`enum.IntFlag` makes the natural thing to write -- matches no
    case in that switch, silently binds nothing, and leaves the caller
    waiting forever for a DEVICE_ADDED that is never coming. Emptiness was
    already refused for exactly that hang while the OR'd form slid through
    unvalidated, so composites are taken apart here before they reach the
    C call.

    Decomposed by masking against the enum's declared members rather than
    by iterating the value, because iterating an ``IntFlag`` *instance*
    only arrived in Python 3.11 and this package supports 3.10. Bits that
    match no member raise :class:`ValueError` naming them: silently
    dropping them would send less than the caller asked for and recreate
    the hang one bit at a time. A bare :class:`DeviceCapability` (not
    wrapped in an iterable) is refused with :class:`TypeError` rather than
    being iterated, because on 3.11+ that would quietly work while on 3.10
    it would fail -- the same call has to mean the same thing on every
    supported interpreter. Repeated members collapse to one vararg; libei
    treats a duplicate as idempotent anyway, and sending it twice says
    nothing the first did not.
    """
    # enum.Flag, not `kind`: ei and eis each define an identically named
    # DeviceCapability, and a test harness driving both ends has both
    # imported -- a bare member of the *sibling* module's enum would pass an
    # isinstance against this one and fall into the iteration below, which
    # is the exact 3.10-vs-3.11 divergence this guard exists to close.
    if isinstance(capabilities, enum.Flag):
        raise TypeError(
            f"{method}() takes an iterable of capabilities, not a bare "
            "DeviceCapability -- wrap it in a tuple, as in "
            "(DeviceCapability.POINTER,)"
        )
    members: list[_Capability] = []
    for value in capabilities:
        # operator.index, not int(): int() would quietly accept a str or
        # truncate a float, both of which the previous c_int() conversion
        # refused with TypeError -- validation must not loosen typing.
        remaining = operator.index(value)
        for member in kind:
            if remaining & member.value:
                remaining &= ~member.value
                if member not in members:
                    members.append(member)
        if remaining:
            raise ValueError(
                f"{method}() was given {value!r}, which carries bits "
                f"{hex(remaining)} matching no DeviceCapability member -- "
                "sent as-is they would match no case in libei's switch "
                "and be silently dropped"
            )
    return tuple(members)


# protocol.xml's bound on one `utf8` request. libei only logs a longer text,
# or an empty one, and drops it.
_MAX_TEXT_BYTES = 254


def _encoded_text(text: str) -> bytes:
    """``text`` as the UTF-8 one ``utf8`` request can carry, or ``ValueError``.

    Not split here: the protocol allows one of these requests per frame, and
    where a frame ends is the caller's to say.
    """
    data = text.encode("utf-8")
    if not 1 <= len(data) <= _MAX_TEXT_BYTES:
        raise ValueError(
            f"text_utf8() sends 1 to {_MAX_TEXT_BYTES} bytes of UTF-8, not "
            f"{len(data)} -- send longer text in pieces, each followed by its "
            "own frame()"
        )
    if b"\0" in data:
        raise ValueError(
            "text_utf8() cannot send a NUL: the text travels as a C string, "
            "so everything after it would be lost"
        )
    return data


class DeviceType(enum.IntEnum):
    """Whether a device is synthesised or backed by real hardware."""

    VIRTUAL = 1
    PHYSICAL = 2


class KeymapType(enum.IntEnum):
    """Keymap format. libei defines exactly one."""

    XKB = 1


class _LogPriority(enum.IntEnum):
    """The log levels, as the integers the C library passes to its handler."""

    DEBUG = 10
    INFO = 20
    WARNING = 30
    ERROR = 40


@dataclasses.dataclass(frozen=True, slots=True)
class XkbModifiersEvent:
    """XKB modifier state from a KEYBOARD_MODIFIERS event.

    ``depressed``/``latched``/``locked`` are XKB's own mod-state bitmasks;
    ``group`` is the active keyboard layout group.
    """

    depressed: int
    latched: int
    locked: int
    group: int


@dataclasses.dataclass(frozen=True, slots=True)
class KeyEvent:
    """Key code and press state from a KEYBOARD_KEY event.

    ``key`` is a Linux ``KEY_*`` code, the same numbering
    :meth:`Device.keyboard_key` sends.
    """

    key: int
    is_press: bool


@dataclasses.dataclass(frozen=True, slots=True)
class ButtonEvent:
    """Button code and press state from a BUTTON_BUTTON event.

    ``button`` is a Linux ``BTN_*`` code, the same numbering
    :meth:`Device.button` sends.
    """

    button: int
    is_press: bool


@dataclasses.dataclass(frozen=True, slots=True)
class PointerEvent:
    """Relative motion deltas, in logical pixels, from a POINTER_MOTION event."""

    dx: float
    dy: float


@dataclasses.dataclass(frozen=True, slots=True)
class PointerAbsoluteEvent:
    """Absolute position from a POINTER_MOTION_ABSOLUTE event.

    In the logical pixel space of the :class:`Region` the emitting device
    covers -- see :meth:`Event.pointer_absolute_event`.
    """

    x: float
    y: float


@dataclasses.dataclass(frozen=True, slots=True)
class ScrollEvent:
    """Smooth scroll deltas from a SCROLL_DELTA event."""

    dx: float
    dy: float


@dataclasses.dataclass(frozen=True, slots=True)
class ScrollDiscreteEvent:
    """Detent scroll deltas (120 per detent) from a SCROLL_DISCRETE event."""

    dx: int
    dy: int


@dataclasses.dataclass(frozen=True, slots=True)
class ScrollStopEvent:
    """Which axes stopped scrolling, from a SCROLL_STOP/SCROLL_CANCEL event."""

    stop_x: bool
    stop_y: bool


@dataclasses.dataclass(frozen=True, slots=True)
class TouchEvent:
    """Touch id and position from a TOUCH_DOWN or TOUCH_MOTION event."""

    touchid: int
    x: float
    y: float


@dataclasses.dataclass(frozen=True, slots=True)
class TouchUpEvent:
    """Touch id and cancellation flag from a TOUCH_UP event.

    See :meth:`Event.touch_up_event` for when ``is_cancel`` is trustworthy.
    """

    touchid: int
    is_cancel: bool


@dataclasses.dataclass(frozen=True, slots=True)
class TextUtf8Event:
    """UTF-8 text carried by a TEXT_UTF8 event."""

    text: str


@dataclasses.dataclass(frozen=True, slots=True)
class TextKeysymEvent:
    """Keysym and press state from a TEXT_KEYSYM event."""

    keysym: int
    is_press: bool


class Region(CObject):
    """A rectangular area of the desktop an absolute device maps onto.

    A device with :attr:`DeviceCapability.POINTER_ABSOLUTE` or ``TOUCH``
    covers one or more regions, and the coordinates passed to
    :meth:`Device.pointer_motion_absolute` are in the desktop-wide logical
    pixel space those regions sit in -- not relative to any one of them.
    Use :meth:`convert_point` to go the other way.
    """

    _ref_func = staticmethod(_capi.libei.region_ref)
    _unref_func = staticmethod(_capi.libei.region_unref)
    _parent_type = staticmethod(lambda: Device)

    def __repr__(self) -> str:
        """The size and position, as WxH+X+Y."""
        w, h = self.dimension
        x, y = self.position
        return f"<Region {w}x{h}+{x}+{y}>"

    @property
    def position(self) -> tuple[int, int]:
        """Top-left corner of the region, in logical pixels."""
        return (
            _capi.libei.region_get_x(self),
            _capi.libei.region_get_y(self),
        )

    @property
    def dimension(self) -> tuple[int, int]:
        """Width and height of the region, in logical pixels."""
        return (
            _capi.libei.region_get_width(self),
            _capi.libei.region_get_height(self),
        )

    @property
    def physical_scale(self) -> float:
        """Scale between logical pixels and this region's physical size."""
        return _capi.libei.region_get_physical_scale(self)

    @property
    def mapping_id(self) -> str | None:
        """Identifier shared by regions that map to the same thing.

        ``None`` where the server set none. Requires libei 1.1.
        """
        raw = _capi.libei.region_get_mapping_id(self)
        return None if raw is None else raw.decode("utf-8")

    def convert_point(self, x: float, y: float) -> tuple[float, float] | None:
        """Convert a desktop-wide point to one relative to this region.

        Returns the point with the region's offset subtracted, or ``None``
        if it falls outside the region -- which is also how you test
        membership without a second :meth:`contains` call.
        """
        # x/y are in-out parameters: libei overwrites them only when the
        # point is inside, so the return value has to gate reading them.
        cx, cy = c_double(x), c_double(y)
        if not _capi.libei.region_convert_point(self, byref(cx), byref(cy)):
            return None
        return (cx.value, cy.value)

    def contains(self, x: float, y: float) -> bool:
        """Whether the given logical-pixel point falls inside this region."""
        return bool(_capi.libei.region_contains(self, x, y))


class Keymap(CObject):
    """The XKB keymap the server has assigned to a keyboard device.

    Read :attr:`fd` and :attr:`size` to feed it to ``xkbcommon`` and work
    out which keycode produces a given character -- see the module
    docstring on why keycodes are positions rather than characters.
    """

    _ref_func = staticmethod(_capi.libei.keymap_ref)
    _unref_func = staticmethod(_capi.libei.keymap_unref)
    _parent_type = staticmethod(lambda: Device)

    @property
    def keymap_type(self) -> KeymapType:
        """Keymap format; currently always XKB."""
        return KeymapType(_capi.libei.keymap_get_type(self))

    @property
    def size(self) -> int:
        """Size of the keymap data, in bytes."""
        return _capi.libei.keymap_get_size(self)

    @property
    def fd(self) -> IO[bytes]:
        """Memmap-able file descriptor holding the keymap data.

        A fresh duplicate on each read, which the caller owns and should
        close; the keymap keeps its own. Rewound to position 0 where the
        fd allows it, so the data is simply readable.
        """
        # ei_keymap_get_fd() is a plain field read; the keymap still owns
        # that fd. os.fdopen() would make the returned file object close
        # it, so duplicate it and hand out the copy.
        raw_fd = _capi.libei.keymap_get_fd(self)
        if raw_fd < 0:
            # Without this, os.dup(-1) surfaces as a bare EBADF that says
            # nothing about which object failed.
            raise Error("ei_keymap_get_fd() reported no usable file descriptor")
        duplicate = os.dup(raw_fd)
        # dup(2) shares the file offset with the original, and libei's own
        # fd is normally sitting at EOF -- reading straight from the copy
        # returned zero bytes and no error, which looks exactly like an
        # empty keymap. Rewind the copy; the offset is shared, so this
        # also rewinds libei's, which is harmless for a memfd it only ever
        # mmaps. A keymap fd is documented as memmap-able and so always
        # seekable, but tolerate one that isn't rather than turning a
        # readable fd into an exception.
        with contextlib.suppress(OSError):
            os.lseek(duplicate, 0, os.SEEK_SET)
        return os.fdopen(duplicate, "rb")

    @property
    def device(self) -> Device:
        """The device this keymap belongs to."""
        device = Device.wrap(_capi.libei.keymap_get_device(self), owner=self)
        # wrap() is typed `T | None` because the C API's getters may
        # return NULL in general; this one is documented never to. The
        # assert is here to narrow the type for mypy, not to enforce an
        # invariant -- under `python -O` it vanishes and a surprise NULL
        # surfaces as an AttributeError on None at the caller, which is
        # survivable. Contrast _cobject.py's cross-class pointer check,
        # which guards memory safety and so is a real `raise`. Every
        # other `assert ... is not None` in this module is the same
        # narrowing idiom.
        assert device is not None
        return device


class Touch(CObject):
    """One touch point, from :meth:`Device.touch_new` to up or cancel.

    Created per touch rather than per device, so several can be in flight
    at once for a multi-touch gesture. Like the :class:`Device` methods,
    the calls here only queue -- :meth:`Device.frame` commits them.

    Keep the object until the touch is over: dropping it lifts the finger.
    """

    _unref_func = staticmethod(_capi.libei.touch_unref)
    _parent_type = staticmethod(lambda: Device)

    @property
    def device(self) -> Device:
        """The device this touch belongs to."""
        device = Device.wrap(_capi.libei.touch_get_device(self), owner=self)
        assert device is not None
        return device

    def down(self, x: float, y: float) -> Touch:
        """Begin the touch at the given point."""
        _capi.libei.touch_down(self, x, y)
        return self

    def motion(self, x: float, y: float) -> Touch:
        """Move the in-progress touch to the given point."""
        _capi.libei.touch_motion(self, x, y)
        return self

    def up(self) -> Touch:
        """End the touch."""
        _capi.libei.touch_up(self)
        return self

    def cancel(self) -> Touch:
        """End the touch as cancelled rather than logically released.

        Requires libei 1.4. It also needs version 2 or later of the
        ``ei_touchscreen`` interface on both sides -- against an older EIS
        implementation the call succeeds but arrives as a plain release.
        """
        _capi.libei.touch_cancel(self)
        return self


class Device(CObject):
    """An input device the server has handed this client.

    Never constructed directly: ask for capabilities with
    :meth:`Seat.bind`, then take the device off the DEVICE_ADDED event and
    wait for DEVICE_RESUMED before sending anything.

    The sending methods queue an event and return ``self``, so a whole
    input sequence chains: :meth:`start_emulating`, the events themselves,
    :meth:`frame` to commit them as one logical hardware event, then
    :meth:`stop_emulating`.
    """

    _ref_func = staticmethod(_capi.libei.device_ref)
    _unref_func = staticmethod(_capi.libei.device_unref)
    _parent_type = staticmethod(lambda: Seat)
    _parent_getter = staticmethod(_capi.libei.device_get_seat)

    def __repr__(self) -> str:
        """Name, device type and capabilities -- what tells two devices apart."""
        caps = "|".join(c.name or str(c.value) for c in self.capabilities)
        return f"<Device {self.name!r} {self.device_type.name} {caps}>"

    @property
    def device_type(self) -> DeviceType:
        """Whether the device is virtual or represents real hardware."""
        return DeviceType(_capi.libei.device_get_type(self))

    @property
    def name(self) -> str:
        """The device name assigned by the server.

        Never ``None``, unlike :attr:`Seat.name`: the device name event is
        just as optional on the wire, but libei pre-fills ``unnamed
        device`` at device creation -- checked in its source -- so the C
        getter always has something to hand back.
        """
        return _capi.libei.device_get_name(self).decode("utf-8")

    @property
    def width(self) -> int:
        """Device width in logical pixels; 0 if unsized."""
        return _capi.libei.device_get_width(self)

    @property
    def height(self) -> int:
        """Device height in logical pixels; 0 if unsized."""
        return _capi.libei.device_get_height(self)

    @property
    def capabilities(self) -> tuple[DeviceCapability, ...]:
        """The capabilities this object actually has."""
        return tuple(
            c for c in DeviceCapability if _capi.libei.device_has_capability(self, c)
        )

    @property
    def regions(self) -> tuple[Region, ...]:
        """The device's regions, in index order."""
        regions = []
        index = 0
        while True:
            pointer = _capi.libei.device_get_region(self, index)
            if not pointer:
                break
            region = Region.wrap(pointer, owner=self)
            assert region is not None
            regions.append(region)
            index += 1
        return tuple(regions)

    @property
    def seat(self) -> Seat:
        """The seat this device belongs to."""
        seat = Seat.wrap(_capi.libei.device_get_seat(self), owner=self)
        assert seat is not None
        return seat

    @property
    def keymap(self) -> Keymap | None:
        """The device's keymap, or None if it has no keyboard capability."""
        return Keymap.wrap(_capi.libei.device_keyboard_get_keymap(self), owner=self)

    def close(self) -> None:
        """Ask the server to remove this device."""
        _capi.libei.device_close(self)

    def start_emulating(self, sequence: int | None = None) -> Device:
        """Begin an emulation transaction; pair with :meth:`stop_emulating`.

        ``sequence`` identifies the transaction and, per libei, "must go up
        by at least 1 on each call". The default draws from a process-wide
        counter that satisfies that for every device.
        """
        if sequence is None:
            sequence = _next_emulating_sequence()
        _capi.libei.device_start_emulating(self, in_range("sequence", sequence, UINT32))
        return self

    def stop_emulating(self) -> Device:
        """End the transaction opened by :meth:`start_emulating`."""
        _capi.libei.device_stop_emulating(self)
        return self

    def frame(self, timestamp: int | None = None) -> Device:
        """Commit the events queued since the last frame as one logical hardware event.

        ``timestamp`` defaults to the context's current time.
        """
        if timestamp is None:
            timestamp = _capi.libei.now(_capi.libei.device_get_context(self))
        _capi.libei.device_frame(self, in_range("timestamp", timestamp, UINT64))
        return self

    def pointer_motion(self, dx: float, dy: float) -> Device:
        """Queue a relative pointer motion, in logical pixels."""
        _capi.libei.device_pointer_motion(self, dx, dy)
        return self

    def pointer_motion_absolute(self, x: float, y: float) -> Device:
        """Queue an absolute pointer motion, in the device's region."""
        _capi.libei.device_pointer_motion_absolute(self, x, y)
        return self

    def button(self, button: int, is_press: bool) -> Device:
        """Queue a button press or release.

        ``button`` is a Linux ``BTN_*`` code (e.g. ``0x110`` for ``BTN_LEFT``).
        """
        _capi.libei.device_button_button(
            self, in_range("button", button, UINT32), is_press
        )
        return self

    def keyboard_key(self, key: int, is_press: bool) -> Device:
        """Queue a key press or release, by Linux ``KEY_*`` keycode."""
        _capi.libei.device_keyboard_key(self, in_range("key", key, KEY), is_press)
        return self

    def scroll_delta(self, dx: float, dy: float) -> Device:
        """Queue a smooth scroll, in logical pixels."""
        _capi.libei.device_scroll_delta(self, dx, dy)
        return self

    def scroll_discrete(self, dx: int, dy: int) -> Device:
        """Queue a discrete (detent) scroll; one detent is 120."""
        _capi.libei.device_scroll_discrete(
            self, in_range("dx", dx, INT32), in_range("dy", dy, INT32)
        )
        return self

    def scroll_stop(self, stop_x: bool, stop_y: bool) -> Device:
        """Signal that scrolling has stopped on the given axes."""
        _capi.libei.device_scroll_stop(self, stop_x, stop_y)
        return self

    def scroll_cancel(self, cancel_x: bool, cancel_y: bool) -> Device:
        """Signal that scroll kinetics are cancelled on the given axes."""
        _capi.libei.device_scroll_cancel(self, cancel_x, cancel_y)
        return self

    def region_at(self, x: float, y: float) -> Region | None:
        """The region containing this desktop-wide point, or None.

        Requires libei 1.1.
        """
        return Region.wrap(_capi.libei.device_get_region_at(self, x, y), owner=self)

    def text_utf8(self, text: str) -> Device:
        """Send text directly, for a device with the TEXT capability.

        The compositor turns this into whatever key events its own layout
        needs -- the one path here that types *characters* rather than key
        positions. Requires libei 1.6 on both sides, and is silently
        ignored by a device without :attr:`DeviceCapability.TEXT`.

        One call carries 1 to 254 bytes of UTF-8 and no NUL, and one frame
        carries one call: anything else raises :class:`ValueError` here, or
        is dropped by libei. Send longer text in pieces, each followed by
        its own :meth:`frame`.
        """
        data = _encoded_text(text)
        _capi.libei.device_text_utf8_with_length(self, data, len(data))
        return self

    def text_keysym(self, keysym: int, is_press: bool) -> Device:
        """Send an XKB keysym, for a device with the TEXT capability.

        Requires libei 1.6 on both sides.
        """
        _capi.libei.device_text_keysym(
            self, in_range("keysym", keysym, UINT32), is_press
        )
        return self

    def touch_new(self) -> Touch:
        """Start a new touch on a device with the TOUCH capability."""
        pointer = _capi.libei.device_touch_new(self)
        if not pointer:
            raise Error("ei_device_touch_new() returned NULL")
        touch = Touch.adopt(pointer, owner=self)
        assert touch is not None
        return touch


class Seat(CObject):
    """A group of devices the server offers, arriving as SEAT_ADDED.

    A seat advertises capabilities; :meth:`bind` asks for the ones you
    want, and the server answers with devices.
    """

    _ref_func = staticmethod(_capi.libei.seat_ref)
    _unref_func = staticmethod(_capi.libei.seat_unref)

    def __repr__(self) -> str:
        """The seat's name and capabilities."""
        caps = "|".join(c.name or str(c.value) for c in self.capabilities)
        return f"<Seat {self.name!r} {caps}>"

    @property
    def name(self) -> str | None:
        """The seat name the server assigned, or ``None`` if it never did.

        The protocol's seat name event is optional ("This event is
        optional", per upstream's protocol.xml) and libei fills in no
        default for a seat, so against a server that skips it the C getter
        answers NULL -- checked in libei's own source rather than assumed.
        Devices differ: libei names every client-side device ``unnamed
        device`` at creation, which is why :attr:`Device.name` stays a
        plain ``str``.
        """
        raw = _capi.libei.seat_get_name(self)
        return None if raw is None else raw.decode("utf-8")

    @property
    def capabilities(self) -> tuple[DeviceCapability, ...]:
        """The capabilities this object actually has."""
        return tuple(
            c for c in DeviceCapability if _capi.libei.seat_has_capability(self, c)
        )

    def bind(self, capabilities: tuple[DeviceCapability, ...]) -> None:
        """Request these capabilities from the seat.

        The server responds by adding matching devices, surfacing as
        DEVICE_ADDED events. An OR'd composite inside the tuple
        (``(POINTER | KEYBOARD,)``) is decomposed into its members before
        the variadic call -- see :func:`_individual_capabilities` for why
        the C side cannot take the mask itself -- and a value carrying
        bits that match no :class:`DeviceCapability` member raises
        :class:`ValueError` naming them. Raises :class:`ValueError` too if
        given nothing to bind (an empty tuple, or values that decompose to
        no member at all): that would send nothing, and the caller would
        wait for devices that are never coming.
        """
        requested = _individual_capabilities(capabilities, "bind", DeviceCapability)
        if not requested:
            raise ValueError(
                "bind() needs at least one capability; binding an empty set "
                "sends nothing and no DEVICE_ADDED event will ever arrive"
            )
        # ei_seat_bind_capabilities is variadic, one *individual* capability
        # value per vararg, sentinel-terminated -- the C side reads them
        # with va_arg and switches on each exact value. A single OR'd mask
        # (e.g. POINTER|KEYBOARD) matches no case, silently binds nothing,
        # and the caller hangs waiting for DEVICE_ADDED -- which is why
        # `_individual_capabilities` above has already taken any composite
        # apart by the time this call is built.
        _capi.libei.seat_bind_capabilities(
            self, *(c_int(c) for c in requested), c_int(0)
        )

    def request_device(self, capabilities: tuple[DeviceCapability, ...]) -> None:
        """Ask for another device with (a subset of) these capabilities.

        For when the devices you have are no longer enough -- after
        :meth:`Device.close`, say. The capabilities must be a subset of
        what :meth:`bind` asked for, the server may answer with a device
        whose capabilities differ, and it may not answer at all. Any
        device it does create arrives as a DEVICE_ADDED event.

        Requires libei 1.6. Composites are decomposed and unknown bits
        refused exactly as in :meth:`bind`, and an empty request raises
        :class:`ValueError` for the same reason.
        """
        requested = _individual_capabilities(
            capabilities, "request_device", DeviceCapability
        )
        if not requested:
            raise ValueError("request_device() needs at least one capability")
        # Variadic and sentinel-terminated, exactly like bind() above --
        # one capability per vararg, never an OR'd mask.
        _capi.libei.seat_request_device_with_capabilities(
            self, *(c_int(c) for c in requested), c_int(0)
        )

    def unbind(self, capabilities: tuple[DeviceCapability, ...]) -> None:
        """Release previously bound capabilities on this seat.

        Composites are decomposed and unknown bits refused exactly as in
        :meth:`bind` -- an OR'd mask here would silently release nothing,
        the quiet mirror image of bind's hang -- and an empty request
        raises :class:`ValueError` for the same reason as there.
        """
        released = _individual_capabilities(capabilities, "unbind", DeviceCapability)
        if not released:
            raise ValueError("unbind() needs at least one capability")
        _capi.libei.seat_unbind_capabilities(
            self, *(c_int(c) for c in released), c_int(0)
        )


class Ping(CObject):
    """A round trip to the EIS implementation, answered by a PONG event.

    Create one with :meth:`Context.new_ping`, call :meth:`send`, then watch
    for :attr:`EventType.PONG` and compare :attr:`Event.pong` against this
    object (or its :attr:`id`). Requires libei 1.4.
    """

    _ref_func = staticmethod(_capi.libei.ping_ref)
    _unref_func = staticmethod(_capi.libei.ping_unref)

    def __repr__(self) -> str:
        """The ping's id, which is all a ping carries."""
        return f"<Ping {self.id}>"

    @property
    def id(self) -> int:
        """The identifier libei assigned to this round trip."""
        return _capi.libei.ping_get_id(self)

    def send(self) -> Ping:
        """Start the round trip. The reply arrives as a PONG event."""
        _capi.libei.ping(self)
        return self


class Event(CObject):
    """One event from :attr:`Context.events`.

    :attr:`event_type` says which of the typed accessors below is valid;
    reading the wrong one raises :class:`TypeError` rather than returning
    the zeroes libei would hand back (see :meth:`_require`).

    Valid only for the loop iteration that yielded it --
    :attr:`Context.events` releases each event as it resumes.
    """

    _unref_func = staticmethod(_capi.libei.event_unref)

    def __repr__(self) -> str:
        """The event type by name, or the raw value for one we do not model."""
        event_type = self.event_type
        label = event_type.name if isinstance(event_type, EventType) else event_type
        return f"<Event {label}>"

    @property
    def event_type(self) -> EventType | int:
        """The event's type.

        Returns a raw int for a value newer than this package's
        :class:`EventType` table -- see its docstring.
        """
        raw = _capi.libei.event_get_type(self)
        try:
            return EventType(raw)
        except ValueError:
            return raw

    @property
    def time(self) -> int:
        """Event timestamp in microseconds, in the context's clock domain."""
        return _capi.libei.event_get_time(self)

    @property
    def device(self) -> Device | None:
        """The device this event concerns, or None if it has none."""
        return Device.wrap(_capi.libei.event_get_device(self), owner=self)

    @property
    def seat(self) -> Seat | None:
        """The seat this event concerns, or None if it has none.

        Connect/disconnect events carry no seat.
        """
        return Seat.wrap(_capi.libei.event_get_seat(self), owner=self)

    def _require(self, getter: str, *valid: EventType) -> None:
        """Raise unless this event is one of ``valid``.

        libei's accessors do not report a type mismatch to the caller:
        reading ``key_event`` off a POINTER_MOTION event returns
        ``KeyEvent(key=0, is_press=False)``, logging an internal "Bug:"
        line for some accessors and nothing at all for others. Checking
        first turns a plausible-looking zero into an immediate error.
        """
        actual = self.event_type
        if actual in valid:
            return
        wanted = " or ".join(v.name for v in valid)
        seen = actual.name if isinstance(actual, EventType) else str(actual)
        raise TypeError(f"Event.{getter} is only valid for {wanted} events, not {seen}")

    @property
    def emulating_sequence(self) -> int:
        """Sequence number of the start_emulating transaction."""
        self._require("emulating_sequence", EventType.DEVICE_START_EMULATING)
        return _capi.libei.event_emulating_get_sequence(self)

    @property
    def keyboard_xkb_modifiers(self) -> XkbModifiersEvent:
        """XKB modifier state for a KEYBOARD_MODIFIERS event."""
        self._require("keyboard_xkb_modifiers", EventType.KEYBOARD_MODIFIERS)
        return XkbModifiersEvent(
            depressed=_capi.libei.event_keyboard_get_xkb_mods_depressed(self),
            latched=_capi.libei.event_keyboard_get_xkb_mods_latched(self),
            locked=_capi.libei.event_keyboard_get_xkb_mods_locked(self),
            group=_capi.libei.event_keyboard_get_xkb_group(self),
        )

    @property
    def key_event(self) -> KeyEvent:
        """Key code and press/release state for a KEYBOARD_KEY event."""
        self._require("key_event", EventType.KEYBOARD_KEY)
        return KeyEvent(
            key=_capi.libei.event_keyboard_get_key(self),
            is_press=bool(_capi.libei.event_keyboard_get_key_is_press(self)),
        )

    @property
    def button_event(self) -> ButtonEvent:
        """Button code and press/release state for a BUTTON_BUTTON event."""
        self._require("button_event", EventType.BUTTON_BUTTON)
        return ButtonEvent(
            button=_capi.libei.event_button_get_button(self),
            is_press=bool(_capi.libei.event_button_get_is_press(self)),
        )

    @property
    def pointer_event(self) -> PointerEvent:
        """Relative motion deltas for a POINTER_MOTION event."""
        self._require("pointer_event", EventType.POINTER_MOTION)
        return PointerEvent(
            dx=_capi.libei.event_pointer_get_dx(self),
            dy=_capi.libei.event_pointer_get_dy(self),
        )

    @property
    def pointer_absolute_event(self) -> PointerAbsoluteEvent:
        """Absolute position for a POINTER_MOTION_ABSOLUTE event."""
        self._require("pointer_absolute_event", EventType.POINTER_MOTION_ABSOLUTE)
        return PointerAbsoluteEvent(
            x=_capi.libei.event_pointer_get_absolute_x(self),
            y=_capi.libei.event_pointer_get_absolute_y(self),
        )

    @property
    def scroll_event(self) -> ScrollEvent:
        """Smooth scroll deltas for a SCROLL_DELTA event."""
        self._require("scroll_event", EventType.SCROLL_DELTA)
        return ScrollEvent(
            dx=_capi.libei.event_scroll_get_dx(self),
            dy=_capi.libei.event_scroll_get_dy(self),
        )

    @property
    def scroll_discrete_event(self) -> ScrollDiscreteEvent:
        """Detent deltas for a SCROLL_DISCRETE event (120 per detent)."""
        self._require("scroll_discrete_event", EventType.SCROLL_DISCRETE)
        return ScrollDiscreteEvent(
            dx=_capi.libei.event_scroll_get_discrete_dx(self),
            dy=_capi.libei.event_scroll_get_discrete_dy(self),
        )

    @property
    def scroll_stop_event(self) -> ScrollStopEvent:
        """Which axes stopped, for a SCROLL_STOP/SCROLL_CANCEL event.

        libei's header documents these accessors for SCROLL_CANCEL only,
        but both event types are accepted -- confirmed by round-tripping
        each through a real libeis server, with no internal "Bug:" log.
        """
        self._require(
            "scroll_stop_event", EventType.SCROLL_STOP, EventType.SCROLL_CANCEL
        )
        return ScrollStopEvent(
            stop_x=bool(_capi.libei.event_scroll_get_stop_x(self)),
            stop_y=bool(_capi.libei.event_scroll_get_stop_y(self)),
        )

    @property
    def touch_event(self) -> TouchEvent:
        """Touch id and position for a TOUCH_DOWN or TOUCH_MOTION event.

        Not TOUCH_UP: that event carries no position, so it has its own
        accessor, :attr:`touch_up_event`.
        """
        self._require("touch_event", EventType.TOUCH_DOWN, EventType.TOUCH_MOTION)
        return TouchEvent(
            touchid=_capi.libei.event_touch_get_id(self),
            x=_capi.libei.event_touch_get_x(self),
            y=_capi.libei.event_touch_get_y(self),
        )

    @property
    def touch_up_event(self) -> TouchUpEvent:
        """Touch id and cancellation flag for a TOUCH_UP event.

        ``is_cancel`` distinguishes a touch the compositor cancelled from
        one the user logically released. It is False on libei older than
        1.4, which cannot express cancellation, and against an EIS
        implementation older than ``ei_touchscreen`` version 2. The touch
        id is available everywhere.
        """
        self._require("touch_up_event", EventType.TOUCH_UP)
        try:
            is_cancel = bool(_capi.libei.event_touch_get_is_cancel(self))
        except LibraryNotFoundError:
            # ei_event_touch_get_is_cancel() arrived in libei 1.4.
            # An older library has no way to express cancellation, so every
            # TOUCH_UP it reports really is a plain release: False is the
            # accurate answer, not a failure. Without this the whole
            # accessor would raise on a 1.0-1.3 install, taking the touch
            # id -- which those versions do provide -- down with it.
            is_cancel = False
        return TouchUpEvent(
            touchid=_capi.libei.event_touch_get_id(self),
            is_cancel=is_cancel,
        )

    @property
    def text_utf8_event(self) -> TextUtf8Event:
        """The text carried by a TEXT_UTF8 event. Requires libei 1.6."""
        self._require("text_utf8_event", EventType.TEXT_UTF8)
        raw = _capi.libei.event_text_get_utf8(self)
        return TextUtf8Event(text="" if raw is None else raw.decode("utf-8"))

    @property
    def text_keysym_event(self) -> TextKeysymEvent:
        """Keysym and press state for a TEXT_KEYSYM event. Requires libei 1.6."""
        self._require("text_keysym_event", EventType.TEXT_KEYSYM)
        return TextKeysymEvent(
            keysym=_capi.libei.event_text_get_keysym(self),
            is_press=bool(_capi.libei.event_text_get_keysym_is_press(self)),
        )

    @property
    def pong(self) -> Ping:
        """The :class:`Ping` this PONG event answers. Requires libei 1.4."""
        self._require("pong", EventType.PONG)
        # Borrowed: the event owns this reference, so wrap() (which takes
        # its own ref) rather than adopt().
        ping = Ping.wrap(_capi.libei.event_pong_get_ping(self), owner=self)
        if ping is None:
            raise Error("ei_event_pong_get_ping() returned NULL for a PONG event")
        return ping


def _log_callback(_ei: int, priority: int, message: bytes, _context: int) -> None:
    """Forward libei's log lines into the logging module.

    Runs inside a ctypes callback, where an exception is printed to stderr
    and then dropped, so every lookup below falls back rather than raising.
    """
    # Look up the raw int, not _LogPriority(priority): constructing the
    # enum from an unrecognized value raises ValueError immediately, which
    # would happen *before* .get()'s default ever gets a chance to apply
    # -- and inside a ctypes callback, that exception is silently dropped
    # (printed to stderr) rather than propagated, so the log line is just
    # lost instead of falling back to DEBUG. Keyed by .value (plain int)
    # rather than the enum members themselves so mypy accepts a plain-int
    # lookup key too.
    level = {
        _LogPriority.DEBUG.value: logging.DEBUG,
        _LogPriority.INFO.value: logging.INFO,
        _LogPriority.WARNING.value: logging.WARNING,
        _LogPriority.ERROR.value: logging.ERROR,
    }.get(priority, logging.DEBUG)
    logger.log(level, message.decode("utf-8", errors="replace"))


# Kept as a module-level reference: ctypes does not keep a CFUNCTYPE callback
# alive on the C side, so letting this get garbage-collected would leave
# libei holding a dangling function pointer.
_log_handler = log_handler_t(_log_callback)


# Lets the chained configuration methods below (set_name/set_fd/set_socket)
# say "returns whatever subclass it was called on" -- annotating `self` with
# a TypeVar is the pre-3.11 spelling of typing.Self, which this package
# can't use while it supports Python 3.10 and ships zero dependencies.
# Without it, Sender.create_for_fd()'s `cls(cls._new()).set_name(...)` chain
# would be typed as plain Context and need a cast at every return.
_ContextT = TypeVar("_ContextT", bound="Context")


class Context(CObject):
    """One connection to an EIS implementation; base of Sender/Receiver.

    Not instantiated directly -- use :meth:`Sender.create_for_fd` or the
    :class:`Receiver` equivalents, which allocate the context, name it and
    set up its transport in one call. :meth:`dispatch` reads from the
    connection and :attr:`events` drains what that queued.
    """

    _unref_func = staticmethod(_capi.libei.unref)
    _keep_func = staticmethod(_capi.libei.ref)
    # Only ever created fresh via _new() inside create_for_fd()/
    # create_for_socket(), never handed out as a sub-object -- so wrap()/
    # adopt() on this class (and Sender/Receiver below) have no legitimate
    # caller. Blocking them stops a garbage pointer from ever reaching
    # __init__'s log_set_handler()/log_set_priority() calls below, which
    # would otherwise dereference it as a real `struct ei *` and segfault.
    _wrappable = False

    def __init__(
        self, pointer: int, *, _adopt: bool = False, _owner: CObject | None = None
    ) -> None:
        """Wrap a freshly created ``struct ei *`` and arm its log handler.

        _adopt is accepted and forwarded for signature consistency with
        CObject, but with _wrappable = False, _get_or_create() never
        actually reaches this constructor -- Context (and Sender/
        Receiver) are always built directly via cls(cls._new()) in
        create_for_fd()/create_for_socket().
        """
        super().__init__(pointer, _adopt=_adopt, _owner=_owner)
        self._name: str | None = None
        # Whether set_fd()/set_socket() has run -- attempted, not
        # succeeded; see _refuse_a_second_backend() for why those are the
        # same thing here.
        self._backend_configured = False
        _capi.libei.log_set_handler(self, _log_handler)
        _capi.libei.log_set_priority(self, _LogPriority.DEBUG)

    def close(self) -> None:
        """End the connection now, the same as :meth:`~libei.ei.Context.release`.

        Everything obtained from this context is released with it. Safe to
        call twice.
        """
        self.release()

    def __enter__(self: _ContextT) -> _ContextT:
        """Return the context; leaving the ``with`` block closes it."""
        return self

    def __exit__(self, *_exc: Any) -> None:
        """Close on the way out, exception or not."""
        self.close()

    def set_name(self: _ContextT, name: str) -> _ContextT:
        """Set the client name announced to the server. Call before connecting."""
        self._name = name
        _capi.libei.configure_name(self, name.encode("utf-8"))
        return self

    @property
    def name(self) -> str | None:
        """The client name set via :meth:`set_name`, if any."""
        return self._name

    @property
    def fd(self) -> int:
        """File descriptor to poll; readable when :meth:`dispatch` has work.

        Only valid once a backend is set up (which the ``create_for_*``
        constructors do before returning); before that libei reports -1.
        """
        # Deliberately not memoized. ei_get_fd() is a plain field read, and
        # caching it meant a read taken before set_fd()/set_socket() -- now
        # reachable, since Context can be obtained via wrap() -- would pin
        # the pre-setup -1 for the object's whole life.
        return _capi.libei.get_fd(self)

    @property
    def events(self) -> Iterator[Event]:
        """Drain currently-queued events.

        Each event is released (unref'd) as soon as this generator resumes
        after yielding it -- do not hold a reference past the loop
        iteration that receives it. This matters beyond just memory: a
        SYNC event's pong reply is sent by libei precisely when the event
        is unref'd, so leaving that to Python's own GC timing (which, for
        a bare ``for event in ctx.events:`` loop, may not happen until the
        loop variable is next reassigned -- possibly never, if that event
        turns out to be the last one in a batch) can silently stall a
        caller waiting on that reply.
        """
        while True:
            pointer = _capi.libei.get_event(self)
            if not pointer:
                break
            # adopt(), not wrap(): ei_get_event() transfers ownership of
            # the returned reference to the caller, and the unref in
            # release() below is the one that balances it.
            event = Event.adopt(pointer, owner=self)
            assert event is not None
            # try/finally, not a bare call after yield: breaking out of a
            # `for event in ctx.events:` loop (or an exception propagating
            # through it) throws GeneratorExit in at the yield and unwinds
            # this frame immediately -- release() right after wouldn't run.
            try:
                yield event
            finally:
                event.release()

    @property
    def now(self) -> int:
        """The context's current time, in microseconds."""
        return _capi.libei.now(self)

    def _refuse_a_second_backend(self) -> None:
        """Raise for a transport setup on a context that already had one.

        Letting the call through instead is not an error return: both
        ``ei_setup_backend_fd()`` and ``ei_setup_backend_socket()`` open
        on ``assert(!ei->backend)``, which aborts the whole process
        (measured: SIGABRT on 1.6.0). And each installs its backend
        object *before* anything that can fail, so a context whose setup
        failed is just as spent as one whose setup succeeded -- which is
        why the flag this reads records the attempt, not the outcome.
        """
        if self._backend_configured:
            raise RuntimeError(
                f"this {type(self).__name__} already has a transport, and a "
                "failed setup attempt also counts -- libei's setup functions "
                "abort the process on a second call rather than returning an "
                "error; create a new context instead"
            )

    def set_fd(self: _ContextT, fd: IO[bytes] | int) -> _ContextT:
        """Use an already-connected socket as the transport.

        A raw int fd is handed over, and closed for you whether setup
        succeeds or fails; a file object is duplicated first, so the
        caller's own object stays valid.

        Once per context, counting :meth:`set_socket` and counting failed
        attempts: a second call raises ``RuntimeError`` here rather than
        reaching C, where it is an assertion failure that aborts the
        process. The refused fd is untouched and stays the caller's.
        """
        self._refuse_a_second_backend()
        # ei_setup_backend_fd() takes ownership of the fd only by succeeding:
        # the source holding it closes it on destroy only once it has been
        # added to the event loop, and every failure comes before that
        # (util-sources.c, the same from 1.0.0 to 1.6.0; measured as one
        # leaked fd per failed call). A raw int is assumed to already be one the caller
        # is handing off (matching what eis.Eis.add_client()/oeffis.eis_fd
        # return); a file object still thinks it owns its own fd and would
        # close it again later -- possibly a *different*, since-reused fd
        # number by then -- so duplicate it rather than handing over the
        # original.
        raw_fd = fd if isinstance(fd, int) else os.dup(fd.fileno())
        # Spent on the attempt: the C call installs its backend object
        # before anything that can fail.
        self._backend_configured = True
        err = _capi.libei.setup_backend_fd(self, raw_fd)
        if err < 0:
            if -err != errno.EBADF:
                os.close(raw_fd)
            raise Error(os.strerror(-err), -err)
        return self

    def set_socket(self: _ContextT, path: Path | None) -> _ContextT:
        """Connect to an EIS socket by path.

        ``None`` uses ``$LIBEI_SOCKET``; a relative path is resolved
        against ``$XDG_RUNTIME_DIR``.

        Once per context, counting :meth:`set_fd` and counting failed
        attempts -- see :meth:`set_fd`.
        """
        encoded = os.fspath(path).encode("utf-8") if path else None
        self._refuse_a_second_backend()
        # Spent on the attempt: the backend object is installed before any
        # of the failure returns (no $LIBEI_SOCKET, no $XDG_RUNTIME_DIR, a
        # failed connect), so even a context that never connected cannot
        # try again.
        self._backend_configured = True
        err = _capi.libei.setup_backend_socket(self, encoded)
        if err < 0:
            raise Error(os.strerror(-err), -err)
        # libei 1.0.x and 1.1.x report a failed connect() as success: their
        # xconnect() breaks out of its signal-blocking block with the
        # still-unconnected socket fd in hand and returns it as if it had
        # connected (util-io.h on both tags; rewritten to return -errno in
        # 1.2.0). What those releases cannot hide is the consequence: the
        # handshake write inside the same C call fails on the unconnected
        # socket, so the context comes back with DISCONNECT already queued
        # -- measured against the real 1.1.0 libraries, where the
        # disconnect is logged and queued before ei_setup_backend_socket()
        # returns. A context born disconnected is a failed connect on any
        # libei, so keep this method's promise and raise. Peeking leaves
        # the queue untouched, and a libei that reports the failure itself
        # never reaches this check.
        if self.peek_event_type() == EventType.DISCONNECT:
            raise Error(
                "connecting to the EIS socket failed, which this libei "
                "reports as success: the context arrived already disconnected"
            )
        return self

    @property
    def is_sender(self) -> bool:
        """Whether this context injects input rather than consuming it."""
        return bool(_capi.libei.is_sender(self))

    def peek_event_type(self) -> EventType | int | None:
        """Type of the next queued event, without consuming it.

        ``None`` when the queue is empty. Only the type is returned, never
        the event itself: libei documents calling ``ei_get_event()`` while
        holding a reference from ``ei_peek_event()`` as undefined
        behavior, so that reference is dropped before this returns rather
        than handed out for a caller to trip over.

        Like :attr:`Event.event_type`, a value newer than this package's
        table comes back as a plain ``int``.
        """
        pointer = _capi.libei.peek_event(self)
        if not pointer:
            return None
        # Deliberately not wrapped in an Event: that would put it in the
        # identity cache and give it a finalizer, i.e. exactly the held
        # reference the C API says must not outlive this call.
        try:
            raw = _capi.libei.event_get_type(pointer)
        finally:
            _capi.libei.event_unref(pointer)
        try:
            return EventType(raw)
        except ValueError:
            return raw

    def new_ping(self) -> Ping:
        """Create a round trip to the server. Requires libei 1.4.

        Call :meth:`Ping.send` to start it; the reply is a PONG event.
        """
        ping = Ping.adopt(_capi.libei.new_ping(self), owner=self)
        if ping is None:
            raise Error("ei_new_ping() returned NULL")
        return ping

    def disconnect(self) -> None:
        """Disconnect from the EIS implementation. Requires libei 1.4.

        Teardown runs through the event queue rather than immediately:
        seats and devices are removed as though the server had done it,
        and DISCONNECT is the last event you will get. The context is
        inert afterwards, but still needs releasing like any other.
        """
        _capi.libei.disconnect(self)

    def dispatch(self) -> None:
        """Read from the connection and queue any events that arrive.

        Call this before iterating :attr:`events`, which only drains what
        is already queued.
        """
        _capi.libei.dispatch(self)


class Sender(Context):
    """An EI client that injects input -- e.g. remote-control automation."""

    @classmethod
    def _new(cls) -> int:
        """A new sender from the C library, or an error if it returned NULL."""
        _refuse_a_crashing_libei()
        pointer = _capi.libei.new_sender(c_void_p(None))
        if not pointer:
            raise Error("ei_new_sender() returned NULL")
        return pointer

    @classmethod
    def create_for_fd(cls, fd: IO[bytes] | int, name: str | None = None) -> Sender:
        """Create a context speaking EI over an already-connected fd."""
        return cls(cls._new()).set_name(name or "unnamed").set_fd(fd)

    @classmethod
    def create_for_socket(
        cls, path: Path | None = None, name: str | None = None
    ) -> Sender:
        """Create a context connecting to an EIS socket by path."""
        return cls(cls._new()).set_name(name or "unnamed").set_socket(path)


class Receiver(Context):
    """An EI client that consumes input -- e.g. a compositor-side test."""

    @classmethod
    def _new(cls) -> int:
        """A new receiver from the C library, or an error if it returned NULL."""
        _refuse_a_crashing_libei()
        pointer = _capi.libei.new_receiver(c_void_p(None))
        if not pointer:
            raise Error("ei_new_receiver() returned NULL")
        return pointer

    @classmethod
    def create_for_fd(cls, fd: IO[bytes] | int, name: str | None = None) -> Receiver:
        """Create a context speaking EI over an already-connected fd."""
        return cls(cls._new()).set_name(name or "unnamed").set_fd(fd)

    @classmethod
    def create_for_socket(
        cls, path: Path | None = None, name: str | None = None
    ) -> Receiver:
        """Create a context connecting to an EIS socket by path."""
        return cls(cls._new()).set_name(name or "unnamed").set_socket(path)


__all__ = [
    "ButtonEvent",
    "Context",
    "Device",
    "DeviceCapability",
    "DeviceType",
    "Error",
    "Event",
    "EventType",
    "KeyEvent",
    "Keymap",
    "KeymapType",
    # Imported rather than defined here: every call bound through
    # _capi.libei can raise it, so a caller importing from this module
    # catches it from here too -- see docs/troubleshooting.md.
    "LibraryNotFoundError",
    "Ping",
    "PointerAbsoluteEvent",
    "PointerEvent",
    "Receiver",
    "Region",
    "ScrollDiscreteEvent",
    "ScrollEvent",
    "ScrollStopEvent",
    "Seat",
    "Sender",
    "TextKeysymEvent",
    "TextUtf8Event",
    "Touch",
    "TouchEvent",
    "TouchUpEvent",
    "XkbModifiersEvent",
    "installed_version",
    "is_available",
    "unusable_reason",
]
