# GEOSearch — Agentic AI Enhancement: Phase 1 through 5

**Date:** 2026-12-07
**Branch:** agentic-refinements
**Goal:** Transform GEOSearch from a fixed deterministic pipeline into an adaptive
agentic system that maps research fields, not just answers queries.

---

## Overview

### The Core Problem

GEOSearch today runs a fixed 7-step pipeline once per query and returns.
It cannot know when it failed. The LLM Judge tells you results are bad —
but nothing acts on that information.

```
Current:  Query → [fixed pipeline] → Results   (done, no feedback)
Agentic:  Query → [plan] → [retrieve] → [judge] → [revise?] → [retrieve] → Results
```

### Why RAG Limits Basic Agentic Gain

GEOSearch is a RAG system. The bottleneck is retrieval quality, not reasoning quality.

```
GeoMiss      = 16,877   relevant datasets never retrieved
BothMatch    =  7,137   correctly found
```

GeoMiss is 2.4× larger than BothMatch. An agent loop calling the same three
retrieval arms in a different order does not break this ceiling.
To get high gain, the agent must reach beyond the local index.

### The 5-Phase Strategy

Each phase attacks a different layer of the problem:

```
Phase 1  Close the reflection loop        (reasoning layer)
Phase 2  Expand corpus via live NCBI      (coverage layer)
Phase 3  Enrich the index permanently     (data quality layer)
Phase 4  Hypothesis-driven decomposition  (scientific reasoning layer)
Phase 5  Citation graph traversal         (research network layer)
```

Gains are multiplicative — each phase improves input quality for the next.

### Projected GeoMiss Reduction

```
Baseline:      16,877
After Phase 1: ~15,000  marginal — same index, better loop
After Phase 2: ~10,000  NCBI coverage breaks local ceiling
After Phase 3:  ~5,000  enriched descriptions surface hidden datasets
After Phase 4:  ~3,000  decomposed queries find multi-aspect evidence
After Phase 5:  ~1,000  citation graph finds what queries cannot express
Irreducible:    ~1,000  unpublished, no linked papers, non-English
```

---

## Phase 1 — Close the Reflection Loop

### What It Is

The agent observes its own output quality and revises its plan before returning results.
This is the Reflection design pattern — currently stub-only in GEOSearch.

### Current State

The Judge runs (Step 7) but its verdict is never acted on. The Rewriter is disabled
because its failures have no recovery path. Both exist as infrastructure with no loop
connecting them.

### What to Build

**New file: `search/orchestrator.py`**

```
SearchOrchestrator
  └── run(query, filters)
        for iteration in range(MAX_ITERATIONS=3):
            1. plan  = rewrite_tool(context)         # parse intent
            2. results = retrieve_tool(context)      # all 3 arms + RRF
            3. verdict = judge_tool(context)         # tier + reason per result
            4. if good enough → return
               else → update_context(verdict) → continue
```

**Signal → Action table (10–15 rules driving orchestrator decisions):**

| Judge Signal | Orchestrator Action |
|---|---|
| relevant_count >= 5 in top-10 | Done — return results |
| All top-10 not_relevant | Broaden query — remove constraints, use raw query |
| > 50% not_relevant | Tighten semantic query — use rewriter topic names |
| Majority reasons say "wrong tissue" | Add tissue filter, re-retrieve |
| Majority reasons say "wrong assay" | Add tech_type filter, re-retrieve |
| Majority reasons say "wrong organism" | Add organism filter, re-retrieve |
| High borderline rate (> 60%) | Relax constraints — widen MeSH expansion cap |
| iteration == MAX_ITERATIONS | Return best_so_far regardless |
| Simple single-concept query | Skip loop entirely — single pass |
| Exact GSE accession | Direct lookup — skip pipeline entirely (already done) |

**What changes in existing code:**
- `search/rewrite.py` — no changes, called in loop now
- `search/judge.py` — no changes, verdict routed back
- `search/hybrid_search.py` — extract private methods as standalone tool functions
- `config.py` — add `orchestrator_max_iterations: int = 3`
- `app.py` — call orchestrator instead of `search_geo()` directly

