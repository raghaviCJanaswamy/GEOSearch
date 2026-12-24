# GEOSearch — Agentic AI Transformation Plan

---

## 1. Search Workflow (Current Pipeline — 7 Steps)

Steps in `search/hybrid_search.py` → `HybridSearchEngine.search()`:

- Step 0: LLM Rewriter (DISABLED) — parses intent → semantic_query, criteria, constraints
- Step 1: MeSH Expansion — spellcheck → synonym expansion → concept groups
- Step 2: Semantic Search — Azure OpenAI embedding → Milvus ANN → adaptive threshold cascade (0.65→0.45)
- Step 3: Lexical Search — PostgreSQL FTS, tsquery, prefix matching, MeSH OR chains
- Step 4: MeSH-Only Retrieval — direct tag lookup → intersection across concept groups
- Step 5: RRF Fusion (k=60) — Semantic×2.0, Lexical×1.5, MeSH×1.5 + MeSH boost
- Step 6: Filter + Metadata Fetch — organism, tech_type, date, min_samples
- Step 7: LLM Judge — 150 results → 6 concurrent batches → tier: relevant/borderline/not_relevant

---

## 2. Is GEOSearch Currently Agentic?

**No. It is a fixed deterministic pipeline.**

| Feature | GEOSearch Today | Agentic |
|---|---|---|
| Decides what to do next | Fixed order | Dynamic |
| Loops / retries | No | Yes |
| Calls tools autonomously | Hardcoded | Selects from registry |
| Memory across turns | Stateless | Session context |
| Self-evaluates and re-plans | No | Core loop |

Where it leans agentic (but incomplete):
- Rewriter + Judge form plan→execute→critique but the loop never closes
- Judge tiers results but verdict never triggers re-retrieval

---

## 3. Design Patterns Currently Used

| Pattern | Where |
|---|---|
| Pipeline / Chain of Responsibility | 7-step sequence in HybridSearchEngine.search() |
| Strategy | use_semantic / use_lexical / use_mesh flags |
| Singleton | _embedding_provider, _vector_store, settings |
| Facade | search_geo() convenience function |
| Template Method | _lexical_search, _mesh_only_search, _rrf as discrete steps |
| Feature Flag | JUDGE_ENABLED, REWRITE_ENABLED in config |

### Reflection Pattern — Partial / Stub Only

Current (pseudo-reflection, no loop):
```
Rewrite → Retrieve → Judge → Return (done)
```

True Reflection would be:
```
Rewrite → Retrieve → Judge → [low relevance?] → Re-plan → Re-retrieve → Judge → ...
```

The scaffolding exists (rewriter + judge both use call_json) but **the loop is never closed**.

---

## 4. External Feedback — LLM Judge

What the judge currently provides (`search/judge.py`):
- Tier labels: relevant / borderline / not_relevant
- 12-word reason fragment naming decisive detail
- Re-sorts results without removing any (preserves recall)
- 6 concurrent batches over 150 results

What judge feedback COULD do if looped back:

| Signal | Action |
|---|---|
| not_relevant rate > 50% | Trigger query rewrite with tighter constraints |
| borderline majority | Soften constraints, broaden semantic vector |
| All top-10 not_relevant | Try alternative search strategy |
| Reason mentions "wrong tissue" | Add tissue filter to re-retrieval |
| Reason mentions "wrong assay" | Adjust tech_type filter |
| Persistent low precision | Escalate reasoning effort: none → low → medium |

---

## 5. Tools to Build (Reusable Across All Agents)

Each existing pipeline step wrapped as a standalone callable with typed I/O:

| Tool | From | Reuse |
|---|---|---|
| EmbeddingTool | vector/embeddings.py | Query agent, Retrieval agent |
| MilvusSearchTool | vector/milvus_store.py | Retrieval agent |
| PostgresFTSTool | search/hybrid_search.py:_lexical_search | Retrieval agent |
| MeSHExpandTool | mesh/query_expand.py | Query agent, Retrieval agent |
| LLMCallTool | search/llm.py:call_json | Rewriter, Judge, all agents |
| FilterBuilderTool | hybrid_search.py:_build_filter_conditions | Retrieval agent |
| RRFFusionTool | hybrid_search.py:_reciprocal_rank_fusion | Any multi-source agent |
| MetadataFetchTool | hybrid_search.py:_fetch_and_filter_results | Retrieval agent |
| ExpressionLookupTool | expression/archs4.py | Expression agent |

All exist as module functions — work is adding consistent Pydantic input/output schemas.

---

## 6. Error Analysis

