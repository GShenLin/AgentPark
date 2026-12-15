"""Live benchmark & smoke test for FastDesktopActor using GPT_GSL (gpt-6.1-terra)."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.computer_use.contracts import PointerFeedback, PointerPoint
from src.computer_use.fast_actor import (
    DEFAULT_FAST_MODEL,
    DEFAULT_FAST_PROVIDER,
    FastActorConfig,
    FastDesktopActor,
    OpenAIResponsesFastVisionClient,
)
from src.computer_use.human_guard import HumanInputGuard
from src.computer_use.service import ComputerUseService


WINDOW = {
    'id': 9001,
    'app': 'process:C:\\BenchmarkApp.exe',
    'pid': 9001,
    'process_started': '2026-12-15T00:00:00+00:00',
    'title': 'AgentPark Skydive Benchmark Form',
    'is_foreground': True,
}


class InteractiveFormScene:
    """Deterministic visual form (1920x1080) to test GPT_GSL grounding, batching, and completion."""

    def __init__(self) -> None:
        self.width = 1920
        self.height = 1080
        self.input_box = (560, 360, 1360, 440)
        self.submit_btn = (820, 520, 1100, 600)
        self.focused = False
        self.typed_text = ''
        self.submitted = False
        self.events: list[tuple[str, dict]] = []

    def list_windows(self): return [WINDOW.copy()]
    def resolve(self, w): return WINDOW.copy()
    def rectangle(self, w): return (0, 0, self.width, self.height)
    def observe(self, w, *args): return {'elements': [], 'focus': [1], 'native_focus': {'focus_id': 9001}}

    def capture(self, w, cancel, mode):
        img = Image.new('RGB', (self.width, self.height), '#181c24')
        draw = ImageDraw.Draw(img)
        draw.rectangle((460, 220, 1460, 740), fill='#232936', outline='#3f4b61', width=3)
        draw.text((560, 260), 'SEARCH BENCHMARK FORM', fill='#e6edf7')
        draw.text((560, 325), 'Search Query Input Box:', fill='#9fb3c8')

        border = '#31e7ff' if self.focused else '#62728d'
        draw.rectangle(self.input_box, fill='#11151d', outline=border, width=4)
        draw.text((585, 392), self.typed_text or '(click here to type)', fill='#ffffff' if self.typed_text else '#6e7c94')

        btn_fill = '#2e7d32' if self.submitted else '#1e88e5'
        draw.rectangle(self.submit_btn, fill=btn_fill, outline='#ffffff', width=2)
        draw.text((915, 552), 'SUBMITTED!' if self.submitted else 'SUBMIT', fill='#ffffff')

        if self.submitted:
            draw.rectangle((560, 635, 1360, 705), fill='#1b5e20', outline='#66bb6a', width=2)
            draw.text((590, 662), f'STATUS: SUCCESS - QUERY="{self.typed_text}"', fill='#e8f5e9')
        return img

    def act(self, action, w, obs, args, cancel):
        self.events.append((action, dict(args)))
        if action == 'click':
            x, y = int(args['x']), int(args['y'])
            if self.input_box[0] <= x <= self.input_box[2] and self.input_box[1] <= y <= self.input_box[3]:
                self.focused = True
            elif self.submit_btn[0] <= x <= self.submit_btn[2] and self.submit_btn[1] <= y <= self.submit_btn[3]:
                self.submitted = True
            return PointerFeedback((PointerPoint('click', x, y),))
        if action == 'type_text' and self.focused:
            self.typed_text += str(args.get('text') or '')
        elif action == 'press_key' and self.focused and str(args.get('key') or '').lower() in {'return', 'enter'}:
            self.submitted = True
        return None


def main() -> int:
    scene = InteractiveFormScene()
    service = ComputerUseService(scene)
    cfg = FastActorConfig(
        provider_id=DEFAULT_FAST_PROVIDER,
        model=DEFAULT_FAST_MODEL,
        reasoning_effort='low',
        max_steps=6,
        timeout_sec=90,
        image_profile='fast',
        settle_mode='smart',
        settle_ms=0,
        enable_hud=False,
        enable_human_guard=False,
    )
    client = OpenAIResponsesFastVisionClient(cfg)
    actor = FastDesktopActor(service, client, config=cfg, human_guard=HumanInputGuard(enable_os_hooks=False))

    started = time.monotonic()
    result = actor.run(
        owner='bench',
        goal='Click the search input box, type "AgentPark Skydive", and submit the form (click SUBMIT or press Return). Stop as soon as STATUS: SUCCESS appears.',
        window_hint='Benchmark Form',
    )
    elapsed = round(time.monotonic() - started, 2)
    report = {
        'provider': cfg.provider_id,
        'model': cfg.model,
        'status': result.status,
        'summary': result.summary,
        'llm_turns': result.llm_turns,
        'steps_executed': result.steps_executed,
        'elapsed_sec': elapsed,
        'typed_text': scene.typed_text,
        'submitted': scene.submitted,
        'trace': result.trace,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if (result.status == 'completed' and scene.submitted and 'AgentPark Skydive' in scene.typed_text) else 1


if __name__ == '__main__':
    raise SystemExit(main())