### Development Environment

**Local first.** Pure Python, no new infrastructure.

```bash
touch search/orchestrator.py
python scripts/batch_search.py          # baseline
# implement Phase 1
python scripts/batch_search.py          # compare
python scripts/compare_detailed.py      # validate vs LLM ground truth
```

Deploy to remote only after benchmark shows improvement.

### Cost and Performance

| | Easy Queries (80%) | Hard Queries (20%) | Average |
|---|---|---|---|
| Cost | $0.10 (unchanged) | $0.25 (up to 3× judge) | $0.13 |
| Latency | 500ms–1s (unchanged) | 2s–6s | +30% avg |

**Mitigation:** Smart routing skips the loop for simple queries. Average stays near baseline.

### Success Criteria

- GeoMiss reduced from 16,877 to ~15,000 on benchmark
- Rewriter safe to enable (failures recovered by loop)
- No regression on BothMatch for easy queries
- Average iteration count < 1.5 across benchmark

### What This Unlocks for Phase 2

The orchestrator is the decision-maker that will call the NCBI tool in Phase 2.
Without Phase 1, Phase 2 has no mechanism to decide when to go live.

---

## Phase 2 — Expand the Corpus (Live NCBI Agent)

### What It Is

When local retrieval fails, the agent calls NCBI Entrez API directly.
NCBI has 500K+ datasets. The local index has 133,923. This breaks the coverage ceiling.

### Current State

`config.py` already has `ncbi_email`, `ncbi_api_key`, `rate_limit_qps=3.0`.
The scaffolding was planned but the tool was never built.

### What to Build

**New file: `search/tools/ncbi_tool.py`**

```
NCBIEntrezTool
  └── search(query, filters, max_results=200)
        → calls NCBI esearch + efetch
        → returns list of GSE accessions + metadata
        → respects rate_limit_qps from config

NCBIIngestTool (optional, for persistent gain)
  └── ingest(accessions)
        → fetches full GSE records not in local DB
        → embeds via EmbeddingTool
        → inserts into Milvus + Postgres
        → available for all future queries
```

**Orchestrator integration:**

```python
# In orchestrator update_context():
if verdict.relevant_count < 5 and iteration == 1:
    ncbi_results = ncbi_tool.search(context.plan)
    context.results = rrf_fusion(context.results + ncbi_results)
    context.used_ncbi = True
```

**Trigger condition:** Only when `judge.relevant_count < 5` after iteration 1.
Applies to ~15–20% of queries (the hard ones where current results are worst).

### Development Environment

**Local first.** NCBI calls work from anywhere with the API key.

Test with 10 known hard queries (rare diseases, niche topics with low current recall).
Verify rate limiting. Verify results merge correctly into RRF.
Deploy to remote after validation.

### Cost and Performance

| | All Queries | Hard Queries Only |
|---|---|---|
| NCBI API cost | Free | Free |
| Extra judge run | +$0.03–0.05 | per triggered query |
| Average across all queries | +$0.01 | — |
| Latency added | 0 (easy) | +1–2s (NCBI network) |

**Trade-off:** +1–2s and +$0.01 average in exchange for 30–40% GeoMiss reduction
on exactly the queries where today's results are worst.

### Success Criteria

- GeoMiss reduced from ~15,000 (Phase 1) to ~10,000
- Hard queries (previously 0–2 relevant results) now return 5+ relevant
- NCBI rate limit never exceeded (verify with load test)
- No latency impact on easy queries

### What This Unlocks for Phase 3

Demonstrates that reaching outside the local index works.
Phase 3 makes this permanent by ingesting those results into the local index.

---

## Phase 3 — Enrich the Index (Options B + C)

### What It Is

Two async agents that run offline (not at query time) to permanently improve
the local index quality and coverage. This is the highest ROI phase in the roadmap.

### Current State

- ~200,000 GSE records exist in NCBI that are not in the local index
- Many local GSE records have summaries < 100 words — too thin to match queries
- Root cause of GeoMiss: GEO text descriptions are thin and curator-written;
  the rich author-written vocabulary lives in PubMed papers, not GEO summaries