| Error Type | Root Cause | Impact |
|---|---|---|
| GeoMiss (~16,877) | Datasets not in Milvus or not MeSH-tagged | High — real relevant results never surfaced |
| IrrelevantInclusion (~1,043) | RRF promotes broadly-matching datasets | Lower — judge can demote |
| MeSH substring alias bug | Fixed — word-boundary regex in query_expand.py | Was matching "ar" inside "cardiac" |
| Rewriter hurts recall | Topic name substitution dilutes embedding | Why rewriter is disabled |
| Judge batch timeout | Azure rate limits on concurrent calls | Fallback: results returned unjudged |
| Zero MeSH coverage | Terms like DNA Methylation have no tagged datasets | Collapses intersection → fallback |

Missing today:
- No per-step latency breakdown stored
- No logging of which retrieval arm contributed winning results
- No detection of query ambiguity (AR = androgen receptor vs augmented reality)

---

## 7. Evaluation Once Agentic

| Level | Metric | How |
|---|---|---|
| Tool level | MeSH expansion precision/recall | Fixed test set query→expected MeSH ID |
| Tool level | Semantic search NDCG@10 | Query + known relevant GSE pairs |
| Tool level | Judge accuracy | LLM_benchmark_100qs.json (already exists) |
| Agent level | Iteration count per query | Did it converge fast or loop wastefully? |
| Agent level | Precision@10 before vs after re-retrieval | Is reflection loop improving? |
| System level | BothMatch, GeoMiss, IrrelevantInclusion | Existing benchmark scripts |
| Latency | Per-step wall time (Step 0–7) | Add timing instrumentation per tool |
| Cost | LLM tokens per query by agent | Already tracked in judge["usage"] — extend to rewriter |

---

## 8. Why Only 10-20% Gain From Basic Agentic on RAG

GEOSearch is a RAG system. The bottleneck is retrieval quality, not reasoning quality.

```
RAG = Retrieval + Reasoning
Agentic improves Reasoning.
It cannot fix what Retrieval never found.
```

GeoMiss (16,877) is 2.4× larger than BothMatch (7,137).
The system misses far more than it finds — that is a retrieval gap, not a reasoning gap.

Each retrieval arm has a hard ceiling:
- Semantic: limited by cosine distance threshold and embedding quality
- Lexical: limited by vocabulary match between query and dataset text
- MeSH: limited by NCBI tagging coverage (incomplete and inconsistent)

**An agent loop calling the same three arms in a different order does not break these ceilings.**

Where agentic gain is high (for comparison):
- Web search agents: retrieval is unbounded, reasoning is the bottleneck → 60-80% gain
- Code agents: environment gives perfect feedback, no fixed corpus → very high gain
- Multi-step planning agents: sequential dependent steps, single-pass cannot do it → high gain

---

## 9. Agentic AI Conversion — Effort

| Phase | What Changes | Effort | Risk |
|---|---|---|---|
| 1. Tool wrapping | Refactor hybrid_search.py methods into standalone functions | 1–2 days | Low |
| 2. Orchestrator + reflection loop | New search/orchestrator.py, judge-signal parsing | 3–5 days | Medium |
| 3. Session memory | SearchSession class, wire into app.py | 2 days | Low |
| 4. Evaluation instrumentation | Timing, iteration logging, benchmark extension | 1 day | Low |
| **Total** | | **7–10 days** | |

Key design decision (not code):
> What judge signal maps to what plan revision?
> Define 10–15 signal→action rules. That drives the orchestrator logic.

What requires no new code:
- LLM infrastructure (call_json, Azure OpenAI) — already works
- Rewriter — already produces criteria, constraints, interpretation suitable for re-planning
- Judge — already produces per-result tier + reason suitable for feedback signals
- Parallel execution — concurrent.futures already in judge.py
- Feature flags — JUDGE_ENABLED/REWRITE_ENABLED allow incremental rollout

---

## 10. Options Beyond Basic Agentic (Ranked by Impact on GeoMiss)

### Option A — Live NCBI Query Agent
- When local retrieval fails, agent calls NCBI Entrez API directly
- NCBI has 500K+ datasets vs local index of 133,923
- config.py already has ncbi_email, ncbi_api_key, rate_limit_qps — scaffolding exists
- Effort: ~1 week
- Gain: 30–40% GeoMiss reduction

### Option B — PubMed → GEO Backchain Agent
- Search PubMed (richer author-written text) → extract GSE accessions from papers
- Attacks root cause: GEO summaries are thin and curator-written; PubMed text is rich
- Nightly async job: failed queries → PubMed → fetch missing GSE records → ingest
- Effort: ~2–3 weeks
- Gain: 40–60% GeoMiss reduction

### Option C — Metadata Inference Agent
- Find GSE records with summary < 100 words
- Read sample-level GSM metadata (tissue, treatment, organism from sample names)
- LLM infers enriched description → re-embeds → replaces thin vector in Milvus
- One-time + ongoing. Permanently improves every future query.
- Effort: ~2 weeks
- Gain: Permanent 20–30% improvement

