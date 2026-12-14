"""Immutable filename index. Queries never read file contents or walk directories."""
from array import array
from dataclasses import dataclass
from heapq import nsmallest
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class FileSearchQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    query: str = Field(default="", max_length=256)
    limit: int = Field(default=30, ge=1, le=50)


class FileChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str
    relative_path: str
    name: str


class FileSearchResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    root: str
    files: list[FileChoice]
    indexing: bool
    truncated: bool
    indexed_count: int
    error: str | None = None


@dataclass(frozen=True)
class FileIndex:
    paths: tuple[str, ...]
    folded: tuple[str, ...]
    names: tuple[str, ...]
    postings: dict[str, array]
    truncated: bool = False

    @classmethod
    def build(cls, paths: list[str], *, truncated: bool = False) -> "FileIndex":
        ordered = tuple(sorted(paths, key=lambda path: (path.casefold(), path)))
        folded = tuple(path.casefold() for path in ordered)
        postings: dict[str, array] = {}
        # Compact sorted posting lists for every unique character and bigram.
        # Even one-character queries use an index, rather than a full path scan.
        for number, path in enumerate(folded):
            grams = set(path)
            grams.update(path[offset:offset + 2] for offset in range(len(path) - 1))
            for gram in grams:
                if gram not in postings:
                    postings[gram] = array("I")
                postings[gram].append(number)
        return cls(ordered, folded, tuple(path.rsplit("/", 1)[-1] for path in folded), postings, truncated)

    def search(self, query: str, limit: int) -> tuple[str, ...]:
        return _search(self, query.casefold().replace("\\", "/"), limit)


def _search(index: FileIndex, query: str, limit: int) -> tuple[str, ...]:
    if not query:
        return index.paths[:limit]
    grams = set(query[offset:offset + 2] for offset in range(len(query) - 1)) if len(query) > 1 else {query}
    lists = []
    for gram in grams:
        posting = index.postings.get(gram)
        if posting is None:
            return ()
        lists.append(posting)
    lists.sort(key=len)
    # Verify literal substring order after the indexed candidate reduction.
    candidates = (number for number in lists[0] if query in index.folded[number])

    def rank(number: int) -> tuple:
        name = index.names[number]
        return (0 if name == query else 1 if name.startswith(query) else 2 if query in name else 3,
                len(index.paths[number]), index.folded[number], index.paths[number])

    return tuple(index.paths[number] for number in nsmallest(limit, candidates, key=rank))


def file_choices(root: Path, paths: tuple[str, ...]) -> list[FileChoice]:
    return [FileChoice(path=str(root / path), relative_path=path, name=path.rsplit("/", 1)[-1]) for path in paths]