### Agent B — PubMed → GEO Backchain (Nightly Job)

**What it does:**
```
Nightly async job:
  1. Read yesterday's failed queries from logs (judge.relevant_count < 5)
  2. For each failed query:
       a. Search PubMed for papers matching the query
       b. Extract GSE accessions from paper abstracts / data availability sections
       c. Fetch those GSE records from NCBI
       d. Embed with text-embedding-3-large
       e. Insert into local Milvus + Postgres
  3. Those datasets now appear in future queries
```

**New files:**
- `search/agents/pubmed_backchain.py` — PubMed search + GSE extraction
- `scripts/nightly_ingest.py` — scheduled runner

**Why PubMed text is richer:**
```
GEO deposit title:   "RNA-seq of patient samples"      ← thin, misses queries
PubMed paper title:  "Single-cell transcriptomic atlas of pancreatic stellate
                      cell activation in PDAC tumor microenvironment"  ← rich
```
The dataset exists. The GEO description makes it invisible. PubMed reveals it.

### Agent C — Metadata Inference (One-Time + Ongoing)

**What it does:**
```
One-time run (then monthly maintenance):
  1. Find all GSE records where len(summary) < 100 words
  2. For each:
       a. Fetch sample-level GSM metadata (sample names, descriptions, treatments)
       b. LLM infers: tissue, disease, assay, organism from sample names
       c. Generates enriched 200-word description
       d. Re-embeds with text-embedding-3-large (3072-dim)
       e. Replaces thin vector in Milvus
  3. Future queries can now find these datasets
```

**New files:**
- `search/agents/metadata_inference.py` — GSM reader + LLM enrichment
- `scripts/enrich_index.py` — batch runner with progress tracking

### Development Environment

**Agent C:** Local first (100 records), then full batch on remote.
**Agent B:** Local first (small batch), then deploy as cron job on remote VM.

The enriched index must ultimately live on remote — that is the production Milvus.

```bash
# Local validation
python scripts/enrich_index.py --limit 100 --dry-run
python scripts/enrich_index.py --limit 100

# Remote full run (after local validation)
docker --context exodocker exec geosearch-api python scripts/enrich_index.py
```

### Cost and Performance

**Agent B (nightly):**
```
PubMed API:         Free
LLM extraction:     ~$0.01–0.05 per paper
Embedding new GSEs: ~$0.00013 per record
Estimated nightly:  $1–5 during active ingestion → near-zero once stable
```

**Agent C (one-time):**
```
LLM inference:      ~$0.001–0.003 per record × 200,000 = $200–600
Re-embedding:       ~$0.00013 × 200,000 = $26
Total one-time:     ~$226–626
```

**Query-time impact:** Zero additional cost or latency.
After Phase 3, query costs go DOWN (fewer iterations, fewer NCBI fallbacks).

### Success Criteria

- GeoMiss reduced from ~10,000 (Phase 2) to ~5,000
- Average judge.relevant_count per query increases measurably
- Phase 2 NCBI fallback trigger rate drops (local index now covers more)
- Thin-description datasets (< 100 word summaries) return in relevant queries

### What This Unlocks for Phase 5

Option 3 (citation graph) needs a dense, well-described index to traverse meaningfully.
Phase 3 creates that. Without it, citation traversal finds nodes it cannot describe.

---

## Phase 4 — Hypothesis-Driven Search

### What It Is

Instead of treating a query as a text matching problem, the agent treats it as
a scientific hypothesis and searches for each evidence type independently.

### Current State

Multi-concept queries are handled by MeSH intersection logic, which is brittle
(low-coverage groups collapse to union). The pipeline cannot adapt if intersection
returns 3 results, and cannot decompose a query into independent evidence streams.

### What to Build

**New file: `search/agents/hypothesis_agent.py`**

