"""
Hybrid search combining semantic, lexical, and MeSH-based search.
Implements Reciprocal Rank Fusion (RRF) for result merging.
"""
import logging
import re
from typing import Any

from sqlalchemy import String, and_, func, or_
from sqlalchemy.orm import Session

from config import settings
from db import GSEMesh, GSESeries, MeshTerm, SessionLocal
from mesh.query_expand import QueryExpander
from search.judge import judge as llm_judge
from search.rewrite import rewrite as llm_rewrite
from vector.search import semantic_search

logger = logging.getLogger(__name__)


class HybridSearchEngine:
    """
    Hybrid search engine combining multiple search strategies.
    """

    def __init__(self, db: Session):
        """
        Initialize hybrid search engine.

        Args:
            db: Database session
        """
        self.db = db
        self.query_expander = QueryExpander(db)

    def search(
        self,
        query: str,
        filters: dict[str, Any] | None = None,
        use_semantic: bool = True,
        use_lexical: bool = True,
        use_mesh: bool = True,
        top_k: int | None = None,
        use_judge: bool | None = None,
        status_callback=None,
    ) -> dict[str, Any]:
        """
        Perform hybrid search.

        Args:
            query: Search query text
            filters: Structured filters (organisms, tech_type, date_range, min_samples)
            use_semantic: Enable semantic search
            use_lexical: Enable lexical/keyword search
            use_mesh: Enable MeSH expansion

        Returns:
            Dictionary with:
                - results: List of ranked results
                - metadata: Search metadata (query expansion info, etc.)

        Example:
            >>> engine = HybridSearchEngine(db)
            >>> results = engine.search(
            ...     query="breast cancer RNA-seq",
            ...     filters={"organisms": ["Homo sapiens"], "tech_type": "rna-seq"},
            ... )
        """
        filters = filters or {}

        def _emit(msg: str) -> None:
            if status_callback:
                status_callback(msg)

        # Fast path: bare GSE accession lookup (e.g. "GSE98386")
        _acc_match = re.fullmatch(r"(GSE\d+)", query.strip(), re.IGNORECASE)
        if _acc_match:
            acc = _acc_match.group(1).upper()
            gse = self.db.query(GSESeries).filter(GSESeries.accession == acc).first()
            if gse:
                result = gse.to_dict()
                result["geo_url"] = f"https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc={acc}"
                result["score"] = 1.0
                result["rank"] = 1
                result["tier"] = "relevant"
                result["reason"] = "Exact accession match"
                logger.info(f"Exact accession match: {acc}")
                return {
                    "results": [result],
                    "metadata": {
                        "query": query,
                        "expanded_query": query,
                        "mesh_terms": [],
                        "semantic_count": 0,
                        "lexical_count": 0,
                        "total_results": 1,
                        "filters_applied": filters,
                        "judge_used": False,
                    },
                }

        logger.info(
            f"Hybrid search: query='{query}', "
            f"semantic={use_semantic}, lexical={use_lexical}, mesh={use_mesh}"
        )

        # Step 0: LLM rewriter — extract structured concepts before retrieval.
        # Controlled by REWRITE_ENABLED=true in .env.
        # Outputs used downstream:
        #   - semantic_query: topic concept names joined → cleaner embedding vector
        #   - filters: organism / date / min_samples auto-parsed from query
        #   - interpretation, criteria, constraints: passed to judge in Step 7
        rw_interpretation = ""
        rw_criteria = ""
        rw_constraints: list[str] = []
        semantic_query = query  # default: use raw query if rewriter disabled/fails
        if settings.rewrite_enabled:
            try:
                rw = llm_rewrite(query, effort=settings.rewrite_effort)
                if not rw["fallback"]:
                    rw_interpretation = rw["interpretation"]
                    rw_criteria = rw["criteria"]
                    rw_constraints = rw["constraints"]

                    # Use topic concept names as semantic query — removes filler
                    # words ("datasets", "after 2023") that dilute the embedding
                    if rw["topic_names"]:
                        semantic_query = " ".join(rw["topic_names"])
                        logger.info(f"Rewriter: semantic_query='{semantic_query}'")

                    # Rewriter-extracted hard filters (organism, date, min_samples)
                    # are NOT injected into retrieval — they collapse results too
                    # aggressively for queries like "COVID-19 datasets from 2020".
                    # The judge enforces these constraints via the criteria string.
                    # Caller-supplied filters (from UI dropdowns) still apply as before.
                    raw = rw.get("raw", {})

                    logger.info(
                        f"Rewriter: interpretation='{rw_interpretation[:80]}' "
                        f"exclude={rw['exclude_names']} "
                        f"filters_added={list(filters.keys())}"
                    )
                else:
                    logger.warning("Rewriter fallback: LLM unavailable, using raw query")
            except Exception as e:
                logger.error(f"Rewriter failed, continuing with raw query: {e}", exc_info=True)

        # Step 1: MeSH expansion (includes spelling correction pre-pass)
        _emit("AGENT:MeSH Expansion — matching query to medical vocabulary")
        expansion_result = None
        expanded_query = query
        corrected_query = query  # may differ from query if spelling was corrected
        matched_mesh_ids = []

        mesh_concept_groups: list[set[str]] = []
        if use_mesh:
            expansion_result = self.query_expander.expand_query(query, max_terms=8)
            expanded_query = expansion_result["expanded_query"]
            corrected_query = expansion_result.get("corrected_query", query)
            matched_mesh_ids = [term["mesh_id"] for term in expansion_result["matched_terms"]]
            logger.info(f"MeSH expansion: {len(matched_mesh_ids)} terms matched")

            # Build concept groups: group MeSH IDs by the query token that produced them.
            # Each distinct source token represents a separate concept in the query
            # (e.g. "breast cancer" and "organ transplant" are two different concepts).
            # Used by _mesh_only_search to require intersection across concepts.
            token_to_ids: dict[str, set[str]] = {}
            for term in expansion_result["matched_terms"]:
                src = term.get("source_token", "")
                token_to_ids.setdefault(src, set()).add(term["mesh_id"])
            mesh_concept_groups = list(token_to_ids.values())

        # Step 2: Semantic search
        if expansion_result and expansion_result.get("matched_terms"):
            n_mesh = len(expansion_result["matched_terms"])
            _emit(f"Found {n_mesh} MeSH synonym{'s' if n_mesh != 1 else ''} — expanding search coverage")
        _emit("AGENT:Hybrid Search — semantic vector search across 263,159 datasets")
        semantic_results = []
        if use_semantic:
            try:
                # When rewriter is active, semantic_query = topic concept names
                # (e.g. "glioma glioma cells glioma tissue") — a cleaner vector
                # than the raw query which may contain filler words or date phrases.
                # When rewriter is off, semantic_query == query (raw, unchanged).
                _sem_q = semantic_query if settings.rewrite_enabled and semantic_query != query else corrected_query
                _exp = expanded_query if (use_mesh and expanded_query != corrected_query) else None
                # Fetch once at the lowest acceptable threshold (0.45); results above
                # higher thresholds naturally rank first because Milvus returns by score.
                # This avoids up to 4 redundant round-trips to Milvus.
                all_semantic = semantic_search(
                    query=_sem_q,
                    expanded_query=_exp,
                    top_k=settings.semantic_top_k,
                    min_score=0.45,
                )
                # Apply a tighter threshold when enough high-quality results exist,
                # falling back to lower thresholds progressively.
                for threshold in (0.65, 0.60, 0.50, 0.45):
                    filtered = [r for r in all_semantic if r["score"] >= threshold]
                    if len(filtered) >= 50 or threshold == 0.45:
                        semantic_results = filtered
                        break
                logger.info(f"Semantic search: {len(semantic_results)} results")
            except Exception as e:
                logger.error(f"Semantic search failed: {e}", exc_info=True)
                # Continue without semantic results

        if semantic_results:
            _emit(f"Semantic search: {len(semantic_results)} candidate datasets")
        _emit("Keyword search across titles, summaries, and experimental design...")
        # Step 3: Lexical search — pass original query + matched MeSH terms separately
        # so each is OR'd, not AND'd together
        lexical_results = []
        if use_lexical:
            # Cap MeSH expansion to prevent over-retrieval in lexical OR chain.
            # Single-concept queries: cap at 5 — broad terms like "lung cancer" already
            # match thousands of datasets; more synonyms inflate noise further.
            # Multi-concept queries: allow up to 8 — each concept group maps to 2–4 MeSH
            # descriptors (e.g. IDH1 glioma subtypes, HBV + hepatocellular carcinoma),
            # so a tighter cap would miss valid disease-subtype terms.
            all_mesh_terms = [t["preferred_name"] for t in (expansion_result["matched_terms"] if expansion_result else [])]
            mesh_cap = 8 if len(mesh_concept_groups) > 1 else 5
            mesh_preferred = all_mesh_terms[:mesh_cap]
            # Build mesh_id → preferred_name lookup for concept group AND logic
            mesh_id_to_name = {
                t["mesh_id"]: t["preferred_name"]
                for t in (expansion_result["matched_terms"] if expansion_result else [])
            }
            lexical_results = self._lexical_search(
                query=corrected_query,
                mesh_terms=mesh_preferred,
                filters=filters,
                mesh_concept_groups=mesh_concept_groups if use_mesh else None,
                mesh_id_to_name=mesh_id_to_name if use_mesh else None,
            )
            logger.info(f"Lexical search: {len(lexical_results)} results")

        # Step 4: MeSH-only retrieval — fetch datasets directly tagged with matched
        # MeSH IDs. This is the primary retrieval path when use_mesh=True and the
        # query term is a precise MeSH descriptor (e.g. "Vitiligo") that may not
        # appear verbatim in dataset text but IS stored in the gse_mesh table.
        # For multi-concept queries, intersection logic is applied across concept groups.
        mesh_only_results = []
        if use_mesh and matched_mesh_ids:
            mesh_only_results = self._mesh_only_search(
                matched_mesh_ids, filters, mesh_concept_groups
            )
            logger.info(f"MeSH-only search: {len(mesh_only_results)} results")

        # Step 5: Combine results using RRF
        _emit("Merging results with Reciprocal Rank Fusion (RRF)...")
        combined_results = self._reciprocal_rank_fusion(
            semantic_results=semantic_results,
            lexical_results=lexical_results,
            mesh_only_results=mesh_only_results,
            matched_mesh_ids=matched_mesh_ids,
        )

        # Step 6: Apply filters and fetch full metadata
        ranked = combined_results[:top_k if top_k is not None else settings.final_top_k]
        final_results = self._fetch_and_filter_results(
            ranked_accessions=ranked,
            filters=filters,
            matched_mesh_ids=matched_mesh_ids,
        )

        # Step 7: LLM judge — post-retrieval relevance filter (Phase 1 integration).
        # Controlled by JUDGE_ENABLED=true in .env. When disabled, results are
        # returned as-is with tier="unjudged" and reason="" on every result.
        judge_meta = {"judge_used": False, "relevant_count": 0, "borderline_count": 0,
                      "unjudged_count": 0, "judge_coverage": 0}
        run_judge = settings.judge_enabled if use_judge is None else use_judge
        if run_judge and final_results:
            _emit(f"AGENT:LLM Judge — scoring top {min(len(final_results), settings.judge_top_k)} results for relevance")
            to_judge = final_results[:settings.judge_top_k]
            remainder = final_results[settings.judge_top_k:]
            try:
                jd = llm_judge(
                    query=query,
                    interpretation=rw_interpretation,
                    items=to_judge,
                    constraints=rw_constraints,
                    criteria=rw_criteria,
                    effort=settings.judge_effort,
                )
                # Attach tier + reason to each judged result
                for r in to_judge:
                    call = jd["calls"].get(r["accession"])
                    if call:
                        r["tier"] = call["tier"]
                        r["reason"] = call["reason"]
                    else:
                        r["tier"] = "unjudged"
                        r["reason"] = ""
                # Remainder (beyond judge_top_k) are unjudged but still returned
                for r in remainder:
                    r["tier"] = "unjudged"
                    r["reason"] = ""
                # Sort judged results: relevant first, borderline next, unjudged,
                # not_relevant last — nothing is removed, preserving recall.
                # Newest-first within each tier.
                TIER_ORDER = {"relevant": 0, "borderline": 1, "unjudged": 2, "not_relevant": 3}
                from itertools import groupby
                to_judge.sort(key=lambda r: TIER_ORDER.get(r.get("tier", "unjudged"), 9))
                tier_sorted = []
                for _, grp in groupby(to_judge, key=lambda r: TIER_ORDER.get(r.get("tier", "unjudged"), 9)):
                    tier_sorted.extend(sorted(grp, key=lambda r: str(r.get("submission_date") or ""), reverse=True))
                final_results = tier_sorted + remainder
                judge_meta = {
                    "judge_used": jd["judged"],
                    "relevant_count": sum(1 for r in to_judge if r.get("tier") == "relevant"),
                    "borderline_count": sum(1 for r in to_judge if r.get("tier") == "borderline"),
                    "not_relevant_count": sum(1 for r in to_judge if r.get("tier") == "not_relevant"),
                    "unjudged_count": len(jd.get("unjudged", [])),
                    "judge_coverage": len(to_judge),
                }
                logger.info(
                    f"Judge: relevant={judge_meta['relevant_count']} "
                    f"borderline={judge_meta['borderline_count']} "
                    f"not_relevant={judge_meta['not_relevant_count']} "
                    f"unjudged={judge_meta['unjudged_count']}"
                )
            except Exception as e:
                logger.error(f"Judge failed, returning unfiltered results: {e}", exc_info=True)
                for r in final_results:
                    r["tier"] = "unjudged"
                    r["reason"] = ""
        else:
            # Judge disabled: mark all results as unjudged
            for r in final_results:
                r.setdefault("tier", "unjudged")
                r.setdefault("reason", "")

        # Prepare metadata
        metadata = {
            "query": query,
            "interpretation": rw_interpretation,
            "criteria": rw_criteria,
            "constraints": rw_constraints,
            "semantic_query": semantic_query,
            "expanded_query": expanded_query if use_mesh else query,
            "mesh_terms": expansion_result["matched_terms"] if expansion_result else [],
            "semantic_count": len(semantic_results),
            "lexical_count": len(lexical_results),
            "mesh_count": len(mesh_only_results),
            "total_results": len(final_results),
            "filters_applied": filters,
            **judge_meta,
        }

        logger.info(f"Hybrid search complete: {len(final_results)} results")

        return {
            "results": final_results,
            "metadata": metadata,
        }

    def _lexical_search(
        self,
        query: str,
        filters: dict[str, Any],
        mesh_terms: list[str] | None = None,
        mesh_concept_groups: list[set[str]] | None = None,
        mesh_id_to_name: dict[str, str] | None = None,
        top_k: int = 10000,
    ) -> list[dict[str, Any]]:
        """
        Perform lexical search using PostgreSQL full-text search.

        For single-concept queries: original OR logic — MeSH terms are OR'd in
        as additional match pathways alongside the original query tokens.

        For multi-concept queries: AND logic across concept groups — a dataset
        must contain tokens from EACH concept group in its text. This aligns
        with NCBI's behaviour where all query concepts must appear in the record.
        MeSH preferred names are used as the representative token per group.
        """
        # Convert query to a PostgreSQL websearch tsquery (handles phrases, AND, OR)
        # Falls back to plain to_tsquery if empty after stripping short tokens
        tsquery = func.websearch_to_tsquery("english", query)

        # Build a weighted tsvector over title (A), summary (B), overall_design (C)
        # setweight gives title matches a higher rank than summary matches
        tsvec = func.setweight(
            func.to_tsvector("english", func.coalesce(GSESeries.title, "")), "A"
        ).op("||")(
            func.setweight(
                func.to_tsvector("english", func.coalesce(GSESeries.summary, "")), "B"
            )
        ).op("||")(
            func.setweight(
                func.to_tsvector("english", func.coalesce(GSESeries.overall_design, "")), "C"
            )
        )

        # Build tsquery strategy:
        # 1. Original query as a whole phrase AND (plainto_tsquery) — most precise
        # 2. Per-word prefix tsquery AND'd together — catches stemming variants:
        #    "pancreatic cancer" query matches records saying "pancreas cancer"
        #    because to_tsquery('pancrea:*') matches both pancreas and pancreatic
        # 3. Each MeSH preferred name OR'd in as an additional match pathway
        # Result: (phrase OR prefix_word1 & prefix_word2 OR MeSH1 OR MeSH2 ...)
        original_tsquery = func.plainto_tsquery("english", query)

        # Build per-word prefix AND query (catches stemming variants like pancreas/pancreatic)
        # Known 2-letter biomedical abbreviations that are meaningful query terms
        KNOWN_SHORT_TERMS = {"ar", "il", "ck", "nk", "pd", "er", "pr"}
        query_words = [w.strip("\"'(),.") for w in query.split()
                       if len(w.strip("\"'(),.")) >= 3
                       or w.strip("\"'(),.").lower() in KNOWN_SHORT_TERMS]
        if len(query_words) > 1:
            # Use prefix matching: 'pancreatic' → 'pancrea:*' catches pancreas/pancreatic
            prefix_parts = " & ".join(f"{w[:6]}:*" for w in query_words)
            prefix_tsquery = func.to_tsquery("english", prefix_parts)
            combined_tsquery = original_tsquery.op("||")(prefix_tsquery)
        else:
            combined_tsquery = original_tsquery

        # Cancer-domain synonym expansion: if query contains a cancer term, also match
        # records using alternative oncology vocabulary (tumor, neoplasm, carcinoma, PDAC etc.)
        # that NCBI catches via PubMed MeSH linkage but we don't have sample-level metadata for.
        CANCER_SYNONYMS = {"cancer", "tumor", "tumour", "neoplas", "carcinoma", "malignancy", "adenocarcinoma"}
        query_lower = query.lower()
        has_cancer_term = any(syn in query_lower for syn in CANCER_SYNONYMS)
        has_organ_term = any(
            w for w in query_words
            if w.lower() not in CANCER_SYNONYMS and len(w) >= 4
        )
        if has_cancer_term and has_organ_term:
            organ_words = [w for w in query_words if w.lower() not in CANCER_SYNONYMS and len(w) >= 4]
            # Use up to 8 chars for organ prefix to reduce false matches (e.g. pancrea:* → pancreatic/pancreas only)
            organ_prefix = " & ".join(f"{w[:8]}:*" for w in organ_words)
            cancer_variants = "cancer:* | tumor:* | neoplas:* | carcinoma:* | adenocarcinoma:* | malign:*"
            expanded_parts = f"({organ_prefix}) & ({cancer_variants})"
            try:
                expanded_tsquery = func.to_tsquery("english", expanded_parts)
                combined_tsquery = combined_tsquery.op("||")(expanded_tsquery)
            except Exception:
                pass  # fallback: skip expansion if tsquery syntax fails

        # Hard-coded lexical aliases for terms that FTS tokenizes poorly.
        # "CAR-T" → PostgreSQL splits to "car" + "t" (both too short/generic).
        # Inject the full clinical phrase directly into the tsquery instead.
        # OR in each MeSH preferred name as a whole phrase.
        # This is critical for lay-term queries like "heart attack" where the original
        # words don't appear in clinical papers — the MeSH terms drive lexical recall.
        for mt in (mesh_terms or []):
            mt_cleaned = mt.strip("\"'(),.")
            if len(mt_cleaned) >= 3:
                combined_tsquery = combined_tsquery.op("||")(
                    func.plainto_tsquery("english", mt_cleaned)
                )
                # Add prefix variant only for long clinical words not already in the query
                # e.g. "Myocardial Infarction" → "myocard:*" catches myocardial/myocardium
                # Skip short anatomy words like "lung", "small" that over-match
                mt_words = mt_cleaned.split()
                query_words_lower = query.lower().split()
                if (len(mt_words) >= 2
                        and len(mt_words[0]) >= 8
                        and mt_words[0].lower() not in query_words_lower):
                    prefix = mt_words[0][:7].lower()
                    try:
                        combined_tsquery = combined_tsquery.op("||")(
                            func.to_tsquery("english", f"{prefix}:*")
                        )
                    except Exception:
                        pass

        ts_rank = func.ts_rank(tsvec, combined_tsquery)
        ts_match = tsvec.op("@@")(combined_tsquery)

        # Multi-concept AND refinement: when multiple distinct concept groups are
        # detected (e.g. "breast cancer" + "organ transplant"), require the dataset
        # text to contain at least one token from EACH group. This mirrors NCBI's
        # AND behaviour and prevents single-concept datasets from flooding results.
        # Each group is represented by its MeSH preferred names OR'd within the group,
        # then all groups are AND'd together as an additional filter condition.
        if mesh_concept_groups and len(mesh_concept_groups) > 1 and mesh_id_to_name:
            group_conditions = []
            for group_ids in mesh_concept_groups:
                group_names = [mesh_id_to_name[mid] for mid in group_ids if mid in mesh_id_to_name]
                if not group_names:
                    continue
                # Build OR tsquery for all names in this concept group
                group_tsquery = None
                for name in group_names:
                    name_cleaned = name.strip("\"'(),.")
                    if len(name_cleaned) < 3:
                        continue
                    tq = func.plainto_tsquery("english", name_cleaned)
                    group_tsquery = tq if group_tsquery is None else group_tsquery.op("||")(tq)
                if group_tsquery is not None:
                    group_conditions.append(tsvec.op("@@")(group_tsquery))

            if len(group_conditions) > 1:
                # AND across all concept groups — dataset must match all groups
                ts_match = and_(ts_match, *group_conditions)

        filter_conditions = self._build_filter_conditions(filters)
        base_filter = and_(ts_match, *filter_conditions) if filter_conditions else ts_match

        results = (
            self.db.query(GSESeries.accession, ts_rank.label("rank"))
            .filter(base_filter)
            .order_by(ts_rank.desc())
            .limit(top_k)
            .all()
        )

        return [
            {"accession": accession, "score": float(rank)}
            for accession, rank in results
        ]

    def _build_filter_conditions(self, filters: dict[str, Any]) -> list[Any]:
        """
        Build SQLAlchemy filter conditions from filter dictionary.

        Args:
            filters: Filter parameters

        Returns:
            List of SQLAlchemy conditions
        """
        conditions = []

        # Organism filter
        if organisms := filters.get("organisms"):
            # Match any of the specified organisms
            organism_conditions = []
            for org in organisms:
                organism_conditions.append(
                    func.cast(GSESeries.organisms, String).like(f"%{org}%")
                )
            if organism_conditions:
                conditions.append(or_(*organism_conditions))

        # Technology type filter
        if tech_type := filters.get("tech_type"):
            conditions.append(GSESeries.tech_type == tech_type)

        # Date range filter
        if date_range := filters.get("date_range"):
            from datetime import date as _date, datetime as _datetime
            def _to_date(v):
                if isinstance(v, _date):
                    return v
                if isinstance(v, _datetime):
                    return v.date()
                try:
                    return _date.fromisoformat(str(v)[:10])
                except (ValueError, TypeError):
                    return None
            start_date = _to_date(date_range.get("start"))
            end_date = _to_date(date_range.get("end"))
            if start_date:
                conditions.append(GSESeries.submission_date >= start_date)
            if end_date:
                conditions.append(GSESeries.submission_date <= end_date)

        # Minimum sample count filter
        if min_samples := filters.get("min_samples"):
            conditions.append(GSESeries.sample_count >= min_samples)

        return conditions

    def _mesh_only_search(
        self,
        matched_mesh_ids: list[str],
        filters: dict[str, Any],
        mesh_concept_groups: list[set[str]] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Retrieve datasets directly tagged with matched MeSH IDs.

        When mesh_concept_groups is provided, intersection logic is applied across
        concept groups that have meaningful dataset coverage (> 10 tagged datasets).
        Groups with ≤ 10 datasets are skipped — they represent either zero-coverage
        MeSH terms or bad expansions from stopword bigrams (e.g. "tumor and" → wrong
        MeSH match) that would collapse the intersection to zero.

        If fewer than 2 groups survive the coverage filter, falls back to union retrieval.
        For single-concept queries the union logic always applies.
        """
        # Single-concept query: union retrieval — return all datasets matching any MeSH ID.
        if not mesh_concept_groups or len(mesh_concept_groups) <= 1:
            rows = (
                self.db.query(GSEMesh.accession, func.count(GSEMesh.mesh_id).label("match_count"))
                .filter(GSEMesh.mesh_id.in_(matched_mesh_ids))
                .group_by(GSEMesh.accession)
                .order_by(func.count(GSEMesh.mesh_id).desc())
                .all()
            )
            return [{"accession": acc, "score": float(cnt)} for acc, cnt in rows]

        # Multi-concept query: intersection across concept groups, but only for groups
        # with meaningful dataset coverage (> MIN_GROUP_COVERAGE).
        #
        # Groups with ≤ MIN_GROUP_COVERAGE datasets are skipped before intersecting.
        # This handles two failure modes:
        #   1. Zero-coverage groups: a MeSH term exists but no datasets are tagged with it
        #      (e.g. "DNA Methylation" D019175 has 0 tagged datasets in our DB).
        #   2. Bad expansions from stopword bigrams: tokens like "tumor and", "normal in",
        #      "ar signaling" partially match unrelated MeSH terms with 0–5 dataset tags.
        #      These spurious groups would collapse the intersection to zero or near-zero,
        #      discarding all valid results from the well-matched groups.
        # If fewer than 2 groups survive the coverage filter, fall back to union retrieval.
        MIN_GROUP_COVERAGE = 10

        # Count tagged datasets per group and filter out low-coverage groups
        qualified_groups: list[set[str]] = []
        for group in mesh_concept_groups:
            cnt = (
                self.db.query(func.count(GSEMesh.accession.distinct()))
                .filter(GSEMesh.mesh_id.in_(group))
                .scalar()
            ) or 0
            if cnt > MIN_GROUP_COVERAGE:
                qualified_groups.append(group)

        # Fewer than 2 qualified groups → AND would be meaningless; fall back to union
        if len(qualified_groups) <= 1:
            rows = (
                self.db.query(GSEMesh.accession, func.count(GSEMesh.mesh_id).label("match_count"))
                .filter(GSEMesh.mesh_id.in_(matched_mesh_ids))
                .group_by(GSEMesh.accession)
                .order_by(func.count(GSEMesh.mesh_id).desc())
                .all()
            )
            return [{"accession": acc, "score": float(cnt)} for acc, cnt in rows]

        # Intersect progressively across qualified groups (smallest first)
        groups_sorted = sorted(qualified_groups, key=len)

        candidate_rows = (
            self.db.query(GSEMesh.accession)
            .filter(GSEMesh.mesh_id.in_(groups_sorted[0]))
            .distinct()
            .all()
        )
        candidate_accessions = {row.accession for row in candidate_rows}

        for group in groups_sorted[1:]:
            if not candidate_accessions:
                break
            group_rows = (
                self.db.query(GSEMesh.accession)
                .filter(
                    GSEMesh.accession.in_(candidate_accessions),
                    GSEMesh.mesh_id.in_(group),
                )
                .distinct()
                .all()
            )
            candidate_accessions = {row.accession for row in group_rows}

        if not candidate_accessions:
            return []

        # Score by total matched MeSH IDs across all groups within the intersection set
        rows = (
            self.db.query(GSEMesh.accession, func.count(GSEMesh.mesh_id).label("match_count"))
            .filter(
                GSEMesh.accession.in_(candidate_accessions),
                GSEMesh.mesh_id.in_(matched_mesh_ids),
            )
            .group_by(GSEMesh.accession)
            .order_by(func.count(GSEMesh.mesh_id).desc())
            .all()
        )
        return [{"accession": acc, "score": float(cnt)} for acc, cnt in rows]

    def _reciprocal_rank_fusion(
        self,
        semantic_results: list[dict[str, Any]],
        lexical_results: list[dict[str, Any]],
        matched_mesh_ids: list[str],
        mesh_only_results: list[dict[str, Any]] | None = None,
        k: int | None = None,
    ) -> list[str]:
        """
        Combine results using Reciprocal Rank Fusion (RRF).

        RRF score = sum(1 / (k + rank)) across all result lists

        Args:
            semantic_results: Results from semantic search
            lexical_results: Results from lexical search
            matched_mesh_ids: MeSH IDs matched in query expansion
            mesh_only_results: Results from direct MeSH tag lookup
            k: RRF constant (default: from settings)

        Returns:
            List of accessions ranked by RRF score
        """
        if k is None:
            k = settings.rrf_k

        scores: dict[str, float] = {}

        # Weighted RRF weights (tuned Sep 2026 vs Azure OpenAI embeddings):
        # - Semantic 2.0: preserves precision for concept/acronym queries
        # - Lexical 1.5: boosted from 1.0 to improve signaling pathway queries
        #   (NFkB, TGFb, AR signaling) where keyword matching outperforms semantic
        # - MeSH 1.5: boosted from 1.0 to lift MeSH-tagged disease/organism datasets
        #   that regressed vs PubMedBERT (Mycobacterium tuberculosis, HBV-related HCC)
        SEMANTIC_WEIGHT = 2.0
        LEXICAL_WEIGHT = 1.5
        MESH_WEIGHT = 1.5

        # Add semantic results
        for rank, result in enumerate(semantic_results, start=1):
            accession = result["accession"]
            rrf_score = SEMANTIC_WEIGHT / (k + rank)
            scores[accession] = scores.get(accession, 0.0) + rrf_score

        # Add lexical results
        for rank, result in enumerate(lexical_results, start=1):
            accession = result["accession"]
            rrf_score = LEXICAL_WEIGHT / (k + rank)
            scores[accession] = scores.get(accession, 0.0) + rrf_score

        # Add MeSH-only results (direct tag lookup)
        for rank, result in enumerate(mesh_only_results or [], start=1):
            accession = result["accession"]
            rrf_score = MESH_WEIGHT / (k + rank)
            scores[accession] = scores.get(accession, 0.0) + rrf_score

        # Boost scores for datasets with matching MeSH terms
        if matched_mesh_ids:
            mesh_boost = self._get_mesh_boost_scores(list(scores.keys()), matched_mesh_ids)
            for accession, boost in mesh_boost.items():
                scores[accession] = scores.get(accession, 0.0) + boost

        # Sort by score
        ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)
        return [accession for accession, score in ranked]

    def _get_mesh_boost_scores(
        self,
        accessions: list[str],
        matched_mesh_ids: list[str],
    ) -> dict[str, float]:
        """
        Calculate MeSH-based boost scores for accessions.

        Args:
            accessions: List of GSE accessions
            matched_mesh_ids: MeSH IDs from query expansion

        Returns:
            Dictionary of accession -> boost_score
        """
        if not matched_mesh_ids or not accessions:
            return {}

        # Query GSEMesh associations
        associations = (
            self.db.query(GSEMesh.accession, func.count(GSEMesh.mesh_id))
            .filter(
                GSEMesh.accession.in_(accessions),
                GSEMesh.mesh_id.in_(matched_mesh_ids),
            )
            .group_by(GSEMesh.accession)
            .all()
        )

        # Calculate boost (0.1 per matching MeSH term, max 0.5)
        boost_scores = {}
        for accession, count in associations:
            boost_scores[accession] = min(0.5, count * 0.1)

        return boost_scores

    def _fetch_and_filter_results(
        self,
        ranked_accessions: list[str],
        filters: dict[str, Any],
        matched_mesh_ids: list[str],
    ) -> list[dict[str, Any]]:
        """
        Fetch full metadata for ranked results and apply filters.

        Args:
            ranked_accessions: List of accessions in rank order
            filters: Structured filters
            matched_mesh_ids: MeSH IDs for highlighting

        Returns:
            List of result dictionaries with full metadata
        """
        if not ranked_accessions:
            return []

        # Fetch GSE records in one query
        gse_records = (
            self.db.query(GSESeries)
            .filter(GSESeries.accession.in_(ranked_accessions))
            .all()
        )
        gse_lookup = {gse.accession: gse for gse in gse_records}

        # Fetch all MeSH associations for all accessions in one batched query
        # instead of one query per result (avoids N+1)
        mesh_by_accession: dict[str, list[dict]] = {}
        if matched_mesh_ids:
            all_mesh_assocs = (
                self.db.query(GSEMesh, MeshTerm)
                .join(MeshTerm, GSEMesh.mesh_id == MeshTerm.mesh_id)
                .filter(
                    GSEMesh.accession.in_(ranked_accessions),
                    GSEMesh.mesh_id.in_(matched_mesh_ids),
                )
                .all()
            )
            for assoc, term in all_mesh_assocs:
                mesh_by_accession.setdefault(assoc.accession, []).append({
                    "mesh_id": assoc.mesh_id,
                    "preferred_name": term.preferred_name,
                    "confidence": assoc.confidence,
                })

        # Apply filters and format results
        results = []
        for accession in ranked_accessions:
            if accession not in gse_lookup:
                continue

            gse = gse_lookup[accession]

            if not self._passes_filters(gse, filters):
                continue

            result = {
                **gse.to_dict(),
                "matched_mesh_terms": mesh_by_accession.get(accession, []),
                "geo_url": f"https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc={accession}",
            }
            results.append(result)

        return results

    def _passes_filters(self, gse: GSESeries, filters: dict[str, Any]) -> bool:
        """
        Check if a GSE record passes all filters.

        Args:
            gse: GSE series object
            filters: Filter dictionary

        Returns:
            True if passes all filters
        """
        # Organism filter
        if organisms := filters.get("organisms"):
            if not gse.organisms:
                return False
            if not any(org in gse.organisms for org in organisms):
                return False

        # Tech type filter
        if tech_type := filters.get("tech_type"):
            if gse.tech_type != tech_type:
                return False

        # Date range filter
        if date_range := filters.get("date_range"):
            if not gse.submission_date:
                return False
            from datetime import date as _date, datetime as _datetime
            def _to_date(v):
                if v is None:
                    return None
                if isinstance(v, _date):
                    return v
                if isinstance(v, _datetime):
                    return v.date()
                try:
                    return _date.fromisoformat(str(v)[:10])
                except (ValueError, TypeError):
                    return None
            gse_date = _to_date(gse.submission_date)
            start_date = _to_date(date_range.get("start"))
            end_date = _to_date(date_range.get("end"))
            if gse_date is None:
                return False
            if start_date and gse_date < start_date:
                return False
            if end_date and gse_date > end_date:
                return False

        # Sample count filter
        if min_samples := filters.get("min_samples"):
            if not gse.sample_count or gse.sample_count < min_samples:
                return False

        return True


def search_geo(
    query: str,
    filters: dict[str, Any] | None = None,
    db: Session | None = None,
) -> dict[str, Any]:
    """
    Convenience function for performing GEO search.

    Args:
        query: Search query
        filters: Optional filters
        db: Optional database session

    Returns:
        Search results dictionary
    """
    if db is None:
        db = SessionLocal()
        close_db = True
    else:
        close_db = False

    try:
        engine = HybridSearchEngine(db)
        return engine.search(query=query, filters=filters)
    finally:
        if close_db:
            db.close()
