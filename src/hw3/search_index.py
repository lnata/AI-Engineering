"""Agent search tool. Reuses HW2 chunks, BM25 and reciprocal rank fusion. No ONNX download."""

from __future__ import annotations

import hashlib
import re
import time
from pathlib import Path

from src.config import ROOT
from src.hw2.bm25_index import BM25LexicalIndex, tokenize_bm25
from src.hw2.index import load_chunks_jsonl
from src.hw2.models import ChunkRecord
from src.hw2.search import reciprocal_rank_fusion

ADDONS_DIR = ROOT / "data" / "hw3" / "addons"
_FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---\n(.*)\Z", re.DOTALL)


class HashEmbedder:
    """Deterministic stand-in so the agent tool is hybrid without downloading a model."""

    dim = 32

    def embed(self, text: str) -> list[float]:
        acc = [0.0] * self.dim
        for tok in tokenize_bm25(text):
            digest = hashlib.sha256(tok.encode("utf-8")).digest()
            for i in range(self.dim):
                acc[i] += (digest[i] - 127.5) / 127.5
        norm = sum(x * x for x in acc) ** 0.5 or 1.0
        return [x / norm for x in acc]


def _parse_front_matter(raw: str) -> tuple[dict[str, str], str]:
    match = _FRONT_MATTER.match(raw)
    if not match:
        raise ValueError("addon markdown is missing front matter")
    meta: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if not line.strip() or ":" not in line:
            continue
        key, value = line.split(":", 1)
        meta[key.strip()] = value.strip().strip('"')
    return meta, match.group(2).strip()


def load_addon_chunks(addons_dir: Path = ADDONS_DIR) -> list[ChunkRecord]:
    chunks: list[ChunkRecord] = []
    if not addons_dir.is_dir():
        return chunks
    for path in sorted(addons_dir.glob("*.md")):
        meta, body = _parse_front_matter(path.read_text(encoding="utf-8"))
        text = (
            f"[{meta['title']} | v{meta['version']} ({meta['date']}) | {meta['section']}]\n\n{body}"
        )
        canonical = " ".join(body.split()).casefold()
        rel = path.relative_to(ROOT).as_posix()
        chunks.append(
            ChunkRecord(
                chunk_id=f"{path.name}#00",
                source=rel,
                title=meta["title"],
                section=meta["section"],
                date=meta["date"],
                version=meta["version"],
                doc_hash=hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
                doc_type=meta.get("doc_type", "note"),
                format="md",
                report_id=None,
                is_latest=meta.get("is_latest", "true").lower() == "true",
                token_count=max(1, len(text) // 4),
                text=text,
            )
        )
    return chunks


class CorpusSearch:
    """BM25 head plus hash-embedding RRF over HW2 chunks and HW3 addons."""

    def __init__(self, chunks: list[ChunkRecord] | None = None) -> None:
        self.chunks = list(chunks) if chunks is not None else load_chunks_jsonl() + load_addon_chunks()
        self.bm25 = BM25LexicalIndex(self.chunks)
        self.embedder = HashEmbedder()
        self._vectors = [self.embedder.embed(chunk.text) for chunk in self.chunks]
        self.last_search_ms = 0.0
        self.last_rerank_ms = 0.0

    def search(self, query: str, top_k: int = 5) -> dict:
        top_k = max(1, min(int(top_k), 8))
        if not query.strip():
            self.last_search_ms = 0.0
            self.last_rerank_ms = 0.0
            return {"status": "ok", "query": query, "hit_count": 0, "hits": [], "retrieval": "hybrid_rrf"}

        started = time.perf_counter()
        q_vec = self.embedder.embed(query)
        dense: list[tuple[ChunkRecord, float]] = []
        for chunk, vec in zip(self.chunks, self._vectors):
            score = sum(a * b for a, b in zip(q_vec, vec))
            dense.append((chunk, score))
        dense.sort(key=lambda item: (-item[1], item[0].chunk_id))
        dense = dense[:12]

        lexical = self.bm25.search(query, top_k=12)
        self.last_search_ms = (time.perf_counter() - started) * 1000
        rerank_started = time.perf_counter()
        fused = reciprocal_rank_fusion(dense, lexical, rrf_k=60)

        ordered: list[ChunkRecord] = []
        seen: set[str] = set()
        for chunk, _score in lexical[:3]:
            if chunk.chunk_id not in seen:
                ordered.append(chunk)
                seen.add(chunk.chunk_id)
        by_id = {chunk.chunk_id: chunk for chunk in self.chunks}
        for hit in fused:
            if hit.chunk_id not in seen and hit.chunk_id in by_id:
                ordered.append(by_id[hit.chunk_id])
                seen.add(hit.chunk_id)
            if len(ordered) >= top_k:
                break
        self.last_rerank_ms = (time.perf_counter() - rerank_started) * 1000

        hits = []
        for chunk in ordered[:top_k]:
            hits.append(
                {
                    "chunk_id": chunk.chunk_id,
                    "source": chunk.source,
                    "title": chunk.title,
                    "section": chunk.section,
                    "version": chunk.version,
                    "date": chunk.date,
                    "is_latest": chunk.is_latest,
                    "excerpt": chunk.text[:700],
                }
            )
        return {
            "status": "ok",
            "query": query,
            "hit_count": len(hits),
            "hits": hits,
            "retrieval": "bm25+hash-embedding+rrf",
        }
