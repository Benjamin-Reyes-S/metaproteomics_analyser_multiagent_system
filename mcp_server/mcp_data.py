"""
SDRF data-standardization and annotation tools (FastMCP).

Adapted from SDRFparsing/containerized-mcp/server.py (derived from
bigbio/sdrf-skills, MIT licence), trimmed for this pipeline:

- Data standardization: standardize_separator, transpose_data_file
  (same signatures as the previous mcp_server/mcp_data.py; used by
  agents/inspect_data.py).
- Bounded, read-only file inspection: probe_file, preview_table,
  header_columns, first_column, read_table_data, safe_grep, ...
- SDRF building / checking: preview_csv, convert_abundance_to_sdrf,
  annotate_samples, validate_sdrf (structural only).
- OLS ontology lookup: searchClasses, search, getChildren. These need
  internet access (EBI OLS4): call them from the multiagent-system
  container or the host, never from the network-isolated sandbox.

Removed from the original: PRIDE/MassIVE/EuropePMC/Unpaywall constants,
execute_python_code (ran LLM code in-process, outside the sandbox),
create_file/delete_file/edit_file_lines, get_docker_fs_info and the HTTP
/health route.

All file tools are confined to DATA_DIR (env var; defaults to this repo's
input/ directory). The functions are plain Python and can be imported
directly; running this module starts the MCP server (stdio by default,
MCP_TRANSPORT=http for streamable HTTP).
"""

import csv
import io
import json
import os
import re
import shutil
import sys
import threading
import urllib.parse
from pathlib import Path
from typing import Any

import pandas as pd

from fastmcp import FastMCP
import httpx

mcp = FastMCP(
    "metaproteomics-sdrf",
    instructions=(
        "Tools for turning metaproteomics input files into SDRF: delimiter/"
        "orientation standardization, bounded file inspection, abundance-matrix "
        "-> SDRF skeleton, annotation, structural validation, and OLS ontology "
        "search. Never invent ontology accessions: cite only what search returns."
    ),
)

# =============================================================================
# Safe I/O tools for bounded file access
# =============================================================================
csv.field_size_limit(sys.maxsize)

# Hard cap on serialized tool result size (~750 tokens)
MAX_OUT_CHARS = int(os.environ.get("SAFE_MAX_OUT_CHARS", "3000"))
SAMPLE_BYTES = 4 * 1024 * 1024          # probe reads at most 4 MB
SCAN_BUDGET = int(os.environ.get("SAFE_SCAN_MB", "512")) * 1024 * 1024
MAX_LINE_READ = 8 * 1024 * 1024         # never buffer more than 8 MB per line
RAW_OK_CHARS = 6000                     # above this a raw command is "dangerous"


def _clip(value: str | int, n: int) -> str:
    """Clip a value to n chars, reporting how much was suppressed."""
    s = str(value)
    return s if len(s) <= n else f"{s[:n]}...(+{len(s) - n} chars)"


def _bounded(obj: dict) -> dict:
    """Hard cap on the serialized size of any tool result."""
    text = json.dumps(obj, ensure_ascii=False)
    if len(text) <= MAX_OUT_CHARS:
        return obj
    return {
        "truncated_by_server": True,
        "original_chars": len(text),
        "text": text[:MAX_OUT_CHARS],
        "hint": "Result exceeded the output cap. Request fewer rows/columns.",
    }


def _guess_sep(line: str) -> str:
    return max([",", ";", "\t", "|"], key=line.count)


def _read_lines(path: Path, n: int):
    """First n lines, each read with a byte limit (no unbounded buffering)."""
    out = []
    with open(path, "rb") as f:
        for _ in range(n):
            raw = f.readline(MAX_LINE_READ)
            if not raw:
                break
            out.append(raw.decode("utf-8", "replace").rstrip("\r\n"))
    return out


def _resolve_safe(path: str) -> Path:
    """Resolve a path and keep it inside DATA_DIR."""
    root = DATA_DIR.resolve()
    raw = Path(path)
    candidate = (raw if raw.is_absolute() else root / raw).resolve()
    if candidate != root and root not in candidate.parents:
        raise ValueError("path is outside DATA_DIR")
    if not candidate.is_file():
        raise FileNotFoundError(path)
    return candidate

OLS_BASE = "https://www.ebi.ac.uk/ols4/api"

_USER_AGENT = "metaproteomics-analyser-sdrf-mcp/0.1"
_DEFAULT_TIMEOUT = 30.0

# Working directory for all local file tools (confined to this tree).
# Defaults to <repo>/input so the tools work on the host and in the
# multiagent-system container (repo bind-mounted at the same path).
DATA_DIR = Path(os.environ.get(
    "DATA_DIR", Path(__file__).resolve().parent.parent / "input"))

# -----------------------------------------------------------------------------
# Shared HTTP client (process-wide singleton) — enables TCP/TLS connection reuse
# across tool calls within a single MCP session.
# -----------------------------------------------------------------------------
_client: httpx.Client | None = None
_client_lock = threading.Lock()


def _get_client() -> httpx.Client:
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = httpx.Client(
                    timeout=_DEFAULT_TIMEOUT,
                    follow_redirects=True,
                    headers={
                        "User-Agent": _USER_AGENT,
                        "Accept": "application/json",
                    },
                )
    return _client


# -----------------------------------------------------------------------------
# Process-local JSON cache keyed by url + params. Bounded FIFO to avoid leak.
# -----------------------------------------------------------------------------
_json_cache: dict[str, Any] = {}
_CACHE_MAX = 512


def _cached_get_json(
    url: str,
    params: dict | None = None,
    timeout: float | None = None,
    not_found_ok: bool = False,
) -> dict | None:
    """GET → JSON with process-local caching. Returns None on non-200 or network error.

    `not_found_ok=True` maps a 404 to `[]` instead of None, so callers can tell
    "nothing there" apart from "request failed". MassIVE's PROXI search 404s when
    you page past the last page; without this the two are indistinguishable and a
    transient failure looks like the end of the result set.
    """
    key = url + "|" + repr(sorted((params or {}).items()))
    hit = _json_cache.get(key)
    if hit is not None:
        return hit
    try:
        resp = _get_client().get(
            url, params=params, timeout=timeout or _DEFAULT_TIMEOUT
        )
        if resp.status_code != 200:
            return [] if (not_found_ok and resp.status_code == 404) else None
        try:
            data = resp.json()
        except UnicodeDecodeError:
            # httpx .json() decodes the raw bytes as UTF-8. MassIVE serves
            # `application/json;charset=ISO-8859-1`, so any record carrying an
            # accented character (author names, European affiliations) blows up
            # and would silently drop a whole page. .text honours the declared
            # charset — decode through it instead.
            data = json.loads(resp.text)
    except Exception:
        return None
    if len(_json_cache) >= _CACHE_MAX:
        _json_cache.pop(next(iter(_json_cache)))
    _json_cache[key] = data
    return data


# --- 4.3 Search OLS for ontology terms (single ontology) ---
def _ols_doc_to_result(d: dict) -> dict:
    """Minimal OLS hit representation: only the fields needed to cite a term in SDRF."""
    return {
        "label": d.get("label"),
        "accession": d.get("obo_id"),
        "ontology": d.get("ontology_prefix") or d.get("ontology_name"),
    }


def _search_ontology_classes(
    query: str, ontology_id: str, page_size: int = 10, exact: bool = False
) -> dict:
    """Shared impl for OLS search filtered by ontology."""
    params: dict[str, Any] = {
        "q": query,
        "ontology": ontology_id.lower().strip(),
        "rows": min(page_size, 50),
    }
    if exact:
        params["exact"] = "true"
    data = _cached_get_json(f"{OLS_BASE}/search", params=params)
    if not data:
        return {"query": query, "ontology_id": ontology_id, "numFound": 0, "results": []}
    docs = data.get("response", {}).get("docs", [])
    num_found = data.get("response", {}).get("numFound", 0)
    return {
        "query": query,
        "ontology_id": ontology_id,
        "numFound": num_found,
        "results": [_ols_doc_to_result(d) for d in docs],
    }


