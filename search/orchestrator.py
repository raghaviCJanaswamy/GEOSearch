from __future__ import annotations

import logging
import re
from typing import Any

from sqlalchemy.orm import Session

from config import settings
from db import SessionLocal
from search.context import SearchContext
from search.hybrid_search import HybridSearchEngine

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
    if signals["wrong_organism"] and "organisms" not in ctx.extra_filters:
        return "filter_organism"
    if signals["wrong_assay"] and "tech_type" not in ctx.extra_filters:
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
    ) -> dict[str, Any]:
        filters = filters or {}
        run_judge = settings.judge_enabled if use_judge is None else use_judge

        if _is_simple_query(query, filters) or not run_judge:
            return self.engine.search(
                query=query,
                filters=filters,
                use_semantic=use_semantic,
                use_lexical=use_lexical,
                use_mesh=use_mesh,
                use_judge=run_judge,
            )

        ctx = SearchContext(
            query=query,
            filters=filters,
            use_semantic=use_semantic,
            use_lexical=use_lexical,
            use_mesh=use_mesh,
            use_judge=True,
        )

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

            if action == "done":
                break

            _apply_action(ctx, action)

        final_results = ctx.best_results if ctx.best_results else ctx.results
        metadata = ctx.metadata.copy()
        metadata["orchestrator"] = {
            "iterations": ctx.iteration,
            "iteration_log": ctx.iteration_log,
            "best_relevant_count": ctx.best_relevant_count,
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
