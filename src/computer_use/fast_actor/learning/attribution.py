"""When the capture interval cannot isolate Actor-only input, retain uncertainty."""


def shared_window(data, start, end):
    if not data:
        return False
    if data['incomplete'] or data['through_ms'] < end:
        return True
    motion = data.get('pointer_motion_ms')
    if motion and motion[0] <= end and motion[1] >= start:
        return True
    return any(a['at_ms'] <= end and a['at_ms'] + a['duration_ms'] >= start for a in data['actions'])
