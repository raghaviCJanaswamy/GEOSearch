"""
Agent C — Metadata Inference: enrich thin GSE summaries and re-embed.

Finds GSE records where len(summary) < THIN_THRESHOLD chars, asks the LLM
to write a richer scientific description, re-embeds with text-embedding-3-large,
and upserts the new vector into Milvus.

Postgres summary is NOT overwritten — the enriched text is used only for the
Milvus embedding. This keeps the original curator text intact in the DB.

Usage:
    # Dry-run: generate enriched summaries for 20 records, print, do NOT embed
    python scripts/enrich_index.py --dry-run --limit 20

    # Live run: enrich and re-embed 100 records
    python scripts/enrich_index.py --limit 100

    # Full run (all thin records, batch of 50 at a time)
    python scripts/enrich_index.py --limit 0

    # Resume from a specific accession (alphabetical order)
    python scripts/enrich_index.py --after GSE50000 --limit 1000
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import func, text

from db import SessionLocal
from db.models import GSESeries
from search.agents.metadata_inference import build_embed_text, infer_enriched_summary
from vector.embeddings import get_embedding_provider
from vector.milvus_store import MilvusStore

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

THIN_THRESHOLD = 400   # chars — records below this are candidates
EMBED_BATCH = 16       # records per embedding API call
LLM_CONCURRENCY = 4    # sequential; Azure rate limit is the bottleneck


def _fetch_thin_records(
    db,
    limit: int,
    after: str | None,
    threshold: int,
) -> list[dict]:
    q = db.query(GSESeries).filter(
        func.length(func.coalesce(GSESeries.summary, "")) < threshold
    )
    if after:
        q = q.filter(GSESeries.accession > after)
    q = q.order_by(GSESeries.accession)
    if limit:
        q = q.limit(limit)
    return [r.to_dict() for r in q.all()]


def _run(
    records: list[dict],
    dry_run: bool,
    embedder,
    milvus: MilvusStore | None,
    out_path: str | None,
) -> dict:
    stats = {
        "total": len(records),
        "enriched": 0,
        "skipped_llm_fail": 0,
        "upserted": 0,
        "dry_run": dry_run,
        "samples": [],
    }

    pending_embed: list[tuple[str, str]] = []  # (accession, embed_text)

    def _flush_embed():
        if not pending_embed or dry_run:
            return
        texts = [t for _, t in pending_embed]
        accs = [a for a, _ in pending_embed]
        try:
            vectors = embedder.embed_texts(texts)
            pairs = list(zip(accs, vectors))
            milvus.upsert_embeddings(pairs)
            stats["upserted"] += len(pairs)
            logger.info("Upserted %d vectors", len(pairs))
        except Exception as exc:
            logger.error("Embedding/upsert failed for batch: %s", exc)
        pending_embed.clear()

    for i, rec in enumerate(records, 1):
        acc = rec["accession"]
        logger.info("[%d/%d] %s — inferring...", i, stats["total"], acc)

        enriched = infer_enriched_summary(rec)
        if not enriched:
            stats["skipped_llm_fail"] += 1
            logger.warning("  skipped (LLM returned nothing)")
            continue

        stats["enriched"] += 1
        embed_text = build_embed_text(rec, enriched)

        if len(stats["samples"]) < 10:
            stats["samples"].append({
                "accession": acc,
                "original_summary": (rec.get("summary") or "")[:200],
                "enriched_summary": enriched[:300],
                "embed_text_len": len(embed_text),
            })

        if dry_run:
            print(f"\n{'='*60}")
            print(f"Accession:  {acc}")
            print(f"Title:      {rec.get('title', '')[:80]}")
            print(f"Original:   {(rec.get('summary') or '')[:150]}")
            print(f"Enriched:   {enriched[:300]}")
        else:
            pending_embed.append((acc, embed_text))
            if len(pending_embed) >= EMBED_BATCH:
                _flush_embed()

    _flush_embed()

    if not dry_run and milvus:
        try:
            from pymilvus import Collection
            col = Collection(milvus.collection_name)
            col.flush()
            logger.info("Milvus flush complete")
        except Exception as exc:
            logger.warning("Milvus flush warning: %s", exc)

    if out_path:
        with open(out_path, "w") as f:
            json.dump({**stats, "timestamp": datetime.utcnow().isoformat()}, f, indent=2)
        logger.info("Results written to %s", out_path)

    return stats


def main():
    parser = argparse.ArgumentParser(description="Agent C — GSE metadata enrichment")
    parser.add_argument("--dry-run", action="store_true",
                        help="Generate enriched summaries but do NOT embed or upsert")
    parser.add_argument("--limit", type=int, default=100,
                        help="Max records to process (0 = all thin records)")
    parser.add_argument("--after", type=str, default=None,
                        help="Resume from accession (alphabetical, exclusive)")
    parser.add_argument("--threshold", type=int, default=THIN_THRESHOLD,
                        help=f"Summary char length threshold (default {THIN_THRESHOLD})")
    parser.add_argument("--out", type=str, default=None,
                        help="Write JSON results to this file path")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        records = _fetch_thin_records(db, args.limit, args.after, args.threshold)
    finally:
        db.close()

    logger.info(
        "Found %d thin records (threshold=%d, limit=%s, after=%s)",
        len(records), args.threshold, args.limit or "all", args.after or "start",
    )

    if not records:
        logger.info("Nothing to enrich.")
        return

    embedder = None
    milvus = None
    if not args.dry_run:
        logger.info("Initialising embedding provider and Milvus...")
        embedder = get_embedding_provider()
        milvus = MilvusStore()

    out_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agentic-ai-testing")
    os.makedirs(out_dir, exist_ok=True)
    ts = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    prefix = "phase3_dryrun" if args.dry_run else "phase3_enrich"
    out_path = args.out or os.path.join(out_dir, f"{prefix}_{ts}.json")

    t0 = time.monotonic()
    stats = _run(records, args.dry_run, embedder, milvus, out_path)
    elapsed = round(time.monotonic() - t0, 1)

    print(f"\n--- Phase 3 Agent C Summary ---")
    print(f"Mode:        {'DRY RUN' if args.dry_run else 'LIVE'}")
    print(f"Records:     {stats['total']}")
    print(f"Enriched:    {stats['enriched']}")
    print(f"LLM failed:  {stats['skipped_llm_fail']}")
    print(f"Upserted:    {stats['upserted']}")
    print(f"Elapsed:     {elapsed}s")
    print(f"Results:     {out_path}")


if __name__ == "__main__":
    main()