def _search_all_ontologies(query: str, page_size: int, exact: bool) -> dict:
    """Shared impl for OLS cross-ontology search (no ontology filter)."""
    params: dict[str, Any] = {"q": query, "rows": min(page_size, 50)}
    if exact:
        params["exact"] = "true"
    data = _cached_get_json(f"{OLS_BASE}/search", params=params)
    if not data:
        return {"query": query, "numFound": 0, "results": []}
    docs = data.get("response", {}).get("docs", [])
    num_found = data.get("response", {}).get("numFound", 0)
    return {
        "query": query,
        "numFound": num_found,
        "results": [_ols_doc_to_result(d) for d in docs],
    }


def _smart_search(searcher, page_size: int) -> dict:
    """Exact-first search that refuses to present a non-exact / one-of-many hit
    as if it were THE answer (issue #35 C4).

    Previously smart mode probed exact with ``page_size=1`` and collapsed
    ``numFound`` to 1, so ``HeLa`` → ``HeLa-MAGI-CCR5`` (a synonym-matched
    *different* entity) came back looking authoritative. Here we probe exact
    **wide**: if more than one *distinct accession* matches the query exactly
    (label or synonym), we return them all with ``ambiguous: true`` so the
    caller must disambiguate rather than trust a single hit. Only a single
    distinct exact match is returned as confident; otherwise we fall back to
    fuzzy (flagged ``fallback: "fuzzy"``).

    ``searcher(page_size, exact) -> dict`` runs one OLS query and returns a dict
    carrying ``results`` (each ``{label, accession, ontology}``).
    """
    probe = min(max(page_size, 10), 50)
    hit = searcher(probe, True)
    results = hit.get("results", [])
    distinct = {r.get("accession") for r in results if r.get("accession")}
    if distinct:
        hit["numFound"] = len(results)
        if len(distinct) > 1:
            hit["ambiguous"] = True
            hit["note"] = (
                "Multiple distinct terms match this query exactly (label or "
                "synonym). This is NOT a single authoritative hit — verify which "
                "entity is intended (e.g. parental cell line vs a derivative, the "
                "drug vs a regimen) before citing an accession."
            )
        return hit
    fuzzy = searcher(page_size, False)
    fuzzy["numFound"] = len(fuzzy.get("results", []))
    fuzzy["fallback"] = "fuzzy"
    return fuzzy


@mcp.tool()
def searchClasses(
    query: str,
    ontologyId: str,
    page_size: int = 3,
    mode: str = "smart",
) -> dict:
    """
    Search OLS (Ontology Lookup Service) for a term in ONE ontology.

    ontologyId: ncbitaxon, uberon, bto, cl, clo, efo, mondo, doid, ncit, pato,
    pride, ms, unimod, mod, chebi, hancestro, envo, po, fbbt, wbbt, zfa, gaz,
    xlmod, go.

    mode (default "smart"):
      - "smart" : EXACT label/synonym first, probed WIDE. A single distinct
                  exact match is returned as confident; if several *distinct*
                  terms match exactly (e.g. a cell line and its derivatives),
                  all are returned with `ambiguous: true` so you disambiguate
                  rather than trust one hit. Only when nothing matches exactly
                  does it fall back to fuzzy top-`page_size`.
      - "exact" : exact-only, cap results at page_size. Returns empty on miss.
      - "fuzzy" : fuzzy-only, returns top-`page_size` regardless of exact hits.

    NOTE: for controlled identifiers where a query commonly names several
    entities — cell lines (`HeLa`), drugs (`methotrexate`), anatomy
    (`hippocampus`) — prefer `mode="fuzzy"` and eyeball the candidates; smart
    mode's exact probe can surface a synonym-matched *different* entity.

    Returns {query, ontology_id, numFound, results:[{label, accession, ontology}]}.
    `fallback: "fuzzy"` marks a non-exact result; `ambiguous: true` marks
    several distinct exact matches (not a single authoritative hit).
    """
    m = (mode or "smart").lower().strip()
    if m == "exact":
        return _search_ontology_classes(query, ontologyId, page_size, exact=True)
    if m == "fuzzy":
        return _search_ontology_classes(query, ontologyId, page_size, exact=False)

    return _smart_search(
        lambda ps, ex: _search_ontology_classes(query, ontologyId, ps, exact=ex),
        page_size,
    )


# --- 4.1 Search OLS across ALL ontologies (no filter) ---
@mcp.tool()
def search(query: str, page_size: int = 3, mode: str = "smart") -> dict:
    """
    Search OLS across ALL ontologies. Prefer searchClasses with a specific
    ontologyId for SDRF column annotation; use this only when the target
    ontology is unknown.

    mode (default "smart"):
      - "smart" : exact-first probed WIDE; a single distinct exact match is
                  confident, several distinct exact matches come back with
                  `ambiguous: true`, else fuzzy top-`page_size` fallback.
      - "exact" : exact-only, cap at page_size. Empty on miss.
      - "fuzzy" : fuzzy-only, returns top-`page_size`.

    Returns {query, numFound, results:[{label, accession, ontology}]}.
    `fallback: "fuzzy"` marks a non-exact result; `ambiguous: true` marks
    several distinct exact matches (not a single authoritative hit).
    """
    m = (mode or "smart").lower().strip()
    if m == "exact":
        return _search_all_ontologies(query, page_size, exact=True)
    if m == "fuzzy":
        return _search_all_ontologies(query, page_size, exact=False)

    return _smart_search(
        lambda ps, ex: _search_all_ontologies(query, ps, ex), page_size
    )


# --- 4.2 Get children of an ontology term (specificity check) ---
def _accession_to_ols_iri(accession: str) -> tuple[str, str] | None:
    """Map 'UNIMOD:1' / 'MONDO:0004992' / ... to (ontology_id, full IRI)."""
    if ":" not in accession:
        return None
    prefix, local = accession.split(":", 1)
    prefix_l = prefix.lower().strip()
    iri_bases = {
        "ncbitaxon": f"http://purl.obolibrary.org/obo/NCBITaxon_{local}",
        "uberon":    f"http://purl.obolibrary.org/obo/UBERON_{local}",
        "efo":       f"http://www.ebi.ac.uk/efo/EFO_{local}",
        "mondo":     f"http://purl.obolibrary.org/obo/MONDO_{local}",
        "cl":        f"http://purl.obolibrary.org/obo/CL_{local}",
        "doid":      f"http://purl.obolibrary.org/obo/DOID_{local}",
        "pato":      f"http://purl.obolibrary.org/obo/PATO_{local}",
        "ms":        f"http://purl.obolibrary.org/obo/MS_{local}",
        "unimod":    f"http://www.unimod.org/obo/unimod#UNIMOD:{local}",
        "hancestro": f"http://purl.obolibrary.org/obo/HANCESTRO_{local}",
        "chebi":     f"http://purl.obolibrary.org/obo/CHEBI_{local}",
        "bto":       f"http://purl.obolibrary.org/obo/BTO_{local}",
        "pride":     f"http://purl.obolibrary.org/obo/PRIDE_{local}",
        "clo":       f"http://purl.obolibrary.org/obo/CLO_{local}",
        "go":        f"http://purl.obolibrary.org/obo/GO_{local}",
        "ncit":      f"http://purl.obolibrary.org/obo/NCIT_{local}",
    }
    iri = iri_bases.get(prefix_l)
    return (prefix_l, iri) if iri else None


def _resolve_ols_term(accession: str) -> tuple[str, str] | None:
    """Fallback: look up (ontology_id, iri) via OLS /search for arbitrary accession.
    Handles ontologies not in our static map (XLMOD, MOD, ENVO, PO, FBBT, ...)."""
    data = _cached_get_json(
        f"{OLS_BASE}/search",
        params={"q": accession, "queryFields": "obo_id", "exact": "true", "rows": 1},
    )
    if not data:
        return None
    docs = data.get("response", {}).get("docs", [])
    if not docs:
        return None
    d = docs[0]
    iri = d.get("iri")
    ont_id = (d.get("ontology_name") or d.get("ontology_prefix") or "").lower()
    return (ont_id, iri) if (iri and ont_id) else None


