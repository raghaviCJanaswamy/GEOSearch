from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
import urllib.request
from typing import Any

_NCBI_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
_DB = "gds"

_NOISE = re.compile(
    r"\b(rna.?seq|scrna|single.cell|microarray|chip.?seq|atac|bulk|spatial|"
    r"proteom|methylat|transcriptom|gene expression|biopsy|resection|"
    r"profiling|sequencing|muscle|liver|skin|blood|brain|kidney|"
    r"cerebellar|transcriptome|dorsal root ganglia|histiocyte|autoantibody)\b",
    re.IGNORECASE,
)


def _simplify_query(query: str) -> str:
    simplified = _NOISE.sub("", query)
    simplified = re.sub(r"\s{2,}", " ", simplified).strip()
    return simplified or query


def _get(url: str, retries: int = 3) -> bytes:
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                return r.read()
        except Exception:
            if attempt == retries - 1:
                raise
            time.sleep(2 ** attempt)


def _api_key() -> str | None:
    return os.environ.get("NCBI_API_KEY") or None


def _delay() -> float:
    return 0.11 if _api_key() else 0.34


def search_ncbi(query: str, top_k: int = 50) -> list[dict[str, Any]]:
    """
    Search NCBI GEO DataSets and return results normalised to GEOSearch schema.
    Returns only GSE series records (skips GDS, GPL, GSM).
    """
    ncbi_query = _simplify_query(query)
    key = _api_key()
    params: dict[str, Any] = {
        "db": _DB,
        "term": ncbi_query,
        "retmax": top_k,
        "retmode": "json",
        "usehistory": "n",
    }
    if key:
        params["api_key"] = key

    url = f"{_NCBI_BASE}/esearch.fcgi?{urllib.parse.urlencode(params)}"
    uids = json.loads(_get(url)).get("esearchresult", {}).get("idlist", [])
    if not uids and ncbi_query != query:
        params["term"] = query
        url = f"{_NCBI_BASE}/esearch.fcgi?{urllib.parse.urlencode(params)}"
        time.sleep(_delay())
        uids = json.loads(_get(url)).get("esearchresult", {}).get("idlist", [])
    if not uids:
        return []

    time.sleep(_delay())

    sum_params: dict[str, Any] = {
        "db": _DB,
        "id": ",".join(uids),
        "retmode": "json",
    }
    if key:
        sum_params["api_key"] = key

    sum_url = f"{_NCBI_BASE}/esummary.fcgi?{urllib.parse.urlencode(sum_params)}"
    result_map = json.loads(_get(sum_url)).get("result", {})

    results = []
    for i, uid in enumerate(uids):
        rec = result_map.get(uid)
        if not rec or not isinstance(rec, dict):
            continue
        acc = rec.get("accession", "")
        if not acc.startswith("GSE"):
            continue
        results.append({
            "accession": acc,
            "title": rec.get("title", ""),
            "summary": rec.get("summary", ""),
            "organisms": [rec.get("taxon", "")],
            "tech_type": rec.get("gdstype", ""),
            "sample_count": rec.get("n_samples"),
            "submission_date": (rec.get("pdat") or "")[:10],
            "geo_url": f"https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc={acc}",
            "score": 1.0 / (i + 1),
            "rank": i + 1,
            "tier": "unjudged",
            "reason": "",
            "matched_mesh_terms": [],
            "source": "ncbi_live",
        })

    return results