```
HypothesisAgent
  └── run(query)
        1. decompose(query)
             → LLM identifies evidence types:
               [disease/topic] + [cell type] + [assay] + [comparison]
               e.g. "CAR-T exhaustion solid tumors" →
                    A: CAR-T cell datasets in solid tumor context
                    B: Exhaustion markers (PD-1, TIM-3, LAG-3)
                    C: Tumor microenvironment immunosuppression

        2. parallel_search(evidence_types)
             → independent retrieval per evidence type (concurrent)
             → each uses full pipeline (semantic + lexical + MeSH)

        3. assemble(results_per_type)
             → datasets covering multiple evidence types ranked highest
             → single-evidence datasets ranked lower
             → judge evaluates assembled set

        4. return: "These datasets together address your question"
```

**Orchestrator integration:**
```python
# In orchestrator.run():
if is_multi_concept(context.plan):
    return hypothesis_agent.run(context)
else:
    return standard_pipeline(context)   # existing Phase 1 behavior
```

**Trigger condition:** Only for queries with 2+ distinct concept types identified
by the rewriter. Single-concept queries skip this entirely.

### Development Environment

**Local first.** No new infrastructure.

Test with known multi-concept queries from benchmark:
- "breast cancer organ transplant immunosuppression"
- "CAR-T exhaustion solid tumors scRNA-seq"
- "NFkB activation macrophage LPS time course"

### Cost and Performance

| | Single-concept (skip) | Multi-concept (trigger) |
|---|---|---|
| Decomposition LLM | $0.00 | +$0.01–0.03 |
| Parallel retrieval | unchanged | same wall time (concurrent) |
| Smaller judge set | unchanged | -$0.03–0.05 (fewer but better candidates) |
| Net per query | $0.00 | +$0.00 to -$0.02 |
| Latency | 0ms | +200–500ms (decomposition) |

Multi-concept queries run slightly cheaper (better candidates = smaller judge set)
and return qualitatively better answers.

### Success Criteria

- Multi-concept queries: BothMatch improves, IrrelevantInclusion drops
- Decomposition correctly identifies evidence types (manual review of 20 queries)
- No regression on single-concept queries
- Average judge.relevant_count for multi-concept queries > single-pass baseline

### What This Unlocks for Phase 5

Citation graph traversal returns a cluster of datasets. The agent needs to know
which nodes in that cluster answer which aspect of the user's question.
Phase 4's decomposition provides that mapping.

---

## Phase 5 — Citation Graph (Option 3: Cross-Modal Reasoning)

### What It Is

The agent traverses the network of relationships between datasets — via papers,
authors, MeSH siblings, and citations — to return a research cluster rather than
a ranked list. This is a qualitative capability jump: the system maps a research
field, not just answers a query.

### Why This Is the Destination

Single-pass RAG returns: a flat ranked list of datasets matching query keywords.
Phase 5 returns: a graph of datasets that the research community validated as related,
with provenance showing which are foundational, which extend prior work, and which contradict it.

This cannot be built in a single pass. It requires:
- Dense local index (Phase 3)
- Rich dataset descriptions (Phase 3)
- Scientific decomposition (Phase 4)
- An agent loop that can traverse multiple hops (Phase 1)

### What to Build

**New file: `search/agents/citation_agent.py`**

```
CitationAgent
  └── run(query, seed_dataset=None)
        1. find_seed(query)
             → Phase 1 orchestrator finds first high-confidence dataset
             → or user provides a known GSE accession

        2. expand_from_seed(seed_gse)
             Parallel traversal:
             a. PubMed: find paper linked to seed → extract cited GSE accessions
             b. PubMed: find papers that CITE the seed paper → their GSE deposits
             c. MeSH siblings: datasets with same MeSH tags as seed
             d. Author: same depositing lab's other GSE records
             e. NCBI links: GEO's own "related datasets" metadata

        3. fetch_and_describe(all_found_accessions)
             → batch fetch from local DB (Phase 3 enriched)
             → anything missing → NCBI fetch (Phase 2 tool)

        4. judge_cluster(all_datasets, query, decomposition)
             → Phase 4 decomposition maps each dataset to evidence type
             → Judge evaluates 20–50 items (much smaller than today's 150)
             → Tier: relevant / borderline / not_relevant per evidence type

        5. build_provenance(judged_cluster)
             → citation centrality: most-cited nodes = foundational
             → temporal ordering: earliest datasets = origin papers
             → contradiction detection: datasets with opposing findings

        6. return research cluster:
             {
               "foundational": [GSE131907, GSE114727],
               "extensions":   [GSE166782, GSE202051],
               "contradicting": [GSE189903],
               "borderline":   [...],
               "provenance_map": {...}
             }
```

