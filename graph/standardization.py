"""Standardization stage: messy raw input -> standardized/ contract.

Runs before inspect_data. Principle: the LLM decides, the MCP tools
(mcp_server/mcp_data.py, called as plain functions) act, deterministic code
checks. No LLM-written code is executed here, so the stage runs in the
multiagent-system container (internet for the OLS ontology search), never in
the network-less sandbox. The raw input directory is only read.

    profile_files   [fixed] bounded MCP inspection tools -> std_profiles
    classify_files  [LLM]   FileRoles
    reshape         [fixed] separator/transpose copies, abundance split, ID
                            normalization, join-coverage checks
                            -> fail: back to classify_files (<= MAX_ATTEMPTS)
    build_sdrf      [fixed] convert_abundance_to_sdrf -> SDRF skeleton
    map_columns     [LLM]   ColumnMapping, checked against the template columns
                            -> rejected: back to map_columns (<= MAX_ATTEMPTS)
    curate_terms    [fixed+LLM] OLS candidates -> TermChoices; accessions not
                            among the candidates are rejected
    validate        [fixed] contract checks + structural + official validator
    write_manifest  [fixed] standardized/manifest.json, standardization_status
    evaluate        [fixed] compare with the ground-truth SDRF, if present
                            (workspace/evaluation/, never shown to agents)
    -> status "failed": END (strict); otherwise inspect_data

Contract (workspace/standardized/):
    metadata.sdrf.tsv  one row per sample, template columns, unknown = "not available"
    abundance.tsv      feature_id + one numeric column per sample (= SDRF source name)
    features.tsv       feature_id + per-feature columns (protein/peptide lists, ...)
    annotation_*.csv   feature annotation files, comma-delimited copies
    manifest.json      StandardizationManifest
"""

from __future__ import annotations

import json
import os
import shutil
from contextlib import contextmanager
from pathlib import Path

import pandas as pd

from agents import standardize_data as llm
from graph.state import MetaproteomicsAnalysisState
from mcp_server import mcp_data as tools
from schemas.schema_standardization import (
    ColumnMapping,
    ColumnProvenance,
    ContractFile,
    FileRoles,
    StandardizationManifest,
)

MAX_ATTEMPTS = 3
MAX_TERM_VALUES = 30
OLS_CANDIDATES = 5
NA = "not available"
RESERVED = {"not available", "not applicable", "normal", "anonymized", "pooled", ""}
DOMAIN_TEMPLATE = "metaproteomics"  # sample-layer templates offered = this one + its children
GROUND_TRUTH_SDRF = (
    Path(__file__).resolve().parent.parent / "ground_truth_benchmarking" / "metaproteomics.sdrf.tsv"
)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
@contextmanager
def _tool_root(root: Path):
    """The MCP file tools only accept paths inside DATA_DIR."""
    previous = tools.DATA_DIR
    tools.DATA_DIR = root
    try:
        yield
    finally:
        tools.DATA_DIR = previous


def _first_all_numeric_column(path: Path) -> str | None:
    df = pd.read_csv(path, sep=None, engine="python", nrows=50)
    numeric = [pd.api.types.is_numeric_dtype(df[c]) for c in df.columns]
    for i in range(len(numeric)):
        if all(numeric[i:]):
            return str(df.columns[i])
    return None


def _skeleton_name(raw: str, existing: list[str]) -> str:
    """Column name convert_abundance_to_sdrf gives a joined metadata column."""
    low = raw.lower()
    match = next((c for c in existing if c in (low, f"characteristics[{low}]")), None)
    return match or (low if "[" in low else f"characteristics[{low}]")


def _inner(column: str) -> str:
    return column[column.index("[") + 1: column.rindex("]")] if "[" in column else column


def _read_sdrf(path: Path) -> tuple[list[str], list[list[str]]]:
    return tools._read_table(path)  # keeps repeated headers verbatim


