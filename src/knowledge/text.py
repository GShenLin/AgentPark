from functools import lru_cache

from src.runtime_environment import is_android_runtime


@lru_cache(maxsize=1)
def _android_tokenizer():
    import jieba
    instance = jieba.Tokenizer()
    instance.initialize()
    return instance


def tokens(text: str) -> str:
    if is_android_runtime():
        return " ".join(
            part.casefold()
            for part in _android_tokenizer().cut_for_search(text, HMM=False)
            if any(char.isalnum() for char in part)
        )
    from src.native import _agentpark_native as _native
    return _native.tokenize_search(text)


def match_query(query: str) -> str:
    terms = list(dict.fromkeys(tokens(query).split()))[:64]
    if not terms:
        raise ValueError("查询必须包含可检索的文字")
    return " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)


def match_queries(query: str) -> tuple[str, str | None]:
    """Return (strict AND FTS5 query, optional OR widening query for multi-term inputs)."""
    terms = list(dict.fromkeys(tokens(query).split()))[:64]
    if not terms:
        raise ValueError("查询必须包含可检索的文字")
    quoted = ['"' + term.replace('"', '""') + '"' for term in terms]
    if len(quoted) == 1:
        return quoted[0], None
    return " AND ".join(quoted), " OR ".join(quoted)