### Multi-Step Planning in Action

Each step's output determines the next step's input — this is impossible
in a single-pass system:

```
Step 1: Find seed dataset                (output: GSE131907)
Step 2: Find paper linked to GSE131907   (output: PMC8234567)
Step 3: Extract GSEs cited in that paper (output: [GSE114727, GSE155698])
Step 4: Find papers citing PMC8234567    (output: [PMC9123456, PMC9234567])
Step 5: Extract their GEO deposits       (output: [GSE166782, GSE202051])
Step 6: Judge the full cluster           (output: tiered research map)
```

The user typed one query. The agent traversed 6 sequential dependent steps
and returned a map of the research field.

### Development Environment

**Local first with small graph (2 hops), then remote with enriched index.**

Phase 5 is only worth full testing after Phase 3 has run on remote —
the citation graph needs a dense, well-described index to traverse meaningfully.

```bash
# Local: test with known seed dataset, limit to 2 hops
python -c "from search.agents.citation_agent import CitationAgent; ..."

# Remote: full graph after Phase 3 enrichment complete
docker --context exodocker exec geosearch-api python scripts/test_citation.py
```

### Cost and Performance

```
Citation traversal:    PubMed API (free) × 2–3 hops = 1–2s (parallelizable)
Fetch cluster items:   local DB (fast) + NCBI fallback if needed
Judge on 20–50 items:  1–2 batches vs today's 6 → $0.02–0.04 vs $0.10

Net vs today:
  Cost:    roughly same or cheaper (smaller, higher-precision judge)
  Latency: +1–2s graph construction, -1–1.5s faster judge → roughly neutral
  Quality: research cluster vs ranked list — qualitatively superior
```

### Success Criteria

- "Find datasets like GSE98386" returns a coherent research cluster
- Foundational datasets identified correctly (manual validation by domain expert)
- Judge operates on 20–50 items (not 150) with higher relevant_count than today
- Provenance map correctly identifies temporal ordering of related work
- No regression on simple keyword queries (those skip citation agent entirely)

---

## Implementation Sequence

### Development Environment Decision Per Phase

| Phase | Develop | Validate | Deploy |
|---|---|---|---|
| 1 | Local | Benchmark locally | Remote after benchmark passes |
| 2 | Local | 10 hard queries locally | Remote after validation |
| 3B | Local (100 records) | Small batch locally | Remote as nightly cron |
| 3C | Local (100 records) | Small batch locally | Full run on remote |
| 4 | Local | 20 multi-concept queries | Remote after validation |
| 5 | Local (2 hops) | Small graph locally | Full test on remote post-Phase 3 |

### Files Created Per Phase

```
Phase 1:
  search/orchestrator.py          — core agentic loop
  search/context.py               — SearchContext dataclass

Phase 2:
  search/tools/ncbi_tool.py       — NCBI Entrez search + ingest

Phase 3:
  search/agents/pubmed_backchain.py   — PubMed → GEO backchain
  search/agents/metadata_inference.py — thin record enrichment
  scripts/nightly_ingest.py           — scheduled runner
  scripts/enrich_index.py             — one-time batch enrichment

Phase 4:
  search/agents/hypothesis_agent.py   — scientific decomposition + parallel search

Phase 5:
  search/agents/citation_agent.py     — citation graph traversal
  scripts/test_citation.py            — validation runner
```

### Existing Files Modified Per Phase

