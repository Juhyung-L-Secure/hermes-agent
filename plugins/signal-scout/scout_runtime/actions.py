from dataclasses import dataclass


@dataclass(frozen=True)
class _VisionAction:
    fields: frozenset[str]
    requires: tuple[str, ...] = ()


_POINT = frozenset({'view', 'x', 'y'})
_VISION = {
    'mouse_move_xy': _VisionAction(_POINT),
    'mouse_click_xy': _VisionAction(_POINT, ('click',)),
    'mouse_down': _VisionAction(_POINT, ('click', 'mouse_up')),
    'mouse_up': _VisionAction(frozenset({'view'}), ('click',)),
    'mouse_drag_xy': _VisionAction(_POINT | {'to_x', 'to_y'}, ('click',)),
    'mouse_wheel': _VisionAction(_POINT | {'delta_x', 'delta_y'}, ('scroll',)),
}
VISION_ACTIONS = frozenset(_VISION)
VISION_REQUIREMENTS = {name: ('screenshot', *action.requires) for name, action in _VISION.items()}

ACTION_FIELDS = {
    'click': frozenset(['ref']),
    'navigate': frozenset(['url']),
    'type': frozenset(['ref', 'text']),
    'keypress': frozenset(['key']),
    'reload': frozenset(),
    'back': frozenset([]),
    'scroll': frozenset(['direction']),
    'snapshot': frozenset([]),
    'screenshot': frozenset([]),
    'get_images': frozenset([]),
    'list_tabs': frozenset([]),
    'switch_tab': frozenset(['target_id']),
    'close': frozenset([]),
    'restart': frozenset(),
    **{name: action.fields for name, action in _VISION.items()},
}
ACTION_MODES = frozenset({"blocked", "allowed"})
