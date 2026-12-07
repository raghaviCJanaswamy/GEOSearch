"""
Phase 2 validation: NCBI live fallback — end-to-end test.

Uses confirmed GeoMiss queries (0 relevant from local index) so the NCBI
fallback is guaranteed to trigger, proving the full path works.

Writes timestamped JSON to agentic-ai-testing/phase2_validation_<timestamp>.json
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db import SessionLocal
from search.orchestrator import SearchOrchestrator

QUERIES = [
    # Confirmed GeoMiss (0 relevant from local index) — NCBI fallback must fire for these
    "Erdheim-Chester disease histiocyte gene expression",
    "fibrodysplasia ossificans progressiva ACVR1 muscle biopsy",
    "progressive familial intrahepatic cholestasis liver biopsy",
    "autoimmune autonomic ganglionopathy dorsal root ganglia",
    # Well-covered queries — NCBI fallback should NOT fire (regression check)
    "CAR-T cell exhaustion solid tumor",
    "COVID-19 cytokine storm PBMC transcriptomics",
    "hepatocellular carcinoma sorafenib resistance",
    "atrial fibrillation cardiac fibrosis gene expression",
    "Parkinson's disease substantia nigra single-cell RNA-seq",
    "type 1 diabetes islet immune infiltration",
]

GEOMISS_QUERIES = {
    "Erdheim-Chester disease histiocyte gene expression",
    "fibrodysplasia ossificans progressiva ACVR1 muscle biopsy",
    "progressive familial intrahepatic cholestasis liver biopsy",
    "autoimmune autonomic ganglionopathy dorsal root ganglia",
}


def run_query(orchestrator: SearchOrchestrator, query: str) -> dict:
    t0 = time.monotonic()
    result = orchestrator.search(query=query)
    elapsed = round(time.monotonic() - t0, 2)

    results = result.get("results", [])
    metadata = result.get("metadata", {})
    orch_meta = metadata.get("orchestrator", {})

    top10 = [
        {
            "accession": r.get("accession"),
            "title": r.get("title", "")[:80],
            "tier": r.get("tier", "unjudged"),
            "reason": r.get("reason", ""),
            "source": r.get("source", "local"),
        }
        for r in results[:10]
    ]

    relevant_count = sum(1 for r in results if r.get("tier") == "relevant")
    borderline_count = sum(1 for r in results if r.get("tier") == "borderline")
    ncbi_results = [r for r in results if r.get("source") == "ncbi_live"]
    ncbi_relevant = sum(1 for r in ncbi_results if r.get("tier") == "relevant")

    return {
        "query": query,
        "geomiss_case": query in GEOMISS_QUERIES,
        "elapsed_s": elapsed,
        "total_results": len(results),
        "relevant_count": relevant_count,
        "borderline_count": borderline_count,
        "ncbi_fallback_triggered": orch_meta.get("ncbi_fallback_triggered", False),
        "ncbi_fallback_added": orch_meta.get("ncbi_fallback_added", 0),
        "ncbi_relevant": ncbi_relevant,
        "orchestrator_iterations": orch_meta.get("iterations", 1),
        "best_relevant_count": orch_meta.get("best_relevant_count", 0),
        "iteration_log": orch_meta.get("iteration_log", []),
        "top10": top10,
    }


def main():
    db = SessionLocal()
    try:
        orchestrator = SearchOrchestrator(db)
        query_results = []
        for i, query in enumerate(QUERIES, 1):
            print(f"[{i:02d}/{len(QUERIES)}] {query}", flush=True)
            r = run_query(orchestrator, query)
            status = "NCBI" if r["ncbi_fallback_triggered"] else "local"
            print(
                f"       relevant={r['relevant_count']} borderline={r['borderline_count']}"
                f" ncbi_added={r['ncbi_fallback_added']} ncbi_relevant={r['ncbi_relevant']}"
                f" source={status} elapsed={r['elapsed_s']}s"
            )
            query_results.append(r)
    finally:
        db.close()

    ncbi_triggered = sum(1 for r in query_results if r["ncbi_fallback_triggered"])
    geomiss_improved = sum(
        1
        for r in query_results
        if r["geomiss_case"] and r["ncbi_relevant"] > 0
    )
    total_ncbi_relevant = sum(r["ncbi_relevant"] for r in query_results)

    summary = {
        "phase": 2,
        "timestamp": datetime.utcnow().isoformat(),
        "total_queries": len(QUERIES),
        "ncbi_triggered_count": ncbi_triggered,
        "geomiss_queries": len(GEOMISS_QUERIES),
        "geomiss_improved": geomiss_improved,
        "total_ncbi_relevant_added": total_ncbi_relevant,
        "avg_elapsed_s": round(sum(r["elapsed_s"] for r in query_results) / len(query_results), 2),
        "results": query_results,
    }

    out_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agentic-ai-testing")
    os.makedirs(out_dir, exist_ok=True)
    ts = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    out_path = os.path.join(out_dir, f"phase2_validation_{ts}.json")
    with open(out_path, "w") as f:
        json.dump(summary, f, indent=2)

    print(f"\n--- Phase 2 Summary ---")
    print(f"NCBI fallback triggered: {ncbi_triggered}/{len(QUERIES)}")
    print(f"GeoMiss cases improved:  {geomiss_improved}/{len(GEOMISS_QUERIES)}")
    print(f"Total NCBI-sourced relevant results added: {total_ncbi_relevant}")
    print(f"Avg query time: {summary['avg_elapsed_s']}s")
    print(f"Results written to: {out_path}")


if __name__ == "__main__":
    main()