```
Phase 1:
  search/hybrid_search.py         — extract private methods as standalone tool functions
  config.py                       — add orchestrator_max_iterations
  app.py                          — call orchestrator instead of search_geo()
  api.py                          — same

Phase 2:
  search/orchestrator.py          — add NCBI fallback trigger
  config.py                       — ncbi credentials already there, no change

Phase 3:
  db/models.py                    — add enriched_summary field if needed
  vector/milvus_store.py          — add upsert method for re-embedding

Phase 4:
  search/orchestrator.py          — add hypothesis agent routing

Phase 5:
  search/orchestrator.py          — add citation agent routing
  app.py                          — UI for research cluster display
```

---

## Cost Summary Across All Phases

### Token Math — What Drives Cost

The judge is 99.98% of the dollar cost and 80% of the latency per query.
All numbers derived from actual config values: BATCH_SIZE=25, MAX_WORKERS=6,
ABSTRACT_CHARS=1200, judge_top_k=150.

```
JUDGE (150 results, 6 batches of 25):
  Input per batch:   PROMPT_HEAD (~600 tokens) + 25 items × 1,200 chars ÷ 4 = ~8,100 tokens
  Output per batch:  25 items × 15 tokens (reason + label + index) = ~375 tokens
  Total per run:     Input 48,600 tokens + Output 2,250 tokens
  Cost @ $2.50/1M in + $10.00/1M out = $0.144 per judge run

REWRITER (when ON):
  Input:  ~3,050 tokens (reference doc + task + query)
  Output: ~650 tokens (concepts JSON)
  Cost:   $0.014 per rewriter call

EMBEDDING (text-embedding-3-large):
  1–2 calls × ~200 tokens = negligible ($0.000026 per query)

NCBI / PubMed API:  Free
Milvus ANN:         Free (self-hosted)
PostgreSQL FTS:     Free (self-hosted)
```

Pricing basis: gpt-4o / gpt-6-luna at $2.50/1M input, $10.00/1M output tokens.

---

### Per-Query Dollar Cost — Detailed Breakdown

#### Baseline Today

```
COMPONENT               TOKENS IN    TOKENS OUT    COST        LATENCY
──────────────────────  ───────────  ────────────  ──────────  ─────────────
Embedding (1–2 calls)        200          —         $0.000026   50ms
MeSH expand (Postgres)        —           —         $0.000      20–50ms
Semantic search (Milvus)      —           —         $0.000      100–300ms
Lexical search (PG FTS)       —           —         $0.000      50–150ms
MeSH-only search              —           —         $0.000      30–80ms
RRF fusion (CPU)              —           —         $0.000      5ms
Filter + fetch (Postgres)     —           —         $0.000      50–100ms
Judge (6 batches, ON)     48,600       2,250        $0.144      2,000–4,000ms
──────────────────────  ───────────  ────────────  ──────────  ─────────────
TOTAL (judge ON):                                   $0.144      2,300–5,000ms
TOTAL (judge OFF):                                  $0.000026     250–700ms
```

#### Phase 1 — Reflection Loop (per iteration)

```
COMPONENT               TOKENS IN    TOKENS OUT    COST        LATENCY
──────────────────────  ───────────  ────────────  ──────────  ─────────────
Rewriter (now ON):           3,050         650      $0.014      300–600ms
Retrieval pass (all arms)      —           —        $0.000      250–600ms
Judge run (150 items):      48,600       2,250      $0.144      2,000–4,000ms
──────────────────────  ───────────  ────────────  ──────────  ─────────────
Per iteration:              51,650       2,900      $0.158      2,550–5,200ms

SCENARIO                ITERATIONS   COST          LATENCY
──────────────────────  ──────────── ────────────  ──────────────
Easy (loop skipped):         0        $0.000026     250–700ms
Converges in 1 iteration:    1        $0.158        2.5–5.2s
Hard (2 iterations):         2        $0.317        5.0–10.4s
Worst case (3 iterations):   3        $0.475        7.5–15.6s

WEIGHTED AVERAGE (80% easy, 20% hard at 2 iterations avg):
  (0.80 × $0.000026) + (0.20 × $0.317) = $0.063
  vs $0.144 today (judge runs on every query regardless)

Phase 1 with smart routing is CHEAPER than today on average.
Simple queries pay $0.000026. Only hard queries pay the iteration cost.
```

