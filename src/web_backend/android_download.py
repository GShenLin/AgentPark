from typing import Literal

from fastapi import HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlTransportError

from .request_access import is_direct_desktop_request


ANDROID_DOWNLOAD_PATH = "/api/peers/android-download"
PUBLIC_RELEASE_ROOT = "https://www.agentpark.ren/agentpark/android/"


class AndroidPublicRelease(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    applicationId: Literal["app.agentpark.mobile"]
    versionCode: int = Field(gt=0)
    versionName: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$", max_length=40)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size: int = Field(gt=0)
    signerSha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


async def android_download(request: Request, response: Response) -> dict[str, str]:
    if not is_direct_desktop_request(request):
        raise HTTPException(403, "Open the download share directly in the desktop workspace.")
    try:
        release = await CurlHttpTransport().request_async(
            method="GET", url=PUBLIC_RELEASE_ROOT + "latest.json", timeout_sec=8,
            follow_redirects=False, max_response_bytes=4096,
        )
        if release.status_code != 200:
            raise HTTPException(502, f"The public Android release manifest returned HTTP {release.status_code}.")
        manifest = AndroidPublicRelease.model_validate_json(release.content)
    except CurlTransportError as exc:
        raise HTTPException(502, "The public Android download server could not be reached.") from exc
    except ValidationError as exc:
        raise HTTPException(502, "The public Android release manifest is invalid.") from exc
    response.headers["Cache-Control"] = "no-store"
    return {"url": f"{PUBLIC_RELEASE_ROOT}AgentPark-{manifest.versionName}-debug.apk"}
