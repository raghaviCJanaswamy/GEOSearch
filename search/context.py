from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class SearchContext:
    query: str
    filters: dict[str, Any] = field(default_factory=dict)
    use_semantic: bool = True
    use_lexical: bool = True
    use_mesh: bool = True
    use_judge: bool = True

    semantic_query: str = ""
    interpretation: str = ""
    criteria: str = ""
    constraints: list[str] = field(default_factory=list)

    results: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    relevant_count: int = 0
    borderline_count: int = 0
    not_relevant_count: int = 0
    top10_tiers: list[str] = field(default_factory=list)
    top10_reasons: list[str] = field(default_factory=list)

    iteration: int = 0
    best_results: list[dict[str, Any]] = field(default_factory=list)
    best_relevant_count: int = 0
    done: bool = False

    extra_filters: dict[str, Any] = field(default_factory=dict)
    iteration_log: list[dict[str, Any]] = field(default_factory=list)

    def combined_filters(self) -> dict[str, Any]:
        return {**self.filters, **self.extra_filters}

    def log_iteration(self, action: str):
        self.iteration_log.append({
            "iteration": self.iteration,
            "action": action,
            "relevant": self.relevant_count,
            "borderline": self.borderline_count,
            "not_relevant": self.not_relevant_count,
            "result_count": len(self.results),
        })