#### Phase 2 — +Live NCBI Fallback

```
Triggers on ~15% of queries (when judge.relevant_count < 5 after iteration 1).

NCBI API call:                  free         free    $0.000      200–800ms
Extra judge on NCBI results
  (~50 items, 2 batches):     16,200          750    $0.048      700–1,500ms

TRIGGERED QUERIES (15%):
  Phase 1 cost:                                       $0.317
  + NCBI + re-judge:                                  $0.048
  Total:                                              $0.365      6–12s

WEIGHTED AVERAGE:
  (0.85 × $0.063) + (0.15 × $0.365) = $0.108
```

#### Phase 3 — Index Enrichment (zero query-time cost)

```
QUERY-TIME COST ADDED:    $0.000
QUERY-TIME LATENCY ADDED: 0ms

Effect: better local index → judge finds relevant results in iteration 1 more often
  Hard queries drop from 20% → 12% of load
  NCBI triggers drop from 15% → 8% of load

WEIGHTED AVERAGE:
  (0.88 × $0.063) + (0.12 × $0.365) = $0.099

Phase 3 REDUCES average query cost vs Phase 2.

OFFLINE COSTS (not per-query):
  Agent C one-time (200K records):
    LLM inference: $0.001–0.003 × 200,000  = $200–600
    Re-embedding:  $0.00013  × 200,000     = $26
    Total one-time:                          $226–626

  Agent B nightly:
    LLM extraction: ~$0.01–0.05 per paper
    Embedding new GSEs: ~$0.00013 per record
    Estimated nightly: $1–5 during ingestion → near-zero once stable
```

#### Phase 4 — +Hypothesis Decomposition

```
Triggers on multi-concept queries (~30% of queries).

COMPONENT               TOKENS IN    TOKENS OUT    COST        LATENCY
──────────────────────  ───────────  ────────────  ──────────  ─────────────
Decomposition LLM:           2,000         400      $0.009      200–500ms
3× parallel embedding:         600          —       $0.000078   100–300ms (concurrent)
3× parallel Milvus:             —           —       $0.000      100–300ms (concurrent)
3× parallel FTS:                —           —       $0.000       50–150ms (concurrent)
Smaller judge (40 items,
  2 batches vs 6):          16,200         750      $0.048      700–1,500ms
──────────────────────  ───────────  ────────────  ──────────  ─────────────
MULTI-CONCEPT TOTAL:        18,800       1,150      $0.057      1,050–2,500ms

vs today's $0.144 and 2,300–5,000ms for the same query type.
Phase 4 multi-concept queries are CHEAPER and FASTER than today
because the targeted judge set (40 items) is much smaller than 150.

WEIGHTED AVERAGE:
  (0.70 × $0.099) + (0.30 × $0.057) = $0.086
```

#### Phase 5 — +Citation Graph

```
Triggers on research-mapping queries (~10% of queries).

COMPONENT               TOKENS IN    TOKENS OUT    COST        LATENCY
──────────────────────  ───────────  ────────────  ──────────  ─────────────
Citation traversal
  (PubMed, 2 hops):           —           —        $0.000      300–900ms (parallel)
Fetch cluster (local DB):     —           —        $0.000       50–100ms
Graph summarization LLM:    5,000         500       $0.018      500–1,000ms
Judge on cluster
  (20–50 items, 1–2 batches):16,200        750      $0.048      700–1,500ms
──────────────────────  ───────────  ────────────  ──────────  ─────────────
CITATION TOTAL:             21,200       1,250      $0.066      1,550–3,500ms

vs today's $0.144 — citation queries are CHEAPER (smaller judge, free traversal).

WEIGHTED AVERAGE:
  (0.90 × $0.086) + (0.10 × $0.066) = $0.084
```

---

### Dollar Cost Summary Table

