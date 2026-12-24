"""Isolated offline inference process. Only the parent reads the authorized capture."""
from __future__ import annotations

import io
import os
from pathlib import Path
import struct
import sys


QUESTION = (
    'Look at this game screenshot. A: playing a 3D character in the scene. '
    'B: looking straight down at the ground. C: a full-screen map with location markers. '
    'D: other menu or unclear. Reply with just the letter.'
)


def main():
    os.environ['HF_HUB_OFFLINE'] = '1'
    os.environ['HF_HUB_DISABLE_PROGRESS_BARS'] = '1'
    import torch
    from PIL import Image
    from transformers import AutoModelForImageTextToText, AutoProcessor

    torch.set_num_threads(8)
    torch.set_num_interop_threads(1)
    local = dict(trust_remote_code=True, local_files_only=True)
    checkpoint = str(Path(sys.argv[1]).resolve(strict=True))
    processor = AutoProcessor.from_pretrained(checkpoint, **local)
    model = AutoModelForImageTextToText.from_pretrained(
        checkpoint, **local, dtype=torch.bfloat16, attn_implementation='sdpa', device_map='cpu',
    ).eval()
    text = processor.apply_chat_template(
        [dict(role='user', content=[dict(type='image'), dict(type='text', text=QUESTION)])],
        tokenize=False, add_generation_prompt=True)
    print('ready', flush=True)
    source = sys.stdin.buffer
    with torch.inference_mode():
        while header := source.read(4):
            size, = struct.unpack('!I', header)
            jpeg = source.read(size)
            if len(jpeg) != size:
                raise EOFError('Truncated observer frame')
            with Image.open(io.BytesIO(jpeg)) as raw:
                image = raw.convert('RGB')
                image = image.resize((672, 384))
                inputs = processor(text=text, images=[image], return_tensors='pt')
            ids = model.generate(**inputs, max_new_tokens=1, do_sample=False)
            label = processor.decode(ids[0, -1:], skip_special_tokens=True).strip()
            if label not in tuple('ABCD'):
                raise ValueError(f'Unexpected observer class {label!r}')
            print(label, flush=True)


if __name__ == '__main__':
    main()
