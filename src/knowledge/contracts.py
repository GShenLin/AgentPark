from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator


LibraryName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class LibraryRename(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: LibraryName


class LibraryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: LibraryName
    folder: str = ""
    source_mode: Literal["directory", "application"] = "directory"
    # Application spaces exist before their first source or index configuration.
    embedding_url: str = ""
    embedding_model: str = Field(default="", max_length=200)
    dimensions: int = Field(default=1024, ge=8, le=8192)
    api_key_alias: str = ""
    batch_size: int = Field(default=32, ge=1, le=128)
    chunk_size: int = Field(default=1600, ge=256, le=8000)
    chunk_overlap: int = Field(default=200, ge=0, le=1000)
    request_timeout: int = Field(default=60, ge=5, le=300)
    retry_interval_seconds: int = Field(default=5, ge=1, le=300)
    max_file_mb: int = Field(default=256, ge=1, le=4096)
    max_page_chars: int = Field(default=200000, ge=10000, le=2000000)
    spreadsheet_header_row: int = Field(default=0, ge=0, le=1048576)
    allow_mcp: bool = True

    @field_validator("embedding_url")
    @classmethod
    def endpoint(cls, value):
        value = value.strip().rstrip("/")
        if not value:
            return ""
        url = urlsplit(value)
        if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError("use an HTTP(S) embeddings endpoint without credentials, query or fragment")
        return value if url.path.endswith(("/embeddings", "/embeddings/multimodal")) else value + "/embeddings"

    @property
    def embedding_protocol(self) -> Literal["openai", "ark_multimodal"]:
        return "ark_multimodal" if urlsplit(self.embedding_url).path.endswith("/embeddings/multimodal") else "openai"

    @property
    def embedding_identity(self) -> tuple[str, str]:
        # Documented Ark Agent Plan alias, not a guess based on name similarity.
        # https://docs.volcengine.com/docs/ark/agent-plan-personal-vectorized-models
        host = urlsplit(self.embedding_url).hostname
        if host == "ark.cn-beijing.volces.com" and self.embedding_model in {
            "doubao-embedding-vision", "doubao-embedding-vision-251215",
        }:
            return ("ark", "doubao-embedding-vision-251215")
        return ("model", self.embedding_model)

    @field_validator("api_key_alias")
    @classmethod
    def key_alias(cls, value):
        if value is not None and value != value.strip():
            raise ValueError("API Key Name 不能包含首尾空白")
        return value

    @model_validator(mode="after")
    def overlap(self):
        self.embedding_model = self.embedding_model.strip()
        if bool(self.embedding_url) != bool(self.embedding_model):
            raise ValueError("请同时配置向量模型地址和模型名称")
        if self.source_mode == "directory" and not self.index_configured:
            raise ValueError("目录知识库必须配置向量模型")
        if self.source_mode == "directory" and not self.folder.strip():
            raise ValueError("目录知识库必须提供资料文件夹")
        if self.source_mode == "application" and self.folder:
            raise ValueError("应用资料知识库不接受目录来源")
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError("chunk_overlap must be smaller than chunk_size")
        return self

    @property
    def index_configured(self) -> bool:
        return bool(self.embedding_url and self.embedding_model)


class LibraryUpdate(LibraryConfig):
    # None retains the reference; an empty string selects an unauthenticated service.
    api_key_alias: str | None = None


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    query: str = Field(min_length=1, max_length=2000)
    limit: int = Field(default=10, ge=1, le=30)
    mode: Literal["hybrid", "semantic", "keyword"] | None = None
    max_tokens: int | None = Field(default=None, ge=128, le=32000)


class Operation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["scan", "resume", "pause", "retry"]


def checked_folder(value: str) -> str:
    path = Path(value).expanduser()
    if not path.is_absolute() or not path.is_dir():
        raise ValueError("资料目录必须是后端机器上存在的绝对路径")
    return str(path.resolve())