### Option D — Hypothesis-Driven Search Agent
- Decomposes query into evidence types: [disease] + [cell type] + [assay]
- Runs separate parallel searches for each evidence type
- Returns datasets that together answer the scientific question
- New capability — no existing tool does this for GEO
- Effort: ~4–6 weeks

### Option 3 (Option E) — Citation Graph / Cross-Modal Reasoning
- Traverse citation links: dataset → paper → cited datasets → author deposits → MeSH siblings
- Returns research cluster (20–50 datasets with provenance), not a flat ranked list
- Requires all prior options as foundation — sparse graph over thin corpus = low value alone
- Effort: ~3–4 weeks (after prior phases)
- Gain: Highest scientific value, lowest standalone gain

Option 3 is the destination — but it requires phases 1–4 as its foundation.

---

## 11. The 5-Phase Roadmap to Option 3

```
Phase 1 → Phase 2 → Phase 3 → Phase 4 → Phase 5
Reflect    Expand    Enrich    Reason    Citation Graph
```

### Phase 1 — Close the Reflection Loop
**Goal:** Pipeline becomes adaptive. Prerequisite for all subsequent phases.
- New search/orchestrator.py
- Judge verdict routes back to rewriter
- Rewriter safe to enable (failures recoverable)
- Signal: iteration 1 → 60% not_relevant → iteration 2 → 30% → iteration 3 → stable
- Gain: 10–20% on hard queries

### Phase 2 — Expand the Corpus (Option A)
**Goal:** Break the 133,923-vector ceiling.
- NCBI Entrez tool the orchestrator calls when judge.relevant_count < 5
- Scaffolding already in config.py (ncbi_email, ncbi_api_key, rate_limit_qps)
- Effort: ~1 week
- Gain: 30–40% GeoMiss reduction. First time system finds datasets it never indexed.

### Phase 3 — Enrich the Index (Options B + C)
**Goal:** Fix the data so the agent can read what's already there.
- Agent B (async nightly): failed queries → PubMed → extract GSE → embed → ingest
- Agent C (one-time): thin GSE summaries → LLM infers enriched description → re-embed
- Gain: 40–60% GeoMiss reduction. Index permanently improves.

### Phase 4 — Hypothesis-Driven Search (Option D)
**Goal:** Agent thinks like a scientist, not a search engine.
- Decompose query into evidence types
- Parallel searches per evidence type
- Assemble multi-dataset answers
- Needed before Phase 5: citation graph traversal requires knowing which nodes answer which aspect
- Gain: New capability, no existing GEO tool approximates this

### Phase 5 — Citation Graph (Option 3)
**Goal:** Map a research field, not just answer a query.
- Full foundation ready: loop (P1) + coverage (P2) + rich descriptions (P3) + decomposition (P4)
- Traverse: dataset → PubMed paper → cited datasets → author deposits → MeSH siblings
- Returns 15–30 deeply related datasets with provenance map
- "GSE131907 is foundational → these 6 extend it → these 4 contradict it"
- Gain: Research landscape, not a ranked list

### Projected GeoMiss Reduction

```
Baseline:      16,877
After Phase 1: ~15,000  (marginal — same index, better loop)
After Phase 2: ~10,000  (NCBI coverage breaks local ceiling)
After Phase 3:  ~5,000  (enriched descriptions surface hidden datasets)
After Phase 4:  ~3,000  (decomposed queries find multi-aspect evidence)
After Phase 5:  ~1,000  (citation graph finds what queries cannot express)
Irreducible:    ~1,000  (unpublished, no linked papers, non-English)
```

Gains are multiplicative, not additive — each phase improves input quality for the next.

---

## 12. What Each Phase Unlocks for the Next

```
Phase 1 (Reflection)    → Makes agent safe to run multiple steps
Phase 2 (Live NCBI)     → Gives agent a larger space to search
Phase 3 (Enrichment)    → Makes that larger space navigable
Phase 4 (Hypothesis)    → Gives agent the reasoning to know what it seeks
Phase 5 (Citation)      → Assembles all prior capabilities into a research cluster
```

---

## 13. Communication Patterns Across Agents

| Pattern | Use Case |
|---|---|
| Sequential | Single-turn query with known steps (current pipeline, agentic-ified) |
| Parallel Fan-Out | Semantic + Lexical + MeSH run concurrently → RRF fusion (already in judge.py) |
| Reflection Loop | Retrieve → Judge → feedback → revise plan → retrieve again |
| Hierarchical | Multi-concept query: sub-agent per concept → merge agent |
| Memory-Augmented | Session stores prior verdicts, rejected datasets, inferred user domain |

---

## 14. One-Line Summary Per Phase

| Phase | One Line |
|---|---|
| 1 | Make the pipeline learn from its own failures |
| 2 | Give the agent a door to the outside world |
| 3 | Fix the data so the agent can read what's already there |
| 4 | Teach the agent to think like a scientist, not a search engine |
| 5 | Let the agent map a research field, not just answer a query |
