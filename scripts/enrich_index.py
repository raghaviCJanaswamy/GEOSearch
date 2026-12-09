"""
Agent C — Metadata Inference: enrich thin GSE summaries and re-embed.

Finds GSE records where len(summary) < THIN_THRESHOLD chars, asks the LLM
to write a richer scientific description, re-embeds with text-embedding-3-large,
and upserts the new vector into Milvus.

Postgres summary is NOT overwritten — the enriched text is used only for the
Milvus embedding. This keeps the original curator text intact in the DB.

Optimisations:
  - Concurrent LLM calls (--workers, default 4) — 4x throughput
  - SuperSeries skipped by default (--include-superseries to override)

Usage:
    # Dry-run: generate enriched summaries for 20 records, print, do NOT embed
    python scripts/enrich_index.py --dry-run --limit 20

    # Live run with 4 concurrent LLM workers
    python scripts/enrich_index.py --limit 100

    # Full run (all thin non-SuperSeries records)
    python scripts/enrich_index.py --limit 0

    # Resume from a specific accession (alphabetical order)
    python scripts/enrich_index.py --after GSE101228 --limit 0
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import logging
import os
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import func

from db import SessionLocal
from db.models import GSESeries
from search.agents.metadata_inference import build_embed_text, infer_enriched_summary
from vector.embeddings import get_embedding_provider
from vector.milvus_store import MilvusStore

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

THIN_THRESHOLD = 400
EMBED_BATCH = 32
DEFAULT_WORKERS = 4

_SUPERSERIES_MARKER = "This SuperSeries is composed of the SubSeries listed below."


def _is_superseries(rec: dict) -> bool:
    summary = (rec.get("summary") or "").strip()
    return summary.startswith("This SuperSeries")


def _fetch_thin_records(
    db,
    limit: int,
    after: str | None,
    threshold: int,
    skip_superseries: bool,
) -> list[dict]:
    q = db.query(GSESeries).filter(
        func.length(func.coalesce(GSESeries.summary, "")) < threshold
    )
    if after:
        q = q.filter(GSESeries.accession > after)
    q = q.order_by(GSESeries.accession)
    if limit:
        q = q.limit(limit * 2 if skip_superseries else limit)
    rows = [r.to_dict() for r in q.all()]
    if skip_superseries:
        rows = [r for r in rows if not _is_superseries(r)]
        if limit:
            rows = rows[:limit]
    return rows


def _process_one(rec: dict) -> tuple[dict, str | None]:
    enriched = infer_enriched_summary(rec)
    return rec, enriched


def _run(
    records: list[dict],
    dry_run: bool,
    embedder,
    milvus: MilvusStore | None,
    out_path: str | None,
    workers: int,
) -> dict:
    stats = {
        "total": len(records),
        "enriched": 0,
        "skipped_llm_fail": 0,
        "skipped_superseries": 0,
        "upserted": 0,
        "dry_run": dry_run,
        "samples": [],
    }

    pending_embed: list[tuple[str, str]] = []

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
            logger.info("Upserted %d vectors (total=%d)", len(pairs), stats["upserted"])
        except Exception as exc:
            logger.error("Embedding/upsert failed: %s", exc)
        pending_embed.clear()

    total = len(records)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_process_one, rec): rec for rec in records}
        done_count = 0
        for future in concurrent.futures.as_completed(futures):
            done_count += 1
            rec, enriched = future.result()
            acc = rec["accession"]

            if not enriched:
                stats["skipped_llm_fail"] += 1
                logger.warning("[%d/%d] %s — LLM returned nothing, skipped", done_count, total, acc)
                continue

            stats["enriched"] += 1
            embed_text = build_embed_text(rec, enriched)
            logger.info("[%d/%d] %s — enriched (%d chars)", done_count, total, acc, len(enriched))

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
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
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
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS,
                        help=f"Concurrent LLM workers (default {DEFAULT_WORKERS})")
    parser.add_argument("--include-superseries", action="store_true",
                        help="Include SuperSeries records (skipped by default)")
    parser.add_argument("--out", type=str, default=None,
                        help="Write JSON results to this file path")
    args = parser.parse_args()

    skip_superseries = not args.include_superseries

    db = SessionLocal()
    try:
        records = _fetch_thin_records(
            db, args.limit, args.after, args.threshold, skip_superseries
        )
    finally:
        db.close()

    logger.info(
        "Found %d thin records (threshold=%d, limit=%s, after=%s, skip_superseries=%s, workers=%d)",
        len(records), args.threshold, args.limit or "all",
        args.after or "start", skip_superseries, args.workers,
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

    out_dir = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agentic-ai-testing"
    )
    os.makedirs(out_dir, exist_ok=True)
    ts = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    prefix = "phase3_dryrun" if args.dry_run else "phase3_enrich"
    out_path = args.out or os.path.join(out_dir, f"{prefix}_{ts}.json")

    t0 = time.monotonic()
    stats = _run(records, args.dry_run, embedder, milvus, out_path, args.workers)
    elapsed = round(time.monotonic() - t0, 1)

    print(f"\n--- Phase 3 Agent C Summary ---")
    print(f"Mode:        {'DRY RUN' if args.dry_run else 'LIVE'}")
    print(f"Workers:     {args.workers}")
    print(f"Records:     {stats['total']}")
    print(f"Enriched:    {stats['enriched']}")
    print(f"LLM failed:  {stats['skipped_llm_fail']}")
    print(f"Upserted:    {stats['upserted']}")
    print(f"Elapsed:     {elapsed}s")
    print(f"Results:     {out_path}")


if __name__ == "__main__":
    main()