@mcp.tool()
def getChildren(accession: str, rows: int = 100) -> dict:
    """
    Get the **descendant** terms (transitive children) of an ontology accession
    (e.g. 'PRIDE:0000895'). Useful for specificity / enumeration checks.

    Returns descendants, not just direct children (issue #35 B7): OLS's own
    `/children` returns only the immediate level, so `getChildren(PRIDE:0000895)`
    would omit `pooled` / `empty` / `bulk control` — genuine descendants reached
    via an intermediate node — and an annotator that trusted it would force
    `not applicable` onto valid rows. The validator's `examples` treat these
    grandchildren as members, so "children" here means *descendant*.

    Falls back to OLS /search for ontologies not in the static IRI map.
    Returns: accession, count, children [{label, accession, ontology}]
    (`children` key kept for backward compatibility; entries are descendants).
    """
    parsed = _accession_to_ols_iri(accession)
    if parsed is None:
        # Unknown prefix (e.g. XLMOD, MOD, PO, ENVO) → resolve via OLS search
        parsed = _resolve_ols_term(accession)
        if parsed is None:
            return {"accession": accession, "count": 0, "children": [],
                    "error": "Could not resolve accession in OLS"}
    ont_id, iri = parsed
    encoded_iri = urllib.parse.quote(urllib.parse.quote(iri, safe=""))
    data = _cached_get_json(
        f"{OLS_BASE}/ontologies/{ont_id}/terms/{encoded_iri}/descendants",
        params={"size": rows},
    )
    if not data:
        return {"accession": accession, "count": 0, "children": [],
                "error": "No descendants or lookup failed"}
    terms = data.get("_embedded", {}).get("terms", []) or []
    children = []
    for t in terms:
        children.append({
            "label": t.get("label"),
            "accession": t.get("obo_id") or t.get("short_form"),
            "ontology": t.get("ontology_prefix") or t.get("ontology_name") or ont_id,
        })
    return {"accession": accession, "count": len(children), "children": children}





# =============================================================================
# Local file + SDRF tools
#
# SDRF files legitimately REPEAT column headers (e.g. several
# `comment[modification parameters]`). pandas silently renames duplicates to
# `name.1`, so these tools use the csv module and keep headers verbatim.
# All paths are confined to DATA_DIR.
# =============================================================================
SDRF_VERSION = "v1.1.0"
_RESERVED_WORDS = {"not available", "not applicable", "anonymized", "pooled"}
_TECH_TYPES = {
    "proteomic profiling by mass spectrometry",
    "protein expression profiling by antibody array",
    "protein expression profiling by aptamer array",
}
_REQUIRED_BASE = [
    "source name", "assay name", "technology type",
    "comment[technical replicate]", "comment[data file]",
]
_REQUIRED_MS = [
    "characteristics[organism]", "characteristics[organism part]",
    "characteristics[biological replicate]",
    "comment[proteomics data acquisition method]", "comment[instrument]",
    "comment[cleavage agent details]", "comment[label]",
    "comment[fraction identifier]",
]


def _resolve_data_path(filepath: str, must_exist: bool = True) -> Path:
    """Resolve a path (absolute or relative to DATA_DIR) and keep it inside DATA_DIR."""
    root = DATA_DIR.resolve()
    raw = Path(filepath)
    candidate = (raw if raw.is_absolute() else root / raw).resolve()
    if not candidate.is_relative_to(root):
        raise ValueError(f"Path must be inside DATA_DIR ({root}): {filepath}")
    if must_exist and not candidate.is_file():
        raise FileNotFoundError(f"File not found: {filepath}")
    return candidate


def _read_table(path: Path) -> tuple[list[str], list[list[str]]]:
    """Read a delimited file → (header, rows). Auto-detects tab / ; / , and keeps
    duplicate headers verbatim. Rows are padded/truncated to the header width."""
    text = None
    for enc in ("utf-8-sig", "latin-1"):
        try:
            text = path.read_text(encoding=enc)
            break
        except UnicodeDecodeError:
            continue
    if not text or not text.strip():
        return [], []
    first = text.split("\n", 1)[0]
    sep = "\t" if "\t" in first else ";" if ";" in first else ","
    rows = list(csv.reader(io.StringIO(text), delimiter=sep))
    header = [h.strip() for h in rows[0]]
    body = []
    for r in rows[1:]:
        if not any(c.strip() for c in r):
            continue
        r = r + [""] * (len(header) - len(r))
        body.append([c.strip() for c in r[: len(header)]])
    return header, body


def _write_tsv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter="\t", lineterminator="\n")
        w.writerow(header)
        w.writerows(rows)