```
                    Easy Query    Hard Query    Multi-Concept   Citation    WEIGHTED
                    (loop skip)   (2 iters)     (Phase 4)       (Phase 5)   AVERAGE
                    ──────────── ──────────── ───────────────  ──────────── ────────
Baseline (judge ON): $0.144        $0.144        $0.144          $0.144      $0.144
Baseline (judge OFF):$0.000026     $0.000026     $0.000026       $0.000026   $0.000026

After Phase 1:       $0.000026     $0.317        —               —           $0.063
After Phase 2:       $0.000026     $0.365        —               —           $0.108
After Phase 3:       $0.000026     $0.365        —               —           $0.099
After Phase 4:       $0.000026     $0.365        $0.057          —           $0.086
After Phase 5:       $0.000026     $0.365        $0.057          $0.066      $0.084
```

The weighted average after all 5 phases ($0.084) is cheaper than today
with judge ON ($0.144) — because simple queries no longer pay the full judge cost.

---

### Latency Summary Table

```
                    Easy Query    Hard Query    Multi-Concept   Citation
                    ──────────── ──────────── ───────────────  ────────────
Baseline (judge ON): 2.3–5s        2.3–5s        2.3–5s          2.3–5s
Baseline (judge OFF):250–700ms     250–700ms     250–700ms       250–700ms

After Phase 1:       250–700ms     5–10s         —               —
After Phase 2:       250–700ms     6–12s         —               —
After Phase 3:       250–700ms     4–8s          —               —
After Phase 4:       250–700ms     4–8s          1–2.5s          —
After Phase 5:       250–700ms     4–8s          1–2.5s          1.5–3.5s
```

---

### The Two Most Important Numbers

```
Today:         Every query costs $0.144 and takes 2.3–5s
               regardless of how easy or hard it is.

After Phase 5: Simple queries cost $0.000026 and take 250ms.
               Hard queries cost $0.365 but return good results
               instead of today's $0.144 with poor results.
               Weighted average $0.084 — cheaper than today.
```

The cost increase only applies to genuinely hard queries. Those are exactly the
queries where today you spend $0.144 and still get bad results. After Phase 2,
you spend $0.365 and get good results. That is a better trade-off.

---

### Offline / One-Time Costs (Phase 3 Only)

```
Agent C (metadata inference, one-time run):
  LLM inference on 200K thin records:   $200–600
  Re-embedding 200K records:            $26
  Total:                                $226–626

Agent B (nightly PubMed backchain):
  During active ingestion:              $1–5 / night
  Once corpus stabilizes:               near-zero
```

All other phases have zero offline costs.

---

## Key Design Decisions Before Starting

### Phase 1 — Signal→Action Table

Before writing `search/orchestrator.py`, decide:

```
Conservative (safe):   retry only when ALL top-10 are not_relevant
Balanced:              retry when relevant_count < 5 out of top-10
Aggressive:            retry when relevant_count < 8 out of top-10
Signal-driven:         retry only when judge reasons name specific patterns
```

Recommendation: start with **Balanced** for Phase 1 benchmark validation.
Tune threshold after seeing iteration distribution across the 100-query benchmark.

### Phase 3 — Remote Run Timing

Agent C (metadata inference) rewrites Milvus vectors for ~200,000 records.
This is a significant write operation. Run during off-peak hours on remote.
Plan for a maintenance window or implement as a background job with throttling.

### Phase 5 — Scope of Citation Traversal

Citation graph can grow unbounded. Define limits before implementation:

```
Max hops:         2 (seed → paper → cited papers)
Max nodes:        100 datasets per traversal
Max PubMed calls: 10 per query
Timeout:          10s for full traversal
```

These are tunable via config. Start conservative, expand after validation.

---

## One-Line Summary Per Phase

| Phase | What It Does |
|---|---|
| 1 | Makes the pipeline learn from its own failures |
| 2 | Gives the agent a door to the outside world |
| 3 | Fixes the data so the agent can read what's already there |
| 4 | Teaches the agent to think like a scientist, not a search engine |
| 5 | Lets the agent map a research field, not just answer a query |
