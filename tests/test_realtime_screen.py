import pytest

from src.desktop_capture.contracts import CapturedFrame
from src.providers.openai_realtime_screen import DataChannelVoiceScreen

FRAME = CapturedFrame(display_id='display', captured_at='2026-10-14T00:00:00Z',
                      width=800, height=450, image='data:image/jpeg;base64,YQ==')


def test_data_channel_screen_builds_single_shot_delivery_without_touching_watch_queue():
    sink = DataChannelVoiceScreen()
    assert sink.delivery_mode == 'data_channel'
    delivery = sink.build_delivery(FRAME, lambda: True)
    assert delivery['frame_id'].startswith('exec_')
    assert delivery['image_url'] == FRAME.image
    for token in (delivery['frame_id'], 'display_id=display', 'image_width=800', 'image_height=450'):
        assert token in delivery['prompt']
    assert sink.pop_latest() is None


def test_data_channel_watch_queue_keeps_only_latest_frame_and_clears_on_pop():
    sink = DataChannelVoiceScreen()
    first = CapturedFrame(display_id='display', captured_at='2026-10-14T00:00:01Z',
                          width=800, height=450, image='data:image/jpeg;base64,MQ==')
    second = CapturedFrame(display_id='display', captured_at='2026-10-14T00:00:02Z',
                           width=800, height=450, image='data:image/jpeg;base64,Mg==')
    third = CapturedFrame(display_id='display', captured_at='2026-10-14T00:00:03Z',
                          width=800, height=450, image='data:image/jpeg;base64,Mw==')
    sink.publish('share', first, lambda: True)
    sink.publish('share', second, lambda: True)
    last_id = sink.publish('share', third, lambda: True)
    latest = sink.pop_latest()
    assert latest is not None
    assert latest['frame_id'] == last_id
    assert latest['image_url'] == third.image
    assert sink.pop_latest() is None


def test_closed_or_stopped_screen_rejects_new_frames_and_clears_pending():
    sink = DataChannelVoiceScreen()
    with pytest.raises(RuntimeError, match='通话已结束'):
        sink.build_delivery(FRAME, lambda: False)
    with pytest.raises(RuntimeError, match='通话已结束'):
        sink.publish('share', FRAME, lambda: False)
    sink.publish('share', FRAME, lambda: True)
    sink.close()
    assert sink.pop_latest() is None
    with pytest.raises(RuntimeError, match='通话已结束'):
        sink.build_delivery(FRAME, lambda: True)
