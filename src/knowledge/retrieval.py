import json

from .context_budget import RecallLedger, apply_context_budget
from .database import Database
from .embedding import Embedder
from .text import match_queries
from .vectors import VectorIndex

_WIDENED_OR_WEIGHT = 0.05


def search(
    store: Database,
    config,
    query: str,
    limit: int = 10,
    mode: str | None = None,
    embedder=None,
    *,
    workspace=None,
    max_tokens: int | None = None,
    recall_ledger: RecallLedger | None = None,
):
    if mode is None:
        mode = "hybrid" if config.index_configured else "keyword"
    if mode not in {"hybrid", "semantic", "keyword"} or type(limit) is not int or not 1 <= limit <= 30:
        raise ValueError("invalid search mode or limit")
    if not isinstance(query, str) or not query.strip() or len(query) > 2000:
        raise ValueError("query must contain 1..2000 characters")
    if max_tokens is not None and (type(max_tokens) is not int or not 128 <= max_tokens <= 32000):
        raise ValueError("max_tokens must be an integer between 128 and 32000")
    if mode != "keyword" and not config.index_configured:
        raise ValueError("语义和混合检索需要配置 Embedding 模型；当前知识库可使用关键词检索")
    if not store.path.exists():
        return {"query": query, "mode": mode, "matches": [], "index_status": "empty",
                "coverage": {}, "partial": True}

    candidates = max(limit * 10, 100)
    ranks: dict[int, float] = {}
    channels: dict[int, list[str]] = {}
    and_expr, or_expr = match_queries(query) if mode in {"hybrid", "keyword"} else ("", None)

    with store.connect() as db:
        if mode in {"hybrid", "semantic"}:
            has_vectors = db.execute("SELECT 1 FROM chunks WHERE embedded=1 LIMIT 1").fetchone() is not None
            if not has_vectors:
                raise ValueError("当前索引尚未生成向量；请在 Knowledge 设置中点击“开始 / 增量扫描”")
            vector = (embedder or Embedder(config, workspace=workspace)).embed([query])[0]
            vec_results = VectorIndex(store.directory, config.dimensions, readonly=True).search(vector, candidates)
            for rank, row in enumerate(vec_results, 1):
                key = row["id"]
                ranks[key] = ranks.get(key, 0.0) + 1.0 / (60 + rank)
                channels.setdefault(key, []).append("semantic")

        if mode in {"hybrid", "keyword"}:
            and_rows = db.execute(
                "SELECT rowid FROM chunk_fts WHERE chunk_fts MATCH ? ORDER BY rank LIMIT ?",
                (and_expr, candidates),
            ).fetchall()
            seen_kw: set[int] = set()
            for rank, (key,) in enumerate(and_rows, 1):
                seen_kw.add(key)
                ranks[key] = ranks.get(key, 0.0) + 1.0 / (60 + rank)
                channels.setdefault(key, []).append("keyword")
            if or_expr is not None and len(and_rows) < limit:
                or_rows = db.execute(
                    "SELECT rowid FROM chunk_fts WHERE chunk_fts MATCH ? ORDER BY rank LIMIT ?",
                    (or_expr, candidates),
                ).fetchall()
                for rank, (key,) in enumerate(or_rows, 1):
                    if key in seen_kw:
                        continue
                    ranks[key] = ranks.get(key, 0.0) + _WIDENED_OR_WEIGHT / (60 + rank)
                    channels.setdefault(key, []).append("keyword")

        ordered_ids = sorted(ranks, key=lambda key: (-ranks[key], key))[: max(limit * 2, limit)]
        hits: list[dict] = []
        if ordered_ids:
            placeholders = ",".join("?" for _ in ordered_ids)
            rows = db.execute(
                f"SELECT c.id AS chunk_id,c.document_id,c.text,c.page,c.line,c.location,d.path,d.warning,"
                f"d.source_kind,d.source_id,d.title,d.provenance,d.state AS document_state "
                f"FROM chunks c JOIN documents d ON d.id=c.document_id "
                f"WHERE c.id IN ({placeholders}) AND c.active=1",
                ordered_ids,
            ).fetchall()
            by_id = {row["chunk_id"]: row for row in rows}
            for key in ordered_ids:
                row = by_id.get(key)
                if row:
                    hits.append({
                        **dict(row),
                        "location": json.loads(row["location"]),
                        "provenance": json.loads(row["provenance"]),
                        "score": ranks[key],
                        "channels": channels[key],
                    })
                if len(hits) == limit:
                    break

        job_status = db.execute("SELECT status FROM job WHERE id=1").fetchone()["status"]
        coverage = dict(db.execute("SELECT state,count FROM counters WHERE kind='documents'"))

    budget_summary = None
    if max_tokens is not None:
        hits, budget_summary = apply_context_budget(
            hits, query=query, max_tokens=max_tokens, recall_ledger=recall_ledger,
        )

    payload = {
        "query": query,
        "mode": mode,
        "matches": hits,
        "index_status": job_status,
        "coverage": coverage,
        "partial": job_status != "completed",
    }
    if budget_summary is not None:
        payload["budget"] = budget_summary
    return payload


def read_chunk(store: Database, chunk_id: int):
    if not store.path.exists():
        raise KeyError("知识库尚未建立索引")
    with store.connect() as db:
        row = db.execute(
            "SELECT c.id AS chunk_id,c.document_id,c.text,c.page,c.line,c.location,d.path,d.warning,"
            "d.source_kind,d.source_id,d.title,d.provenance "
            "FROM chunks c JOIN documents d ON d.id=c.document_id WHERE c.id=? AND c.active=1",
            (chunk_id,),
        ).fetchone()
    if row is None:
        raise KeyError("片段不存在或已经被更新，请重新检索")
    return {**dict(row), "location": json.loads(row["location"]), "provenance": json.loads(row["provenance"])}
