from __future__ import annotations

import json
import logging
import os
import re
import threading
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy.orm import Session

from config import settings
from db import SessionLocal
from search.context import SearchContext
from search.hybrid_search import HybridSearchEngine
from search.judge import judge as _judge_live
from search.tools.ncbi_tool import search_ncbi

_failure_log_lock = threading.Lock()


def _log_query_failure(query: str, relevant_count: int) -> None:
    """Append a failed query to the query failure log (JSON-lines)."""
    try:
        log_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "logs",
            "query_failures.jsonl",
        )
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        entry = json.dumps({
            "query": query,
            "relevant_count": relevant_count,
            "ts": datetime.now(timezone.utc).isoformat(),
        })
        with _failure_log_lock:
            with open(log_path, "a") as f:
                f.write(entry + "\n")
    except Exception as exc:
        logger.debug("Could not write query failure log: %s", exc)

logger = logging.getLogger(__name__)

_TISSUE_PATTERN = re.compile(
    r"\b(tissue|skin|blood|liver|lung|brain|kidney|colon|breast|bone marrow|"
    r"pbmc|biopsy|resection|tumor|tumour)\b",
    re.IGNORECASE,
)
_ASSAY_PATTERN = re.compile(
    r"\b(rna.?seq|scrna|single.cell|microarray|chip.?seq|atac|bulk|spatial|"
    r"proteom|methylat)\b",
    re.IGNORECASE,
)
_ORGANISM_PATTERN = re.compile(
    r"\b(mouse|mice|murine|rat|human|homo sapiens|mus musculus|"
    r"zebrafish|drosophila|yeast|arabidopsis)\b",
    re.IGNORECASE,
)


def _is_simple_query(query: str, filters: dict) -> bool:
    if filters:
        return False
    words = [w for w in query.strip().split() if len(w) > 2]
    return len(words) <= 2


