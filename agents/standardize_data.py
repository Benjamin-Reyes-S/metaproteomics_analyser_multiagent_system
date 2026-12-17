"""LLM decisions of the standardization stage (graph/standardization.py).

Three decisions, each one structured-output call (method="json_schema",
same reliability rules as the other agents, see PIPELINE.md):

- classify_files: FileRoles from bounded file profiles (MCP inspection tools)
- map_columns:    ColumnMapping from the SDRF skeleton's metadata columns and
                  the allowed template columns (MCP list_template_columns)
- choose_terms:   TermChoices for one column from OLS candidates (MCP
                  searchClasses); the graph rejects any accession that was not
                  among the candidates

The LLM never touches files and never calls tools: deterministic nodes run
the MCP tools and pass their (bounded) results in, then check the answer.
Every function returns (result | None, error | None); None means the caller
falls back or fails the stage. Unlike the downstream agents there is no
"structural fallback" here: without these decisions there is no contract.
"""

from __future__ import annotations

import json
import os

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI

from schemas.schema_standardization import ColumnMapping, FileRoles, SearchQueries, TermChoices

DEFAULT_MODEL_NAME = "vllm/Qwen/Qwen3.6-35B-A3B"
DEFAULT_API_BASE_URL = "https://llm.bi.denbi.de/v1"


def _model(schema):
    api_token = os.getenv("DENBI_TOKEN")
    if not api_token:
        raise RuntimeError("DENBI_TOKEN is not set")
    return ChatOpenAI(
        model=os.getenv("DENBI_MODEL", DEFAULT_MODEL_NAME),
        base_url=os.getenv("DENBI_API_BASE", DEFAULT_API_BASE_URL),
        api_key=api_token,
        temperature=0,
    ).with_structured_output(schema, method="json_schema")


def _invoke(schema, system: str, payload: dict, feedback: list[str] | None):
    message = json.dumps(payload, separators=(",", ":"), default=str)
    if feedback:
        message += (
            "\n\nYour previous answer was rejected by the deterministic checks. "
            "Fix exactly these problems:\n- " + "\n- ".join(feedback)
        )
    try:
        result = _model(schema).invoke([SystemMessage(content=system), HumanMessage(content=message)])
    except Exception as exc:  # noqa: BLE001 - reported to the caller
        return None, f"{type(exc).__name__}: {exc}"
    if result is None:
        return None, "the model returned no structured output"
    return result, None


CLASSIFY_PROMPT = """
You prepare messy metaproteomics input files for standardization. You get a
bounded profile of every file (size, separator, header excerpt, first rows,
first column, and structural hints computed by code). Decide for EACH file:

- role: abundance_matrix (features x samples with numeric per-sample
  intensities), sample_metadata (one record per sample: IDs, conditions,
  covariates), feature_annotation (per-protein/peptide taxonomy or function),
  or other.
- orientation (sample_metadata only): samples_as_rows or samples_as_columns
  (variables stored as rows, one column per sample: few rows, very many columns,
  and the first column lists variable names such as an ID label or "condition").
- sample_id_column (sample_metadata only): the column that will hold the sample
  IDs once the file has one row per sample. For samples_as_columns files this is
  the variable name in the first column whose row contains the IDs, or the first
  header cell when the header itself carries the IDs.
- first_sample_column / feature_id_column (abundance_matrix only): exact header
  names. Use structural_hints.first_all_numeric_column as evidence, but check
  that it is really the first SAMPLE column and not a numeric ID column.

Choose sample_id_normalization only from evidence in the profiles. Exactly one
file must be the abundance_matrix. Copy every name exactly. Put anything you
cannot decide into open_questions instead of guessing.
""".strip()


MAP_PROMPT = """
You map sample metadata onto the SDRF-Proteomics standard for a metaproteomics
dataset. You get: the metadata columns of an SDRF skeleton with their most
frequent values, the allowed sample-layer templates, and the columns each
template allows (name, requirement, ontologies).

1. sample_template: pick the one sample-layer template that fits the evidence
   in the values (e.g. human-gut only if the data are clearly human gut samples;
   otherwise the generic metaproteomics template).
2. mappings: for EVERY raw metadata column give one target_column. Use a
   template column only if the raw column holds exactly that kind of
   information; otherwise keep it as comment[<raw name in lower case>].
   Never map two raw columns to the same template column. When several raw
   columns describe the same concept at different granularity (e.g. a coarse
   case/control flag and a specific diagnosis), map the MOST SPECIFIC one to
   the template column and keep the coarser one as a comment[...] column.
   Template columns that expect ontology terms (non-empty ontologies) should
   receive raw columns whose values name such entities (diagnoses, tissues,
   species), not group labels.
3. factor_columns: the single target column carrying the experimental factor
   that samples are compared by (e.g. disease status). Only columns you mapped.

Do not invent values or columns that are not in the data. Put doubts into
open_questions.
""".strip()


TERMS_PROMPT = """
You assign ontology terms to the distinct raw values of ONE SDRF column. For
each raw value you get OLS search candidates (label, accession, ontology).
Pick the candidate that denotes exactly the same entity, copying its accession
and label exactly. Never invent or edit an accession; if no candidate fits,
leave accession null. For a disease-status column use reserved_word "normal"
for healthy/control values. Use reserved_word "not available" for values that
are placeholders (e.g. "NA", "-", empty) or do not identify a term.
Return exactly one choice per raw value.
""".strip()


def classify_files(profiles: dict, feedback: list[str] | None = None):
    return _invoke(FileRoles, CLASSIFY_PROMPT, {"file_profiles": profiles}, feedback)


def map_columns(metadata_columns: dict, sample_templates: list[dict], template_columns: dict,
                feedback: list[str] | None = None):
    payload = {
        "metadata_columns": metadata_columns,
        "allowed_sample_templates": sample_templates,
        "template_columns": template_columns,
    }
    return _invoke(ColumnMapping, MAP_PROMPT, payload, feedback)


EXPAND_PROMPT = """
You prepare ontology searches for the distinct raw values of ONE SDRF column.
For each raw value give up to 3 full-text search terms that an ontology
lookup (OLS) would match: expand abbreviations to the full entity name only
when the column context makes the meaning unambiguous (e.g. in an
inflammatory-bowel-disease cohort "CD" -> "Crohn disease", "UC" ->
"ulcerative colitis"), and include the raw value itself if it is already a
full name. Give no search terms for placeholders and for healthy/control
values. Return exactly one entry per raw value.
""".strip()


def expand_values(column: str, ontologies: list[str], raw_values: list[str], context: dict):
    payload = {"column": column, "ontologies": ontologies, "raw_values": raw_values, "dataset_context": context}
    return _invoke(SearchQueries, EXPAND_PROMPT, payload, None)


def choose_terms(column: str, ontologies: list[str], candidates: dict, feedback: list[str] | None = None):
    payload = {"column": column, "ontologies": ontologies, "candidates_per_value": candidates}
    return _invoke(TermChoices, TERMS_PROMPT, payload, feedback)
