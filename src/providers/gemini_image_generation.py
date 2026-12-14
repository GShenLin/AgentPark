from src.providers.curl_transport import CurlHttpTransport, CurlHttpError, CurlTransportError
import base64
import json
import mimetypes
import os
import urllib.parse
from datetime import datetime

from src.provider_auth_contracts import resolve_provider_request_credentials
from src.providers.provider_pressure import acquire_provider_pressure
from src.runtime_cancellation import CancellationRequested, cancel_source_from_agent
from src.providers.provider_runtime_events import ProviderRuntimeEventMixin
from src.service_host import HostBoundService


class GeminiImageGeneration(ProviderRuntimeEventMixin, HostBoundService):
    def save_inline_images(self, parts, filename_prefix="generated_image") -> list[str]:
        save_dir = os.path.dirname(self.current_memory_path)
        os.makedirs(save_dir, exist_ok=True)

        agent_id = os.path.splitext(os.path.basename(self.current_memory_path))[0]
        if not filename_prefix.startswith(f"{agent_id}_"):
            filename_prefix = f"{agent_id}_{filename_prefix}"

        saved_files: list[str] = []
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        for part in parts if isinstance(parts, list) else []:
            if not isinstance(part, dict):
                continue
            inline = part.get("inlineData") or part.get("inline_data")
            if not isinstance(inline, dict):
                continue
            mime_type = str(inline.get("mimeType") or inline.get("mime_type") or "image/png").strip()
            if not mime_type.lower().startswith("image/"):
                continue
            data_b64 = inline.get("data")
            if not data_b64:
                continue

            ext = mime_type.split("/", 1)[-1].split(";", 1)[0].strip() or "png"
            filename = f"{filename_prefix}_{timestamp}_{len(saved_files) + 1}.{ext}"
            file_path = os.path.join(save_dir, filename)
            with open(file_path, "wb") as f:
                f.write(base64.b64decode(data_b64))
            saved_files.append(file_path)
        return saved_files

    def generate_image(
        self,
        prompt,
        filename_prefix="generated_image",
        image=None,
        aspect_ratio=None,
        image_size=None,
        response_format=None,
        watermark=None,
        size=None,
    ):
        read_provider_config = getattr(self.host, "_read_provider_config_from_file", None)
        if callable(read_provider_config):
            self.config = read_provider_config()
        _ = response_format
        _ = watermark
        auth_config = {**self.config, "type": str(self.config.get("type") or "gemini")}
        auth_mode = str(auth_config.get("authMode") or "api_key").strip().lower()
        creds = resolve_provider_request_credentials(auth_config)
        base_url = creds.base_url.rstrip("/")
        use_model = self.config.get("model")
        if not use_model:
            raise ValueError("Gemini model is required for image generation.")

        url = f"{base_url}/models/{use_model}:generateContent"
        parts = [{"text": str(prompt)}]
        parts.extend(self._build_image_input_parts(image))

        generation_config = {"responseModalities": ["TEXT", "IMAGE"]}
        image_config = {}
        if aspect_ratio:
            image_config["aspectRatio"] = str(aspect_ratio)
        final_image_size = image_size or size
        if final_image_size:
            image_config["imageSize"] = str(final_image_size)
        if image_config:
            generation_config["imageConfig"] = image_config

        payload = {
            "contents": [
                {
                    "role": "user",
                    "parts": parts,
                }
            ],
            "generationConfig": generation_config,
        }
        headers = {
            "Content-Type": "application/json",
            **creds.headers,
        }
        req = dict(url=url, body=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")

        max_retries = int(self.config.get("maxRetries", 2))
        retry_delay = float(self.config.get("retryDelaySec", 1))
        timeout = self.config.get("timeoutMs", 60000) / 1000
        refreshed_auth = False

        last_error = None
        for attempt in range(max_retries + 1):
            try:
                with acquire_provider_pressure(self):
                    response = CurlHttpTransport().request(
                        **req, timeout_sec=timeout, cancel_event=cancel_source_from_agent(self)
                    ).raise_for_status()
                    response_data = response.content.decode("utf-8")
                    if response.status_code != 200:
                        last_error = f"Error: {response.status_code} - {response_data}"
                        break

                result = json.loads(response_data)
                candidates = result.get("candidates") or []
                if not candidates:
                    raise ValueError(f"Unexpected response format: {response_data}")

                content = candidates[0].get("content") or {}
                parts = content.get("parts") or []
                text_parts = []
                for part in parts:
                    if not isinstance(part, dict):
                        continue
                    if "text" in part and part["text"] is not None:
                        text_parts.append(str(part["text"]))
                saved_files = self.save_inline_images(parts, filename_prefix=filename_prefix)

                meta = {
                    "model": use_model,
                    "saved_files": saved_files,
                }
                if text_parts:
                    meta["text"] = "".join(text_parts).strip()

                self.Message("assistant", json.dumps(meta, ensure_ascii=False))
                if not saved_files:
                    raise ValueError(f"No image data returned. Response: {response_data}")

                result_path = saved_files[0] if len(saved_files) == 1 else saved_files
                return {
                    "image_path": result_path,
                    "action": "inspect_image",
                    "status": "success",
                }
            except CurlHttpError as e:
                if e.status_code == 401 and auth_mode == "vertex_adc" and not refreshed_auth:
                    refreshed_auth = True
                    creds = resolve_provider_request_credentials(auth_config, force_refresh=True)
                    req["headers"] = {"Content-Type": "application/json", **creds.headers}
                    continue
                error_content = e.content.decode("utf-8", errors="replace")
                last_error = f"HTTP Error: {e.status_code} - {error_content}"
            except CancellationRequested:
                raise
            except Exception as e:
                last_error = str(e)

            if attempt < max_retries:
                self._wait_for_retry_with_jitter(
                    error=last_error,
                    base_delay=retry_delay,
                    stage="gemini_image_generation_retry",
                    attempt=attempt + 1,
                    max_retries=max_retries,
                    headers=req["headers"],
                )
                retry_delay *= 2
                continue

        raise RuntimeError(last_error or "Unknown error during image generation.")

    @staticmethod
    def _iter_image_refs(image):
        if image is None:
            return []
        if isinstance(image, list):
            return [str(item).strip() for item in image if str(item).strip()]
        text = str(image or "").strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except Exception:
                parsed = None
            if isinstance(parsed, list):
                return [str(item).strip() for item in parsed if str(item).strip()]
        return [text]

    @staticmethod
    def _split_data_url(value: str):
        if not value.startswith("data:") or "," not in value:
            return None
        header, data = value.split(",", 1)
        mime = header[5:].split(";", 1)[0].strip() or "image/png"
        return mime, data.strip()

    @staticmethod
    def _is_http_url(value: str) -> bool:
        try:
            parsed = urllib.parse.urlparse(value)
        except Exception:
            return False
        return parsed.scheme in {"http", "https"} and bool(parsed.netloc)

    def _read_remote_image_part(self, url: str):
        timeout = self.config.get("timeoutMs", 60000) / 1000
        with acquire_provider_pressure(self):
            response = CurlHttpTransport().request(url=url, timeout_sec=max(1, float(timeout or 60))).raise_for_status()
            raw = response.content
            mime_type = response.headers.get("content-type", "").split(";", 1)[0].strip() or mimetypes.guess_type(url)[0] or "image/png"
        if not raw:
            raise ValueError(f"reference image URL returned no data: {url}")
        data_b64 = base64.b64encode(raw).decode("utf-8")
        return {"inline_data": {"mime_type": mime_type, "data": data_b64}}

    def _build_image_input_parts(self, image):
        parts = []
        for ref in self._iter_image_refs(image):
            data_url = self._split_data_url(ref)
            if data_url:
                mime_type, data_b64 = data_url
                parts.append({"inline_data": {"mime_type": mime_type, "data": data_b64}})
                continue
            if os.path.isfile(ref):
                mime_type = mimetypes.guess_type(ref)[0] or "image/png"
                with open(ref, "rb") as img_file:
                    data_b64 = base64.b64encode(img_file.read()).decode("utf-8")
                parts.append({"inline_data": {"mime_type": mime_type, "data": data_b64}})
                continue
            if self._is_http_url(ref):
                parts.append(self._read_remote_image_part(ref))
                continue
            raise ValueError(f"Unsupported reference image URI: {ref}")
        return parts
