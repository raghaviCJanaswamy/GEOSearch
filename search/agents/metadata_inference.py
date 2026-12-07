from __future__ import annotations

import logging
from typing import Any

from search.llm import LLMError, call_json

logger = logging.getLogger(__name__)

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["enriched_summary"],
    "properties": {
        "enriched_summary": {
            "type": "string",
            "description": (
                "150-250 word scientific description of the dataset covering: "
                "what biological question it addresses, what samples/tissue/cell types "
                "were profiled, what assay/technology was used, the experimental design "
                "(conditions, comparisons, time points), and any key findings stated in "
                "the original summary. Use precise scientific vocabulary."
            ),
        },
    },
}

_PROMPT = """\
You are a bioinformatics curator enriching a GEO dataset description.

The following GEO dataset has a thin or incomplete description. Write a \
150-250 word scientific summary that would help researchers find this dataset \
when searching for relevant data.

Cover these aspects (use only what the record provides — do not invent):
- Biological question or disease/phenotype studied
- Sample types: tissue, cell type, organism, developmental stage
- Experimental assay / technology (e.g. RNA-seq, microarray, ChIP-seq, scRNA-seq)
- Experimental design: conditions compared, number of samples, time points, treatments
- Key biological findings or purpose (if stated)

Write as a single dense paragraph. Use precise scientific terms. Do not start \
with "This dataset" or "This study". Do not add information not present in the \
input fields.

## Record

Accession: {accession}
Title: {title}
Organism(s): {organisms}
Technology: {tech_type}
Sample count: {sample_count}
Original summary: {summary}
Experimental design: {overall_design}
"""


def _build_prompt(record: dict[str, Any]) -> str:
    orgs = record.get("organisms") or []
    if isinstance(orgs, list):
        orgs = "; ".join(str(o) for o in orgs if o)
    return _PROMPT.format(
        accession=record.get("accession", ""),
        title=record.get("title", ""),
        organisms=orgs or record.get("organism_text", "") or "unknown",
        tech_type=record.get("tech_type", "") or "unknown",
        sample_count=record.get("sample_count") or "unknown",
        summary=(record.get("summary") or "").strip() or "(none)",
        overall_design=(record.get("overall_design") or "").strip() or "(none)",
    )


def infer_enriched_summary(
    record: dict[str, Any],
    effort: str = "none",
    timeout: float = 30.0,
) -> str | None:
    prompt = _build_prompt(record)
    try:
        obj, _ = call_json(
            prompt,
            SCHEMA,
            "metadata_inference",
            effort=effort,
            max_output_tokens=512,
            timeout=timeout,
        )
        text = (obj.get("enriched_summary") or "").strip()
        return text if len(text) > 50 else None
    except (LLMError, ValueError) as exc:
        logger.warning("metadata_inference failed for %s: %s", record.get("accession"), exc)
        return None


def build_embed_text(record: dict[str, Any], enriched_summary: str) -> str:
    parts = [record.get("title", "")]
    orgs = record.get("organisms") or []
    if isinstance(orgs, list):
        orgs = "; ".join(str(o) for o in orgs if o)
    if orgs:
        parts.append(orgs)
    if record.get("tech_type"):
        parts.append(record["tech_type"])
    parts.append(enriched_summary)
    return " | ".join(p for p in parts if p)
