#!/usr/bin/env python3
"""
Phase 1 local validation — 10 hard queries through the orchestrator.

Usage:
    python scripts/validate_phase1.py
    python scripts/validate_phase1.py --judge
"""
import json
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from dotenv import load_dotenv
load_dotenv()

import logging
logging.basicConfig(level=logging.WARNING)

from db.session import SessionLocal
from search.orchestrator import SearchOrchestrator

QUERIES = [
    "MASLD liver fibrosis single-cell",
    "CAR-T exhaustion solid tumors",
    "AR signaling prostate cancer scRNA-seq",
    "NFkB activation macrophage LPS time course",
    "vitiligo skin scRNA-seq",
    "glioma IDH1 mutation RNA-seq",
    "HBV hepatocellular carcinoma immune",
    "triple negative breast cancer organ transplant immunosuppression",
    "GVHD bone marrow transplant single cell",
    "Mycobacterium tuberculosis macrophage infection",
]

OUT_DIR = Path(__file__).parent.parent / "agentic-ai-testing"


def run(force_judge: bool):
    OUT_DIR.mkdir(exist_ok=True)
    db = SessionLocal()
    rows = []
    total_iterations = 0

    try:
        orchestrator = SearchOrchestrator(db)

        for i, query in enumerate(QUERIES, 1):
            t0 = time.time()
            result = orchestrator.search(query=query, use_judge=True if force_judge else None)
            elapsed = round(time.time() - t0, 2)

            meta = result.get("metadata", {})
            orch = meta.get("orchestrator", {})
            iterations = orch.get("iterations", 1)
            best_relevant = orch.get("best_relevant_count", meta.get("relevant_count", 0))
            borderline = meta.get("borderline_count", 0)
            not_relevant = meta.get("not_relevant_count", 0)
            total_results = meta.get("total_results", len(result.get("results", [])))
            log = orch.get("iteration_log", [])
            total_iterations += iterations

            row = {
                "query": query,
                "total_results": total_results,
                "relevant": best_relevant,
                "borderline": borderline,
                "not_relevant": not_relevant,
                "iterations": iterations,
                "elapsed_s": elapsed,
                "iteration_log": log,
                "top10": [
                    {"accession": r.get("accession"), "tier": r.get("tier"), "reason": r.get("reason")}
                    for r in result.get("results", [])[:10]
                ],
            }
            rows.append(row)

            print(f"[{i:02d}] {query}")
            print(f"     results={total_results}  relevant={best_relevant}  "
                  f"borderline={borderline}  not_relevant={not_relevant}  "
                  f"iterations={iterations}  time={elapsed}s")
            for entry in log:
                print(f"       iter {entry['iteration']}: action={entry['action']}  "
                      f"rel={entry['relevant']} bord={entry['borderline']} nr={entry['not_relevant']}")

        avg_iter = total_iterations / len(QUERIES)
        print(f"\nsummary: {len(QUERIES)} queries  avg_iterations={avg_iter:.2f}")

    finally:
        db.close()

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_file = OUT_DIR / f"phase1_validation_{timestamp}.json"
    out_file.write_text(json.dumps({"run_at": timestamp, "queries": rows}, indent=2))
    print(f"results written to {out_file}")


if __name__ == "__main__":
    force_judge = "--judge" in sys.argv
    run(force_judge)