def compare_sdrf(generated: Path, truth: Path) -> dict:
    """Row/column coverage and per-column agreement of two SDRF files."""
    gen = pd.read_csv(generated, sep="\t", dtype=str, keep_default_na=False)
    ref = pd.read_csv(truth, sep="\t", dtype=str, keep_default_na=False)
    gen_cols = [c for c in gen.columns if not c.rsplit(".", 1)[-1].isdigit()]
    ref_cols = [c for c in ref.columns if not c.rsplit(".", 1)[-1].isdigit()]
    key = "source name"
    gen_ids, ref_ids = set(gen[key]), set(ref[key])
    shared = sorted(gen_ids & ref_ids)
    g = gen.drop_duplicates(key).set_index(key).loc[shared]
    r = ref.drop_duplicates(key).set_index(key).loc[shared]

    def norm(v):
        return str(v).strip().casefold()

    per_column = {}
    for col in sorted((set(gen_cols) & set(ref_cols)) - {key}):
        match = g[col].map(norm) == r[col].map(norm)
        per_column[col] = {
            "agreement_pct": round(100 * match.mean(), 1) if len(match) else None,
            "example_mismatches": [
                {"source name": sid, "generated": g.at[sid, col], "ground_truth": r.at[sid, col]}
                for sid in match[~match].index[:5]
            ],
        }
    scored = [v["agreement_pct"] for v in per_column.values() if v["agreement_pct"] is not None]
    return {
        "generated_file": str(generated),
        "ground_truth_file": str(truth),
        "rows": {
            "generated": len(gen), "ground_truth": len(ref), "shared_samples": len(shared),
            "missing_in_generated": sorted(ref_ids - gen_ids)[:20],
            "extra_in_generated": sorted(gen_ids - ref_ids)[:20],
        },
        "columns": {
            "ground_truth": len(ref_cols), "generated": len(gen_cols), "shared": len(per_column) + 1,
            "missing_in_generated": [c for c in ref_cols if c not in gen_cols],
            "extra_in_generated": [c for c in gen_cols if c not in ref_cols],
        },
        "mean_agreement_shared_columns_pct": round(sum(scored) / len(scored), 1) if scored else None,
        "per_column_agreement": per_column,
    }


