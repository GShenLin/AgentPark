"""Translate normalized window samples into the existing physical-display annotation protocol."""
from src.desktop_annotations.contracts import AnnotationDrawing
from .contracts import ComputerUseError


def project_drawing(drawing: AnnotationDrawing, bounds, displays) -> dict:
    if drawing.action == 'clear':
        return {'action': 'clear'}
    left, top, right, bottom = bounds
    matches = []
    for display in displays:
        rect = display['physical_bounds']
        if (rect['x'] <= left < right <= rect['x'] + rect['width'] and
                rect['y'] <= top < bottom <= rect['y'] + rect['height']):
            matches.append(display)
    if len(matches) != 1:
        raise ComputerUseError('Watched window must fit entirely on one unambiguous display.')
    display = matches[0]
    rect = display['physical_bounds']
    sx, sy = (right-left)/rect['width'], (bottom-top)/rect['height']
    ox, oy = (left-rect['x'])/rect['width'], (top-rect['y'])/rect['height']
    payload = drawing.model_dump()
    for shape in payload['shapes']:
        if shape['kind'] == 'ellipse':
            if shape['x'] + shape['width'] > 1 or shape['y'] + shape['height'] > 1:
                raise ComputerUseError('Ellipse must fit within the watched window.')
            shape['width'] *= sx
            shape['height'] *= sy
        if shape['kind'] == 'arrow':
            shape['to_x'] = ox + sx*shape['to_x']
            shape['to_y'] = oy + sy*shape['to_y']
        shape['x'] = ox + sx*shape['x']
        shape['y'] = oy + sy*shape['y']
    return {'action': 'draw', 'display_id': display['id'], 'drawing': payload}