def _judge_signals(ctx: SearchContext) -> dict[str, Any]:
    top10 = ctx.results[:10]
    tiers = [r.get("tier", "unjudged") for r in top10]
    reasons = [r.get("reason", "") for r in top10]
    n = len(top10)
    if n == 0:
        return {"empty": True}

    relevant = sum(1 for t in tiers if t == "relevant")
    borderline = sum(1 for t in tiers if t == "borderline")
    not_relevant = sum(1 for t in tiers if t == "not_relevant")
    tissue_hits = sum(1 for r in reasons if _TISSUE_PATTERN.search(r))
    assay_hits = sum(1 for r in reasons if _ASSAY_PATTERN.search(r))
    organism_hits = sum(1 for r in reasons if _ORGANISM_PATTERN.search(r))

    return {
        "empty": False,
        "n": n,
        "relevant": relevant,
        "borderline": borderline,
        "not_relevant": not_relevant,
        "not_relevant_rate": not_relevant / n,
        "borderline_rate": borderline / n,
        "all_not_relevant": not_relevant == n,
        "wrong_tissue": tissue_hits >= max(2, n // 3),
        "wrong_assay": assay_hits >= max(2, n // 3),
        "wrong_organism": organism_hits >= max(2, n // 3),
        "improving": relevant > ctx.best_relevant_count,
    }


def _decide_action(ctx: SearchContext, signals: dict[str, Any]) -> str:
    if signals.get("empty"):
        return "broaden"
    if signals["relevant"] >= 5:
        return "done"
    if ctx.iteration >= settings.orchestrator_max_iterations:
        return "done"
    if signals["all_not_relevant"]:
        return "broaden"
    last_actions = [e["action"] for e in ctx.iteration_log]
    if signals["wrong_organism"] and last_actions.count("filter_organism") == 0:
        return "filter_organism"
    if signals["wrong_assay"] and last_actions.count("filter_assay") == 0:
        return "filter_assay"
    if signals["not_relevant_rate"] > 0.6:
        return "tighten"
    if signals["borderline_rate"] > 0.6:
        return "relax"
    if signals["improving"] and signals["relevant"] >= 3:
        return "continue"
    if not signals["improving"] and signals["relevant"] < 3:
        return "final_broaden"
    return "continue"


def _apply_action(ctx: SearchContext, action: str):
    if action in ("broaden", "final_broaden"):
        ctx.extra_filters = {}
        ctx.semantic_query = ctx.query
        ctx.interpretation = ""
        ctx.criteria = ""
        ctx.constraints = []
    elif action == "tighten":
        if ctx.interpretation:
            ctx.semantic_query = ctx.interpretation
    elif action == "relax":
        ctx.extra_filters = {}
    logger.info("Orchestrator[%d]: %s", ctx.iteration, action)


class SearchOrchestrator:
    def __init__(self, db: Session):
        self.db = db
        self.engine = HybridSearchEngine(db)

    def search(
        self,
        query: str,
        filters: dict[str, Any] | None = None,
        use_semantic: bool = True,
        use_lexical: bool = True,
        use_mesh: bool = True,
        use_judge: bool | None = None,
        status_callback: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        filters = filters or {}
        run_judge = settings.judge_enabled if use_judge is None else use_judge

        def _emit(msg: str) -> None:
            if status_callback:
                status_callback(msg)

        if _is_simple_query(query, filters) or not run_judge:
            return self.engine.search(
                query=query,
                filters=filters,
                use_semantic=use_semantic,
                use_lexical=use_lexical,
                use_mesh=use_mesh,
                use_judge=run_judge,
                status_callback=status_callback,
            )

        ctx = SearchContext(
            query=query,
            filters=filters,
            use_semantic=use_semantic,
            use_lexical=use_lexical,
            use_mesh=use_mesh,
            use_judge=True,
        )

        _ACTION_LABELS = {
            "done":           "Sufficient results found",
            "broaden":        "Broadening query — results too narrow",
            "final_broaden":  "Final attempt — broadening query",
            "tighten":        "Tightening query — too many irrelevant results",
            "relax":          "Relaxing filters — results mostly borderline",
            "filter_organism":"Applying organism filter — wrong species detected",
            "filter_assay":   "Applying assay filter — wrong assay detected",
            "continue":       "Refining results...",
        }

        for iteration in range(1, settings.orchestrator_max_iterations + 1):
            ctx.iteration = iteration
            effective_query = ctx.semantic_query or query

            raw = self.engine.search(
                query=effective_query,
                filters=ctx.combined_filters(),
                use_semantic=use_semantic,
                use_lexical=use_lexical,
                use_mesh=use_mesh,
                use_judge=True,
                status_callback=status_callback,
            )

            ctx.results = raw.get("results", [])
            ctx.metadata = raw.get("metadata", {})
            ctx.relevant_count = ctx.metadata.get("relevant_count", 0)
            ctx.borderline_count = ctx.metadata.get("borderline_count", 0)
            ctx.not_relevant_count = ctx.metadata.get("not_relevant_count", 0)
            ctx.top10_tiers = [r.get("tier", "unjudged") for r in ctx.results[:10]]
            ctx.top10_reasons = [r.get("reason", "") for r in ctx.results[:10]]

            if ctx.relevant_count > ctx.best_relevant_count:
                ctx.best_relevant_count = ctx.relevant_count
                ctx.best_results = ctx.results

            signals = _judge_signals(ctx)
            action = _decide_action(ctx, signals)
            ctx.log_iteration(action)

            _emit(
                f"{ctx.relevant_count} best match, "
                f"{ctx.borderline_count} possible, "
                f"{ctx.not_relevant_count} low relevance"
            )
            _emit(f"AGENT:Orchestrator — {_ACTION_LABELS.get(action, action)}")

            if action == "done":
                break

            _apply_action(ctx, action)

        ncbi_triggered = False
        ncbi_added = 0
        if (
            settings.ncbi_fallback_enabled
            and ctx.best_relevant_count < settings.ncbi_fallback_threshold
        ):
            _emit("AGENT:NCBI Fallback — querying live NCBI for recent datasets")
            live = search_ncbi(query, settings.ncbi_fallback_top_k)
            if live:
                existing = {r.get("accession") for r in (ctx.best_results or ctx.results)}
                new_live = [r for r in live if r.get("accession") not in existing]
                if new_live:
                    ncbi_triggered = True
                    ncbi_added = len(new_live)
                    _emit(f"Found {ncbi_added} new datasets from NCBI")
                    _emit("AGENT:LLM Judge — scoring NCBI results")
                    verdict = _judge_live(
                        query=query,
                        interpretation="",
                        items=new_live,
                        effort=settings.judge_effort,
                    )
                    calls = verdict.get("calls", {})
                    for r in new_live:
                        acc = r.get("accession", "")
                        v = calls.get(acc, {})
                        r["tier"] = v.get("tier", "unjudged")
                        r["reason"] = v.get("reason", "")
                    judged_live = sorted(
                        new_live,
                        key=lambda r: (r["tier"] != "relevant", r["tier"] != "borderline"),
                    )
                    base = ctx.best_results if ctx.best_results else ctx.results
                    merged = base + judged_live
                    ctx.best_results = merged
                    extra_relevant = sum(1 for r in judged_live if r["tier"] == "relevant")
                    ctx.best_relevant_count += extra_relevant
                    logger.info(
                        "NCBI fallback: +%d new, +%d relevant after judge",
                        ncbi_added,
                        extra_relevant,
                    )

        # Log queries that still have few relevant results after all fallbacks
        if ctx.best_relevant_count < settings.agent_b_log_threshold:
            _log_query_failure(query, ctx.best_relevant_count)

        final_results = ctx.best_results if ctx.best_results else ctx.results
        metadata = ctx.metadata.copy()
        metadata["orchestrator"] = {
            "iterations": ctx.iteration,
            "iteration_log": ctx.iteration_log,
            "best_relevant_count": ctx.best_relevant_count,
            "ncbi_fallback_triggered": ncbi_triggered,
            "ncbi_fallback_added": ncbi_added,
        }
        return {"results": final_results, "metadata": metadata}


def orchestrated_search(
    query: str,
    filters: dict[str, Any] | None = None,
    db: Session | None = None,
) -> dict[str, Any]:
    close_db = False
    if db is None:
        db = SessionLocal()
        close_db = True
    try:
        return SearchOrchestrator(db).search(query=query, filters=filters)
    finally:
        if close_db:
            db.close()