# --------------------------------------------------------------------------
# stage
# --------------------------------------------------------------------------
def add_standardization_stage(builder, workspace_dir: Path, input_dir: Path, next_node: str,
                              ground_truth: Path = GROUND_TRUTH_SDRF) -> str:
    """Add the stage's nodes/edges to `builder`; returns the entry node name.
    The stage ends in `next_node`, or END when the status is "failed"."""
    from langgraph.graph import END  # noqa: PLC0415

    std_dir = workspace_dir / "standardized"
    work_dir = workspace_dir / "standardization_work"
    eval_dir = workspace_dir / "evaluation"
    sdrf_path = std_dir / "metadata.sdrf.tsv"
    root = Path(os.path.commonpath([input_dir.resolve(), workspace_dir.resolve()]))

    # ---- profile_files ---------------------------------------------------
    def profile_files(state: MetaproteomicsAnalysisState) -> dict:
        for d in (std_dir, work_dir):
            if d.exists():
                shutil.rmtree(d)
            d.mkdir(parents=True)
        profiles, issues = {}, []
        with _tool_root(root):
            for raw in state["data_raw_paths"]:
                path = Path(raw)
                try:
                    header = tools.header_columns(str(path), 0, 30)
                    profiles[path.name] = {
                        "probe": tools.probe_file(str(path)),
                        "header_first_30": header,
                        "header_last_5": tools.header_columns(
                            str(path), max(0, header.get("total_columns", 5) - 5), 5),
                        "preview": tools.preview_table(str(path), rows=4, col_count=12, cell_chars=40),
                        "first_column": tools.first_column(str(path), max_lines=12),
                        "structural_hints": {
                            "first_all_numeric_column": _first_all_numeric_column(path),
                        },
                    }
                except Exception as exc:  # noqa: BLE001
                    issues.append(f"standardization: could not profile {path.name}: {exc}")
        (work_dir / "profiles.json").write_text(json.dumps(profiles, indent=2, default=str), encoding="utf-8")
        return {"std_profiles": profiles, "std_attempts": 0, "std_feedback": [], "issues": issues}

    # ---- classify_files (LLM) --------------------------------------------
    def classify_files(state: MetaproteomicsAnalysisState) -> dict:
        roles, error = llm.classify_files(state.get("std_profiles") or {}, state.get("std_feedback"))
        attempts = state.get("std_attempts", 0) + 1
        if roles is None:
            return {"file_roles": None, "std_attempts": attempts,
                    "std_feedback": [f"classify_files LLM call failed: {error}"]}
        (work_dir / f"file_roles_attempt{attempts}.json").write_text(roles.model_dump_json(indent=2), encoding="utf-8")
        return {"file_roles": roles, "std_attempts": attempts, "std_feedback": []}

    # ---- reshape (fixed) -------------------------------------------------
    def reshape(state: MetaproteomicsAnalysisState) -> dict:
        roles: FileRoles | None = state.get("file_roles")
        if roles is None:
            return {"std_feedback": state.get("std_feedback") or ["no FileRoles produced"]}
        raw_by_name = {Path(p).name: Path(p) for p in state["data_raw_paths"]}
        problems: list[str] = []
        named = {f.file_name for f in roles.files}
        problems += [f"file {n!r} has no role" for n in raw_by_name if n not in named]
        problems += [f"unknown file {n!r}" for n in named if n not in raw_by_name]
        abundance = [f for f in roles.files if f.role == "abundance_matrix"]
        metadata = [f for f in roles.files if f.role == "sample_metadata"]
        if len(abundance) != 1:
            problems.append(f"exactly one abundance_matrix is required, got {len(abundance)}")
        if len(metadata) > 1:
            problems.append(f"at most one sample_metadata file is supported, got {len(metadata)}")
        if problems:
            return {"std_feedback": problems}

        paths: dict = {"annotations": []}
        with _tool_root(root):
            comma = {}
            for name, src in raw_by_name.items():
                comma[name] = Path(tools.standardize_separator(name, str(src.parent), str(work_dir))["output_path"])

            # sample metadata -> one row per sample, ID column first, IDs normalized
            meta_ids: list[str] = []
            if metadata:
                m = metadata[0]
                mpath = comma[m.file_name]
                if m.orientation == "samples_as_columns":
                    mpath = Path(tools.transpose_data_file(mpath.name, str(work_dir), str(work_dir))["output_path"])
                mdf = pd.read_csv(mpath, dtype=str, keep_default_na=False)
                if m.sample_id_column not in mdf.columns:
                    problems.append(
                        f"sample_id_column {m.sample_id_column!r} not found in {m.file_name} after "
                        f"{m.orientation} handling; available columns: {list(mdf.columns)[:15]}")
                else:
                    ids = mdf[m.sample_id_column].map(
                        lambda v: tools.normalize_sample_id(v, roles.sample_id_normalization))
                    if ids.duplicated().any():
                        problems.append(f"sample IDs in {m.sample_id_column!r} are not unique, e.g. "
                                        f"{ids[ids.duplicated()].head(3).tolist()}")
                    mdf = mdf.drop(columns=[m.sample_id_column])
                    mdf.insert(0, "sample_id", ids)
                    paths["metadata"] = str(work_dir / "metadata_normalized.csv")
                    mdf.to_csv(paths["metadata"], index=False)
                    meta_ids = ids.tolist()

            # abundance -> abundance.tsv + features.tsv
            a = abundance[0]
            if a.first_sample_column is None:
                problems.append("abundance_matrix needs first_sample_column")
            else:
                split = tools.split_abundance_matrix(
                    str(comma[a.file_name]), str(std_dir), a.first_sample_column,
                    a.feature_id_column, roles.sample_id_normalization)
                if split["status"] != "success":
                    problems.append(f"split_abundance_matrix: {split.get('message')} {split.get('examples', '')}")
                else:
                    paths.update(abundance=split["abundance_file"], features=split["features_file"],
                                 n_features=split["n_features"])
                    samples = pd.read_csv(split["abundance_file"], sep="\t", nrows=0).columns[1:].tolist()
                    paths["samples"] = samples
                    if meta_ids:
                        matched = len(set(samples) & set(meta_ids))
                        paths["n_matched"] = matched
                        if matched == 0:
                            problems.append(
                                "no metadata sample ID matches an abundance sample column; e.g. metadata "
                                f"{meta_ids[:3]} vs abundance {samples[:3]}")

            for f in roles.files:
                if f.role == "feature_annotation":
                    target = std_dir / f"annotation_{comma[f.file_name].stem}.csv"
                    shutil.copyfile(comma[f.file_name], target)
                    paths["annotations"].append(str(target))

        if problems:
            return {"std_feedback": problems}
        return {"std_feedback": [], "std_paths": paths}

    def after_reshape(state: MetaproteomicsAnalysisState) -> str:
        if not state.get("std_feedback"):
            return "build_sdrf"
        return "classify_files" if state.get("std_attempts", 0) < MAX_ATTEMPTS else "write_manifest"

    # ---- build_sdrf (fixed) ----------------------------------------------
    def build_sdrf(state: MetaproteomicsAnalysisState) -> dict:
        paths = dict(state["std_paths"])
        with _tool_root(root):
            res = tools.convert_abundance_to_sdrf(
                paths["abundance"], paths.get("metadata"), str(sdrf_path), first_sample_column=1)
            if res["status"] != "success":
                return {"std_feedback": [f"convert_abundance_to_sdrf: {res.get('message')}"],
                        "std_attempts": MAX_ATTEMPTS}
            header, rows = _read_sdrf(sdrf_path)
            tools.annotate_samples(str(sdrf_path), {
                "characteristics[sample name]": [r[0] for r in rows],
            }, output_file=str(sdrf_path))
        meta_cols = {}
        if paths.get("metadata"):
            raw_cols = pd.read_csv(paths["metadata"], nrows=0).columns[1:]
            meta_cols = {_skeleton_name(c, header): c for c in raw_cols}
        paths["metadata_columns"] = meta_cols
        # skeleton columns that already carry values must not be overwritten by a mapping
        header, rows = _read_sdrf(sdrf_path)
        paths["filled_columns"] = [h for i, h in enumerate(header)
                                   if h not in meta_cols and any(r[i] != NA for r in rows)]
        return {"std_paths": paths, "std_attempts": 0, "std_feedback": []}

    # ---- map_columns (LLM) -----------------------------------------------
    def _sample_templates() -> list[dict]:
        listed = tools.list_sdrf_templates()
        if listed.get("status") != "success":
            return []
        return [t for t in listed["templates"]
                if t["name"] == DOMAIN_TEMPLATE or str(t.get("extends") or "").startswith(DOMAIN_TEMPLATE + "@")]

    def map_columns(state: MetaproteomicsAnalysisState) -> dict:
        paths = state["std_paths"]
        meta_cols: dict = paths.get("metadata_columns") or {}
        attempts = state.get("std_attempts", 0) + 1
        if not meta_cols:
            return {"column_mapping": None, "std_attempts": attempts, "std_feedback": []}
        templates = _sample_templates()
        if not templates:
            return {"column_mapping": None, "std_attempts": MAX_ATTEMPTS,
                    "std_feedback": [], "issues": ["standardization: SDRF templates unavailable "
                                                    "(install sdrf-pipelines); metadata columns kept as-is"]}
        with _tool_root(root):
            values = {col: {"raw_name": raw, **{k: v for k, v in tools.column_value_counts(
                str(sdrf_path), col, 10).items() if k in ("n_distinct", "values")}}
                for col, raw in meta_cols.items()}
            template_columns = {}
            for t in templates:
                cols = tools.list_template_columns([tools.TECHNOLOGY_TEMPLATE, t["name"]])
                template_columns[t["name"]] = [
                    {"name": c["name"], "requirement": c["requirement"], "ontologies": c["ontologies"]}
                    for c in cols.get("columns", []) if c["template"] not in ("base", tools.TECHNOLOGY_TEMPLATE)
                ]
        mapping, error = llm.map_columns(values, templates, template_columns, state.get("std_feedback"))
        if mapping is None:
            return {"column_mapping": None, "std_attempts": attempts,
                    "std_feedback": [f"map_columns LLM call failed: {error}"]}

        # deterministic clean-up: SDRF column names are lower case
        for m in mapping.mappings:
            m.target_column = m.target_column.strip()
            if m.target_column.startswith("comment["):
                m.target_column = m.target_column.lower()
        mapping.factor_columns = [f.strip() for f in mapping.factor_columns]
        problems = []
        names = {t["name"] for t in templates}
        if mapping.sample_template not in names:
            problems.append(f"sample_template must be one of {sorted(names)}, got {mapping.sample_template!r}")
        else:
            allowed = {c["name"] for c in tools.list_template_columns(
                [tools.TECHNOLOGY_TEMPLATE, mapping.sample_template]).get("columns", [])}
            seen = set()
            for m in mapping.mappings:
                if m.raw_column not in meta_cols:
                    problems.append(f"raw_column {m.raw_column!r} is not one of {sorted(meta_cols)}")
                if m.target_column not in allowed and not (
                        m.target_column.startswith("comment[") and m.target_column.endswith("]")):
                    problems.append(f"target_column {m.target_column!r} is not a column of "
                                    f"{mapping.sample_template} and not comment[...]")
                if m.target_column in paths.get("filled_columns", []):
                    problems.append(f"target_column {m.target_column!r} already holds pipeline values")
                if m.target_column in seen:
                    problems.append(f"target_column {m.target_column!r} is used twice")
                seen.add(m.target_column)
            for f in mapping.factor_columns:
                if f not in seen:
                    problems.append(f"factor column {f!r} is not one of the mapped target columns")
        (work_dir / f"column_mapping_attempt{attempts}.json").write_text(
            mapping.model_dump_json(indent=2), encoding="utf-8")
        return {"column_mapping": mapping, "std_attempts": attempts, "std_feedback": problems}

    def after_map(state: MetaproteomicsAnalysisState) -> str:
        if state.get("std_feedback") and state.get("std_attempts", 0) < MAX_ATTEMPTS:
            return "map_columns"
        return "curate_terms"

    # ---- curate_terms (fixed + LLM) --------------------------------------
    def curate_terms(state: MetaproteomicsAnalysisState) -> dict:
        mapping: ColumnMapping | None = state.get("column_mapping")
        meta_cols: dict = state["std_paths"].get("metadata_columns") or {}
        issues, provenance, choices_log = [], [], {}
        if mapping is not None and state.get("std_feedback"):
            issues.append("standardization: column mapping still rejected after retries, "
                          f"metadata columns kept unmapped: {state['std_feedback']}")
            mapping = None
        if mapping is None:
            provenance += [ColumnProvenance(column=c, source="raw_column", detail=raw).model_dump()
                           for c, raw in meta_cols.items()]
            return {"column_mapping": None, "std_provenance": provenance, "issues": issues}

        with _tool_root(root):
            template_cols = {c["name"]: c for c in tools.list_template_columns(
                [tools.TECHNOLOGY_TEMPLATE, mapping.sample_template]).get("columns", [])}
            renames = {m.raw_column: m.target_column for m in mapping.mappings if m.raw_column != m.target_column}
            unmapped = [c for c in meta_cols if c not in {m.raw_column for m in mapping.mappings}]
            # a skeleton placeholder with the target's name would collide: drop it if it is empty
            header, rows = _read_sdrf(sdrf_path)
            drop = [t for t in renames.values()
                    if t in header and t not in renames and all(r[header.index(t)] == NA for r in rows)]
            res = tools.rename_sdrf_columns(str(sdrf_path), renames, drop)
            if res["status"] != "success":
                issues.append(f"standardization: rename failed: {res.get('message')}")
                return {"std_provenance": provenance, "issues": issues}
            for m in mapping.mappings:
                provenance.append(ColumnProvenance(column=m.target_column, source="raw_column",
                                                   detail=meta_cols.get(m.raw_column)).model_dump())
            provenance += [ColumnProvenance(column=c, source="raw_column", detail=meta_cols[c]).model_dump()
                           for c in unmapped]

            for m in mapping.mappings:
                col = m.target_column
                onts = (template_cols.get(col) or {}).get("ontologies") or []
                if not onts:
                    continue
                counts = tools.column_value_counts(str(sdrf_path), col, MAX_TERM_VALUES)
                if counts.get("truncated"):
                    issues.append(f"standardization: {col} has more than {MAX_TERM_VALUES} distinct values; "
                                  "ontology curation skipped, raw values kept")
                    continue
                raw_values = [v["value"] for v in counts.get("values", []) if v["value"].strip().casefold() not in RESERVED]
                context = {"other_metadata_columns": {
                    c: [v["value"] for v in tools.column_value_counts(str(sdrf_path), c, 8).get("values", [])]
                    for c in [mm.target_column for mm in mapping.mappings if mm.target_column != col]}}
                queries, _ = llm.expand_values(col, onts, raw_values, context) if raw_values else (None, None)
                terms = {q.raw_value: q.search_terms for q in (queries.queries if queries else [])}
                candidates = {}
                for value in raw_values:
                    found, seen_acc = [], set()
                    for term in [value] + [t for t in terms.get(value, []) if t != value][:3]:
                        for ont in onts[:2]:
                            hit = tools.searchClasses(term, ont, page_size=OLS_CANDIDATES)
                            for r in hit.get("results", []):
                                if r.get("accession") and r["accession"] not in seen_acc:
                                    seen_acc.add(r["accession"])
                                    found.append(r)
                    candidates[value] = found
                choice, error = llm.choose_terms(col, onts, candidates) if raw_values else (None, None)
                if raw_values and choice is None:
                    issues.append(f"standardization: term choice for {col} failed ({error}); raw values kept")
                    continue
                decided = {}
                for c in (choice.choices if choice else []):
                    allowed = {r["accession"]: r["label"] for r in candidates.get(c.raw_value, [])}
                    if c.accession and c.accession in allowed:
                        decided[c.raw_value] = allowed[c.accession]
                    elif c.reserved_word:
                        decided[c.raw_value] = c.reserved_word
                    else:
                        if c.accession:
                            issues.append(f"standardization: rejected {c.accession!r} for {col}={c.raw_value!r} "
                                          "(not among the OLS candidates)")
                        decided[c.raw_value] = NA
                choices_log[col] = {"candidates": candidates,
                                    "choices": [c.model_dump() for c in choice.choices] if choice else [],
                                    "applied": decided}
                header, rows = _read_sdrf(sdrf_path)
                i = header.index(col)
                raw_column = [r[i] for r in rows]
                curated = [decided.get(v, v if v.strip().casefold() in RESERVED else NA) for v in raw_column]
                tools.annotate_samples(str(sdrf_path), {
                    col: curated, f"comment[original {_inner(col)}]": raw_column,
                }, output_file=str(sdrf_path))
                provenance.append(ColumnProvenance(column=col, source="ontology_lookup",
                                                   detail=f"OLS {onts[:2]}").model_dump())
                provenance.append(ColumnProvenance(column=f"comment[original {_inner(col)}]",
                                                   source="raw_column", detail=meta_cols.get(m.raw_column)).model_dump())

            header, rows = _read_sdrf(sdrf_path)
            factors = {}
            for f in mapping.factor_columns:
                if f in header:
                    factors[f"factor value[{_inner(f)}]"] = [r[header.index(f)] for r in rows]
                    provenance.append(ColumnProvenance(column=f"factor value[{_inner(f)}]", source="derived",
                                                       detail=f"copy of {f}").model_dump())
            if factors:
                tools.annotate_samples(str(sdrf_path), factors, output_file=str(sdrf_path))
        (work_dir / "term_choices.json").write_text(json.dumps(choices_log, indent=2, default=str), encoding="utf-8")
        return {"std_provenance": provenance, "issues": issues}

    # ---- validate (fixed) ------------------------------------------------
    def validate(state: MetaproteomicsAnalysisState) -> dict:
        mapping: ColumnMapping | None = state.get("column_mapping")
        sample_template = mapping.sample_template if mapping else DOMAIN_TEMPLATE
        templates = [tools.TECHNOLOGY_TEMPLATE, sample_template]
        with _tool_root(root):
            listed = tools.list_template_columns(templates)
            versions = listed.get("templates", [])
            # required template columns the raw data cannot fill: present, but "not available"
            header, _ = _read_sdrf(sdrf_path)
            missing_required = {c["name"]: NA for c in listed.get("columns", [])
                                if c["requirement"] == "required" and c["name"] not in header
                                and c["name"] != "comment[sdrf template]"}
            if missing_required:
                tools.annotate_samples(str(sdrf_path), missing_required, output_file=str(sdrf_path))
            tools.annotate_samples(str(sdrf_path), {"comment[sdrf version]": tools.SDRF_TARGET_VERSION},
                                   output_file=str(sdrf_path))
            header, _ = _read_sdrf(sdrf_path)
            if "comment[sdrf template]" not in header:
                for v in versions:
                    name, version = v.split("@", 1)
                    tools.annotate_samples(str(sdrf_path), {"comment[sdrf template]": f"{name} v{version}"},
                                           output_file=str(sdrf_path), allow_repeated_columns=True)
            tools.reorder_sdrf_columns(str(sdrf_path))
            header, rows = _read_sdrf(sdrf_path)
            contract_errors = []
            source = [r[0] for r in rows]
            samples = state["std_paths"]["samples"]
            if len(set(source)) != len(source):
                contract_errors.append("SDRF source name is not unique")
            if source != samples:
                contract_errors.append("SDRF rows and abundance.tsv sample columns differ "
                                       f"({len(source)} vs {len(samples)})")
            structural = tools.validate_sdrf(str(sdrf_path))
            official = tools.validate_sdrf_official(str(sdrf_path), templates)
        if structural.get("status") != "valid":
            contract_errors += [f"structural: {e}" for e in structural.get("errors", [])[:10]]
        validation = {"contract_errors": contract_errors, "structural": structural, "official": official,
                      "templates": versions, "added_required_columns": sorted(missing_required)}
        (std_dir / "validation.json").write_text(json.dumps(validation, indent=2), encoding="utf-8")
        if contract_errors:
            status = "failed"
        elif official.get("status") == "valid":
            status = "complete"
        else:
            status = "partial"
        return {"sdrf_validation": validation, "standardization_status": status}

    # ---- write_manifest (fixed) ------------------------------------------
    def write_manifest(state: MetaproteomicsAnalysisState) -> dict:
        paths = state.get("std_paths") or {}
        status = state.get("standardization_status") or "failed"
        issues = list(state.get("std_feedback") or []) if status == "failed" or not paths else []
        if not paths:
            status = "failed"
            issues.insert(0, "standardization failed before the contract was built")
        files, not_available, n_meta = [], [], None
        if sdrf_path.is_file() and paths:
            header, rows = _read_sdrf(sdrf_path)
            not_available = [h for i, h in enumerate(header) if all(r[i] == NA for r in rows)]
            files.append(ContractFile(path=str(sdrf_path), kind="sdrf", n_rows=len(rows), n_columns=len(header),
                                      description="SDRF sample metadata: one row per sample, source name = "
                                                  "abundance sample column; unknown values are 'not available'"))
            n_meta = paths.get("n_matched")
        if paths.get("abundance"):
            files.append(ContractFile(path=paths["abundance"], kind="abundance", n_rows=paths.get("n_features"),
                                      n_columns=len(paths.get("samples", [])) + 1,
                                      description="feature_id + one numeric intensity column per sample "
                                                  "(column names = SDRF source name)"))
            files.append(ContractFile(path=paths["features"], kind="features", n_rows=paths.get("n_features"),
                                      description="feature_id + per-feature columns from the abundance file "
                                                  "(e.g. protein / peptide lists)"))
        for a in paths.get("annotations", []):
            files.append(ContractFile(path=a, kind="annotation",
                                      description="feature annotation (taxonomy/function), comma-delimited; "
                                                  "join to features.tsv not yet standardized"))
        samples = paths.get("samples", [])
        meta_ids = set()
        if paths.get("metadata"):
            meta_ids = set(pd.read_csv(paths["metadata"], dtype=str, usecols=[0]).iloc[:, 0])
        provenance = list(state.get("std_provenance") or [])
        provenance += [ColumnProvenance(column=c, source="not_available",
                                        detail="required by the template, not in the raw files").model_dump()
                       for c in (state.get("sdrf_validation") or {}).get("added_required_columns", [])]
        manifest = StandardizationManifest(
            status=status,
            standardized_dir=str(std_dir),
            files=files,
            templates=(state.get("sdrf_validation") or {}).get("templates", []),
            n_samples=len(samples) or None,
            n_samples_with_metadata=n_meta,
            unmatched_samples_example=[s for s in samples if s not in meta_ids][:10] if meta_ids else [],
            file_roles=state.get("file_roles"),
            column_mapping=state.get("column_mapping"),
            provenance=provenance,
            not_available_columns=not_available,
            validation=state.get("sdrf_validation") or {},
            issues=issues,
        )
        std_dir.mkdir(parents=True, exist_ok=True)
        (std_dir / "manifest.json").write_text(manifest.model_dump_json(indent=2), encoding="utf-8")
        result = {"standardization_manifest": manifest, "standardization_status": status,
                  "standardized_files": [f.path for f in files if f.kind != "sdrf"] + (
                      [str(sdrf_path)] if sdrf_path.is_file() and paths else []),
                  "sdrf_path": str(sdrf_path) if sdrf_path.is_file() and paths else None}
        if status == "failed":
            result["issues"] = [f"standardization failed: {i}" for i in issues] or ["standardization failed"]
        return result

    # ---- evaluate (fixed) ------------------------------------------------
    def evaluate(state: MetaproteomicsAnalysisState) -> dict:
        if not ground_truth.is_file() or not state.get("sdrf_path"):
            return {"sdrf_comparison": None}
        try:
            comparison = compare_sdrf(Path(state["sdrf_path"]), ground_truth)
        except Exception as exc:  # noqa: BLE001
            return {"sdrf_comparison": None, "issues": [f"evaluation failed: {exc}"]}
        eval_dir.mkdir(parents=True, exist_ok=True)
        (eval_dir / "sdrf_comparison.json").write_text(json.dumps(comparison, indent=2), encoding="utf-8")
        return {"sdrf_comparison": comparison}

    def after_evaluate(state: MetaproteomicsAnalysisState) -> str:
        return END if state.get("standardization_status") == "failed" else next_node

    for name, fn in [("profile_files", profile_files), ("classify_files", classify_files),
                     ("reshape", reshape), ("build_sdrf", build_sdrf), ("map_columns", map_columns),
                     ("curate_terms", curate_terms), ("validate_sdrf", validate),
                     ("write_manifest", write_manifest), ("evaluate", evaluate)]:
        builder.add_node(name, fn)
    builder.add_edge("profile_files", "classify_files")
    builder.add_edge("classify_files", "reshape")
    builder.add_conditional_edges("reshape", after_reshape, ["build_sdrf", "classify_files", "write_manifest"])
    builder.add_conditional_edges(
        "build_sdrf", lambda st: "write_manifest" if st.get("std_feedback") else "map_columns",
        ["map_columns", "write_manifest"])
    builder.add_conditional_edges("map_columns", after_map, ["map_columns", "curate_terms"])
    builder.add_edge("curate_terms", "validate_sdrf")
    builder.add_edge("validate_sdrf", "write_manifest")
    builder.add_edge("write_manifest", "evaluate")
    builder.add_conditional_edges("evaluate", after_evaluate, [next_node, END])
    return "profile_files"
