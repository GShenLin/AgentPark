"""Serve the UI entry document fresh while retaining normal asset caching."""

import re

from fastapi.staticfiles import StaticFiles
from starlette.responses import Response
from starlette.types import Scope


class WebUiStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> Response:
        if re.fullmatch(r"/peer-board/[a-f0-9]{64}", scope["path"]):
            path = "index.html"
        response = await super().get_response(path, scope)
        # Include conditional (304) responses, which do not have a content type.
        if path in {"", ".", "index.html"} or path.lower().endswith(".html") or (
            response.headers.get("content-type", "").startswith("text/html")
        ):
            response.headers["Cache-Control"] = "no-store"
        return response
