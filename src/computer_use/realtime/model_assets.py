"""Verified local ONNX model asset cache and GPU execution provider selection."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import threading

from src.providers.curl_transport import CurlHttpTransport
from ..contracts import ComputerUseError

_DOWNLOAD_LOCK = threading.Lock()


@dataclass(frozen=True)
class ModelAssetSpec:
    name: str
    filename: str
    url: str
    sha256: str


VITTRACK_SPEC = ModelAssetSpec(
    name='vittrack',
    filename='object_tracking_vittrack_2023sep.onnx',
    url='https://huggingface.co/opencv/opencv_zoo/resolve/main/models/object_tracking_vittrack/object_tracking_vittrack_2023sep.onnx',
    sha256='2990f0b7cd44d92afa48cd97db6de7be113fc1d9594fddb74e2725c10478e91d',
)


def default_model_dir() -> Path:
    override = os.environ.get('AGENTPARK_COMPUTER_USE_MODEL_DIR', '').strip()
    if override:
        return Path(override)
    repo_root = Path(__file__).resolve().parents[3]
    return repo_root / '.cache' / 'computer_use_models'


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(65536), b''):
            digest.update(chunk)
    return digest.hexdigest()


def cached_model_path(spec: ModelAssetSpec = VITTRACK_SPEC, *, model_dir: Path | None = None) -> Path:
    base = model_dir if model_dir is not None else default_model_dir()
    return base / spec.filename


def has_verified_model(spec: ModelAssetSpec = VITTRACK_SPEC, *, model_dir: Path | None = None) -> bool:
    target = cached_model_path(spec, model_dir=model_dir)
    return target.is_file() and sha256_file(target) == spec.sha256


def ensure_model_asset(
    spec: ModelAssetSpec = VITTRACK_SPEC,
    *,
    model_dir: Path | None = None,
    download: bool = True,
    timeout_sec: float = 60.0,
    cancel=None,
) -> Path:
    """Return a SHA-256 verified local path for a model asset, downloading via CurlHttpTransport if needed."""
    target = cached_model_path(spec, model_dir=model_dir)
    if target.is_file():
        if sha256_file(target) == spec.sha256:
            return target
        if not download:
            raise ComputerUseError(f'Model asset {target.name} failed SHA-256 verification.')
    if not download:
        raise ComputerUseError(f'Model asset {spec.filename} is not cached at {target}.')
    with _DOWNLOAD_LOCK:
        if target.is_file() and sha256_file(target) == spec.sha256:
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + '.part')
        if tmp.exists():
            tmp.unlink()
        transport = CurlHttpTransport()
        response = transport.request(
            url=spec.url,
            method='GET',
            timeout_sec=timeout_sec,
            follow_redirects=True,
            cancel_event=cancel,
            output_file=tmp,
        )
        if response.status_code != 200 or not tmp.is_file():
            if tmp.exists():
                tmp.unlink()
            raise ComputerUseError(
                f'Failed to download {spec.filename} (HTTP {response.status_code}).'
            )
        actual = sha256_file(tmp)
        if actual != spec.sha256:
            tmp.unlink()
            raise ComputerUseError(
                f'Downloaded {spec.filename} failed SHA-256 verification (got {actual[:12]}).'
            )
        tmp.replace(target)
        return target


def select_onnx_providers(*, prefer_gpu: bool = True) -> list[str]:
    """Select ONNX Runtime execution providers in strict GPU-first order."""
    import onnxruntime as ort

    available = list(ort.get_available_providers())
    if not prefer_gpu:
        return ['CPUExecutionProvider'] if 'CPUExecutionProvider' in available else available
    preferred = ('CUDAExecutionProvider', 'DmlExecutionProvider', 'CPUExecutionProvider')
    ordered = [provider for provider in preferred if provider in available]
    return ordered or available


def onnxruntime_available() -> bool:
    try:
        import onnxruntime  # noqa: F401
        return True
    except ImportError:
        return False
