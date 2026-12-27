from dataclasses import dataclass, replace
import json
import math
import secrets
import struct
from typing import TYPE_CHECKING, Self, TypedDict, Unpack, cast

from ..actions import VISION_ACTIONS
from ._cdp import _DocumentKey, _ObservedEffect
from ._geometry import Point
from ._errors import ActionRejected, BrowserFailure
from .facts import Intent
from .observation import _root


if TYPE_CHECKING:
    from .session import BrowserSession, _Frame, _Invoke


class Viewport(TypedDict):
    view: str
    width: int
    height: int


class _MouseOptions(TypedDict, total=False):
    button: str
    clickCount: int
    deltaX: int
    deltaY: int


class _MouseEvent(_MouseOptions):
    type: str
    x: float
    y: float
    buttons: int


STALE_VIEW = 'The viewport changed. Take a fresh screenshot before using mouse input.'
_HOLD_ACTIONS = frozenset({'mouse_move_xy', 'mouse_up', 'snapshot', 'screenshot',
                           'list_tabs', 'get_images', 'close', 'restart'})


class PointUnavailable(ActionRejected):
    pass


@dataclass(frozen=True)
class Geometry:
    width: int
    height: int
    scale: float
    scroll_x: float
    scroll_y: float
    observer: str
    occurrence: int
    revision: int

    @classmethod
    def read(cls, session: "BrowserSession", root: "_Frame") -> Self:
        values = session._evaluate(root, """[
            innerWidth, innerHeight, devicePixelRatio, scrollX, scrollY,
            ...globalThis.__scoutView()
        ]""", intent=Intent.READ).get('value')
        if (not isinstance(values, list) or len(values) != 8
                or not all(type(v) in (float, int) and math.isfinite(v) for v in values[:5])
                or min(values[:3]) <= 0 or not isinstance(values[5], str)
                or any(type(v) is not int for v in values[6:])):
            raise BrowserFailure('Required viewport geometry is unavailable.')
        return cls(*values)


@dataclass(frozen=True)
class View:
    token: str
    generation: int
    target: str
    key: _DocumentKey
    geometry: Geometry
    width: int
    height: int
    held: Point | None = None

    @classmethod
    def captured(cls, session: "BrowserSession", key: _DocumentKey, geometry: Geometry, png: bytes) -> Self:
        if len(png) < 24 or png[:16] != b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR':
            raise BrowserFailure('Required viewport capture failed.')
        width, height = struct.unpack('>II', png[16:24])
        if (width, height) != (round(geometry.width * geometry.scale), round(geometry.height * geometry.scale)):
            raise BrowserFailure('Required viewport capture failed.')
        view = cls('@v' + secrets.token_hex(8), session._browser.generation, session._target,
                   key, geometry, width, height)
        view.verify(session)
        if session._view is not None and session._view.held is not None:
            previous = session._view
            if replace(previous, token=view.token, held=None) != view:
                raise ActionRejected(STALE_VIEW)
            view = replace(view, held=previous.held)
        return view

    def public(self) -> Viewport:
        return {'view': self.token, 'width': self.width, 'height': self.height}

    def project(self, x: str, y: str) -> Point:
        px, py = int(x), int(y)
        if px >= self.width or py >= self.height:
            raise ActionRejected('Use zero-based pixels inside the current screenshot.')
        return px * self.geometry.width / self.width, py * self.geometry.height / self.height

    def verify(self, session: "BrowserSession", *, current: "tuple[_DocumentKey, _Frame] | None" = None,
               points: tuple[Point, ...] = ()) -> None:
        key, root = current or _root(session, session._target)
        if (self.generation != session._browser.generation or self.target != session._target
                or self.key != key or self.geometry != Geometry.read(session, root)):
            raise ActionRejected(STALE_VIEW)
        if points:
            visible = session._evaluate(root, f"""!document.hidden &&
                {json.dumps(points)}.every(([x, y]) => document.elementFromPoint(x, y)
                    ?.checkVisibility({{checkOpacity:true,checkVisibilityCSS:true}}))""", intent=Intent.READ)
            if visible.get('value') is not True:
                raise PointUnavailable('Choose a visible point on the selected page.')


@dataclass(frozen=True)
class Gesture:
    view: View
    events: tuple[_MouseEvent, ...]
    held: Point | None = None

    def perform(self, session: "BrowserSession", action: str, invoke: "_Invoke") -> _ObservedEffect:
        points = tuple((event['x'], event['y']) for event in self.events)
        def send() -> None:
            for i, event in enumerate(self.events):
                if i:
                    self.view.verify(session, points=(points[i],))
                session._command('Input.dispatchMouseEvent', event, self.view.key.session)
        result = session._observe_effect(action, self.view.key, send, invoke,
            prepare=lambda: self.view.verify(session, points=points))
        session._view = replace(self.view, held=self.held) if self.held is not None else None
        return result


def prepare(view: View | None, action: str, args: dict[str, str]) -> Gesture | dict[str, str]:
    held = view.held if view is not None else None
    if held is not None and action not in _HOLD_ACTIONS:
        raise ActionRejected('Release the held mouse button with mouse_up before other input.')
    if action not in VISION_ACTIONS:
        return args
    if action == 'mouse_up' and held is None:
        raise ActionRejected('There is no confirmed mouse press to release.')
    if view is None or args['view'] != view.token:
        raise ActionRejected('Use the latest viewport view ID or take a fresh screenshot.')

    def event(kind: str, point: Point, buttons: int, **extra: Unpack[_MouseOptions]) -> _MouseEvent:
        return {'type': kind, 'x': point[0], 'y': point[1], 'buttons': buttons, **extra}

    def release(point: Point) -> _MouseEvent:
        return event('mouseReleased', point, 0, button='left', clickCount=1)

    if action == 'mouse_up':
        return Gesture(view, (release(cast(Point, held)),))
    point = view.project(args['x'], args['y'])
    if action == 'mouse_move_xy':
        move = event('mouseMoved', point, int(held is not None), button='left' if held else 'none')
        return Gesture(view, (move,), point if held else None)
    if action == 'mouse_wheel':
        wheel = event('mouseWheel', point, 0, deltaX=int(args['delta_x']), deltaY=int(args['delta_y']))
        return Gesture(view, (wheel,))
    press = event('mousePressed', point, 1, button='left', clickCount=1)
    if action == 'mouse_down':
        return Gesture(view, (press,), point)
    if action == 'mouse_click_xy':
        return Gesture(view, (press, release(point)))
    if action == 'mouse_drag_xy':
        end = view.project(args['to_x'], args['to_y'])
        return Gesture(view, (press, event('mouseMoved', end, 1, button='left'), release(end)))
    raise ActionRejected('Unsupported mouse gesture.')