@mcp.tool()
def preview_csv(filepath: str, n_rows: int = 5) -> dict:
    """
    Preview a CSV/TSV (separator auto-detected: tab, ';' or ',') without returning
    the whole file. Path is absolute or relative to DATA_DIR.

    Returns {status, filepath, separator_note, columns, duplicate_columns,
    num_columns, num_rows, sample_rows (list of row lists, aligned with `columns`)}.
    Sample rows are lists, not dicts, so repeated column names are not lost.
    """
    try:
        path = _resolve_data_path(filepath)
        header, rows = _read_table(path)
        dupes = sorted({h for h in header if header.count(h) > 1})
        return {
            "status": "success",
            "filepath": str(path),
            "columns": header,
            "duplicate_columns": dupes,
            "num_columns": len(header),
            "num_rows": len(rows),
            "sample_rows": rows[: max(0, n_rows)],
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


@mcp.tool()
def convert_abundance_to_sdrf(
    abundance_file: str,
    metadata_file: str | None = None,
    output_file: str = "output.sdrf.tsv",
    first_sample_column: int = 0,
    condition_row: bool = False,
) -> dict:
    """
    Build an SKELETON SDRF from an abundance matrix: one row per sample column.

    - Header row of `abundance_file` supplies the sample IDs. `first_sample_column`
      skips leading non-sample columns (e.g. a protein-ID column → pass 1).
    - `condition_row=True` treats the FIRST DATA ROW as a per-sample condition and
      writes it to characteristics[disease]. Leave False for a normal abundance
      matrix, where row 2 is a numeric abundance, not metadata.
    - `metadata_file` (optional CSV/TSV): first column = sample ID; every other
      column is joined on that ID. A column named like an existing SDRF column
      (e.g. `characteristics[organism]` or `organism`) fills it; anything else is
      appended as `characteristics[<name lower-cased>]`.

    Output follows SDRF-Proteomics v1.1.0 (lower-case column names, MS-proteomics
    required columns). Everything unknown is the reserved word `not available`;
    the agent MUST then fill organism, instrument, label, data file, etc.
    The file is written inside DATA_DIR.

    Returns {status, output_file, num_samples, columns, unmatched_metadata_samples,
    placeholders_to_fill, preview (first rows)}.
    """
    try:
        a_path = _resolve_data_path(abundance_file)
        header, rows = _read_table(a_path)
        if not header:
            return {"status": "error", "message": "Abundance file is empty"}
        sample_ids = [h for h in header[first_sample_column:] if h]
        if not sample_ids:
            return {"status": "error", "message": "No sample columns found"}
        conditions: list[str] = []
        if condition_row and rows:
            conditions = rows[0][first_sample_column:]

        cols = [
            "source name", "characteristics[organism]", "characteristics[organism part]",
            "characteristics[disease]", "characteristics[biological replicate]",
            "assay name", "technology type",
            "comment[proteomics data acquisition method]", "comment[label]",
            "comment[instrument]", "comment[cleavage agent details]",
            "comment[fraction identifier]", "comment[technical replicate]",
            "comment[data file]", "comment[sdrf version]",
        ]
        NA = "not available"
        fixed = {
            "technology type": "proteomic profiling by mass spectrometry",
            "characteristics[biological replicate]": "1",
            "comment[fraction identifier]": "1",
            "comment[technical replicate]": "1",
            "comment[sdrf version]": SDRF_VERSION,
        }
        out_rows: list[list[str]] = []
        for i, sid in enumerate(sample_ids):
            row = []
            for c in cols:
                if c in ("source name", "assay name"):
                    row.append(sid)
                elif c == "characteristics[disease]" and i < len(conditions) and conditions[i]:
                    row.append(conditions[i])
                else:
                    row.append(fixed.get(c, NA))
            out_rows.append(row)

        unmatched: list[str] = []
        if metadata_file:
            m_header, m_rows = _read_table(_resolve_data_path(metadata_file))
            lookup = {r[0]: r for r in m_rows if r}
            for j, name in enumerate(m_header[1:], start=1):
                if not name:
                    continue
                low = name.lower()
                target = next((c for c in cols if c == low or c == f"characteristics[{low}]"), None)
                if target is None:
                    target = low if "[" in low else f"characteristics[{low}]"
                if target in cols:
                    idx = cols.index(target)
                else:
                    cols.append(target)
                    idx = len(cols) - 1
                    for r in out_rows:
                        r.append(NA)
                for r in out_rows:
                    src = lookup.get(r[0])
                    if src and j < len(src) and src[j]:
                        r[idx] = src[j]
            unmatched = [s for s in sample_ids if s not in lookup]

        out_path = _resolve_data_path(output_file, must_exist=False)
        _write_tsv(out_path, cols, out_rows)
        placeholders = sorted(
            {cols[k] for r in out_rows for k, v in enumerate(r) if v == NA}
        )
        return {
            "status": "success",
            "output_file": str(out_path),
            "num_samples": len(out_rows),
            "columns": cols,
            "unmatched_metadata_samples": unmatched,
            "placeholders_to_fill": placeholders,
            "preview": out_rows[:3],
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


@mcp.tool()
def annotate_samples(
    sdrf_file: str,
    annotations: dict,
    output_file: str | None = None,
    allow_repeated_columns: bool = False,
) -> dict:
    """
    Add or overwrite columns in an SDRF file.

    `annotations` maps column name → value. A string is broadcast to every row; a
    list must have exactly one entry per row (use it for per-sample values).
    Column names must follow the spec: lower-case, no space before '[' (e.g.
    `characteristics[organism part]`); violations are returned in `warnings`.

    If a column already exists it is OVERWRITTEN, unless `allow_repeated_columns`
    is true, in which case a second column with the same header is APPENDED (this
    is how SDRF holds several values, e.g. multiple
    `comment[modification parameters]`).

    Output defaults to `<name>.annotated.sdrf.tsv` beside the input. Returns
    {status, output_file, num_rows, num_columns_after, added_columns,
    overwritten_columns, warnings, preview}.
    """
    try:
        in_path = _resolve_data_path(sdrf_file)
        header, rows = _read_table(in_path)
        if not header:
            return {"status": "error", "message": "SDRF file is empty"}

        warnings: list[str] = []
        added: list[str] = []
        overwritten: list[str] = []
        for col, val in annotations.items():
            if col != col.lower():
                warnings.append(f"{col!r}: column names must be lower-case")
            if re.search(r"\s\[", col):
                warnings.append(f"{col!r}: no space allowed before '['")
            if isinstance(val, list):
                if len(val) != len(rows):
                    return {"status": "error", "message":
                            f"{col!r}: got {len(val)} values for {len(rows)} rows"}
                values = [str(v) for v in val]
            else:
                values = [str(val)] * len(rows)

            if col in header and not allow_repeated_columns:
                idx = header.index(col)
                for r, v in zip(rows, values):
                    r[idx] = v
                overwritten.append(col)
            else:
                header.append(col)
                for r, v in zip(rows, values):
                    r.append(v)
                added.append(col)

        if output_file:
            out_path = _resolve_data_path(output_file, must_exist=False)
        elif in_path.name.endswith(".sdrf.tsv"):
            out_path = in_path.with_name(in_path.name[: -len(".sdrf.tsv")] + ".annotated.sdrf.tsv")
        else:
            out_path = in_path.with_name(in_path.stem + ".annotated.sdrf.tsv")
        _write_tsv(out_path, header, rows)
        return {
            "status": "success",
            "output_file": str(out_path),
            "num_rows": len(rows),
            "num_columns_after": len(header),
            "added_columns": added,
            "overwritten_columns": overwritten,
            "warnings": warnings,
            "preview": rows[:3],
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


@mcp.tool()
def validate_sdrf(sdrf_file: str) -> dict:
    """
    Fast STRUCTURAL check of an SDRF file against SDRF-Proteomics v1.1.0. It does
    not validate ontology terms or templates; for the authoritative check run
    `parse_sdrf validate-sdrf --sdrf_file <file> --template <t>` (sdrf-pipelines).

    Checks: required columns (base; plus the MS-proteomics set when technology type
    is mass spectrometry), column-name casing/spacing, allowed `technology type`
    values, reserved words written in lower case, empty cells, and uniqueness of
    (source name + assay name + comment[label]) as an error (spec rule).

    Returns {status: valid|invalid, file, num_rows, num_columns, errors, warnings,
    missing_columns, repeated_columns, all_columns}. Messages are capped at 50 each.
    """
    try:
        path = _resolve_data_path(sdrf_file)
        header, rows = _read_table(path)
        errors: list[str] = []
        warnings: list[str] = []
        if not header:
            return {"status": "invalid", "file": str(path), "errors": ["File is empty"]}

        for h in header:
            if h != h.lower():
                errors.append(f"Column {h!r}: names are case-sensitive and must be lower-case")
            if re.search(r"\s\[", h):
                errors.append(f"Column {h!r}: no space allowed before '['")
            if not h:
                errors.append("Empty column header")

        def col(name: str) -> int | None:
            return header.index(name) if name in header else None

        tech_idx = col("technology type")
        tech_vals = {r[tech_idx] for r in rows} if tech_idx is not None else set()
        is_ms = "proteomic profiling by mass spectrometry" in tech_vals
        required = list(_REQUIRED_BASE) + (_REQUIRED_MS if is_ms else [])
        missing = [c for c in required if c not in header]
        for c in missing:
            errors.append(f"Missing required column {c!r}")
        for v in sorted(tech_vals - _TECH_TYPES):
            warnings.append(f"technology type {v!r} is not one of the proteomics values")

        for j, h in enumerate(header):
            for i, r in enumerate(rows, start=1):
                v = r[j]
                if v == "":
                    warnings.append(f"Row {i}, {h!r}: empty cell (use a reserved word)")
                elif v.lower() in _RESERVED_WORDS and v != v.lower():
                    errors.append(f"Row {i}, {h!r}: reserved word must be lower-case, got {v!r}")

        keys = [c for c in ("source name", "assay name", "comment[label]") if c in header]
        if len(keys) == 3:
            seen: set[tuple] = set()
            for i, r in enumerate(rows, start=1):
                k = tuple(r[header.index(c)] for c in keys)
                if k in seen:
                    errors.append(f"Row {i}: duplicate (source name, assay name, label) = {k}")
                seen.add(k)

        return {
            "status": "invalid" if errors else "valid",
            "file": str(path),
            "num_rows": len(rows),
            "num_columns": len(header),
            "errors": errors[:50],
            "warnings": warnings[:50],
            "missing_columns": missing,
            "repeated_columns": sorted({h for h in header if header.count(h) > 1}),
            "all_columns": header,
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


# =============================================================================
# Safe I/O tools for bounded file access (agents with small context windows)
#
# Principle: the agent never gets raw output. Every tool
#   1. measures first (cheap, bounded I/O),
#   2. clips every cell/line and caps total characters,
#   3. reports what was suppressed, so the agent knows to narrow its query.
# =============================================================================
@mcp.tool()
def probe_file(path: str) -> dict:
    """Cost profile of a file WITHOUT printing its content: size, estimated
    line count, separator, column count, longest line, and the exact number of
    characters that `head -n 5` / `head -n 1` would dump. Call this first."""
    try:
        p = _resolve_safe(path)
        size = p.stat().st_size
        with open(p, "rb") as f:
            sample = f.read(SAMPLE_BYTES)
        lines = sample.split(b"\n")
        if len(sample) == size:
            pass  # whole file sampled, last piece is complete
        else:
            lines = lines[:-1]  # drop the possibly cut-off last line
        lens = [len(x) for x in lines] or [len(sample)]
        first = lines[0].decode("utf-8", "replace") if lines else ""
        sep = _guess_sep(first)
        avg = sum(lens) / len(lens) if lens else 0
        max_len = max(lens)
        head5 = sum(lens[:5])
        risk = "high" if (max_len > 5000 or head5 > RAW_OK_CHARS) else "low"
        return _bounded({
            "path": path,
            "size_mb": round(size / 1e6, 2),
            "est_total_lines": int(size / avg) if avg else 0,
            "sampled_lines": len(lens),
            "separator": repr(sep),
            "header_columns_approx": first.count(sep) + 1,
            "header_chars": lens[0],
            "max_line_chars_in_sample": max_len,
            "chars_if_head_1": lens[0],
            "chars_if_head_5": head5,
            "risk_of_raw_head": risk,
            "advice": (
                "DO NOT use raw head/cat. Use preview_table / first_column."
                if risk == "high"
                else "Raw head is small enough, but preview_table is still preferred."
            ),
        })
    except Exception as e:
        return {"path": path, "error": str(e)}


@mcp.tool()
def estimate_grep(path: str, pattern: str, fixed: bool = True,
                  ignore_case: bool = False) -> dict:
    """DRY RUN of grep: how many lines match and how many characters a raw
    grep would print. Streams the file (bounded by SAFE_SCAN_MB), prints
    nothing. Use before safe_grep or any shell grep on a large file."""
    try:
        p = _resolve_safe(path)
        flags = re.IGNORECASE if ignore_case else 0
        pat = re.compile(re.escape(pattern) if fixed else pattern, flags)
        pat_bytes = re.compile(pat.pattern.encode(), flags)
        matches = total_bytes = max_len = scanned = 0
        complete = True
        with open(p, "rb") as f:
            while True:
                raw = f.readline(MAX_LINE_READ)
                if not raw:
                    break
                scanned += len(raw)
                if pat_bytes.search(raw):
                    matches += 1
                    total_bytes += len(raw)
                    max_len = max(max_len, len(raw))
                if scanned > SCAN_BUDGET:
                    complete = False
                    break
        return _bounded({
            "pattern": pattern,
            "matching_lines": matches,
            "chars_if_printed_raw": total_bytes,
            "longest_match_line": max_len,
            "scan_complete": complete,
            "scanned_mb": round(scanned / 1e6, 1),
            "verdict": "DANGEROUS_RAW" if total_bytes > RAW_OK_CHARS else "ok_raw",
            "advice": (
                "Use safe_grep (clips lines, caps matches)."
                if total_bytes > RAW_OK_CHARS
                else "Output is small."
            ),
        })
    except Exception as e:
        return {"pattern": pattern, "error": str(e)}


@mcp.tool()
def safe_grep(path: str, pattern: str, fixed: bool = True,
              max_matches: int = 20, line_clip: int = 200,
              ignore_case: bool = False) -> dict:
    """grep with hard limits: at most max_matches lines, each clipped to
    line_clip chars, total output capped. Also reports total matches and how
    much was suppressed."""
    try:
        p = _resolve_safe(path)
        max_matches = min(max_matches, 50)
        line_clip = min(line_clip, 400)
        flags = re.IGNORECASE if ignore_case else 0
        pat = re.compile((re.escape(pattern) if fixed else pattern).encode(), flags)
        hits, total, scanned, lineno = [], 0, 0, 0
        complete = True
        with open(p, "rb") as f:
            while True:
                raw = f.readline(MAX_LINE_READ)
                if not raw:
                    break
                lineno += 1
                scanned += len(raw)
                if pat.search(raw):
                    total += 1
                    if len(hits) < max_matches:
                        text = raw.decode("utf-8", "replace").rstrip("\r\n")
                        hits.append({"line": lineno, "text": _clip(text, line_clip)})
                if scanned > SCAN_BUDGET:
                    complete = False
                    break
        return _bounded({
            "total_matching_lines": total,
            "returned": len(hits),
            "scan_complete": complete,
            "matches": hits,
        })
    except Exception as e:
        return {"pattern": pattern, "error": str(e)}


@mcp.tool()
def preview_table(path: str, rows: int = 5, col_start: int = 0,
                  col_count: int = 15, cell_chars: int = 40,
                  sep: str = "") -> dict:
    """Preview a delimited file: first `rows` lines, columns
    [col_start, col_start+col_count), every cell clipped. Works on very wide
    and very long files; never loads more than `rows` lines."""
    try:
        p = _resolve_safe(path)
        rows, col_count = min(rows, 20), min(col_count, 30)
        cell_chars = min(cell_chars, 80)
        lines = _read_lines(p, rows)
        if not lines:
            return {"path": path, "rows": []}
        s = sep or _guess_sep(lines[0])
        parsed = list(csv.reader(lines, delimiter=s))
        n_cols = max(len(r) for r in parsed)
        window = slice(col_start, col_start + col_count)
        return _bounded({
            "path": path,
            "separator": repr(s),
            "total_columns_in_widest_shown_row": n_cols,
            "showing_columns": f"{col_start}-{min(col_start + col_count, n_cols) - 1}",
            "rows": [[_clip(str(c), cell_chars) for c in r[window]] for r in parsed],
        })
    except Exception as e:
        return {"path": path, "error": str(e)}


@mcp.tool()
def first_column(path: str, max_lines: int = 50, sep: str = "") -> dict:
    """First field of each of the first max_lines lines. For TRANSPOSED
    metadata files this lists the row labels (condition, disease, ...)."""
    try:
        p = _resolve_safe(path)
        lines = _read_lines(p, min(max_lines, 200))
        if not lines:
            return {"path": path, "labels": []}
        s = sep or _guess_sep(lines[0])
        labels = [next(csv.reader([ln], delimiter=s), [""])[0] for ln in lines]
        return _bounded({"path": path, "labels": [_clip(str(x), 60) for x in labels]})
    except Exception as e:
        return {"path": path, "error": str(e)}


@mcp.tool()
def header_columns(path: str, start: int = 0, count: int = 30,
                   cell_chars: int = 60, sep: str = "") -> dict:
    """Column names of line 1, windowed. Use to page through a header with
    hundreds of sample columns."""
    try:
        p = _resolve_safe(path)
        lines = _read_lines(p, 1)
        s = sep or _guess_sep(lines[0])
        cols = next(csv.reader(lines, delimiter=s), [])
        count = min(count, 60)
        return _bounded({
            "total_columns": len(cols),
            "start": start,
            "columns": [_clip(str(c), cell_chars) for c in cols[start:start + count]],
        })
    except Exception as e:
        return {"path": path, "error": str(e)}


# =============================================================================
# Flexible table reading & Python code execution tools
# These replace rigid preview tools with agent-controlled data access.
# =============================================================================


@mcp.tool()
def read_table_data(
    path: str,
    mode: str = "preview",
    rows: int = 5,
    col_start: int = 0,
    col_count: int = -1,
    column_name: str = "",
    search_pattern: str = "",
    cell_clip: int = 100,
) -> dict:
    """Read structured data from a delimited file with agent-controlled output.

    Replaces rigid preview tools (preview_csv, header_columns, first_column)
    with a single flexible tool that the agent controls via the `mode` parameter.

    Modes:
      - "preview": First N rows, columns [col_start, col_start+col_count).
                   Like preview_csv but more flexible and returns all columns
                   when col_count=-1 (default).
      - "headers": Returns the full header with column indices.
      - "unique_values": Returns unique (non-empty) values from the named column.
      - "range": Returns rows [row_start:row_start+rows], columns [col_start:col_start+col_count).
                 row_start defaults to 0 (header) or 1 (data).
      - "search": Returns rows matching search_pattern (regex supported).

    The agent should call probe_file first to understand file structure,
    then use read_table_data with the appropriate mode and parameters.

    Args:
        path: Path to the file (relative to DATA_DIR).
        mode: Read mode (preview, headers, unique_values, range, search).
        rows: Number of rows to read (default 5, max 200).
        col_start: Starting column index for preview/range modes (default 0).
        col_count: Number of columns to read (-1 for all, default -1).
        column_name: Column name for unique_values mode.
        search_pattern: Regex pattern for search mode.
        cell_clip: Max characters per cell in output (default 100).

    Returns:
        Mode-specific result dict with status, data, and metadata.
    """
    try:
        p = _resolve_data_path(path)
        header, body = _read_table(p)
        if not header:
            return {"status": "error", "message": f"Empty file: {path}"}

        cell_clip = min(cell_clip, 500)

        if mode == "headers":
            return {
                "status": "success",
                "mode": "headers",
                "path": str(p),
                "total_columns": len(header),
                "duplicate_columns": sorted({h for h in header if header.count(h) > 1}),
                "columns": [
                    {"index": i, "name": h, "is_duplicate": header.count(h) > 1}
                    for i, h in enumerate(header)
                ],
            }

        if mode == "unique_values":
            if not column_name:
                return {"status": "error", "message": "column_name required for unique_values mode"}
            if column_name not in header:
                return {"status": "error", "message": f"Column '{column_name}' not found. Available: {header[:20]}"}
            idx = header.index(column_name)
            seen = set()
            unique = []
            for row in body:
                val = row[idx].strip() if idx < len(row) else ""
                if val and val.lower() not in seen:
                    seen.add(val.lower())
                    unique.append(val)
                if len(unique) >= 100:
                    break
            return {
                "status": "success",
                "mode": "unique_values",
                "path": str(p),
                "column": column_name,
                "total_unique": len(unique),
                "values": unique,
            }

        if mode == "search":
            if not search_pattern:
                return {"status": "error", "message": "search_pattern required for search mode"}
            try:
                pat = re.compile(search_pattern, re.IGNORECASE)
            except re.error as e:
                return {"status": "error", "message": f"Invalid regex: {e}"}
            matches = []
            for i, row in enumerate(body):
                combined = " ".join(row)
                if pat.search(combined):
                    matches.append({
                        "row_index": i + 1,
                        "cells": [_clip(str(c), cell_clip) for c in row],
                    })
                    if len(matches) >= min(rows, 50):
                        break
            return {
                "status": "success",
                "mode": "search",
                "path": str(p),
                "pattern": search_pattern,
                "total_matches": len(matches),
                "returned": len(matches),
                "rows": matches,
            }

        if mode == "range":
            rows = min(rows, 200)
            col_end = col_start + col_count if col_count > 0 else None
            window = slice(col_start, col_end)
            return {
                "status": "success",
                "mode": "range",
                "path": str(p),
                "header": [_clip(str(h), cell_clip) for h in header[window]],
                "rows": [
                    [_clip(str(c), cell_clip) for c in r[window]]
                    for r in body[:rows]
                ],
            }

        # Default: preview mode
        rows = min(rows, 200)
        col_end = col_start + col_count if col_count > 0 else None
        window = slice(col_start, col_end)
        return {
            "status": "success",
            "mode": "preview",
            "path": str(p),
            "separator": "\t" if "\t" in header[0] else ";" if ";" in header[0] else ",",
            "total_columns": len(header),
            "total_rows": len(body),
            "columns": [_clip(str(h), cell_clip) for h in header[window]],
            "sample_rows": [
                [_clip(str(c), cell_clip) for c in r[window]]
                for r in body[:rows]
            ],
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}



# =============================================================================
# Data Standardization tools (metaproteomics input files)
# =============================================================================
ORIGINAL_FILES_SUBDIR = "original_files"
TAGS = ("Separator", "Transpose")


def _sniff_separator(path: Path) -> str:
    with open(path, newline="") as f:
        sample = f.readline()
    return csv.Sniffer().sniff(sample, delimiters=",\t;").delimiter


def _is_tagged(path: Path) -> bool:
    return any(tag in path.stem for tag in TAGS)


def _tagged_path(path: Path, tag: str) -> Path:
    return path.with_name(f"{path.stem}+{tag}{path.suffix}")


def _archive_original(path: Path, input_dir: Path) -> str | None:
    """Move an untagged original out of INPUT_DIR once it's been replaced."""
    if _is_tagged(path):
        return None
    archive_dir = input_dir / ORIGINAL_FILES_SUBDIR
    archive_dir.mkdir(parents=True, exist_ok=True)
    archive_path = archive_dir / path.name
    shutil.move(str(path), str(archive_path))
    return str(archive_path)


@mcp.tool()
def standardize_separator(file_path: str, input_dir: str, output_dir: str | None = None) -> dict:
    """Rewrite a CSV/TSV file to use "," as its delimiter.

    CSV and TSV files in this project's inputs use different delimiters
    (",", "\\t", ";"), which confuses agents that assume comma-separated
    data. Detects the file's actual delimiter.

    With `output_dir` (the standardization stage uses this): the raw file is
    never touched; a comma-delimited copy is always written to
    "<output_dir>/<stem>.csv" (a plain copy if it already uses ",").

    Without `output_dir` (legacy behaviour): if the delimiter isn't ",",
    rewrites the file as "<name>+Separator.csv" in INPUT_DIR and archives the
    original into "<input_dir>/original_files/"; otherwise nothing changes.
    """
    src = Path(input_dir) / file_path
    separator = _sniff_separator(src)

    if output_dir is not None:
        out_dir = Path(output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"{src.stem}.csv"
        if separator == ",":
            shutil.copyfile(src, out_path)
        else:
            pd.read_csv(src, sep=separator).to_csv(out_path, index=False)
        return {"output_path": str(out_path), "changed": separator != ",",
                "detected_separator": separator, "archived_original": None}

    if separator == ",":
        return {"output_path": str(src), "changed": False, "archived_original": None}

    df = pd.read_csv(src, sep=separator)
    out_path = _tagged_path(src, "Separator")
    df.to_csv(out_path, index=False)
    archived = _archive_original(src, Path(input_dir))

    return {"output_path": str(out_path), "changed": True, "archived_original": archived}


@mcp.tool()
def transpose_data_file(file_path: str, input_dir: str, output_dir: str | None = None) -> dict:
    """Transpose a variables-as-rows file into samples-as-rows.

    Some metaproteomics metadata files store one row per variable (e.g.
    SampleID, condition, study) and one column per sample. Only call this on
    that kind of small, wide table, never on an abundance/feature matrix.
    Transposes it so each sample becomes a row; the first column is named
    after the original first header cell (or "SampleID" if that is empty).

    With `output_dir`: the source is left untouched and the result is written
    to "<output_dir>/<stem>+Transpose.csv". Without it (legacy): written next
    to the source and the source is archived into "<input_dir>/original_files/".
    """
    src = Path(input_dir) / file_path
    separator = _sniff_separator(src)

    df = pd.read_csv(src, sep=separator, index_col=0)
    id_name = str(df.index.name) if df.index.name and not str(df.index.name).startswith("Unnamed") else "SampleID"
    df = df.T.reset_index().rename(columns={"index": id_name})

    if output_dir is not None:
        out_dir = Path(output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"{src.stem}+Transpose.csv"
        df.to_csv(out_path, index=False)
        return {"output_path": str(out_path), "changed": True, "archived_original": None}

    out_path = _tagged_path(src, "Transpose")
    df.to_csv(out_path, index=False)
    archived = _archive_original(src, Path(input_dir))

    return {"output_path": str(out_path), "changed": True, "archived_original": archived}


# =============================================================================
# Contract-building tools (standardization stage)
#
# These produce the standardized/ contract: a purely numeric abundance matrix
# whose sample columns are the SDRF `source name`s, a feature table, and a
# template-conformant SDRF. Paths are confined to DATA_DIR like every other
# local tool.
# =============================================================================
SDRF_TARGET_VERSION = "v2.0.0"
TECHNOLOGY_TEMPLATE = "ms-proteomics"


def _templates_dir() -> Path | None:
    env = os.environ.get("SDRF_TEMPLATES_DIR")
    if env:
        return Path(env)
    try:
        import sdrf_pipelines  # noqa: PLC0415 - optional dependency
    except ImportError:
        return None
    path = Path(sdrf_pipelines.__file__).parent / "sdrf" / "sdrf-templates"
    return path if path.is_dir() else None


def _latest_template_file(root: Path, name: str) -> Path | None:
    versions = sorted(
        (d for d in (root / name).glob("*") if d.is_dir()),
        key=lambda d: tuple(int(x) if x.isdigit() else 0 for x in d.name.split(".")),
    )
    return (versions[-1] / f"{name}.yaml") if versions else None


@mcp.tool()
def list_sdrf_templates() -> dict:
    """List the official SDRF templates (from sdrf-pipelines) with layer,
    latest version and description. Sample-layer templates describe the
    biological sample (e.g. human-gut, soil, water for metaproteomics)."""
    import yaml  # noqa: PLC0415
    root = _templates_dir()
    if root is None:
        return {"status": "error", "message": "sdrf-pipelines templates not found (pip install sdrf-pipelines)"}
    out = []
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        f = _latest_template_file(root, d.name)
        if f is None or not f.is_file():
            continue
        t = yaml.safe_load(f.read_text())
        out.append({
            "name": t.get("name"), "version": t.get("version"), "layer": t.get("layer"),
            "extends": t.get("extends"), "usable_alone": t.get("usable_alone", True),
            "description": " ".join(str(t.get("description", "")).split())[:300],
        })
    return {"status": "success", "templates": out}


@mcp.tool()
def list_template_columns(templates: list[str]) -> dict:
    """Merged column list for a combination of SDRF templates (e.g.
    ["ms-proteomics", "human-gut"]), following each template's `extends`
    chain and honouring `excludes`. Each column: name, requirement
    (required/recommended/optional), allowed ontologies, whether
    "not available" is allowed, and the template that defines it."""
    import yaml  # noqa: PLC0415
    root = _templates_dir()
    if root is None:
        return {"status": "error", "message": "sdrf-pipelines templates not found (pip install sdrf-pipelines)"}

    loaded: dict[str, dict] = {}

    def load(name: str) -> None:
        if name in loaded:
            return
        f = _latest_template_file(root, name)
        if f is None or not f.is_file():
            raise FileNotFoundError(f"unknown template: {name}")
        t = yaml.safe_load(f.read_text())
        loaded[name] = t
        parent = t.get("extends")
        if parent:
            load(str(parent).split("@", 1)[0])

    try:
        for name in templates:
            load(name)
    except FileNotFoundError as e:
        return {"status": "error", "message": str(e)}

    excluded = {x for t in loaded.values() for x in (t.get("excludes") or {}).get("templates", [])}
    columns: dict[str, dict] = {}
    for name, t in loaded.items():
        if name in excluded:
            continue
        for c in t.get("columns", []) or []:
            onts = sorted({o for v in c.get("validators", []) or []
                           for o in ((v.get("params") or {}).get("ontologies") or [])})
            columns[c["name"]] = {
                "name": c["name"],
                "requirement": c.get("requirement", "optional"),
                "ontologies": onts,
                "allow_not_available": c.get("allow_not_available", True),
                "template": name,
                "description": " ".join(str(c.get("description", "")).split())[:200],
            }
    return {
        "status": "success",
        "templates": [f"{n}@{loaded[n].get('version')}" for n in loaded if n not in excluded],
        "excluded_templates": sorted(excluded),
        "columns": list(columns.values()),
    }


@mcp.tool()
def split_abundance_matrix(
    abundance_file: str,
    output_dir: str,
    first_sample_column: str,
    feature_id_column: str | None = None,
    sample_id_normalization: str = "none",
) -> dict:
    """Split a features-x-samples abundance file into the contract files:

    - <output_dir>/abundance.tsv : feature_id + one numeric column per sample
    - <output_dir>/features.tsv  : feature_id + every non-sample column

    Sample columns are `first_sample_column` and every column after it; all of
    them must be numeric. `feature_id_column` (optional) becomes feature_id;
    without it, row positions F1..Fn are used. `sample_id_normalization`
    (none | strip | casefold | strip_casefold) is applied to sample names.
    """
    try:
        src = _resolve_data_path(abundance_file)
        out_dir = _resolve_data_path(output_dir, must_exist=False)
        out_dir.mkdir(parents=True, exist_ok=True)
        df = pd.read_csv(src, sep=None, engine="python") if src.suffix != ".csv" else pd.read_csv(src)
        if first_sample_column not in df.columns:
            return {"status": "error", "message": f"first_sample_column {first_sample_column!r} not in header"}
        start = list(df.columns).index(first_sample_column)
        sample_cols = list(df.columns[start:])
        non_numeric = [c for c in sample_cols if not pd.api.types.is_numeric_dtype(df[c])]
        if non_numeric:
            return {"status": "error",
                    "message": f"{len(non_numeric)} sample columns are not numeric",
                    "examples": non_numeric[:10]}
        if feature_id_column is not None and feature_id_column not in df.columns:
            return {"status": "error", "message": f"feature_id_column {feature_id_column!r} not in header"}

        feature_ids = (df[feature_id_column].astype(str) if feature_id_column
                       else pd.Series([f"F{i + 1}" for i in range(len(df))]))
        if feature_ids.duplicated().any():
            return {"status": "error", "message": "feature ids are not unique",
                    "examples": feature_ids[feature_ids.duplicated()].head(5).tolist()}

        names = [normalize_sample_id(c, sample_id_normalization) for c in sample_cols]
        if len(set(names)) != len(names):
            return {"status": "error", "message": "sample names collide after normalization"}

        abundance = df[sample_cols].copy()
        abundance.columns = names
        abundance.insert(0, "feature_id", feature_ids.values)
        abundance.to_csv(out_dir / "abundance.tsv", sep="\t", index=False)

        features = df[[c for c in df.columns[:start] if c != feature_id_column]].copy()
        features.insert(0, "feature_id", feature_ids.values)
        features.to_csv(out_dir / "features.tsv", sep="\t", index=False)
        return {
            "status": "success",
            "abundance_file": str(out_dir / "abundance.tsv"),
            "features_file": str(out_dir / "features.tsv"),
            "n_features": len(df),
            "n_samples": len(names),
            "feature_columns": list(features.columns),
            "example_samples": names[:5],
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


def normalize_sample_id(value, mode: str) -> str:
    s = str(value)
    if mode in ("strip", "strip_casefold"):
        s = s.strip()
    if mode in ("casefold", "strip_casefold"):
        s = s.casefold()
    return s


@mcp.tool()
def column_value_counts(path: str, column: str, max_values: int = 50) -> dict:
    """Distinct values of one column with their counts (most frequent first),
    capped at max_values. Use it to see what has to be mapped to ontology terms."""
    try:
        p = _resolve_data_path(path)
        header, rows = _read_table(p)
        if column not in header:
            return {"status": "error", "message": f"column {column!r} not in header"}
        i = header.index(column)
        counts: dict[str, int] = {}
        for r in rows:
            counts[r[i]] = counts.get(r[i], 0) + 1
        ordered = sorted(counts.items(), key=lambda kv: -kv[1])
        return {"status": "success", "column": column, "n_distinct": len(ordered),
                "values": [{"value": v, "count": n} for v, n in ordered[:max_values]],
                "truncated": len(ordered) > max_values}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@mcp.tool()
def rename_sdrf_columns(sdrf_file: str, renames: dict, drop: list | None = None) -> dict:
    """Rename and/or drop SDRF columns, keeping the column order and any
    repeated headers verbatim. `renames` maps old name -> new name."""
    try:
        p = _resolve_data_path(sdrf_file)
        header, rows = _read_table(p)
        missing = [c for c in list(renames) + list(drop or []) if c not in header]
        if missing:
            return {"status": "error", "message": f"columns not in file: {missing}"}
        keep = [i for i, h in enumerate(header) if h not in set(drop or [])]
        new_header = [renames.get(header[i], header[i]) for i in keep]
        _write_tsv(p, new_header, [[r[i] for i in keep] for r in rows])
        return {"status": "success", "file": str(p), "columns": new_header}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@mcp.tool()
def reorder_sdrf_columns(sdrf_file: str) -> dict:
    """Put SDRF columns into the order the spec requires: source name, then
    all characteristics[...] columns, then everything else (assay name,
    technology type, comment[...]) in its current order, and factor value[...]
    columns last. Repeated headers are kept."""
    try:
        p = _resolve_data_path(sdrf_file)
        header, rows = _read_table(p)

        def rank(i: int) -> int:
            h = header[i]
            if h == "source name":
                return 0
            if h.startswith("characteristics["):
                return 1
            if h.startswith("factor value["):
                return 3
            return 2

        order = sorted(range(len(header)), key=lambda i: (rank(i), i))
        _write_tsv(p, [header[i] for i in order], [[r[i] for i in order] for r in rows])
        return {"status": "success", "file": str(p), "columns": [header[i] for i in order]}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@mcp.tool()
def validate_sdrf_official(sdrf_file: str, templates: list[str]) -> dict:
    """Validate an SDRF with the official sdrf-pipelines validator
    (`parse_sdrf validate-sdrf`, ontology checks skipped). Returns the ERROR
    and WARNING lines; status "skipped" if parse_sdrf is not installed."""
    import subprocess  # noqa: PLC0415
    exe = shutil.which("parse_sdrf")
    if exe is None:
        return {"status": "skipped", "message": "parse_sdrf (sdrf-pipelines) is not installed"}
    try:
        p = _resolve_data_path(sdrf_file)
        cmd = [exe, "validate-sdrf", "-s", str(p), "--skip-ontology"]
        for t in templates:
            cmd += ["-t", t]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        lines = (proc.stdout + "\n" + proc.stderr).splitlines()
        errors = [line for line in lines if line.startswith("ERROR")]
        warnings = [line for line in lines if line.startswith("WARNING")]
        return {"status": "invalid" if errors else "valid", "templates": templates,
                "errors": errors[:50], "warnings": warnings[:50]}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# =============================================================================
# Filesystem tools — agent-driven file exploration and manipulation
# These give the agent direct visibility into the DATA_DIR filesystem so it
# can diagnose path issues itself instead of relying on inferred paths.
# =============================================================================


def _resolve_data_path_safe(path: str) -> Path:
    """Resolve a path relative to DATA_DIR, enforcing confinement."""
    root = DATA_DIR.resolve()
    raw = Path(path)
    candidate = (raw if raw.is_absolute() else root / raw).resolve()
    if not candidate.is_relative_to(root):
        raise ValueError(f"Path must be inside DATA_DIR ({root}): {path}")
    return candidate


@mcp.tool()
def list_directory(path: str = ".") -> dict:
    """List files and subdirectories in a directory inside DATA_DIR.

    Returns metadata for each entry (name, type, size, modification time).
    Path is relative to DATA_DIR (default "." lists the DATA_DIR root).

    Returns:
        {status, path, entries: [{name, type, size_bytes, modified_iso}], total_count}
    """
    try:
        dir_path = _resolve_data_path_safe(path)
        if not dir_path.is_dir():
            return {"status": "error", "message": f"Not a directory: {path}"}
        entries = []
        for item in sorted(dir_path.iterdir()):
            try:
                stat = item.stat()
                entries.append({
                    "name": item.name,
                    "type": "directory" if item.is_dir() else "file",
                    "size_bytes": stat.st_size if item.is_file() else None,
                    "modified_iso": stat.st_mtime_iso() if hasattr(stat, 'st_mtime_iso') else None,
                })
            except OSError:
                entries.append({"name": item.name, "type": "unknown", "size_bytes": None, "modified_iso": None})
        return {
            "status": "success",
            "path": str(dir_path),
            "entries": entries,
            "total_count": len(entries),
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


@mcp.tool()
def get_file_info(path: str) -> dict:
    """Get metadata about a file or directory inside DATA_DIR.

    Returns size, type, modification time, and for files: line count (for text).

    Args:
        path: Path relative to DATA_DIR.

    Returns:
        {status, path, type, size_bytes, modified_iso, line_count (files only)}
    """
    try:
        target = _resolve_data_path_safe(path)
        if not target.exists():
            return {"status": "error", "message": f"Not found: {path}"}
        stat = target.stat()
        info = {
            "status": "success",
            "path": str(target),
            "type": "directory" if target.is_dir() else "file",
            "size_bytes": stat.st_size,
            "modified_iso": None,
        }
        # Try to get human-readable modification time
        try:
            import datetime
            info["modified_iso"] = datetime.datetime.fromtimestamp(stat.st_mtime, tz=datetime.timezone.utc).isoformat()
        except Exception:
            info["modified_iso"] = str(stat.st_mtime)
        # For files, estimate line count
        if target.is_file():
            try:
                with open(target, "rb") as f:
                    lines = 0
                    while f.readline(MAX_LINE_READ):
                        lines += 1
                info["line_count"] = lines
            except Exception:
                info["line_count"] = None
        return info
    except Exception as e:
        return {"status": "error", "message": str(e)}


@mcp.tool()
def get_file_size(path: str) -> dict:
    """Get the size of a file in bytes.

    Args:
        path: Path relative to DATA_DIR.

    Returns:
        {status, path, size_bytes} or error.
    """
    try:
        target = _resolve_data_path_safe(path)
        if not target.is_file():
            return {"status": "error", "message": f"Not a file: {path}"}
        return {
            "status": "success",
            "path": str(target),
            "size_bytes": target.stat().st_size,
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


@mcp.tool()
def read_file(path: str, offset: int = 0, max_bytes: int = 10000, max_lines: int = 200) -> dict:
    """Read content from a file inside DATA_DIR.

    Use offset to seek into large files, max_bytes to limit output size,
    and max_lines to limit line count. For large files, call probe_file or
    get_file_info first to understand size, then read in chunks.

    Args:
        path: Path relative to DATA_DIR.
        offset: Byte offset to start reading from (default 0).
        max_bytes: Maximum bytes to return (default 10000).
        max_lines: Maximum lines to return (default 200).

    Returns:
        {status, path, content, total_lines, bytes_read, truncated}
    """
    try:
        target = _resolve_data_path_safe(path)
        if not target.is_file():
            return {"status": "error", "message": f"Not a file: {path}"}
        max_bytes = min(max_bytes, 50000)  # Cap at 50KB
        max_lines = min(max_lines, 500)

        text = ""
        try:
            with open(target, "rb") as f:
                if offset > 0:
                    f.seek(offset)
                raw = f.read(max_bytes * 2)  # Read extra to avoid splitting lines
            text = raw.decode("utf-8", "replace")
        except Exception as e:
            return {"status": "error", "message": f"Read error: {e}"}

        # Enforce max_lines
        lines = text.split("\n")
        if len(lines) > max_lines:
            lines = lines[:max_lines]
            text = "\n".join(lines)
            truncated = True
        else:
            truncated = False

        bytes_read = len(raw) if 'raw' in dir() else len(text.encode("utf-8"))

        return {
            "status": "success",
            "path": str(target),
            "content": text,
            "total_lines": len(lines),
            "bytes_read": bytes_read,
            "truncated": truncated,
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


@mcp.tool()
def read_file_lines(path: str, line_number: int = 1, max_lines: int = 50) -> dict:
    """Read specific lines from a file, identified by 1-based line number.

    Use this for reading specific sections of plan.md or any text file
    without loading the entire file.

    Args:
        path: Path relative to DATA_DIR.
        line_number: 1-based line number to start reading from (default 1).
        max_lines: Maximum number of lines to return (default 50).

    Returns:
        {status, path, content, start_line, end_line, total_lines, truncated}
    """
    try:
        target = _resolve_data_path_safe(path)
        if not target.is_file():
            return {"status": "error", "message": f"Not a file: {path}"}

        lines = target.read_text(encoding="utf-8").split("\n")
        total_lines = len(lines)

        # Convert 1-based line_number to 0-based index
        start_idx = max(0, line_number - 1)
        end_idx = min(start_idx + max_lines, total_lines)
        content = "\n".join(lines[start_idx:end_idx])

        return {
            "status": "success",
            "path": str(target),
            "content": content,
            "start_line": line_number,
            "end_line": end_idx,
            "total_lines": total_lines,
            "truncated": end_idx < total_lines,
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}




if __name__ == "__main__":
    transport = os.environ.get("MCP_TRANSPORT", "stdio").lower()
    if transport in {"http", "streamable-http", "sse"}:
        mcp.run(
            transport=transport,
            host=os.environ.get("MCP_HOST", "0.0.0.0"),
            port=int(os.environ.get("MCP_PORT", "8000")),
        )
    else:
        mcp.run()
