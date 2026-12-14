import json
from pathlib import Path
import shutil
from urllib.parse import urljoin, urlsplit

from src.providers.curl_transport import CurlHttpTransport
from .manifest import digest, verified


class ReleaseSource:
    def __init__(self, location):
        self.location = str(location)
        self.remote = self.location.startswith("https://")
        if "://" in self.location and not self.remote:
            raise ValueError("Online releases require HTTPS")
        if self.remote:
            url = urlsplit(self.location)
            if not url.hostname or url.fragment:
                raise ValueError("Invalid HTTPS release URL")
        else:
            self.location = str(Path(self.location).resolve(strict=True))

    def load(self):
        if self.remote:
            response = CurlHttpTransport().request(url=self.location, follow_redirects=False, max_response_bytes=16*1024*1024)
            if response.status_code != 200:
                raise RuntimeError(f"Release manifest HTTP {response.status_code}")
            envelope = response.json()
        else:
            envelope = json.loads(Path(self.location).read_bytes())
        return envelope, verified(envelope)

    def download(self, entry, directory):
        name = entry["sha256"]
        target = directory / name
        if target.is_file() and digest(target) == name:
            return
        tmp = directory / (name + ".part")
        if self.remote:
            response = CurlHttpTransport().request(url=urljoin(self.location, "objects/" + name),
                timeout_sec=1800, follow_redirects=False, max_response_bytes=entry["size"], output_file=tmp)
            if response.status_code != 200:
                raise RuntimeError(f"File download HTTP {response.status_code}: {name}")
        else:
            shutil.copyfile(Path(self.location).parent / "objects" / name, tmp)
        if tmp.stat().st_size != entry["size"] or digest(tmp) != name:
            raise ValueError(f"Downloaded file failed SHA-256 verification: {name}")
        tmp.replace(target)
