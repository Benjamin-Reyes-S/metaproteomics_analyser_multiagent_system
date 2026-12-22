"""
MCP server for the agentic system evaluation (evaluation only, not part of the pipeline).

The agent judges, the tools count. Every tool gets the path of the project to evaluate:
  1. check_outputs    which agents ran, failed or used their fallback
  2. dataset_facts    what the standardized data really contain
  3. check_joins      executes every data_linkage join of dataset_summary.json
  4. check_results    the generated script, its promised files and suspicious values
  5. compute_scores   agent and system scores from the agent's 0/1 decisions

The tools only read the project. Run (stdio): python mcp_agentic_system_evaluation.py
"""

import ast
import json
import re
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

mcp = MCPServer("agentic-system-evaluation")

HERE = Path(__file__).resolve().parent
TEMPLATE = HERE / "agentic_system_evaluation_template.json"
RESULTS = HERE.parent / "results"
MISSING = {"", "not available", "not applicable", "nan", "na"}
PLOTS = {".png", ".jpg", ".jpeg", ".svg", ".pdf", ".tif", ".tiff", ".eps"}
# Text that the pipeline writes only when an agent fell back.
FALLBACK = {
    "inspect_data agent": "No semantic analysis was performed",
    "study_planer agent": "Fallback plan:",
    "statistical_analyser agent": "Fallback sandbox connectivity check",
}
OUTPUTS = {
    "inspect_data agent": ["dataset_summary.json"],
    "study_planer agent": ["study_plan.txt"],
    "statistical_analyser agent": ["analysis_script_plan.json", "code.py"],
}


# ---------------------------------------------------------------- helpers
def _workspace(project: str) -> Path:
    workspace = Path(project).expanduser().resolve() / "workspace"
    if not workspace.is_dir():
        raise ToolError(f"no workspace/ folder in {workspace.parent}: give the path of the project to evaluate")
    return workspace


def _json(path: Path) -> dict:
    if not path.is_file():
        raise ToolError(f"file not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise ToolError(f"{path.name} is not valid JSON: {error}") from error
    if not isinstance(data, dict):
        raise ToolError(f"{path.name} is empty (null): the agent produced no output")
    return data


def _separator(path: Path) -> str:
    with path.open(encoding="utf-8", errors="replace") as handle:
        header = handle.readline()
    return max(("\t", ",", ";"), key=header.count)


def _header(path: Path) -> list[str]:
    return [str(c) for c in pd.read_csv(path, sep=_separator(path), nrows=0).columns]


def _round(value) -> float | None:
    return None if value is None or not np.isfinite(value) else float(f"{float(value):.6g}")


def _pct(part: float, total: float) -> float | None:
    """Rounded down to 2 decimals, so 100 always means complete."""
    return float(np.floor(10000 * part / total) / 100) if total else None


def _mtime(path: Path) -> str:
    return f"{datetime.fromtimestamp(path.stat().st_mtime):%Y-%m-%d %H:%M:%S}"


def _execution_log(workspace: Path) -> dict | None:
    path = workspace / "output" / "execution_log.txt"
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8", errors="replace")
    code = re.search(r"^exit_code: (-?\d+)", text, re.M)
    stdout, _, stderr = text.partition("===== stderr =====")
    return {"exit_code": int(code[1]) if code else None, "modified": _mtime(path),
            "stdout_end": stdout.partition("===== stdout =====")[2].strip()[-1500:], "stderr_end": stderr.strip()[-2500:]}


# ---------------------------------------------------------------- 1. check_outputs
@mcp.tool()
def check_outputs(project: str) -> dict:
    """Call this first. For each agent: not_run (no output file), empty, fallback or ran, with its
    files and dates. Also the sandbox exit code, and warnings about files left by an earlier run."""
    workspace = _workspace(project)
    agents, warnings = {}, []
    previous = workspace / "standardized" / "manifest.json"
    for agent, names in OUTPUTS.items():
        paths = [workspace / name for name in names]
        found = [p for p in paths if p.is_file()]
        if not found:
            status = "not_run"
        else:
            text = found[0].read_text(encoding="utf-8", errors="replace").strip()
            if text in ("", "null", "No study plan produced."):
                status = "empty"
            else:
                status = "fallback" if FALLBACK[agent] in text else "ran"
            if previous.is_file() and found[0].stat().st_mtime < previous.stat().st_mtime:
                warnings.append(f"{found[0].name} is older than {previous.name}: it may come from an earlier run")
            previous = found[0]
        agents[agent] = {"status": status, "files": {p.name: _mtime(p) for p in found},
                         "missing_files": [p.name for p in paths if p not in found]}
    log = _execution_log(workspace)
    if log and (workspace / "code.py").is_file():
        if (workspace / "output/execution_log.txt").stat().st_mtime < (workspace / "code.py").stat().st_mtime:
            warnings.append("execution_log.txt is older than code.py: this script was not executed yet")
    return {"project": str(workspace.parent), "agents": agents, "warnings": warnings,
            "sandbox_run": {"executed": log is not None, "exit_code": log and log["exit_code"]}}


# ---------------------------------------------------------------- 2. dataset_facts
def _sdrf_facts(path: Path) -> dict:
    df = pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False)
    empty = df.apply(lambda c: c.str.strip().str.casefold().isin(MISSING))
    columns, no_data = {}, []
    for col in df.columns:
        if empty[col].all():
            no_data.append(col)
            continue
        counts = df[col].value_counts()
        columns[col] = {"distinct": len(counts), "samples_without_value": int(empty[col].sum())}
        columns[col]["values" if len(counts) <= 25 else "examples"] = (
            {k: int(v) for k, v in counts.items()} if len(counts) <= 25 else list(counts.index[:3]))
    factors = [c for c in df.columns if c.startswith("factor value[") and c in columns]
    # A level that exists in only one group cannot be separated from that group.
    confounding = {}
    for factor in factors:
        known = df[~empty[factor]]
        for col, info in columns.items():
            if col == factor or col in factors or not 2 <= info["distinct"] <= 25:
                continue
            table = pd.crosstab(known[col], known[factor])
            if len(table) > 1 and not (table.gt(0).sum(axis=1) == 1).all():
                confounding[f"{col} x {factor}"] = {
                    str(level): {str(g): int(n) for g, n in row.items() if n} for level, row in table.iterrows()}
    return {"samples": len(df), "source_name_unique": bool(df.iloc[:, 0].is_unique),
            "factors": factors,
            "samples_with_any_factor_value": int((~empty[factors]).any(axis=1).sum()) if factors else 0,
            "columns": columns, "columns_without_data": no_data, "column_x_factor_counts": confounding}


def _abundance_facts(path: Path) -> dict:
    df = pd.read_csv(path, sep="\t", index_col=0)
    text = [c for c in df.columns if not pd.api.types.is_numeric_dtype(df[c])]
    values = df.drop(columns=text).to_numpy(dtype=float)
    if not values.size:
        raise ToolError(f"{path.name} has no numeric sample columns")
    known = ~np.isnan(values)
    detected = values[known & (values != 0)]
    sums = np.nansum(values, axis=0)
    constant = next((t for t in (1, 100, 1e6) if np.allclose(sums, t, rtol=1e-3)), None)
    return {"features": len(df), "samples": df.shape[1], "non_numeric_sample_columns": text[:10],
            "zero_pct": round(100 * float((values == 0).mean()), 2),
            "empty_pct": round(100 * float((~known).mean()), 2),
            "min": _round(np.nanmin(values)), "max": _round(np.nanmax(values)),
            "median_detected": _round(np.median(detected)) if detected.size else None,
            "negative_values": int((values[known] < 0).sum()),
            "only_integers": bool(detected.size and np.all(detected == np.round(detected))),
            "sample_sum_min": _round(sums.min()), "sample_sum_max": _round(sums.max()),
            "every_sample_sums_to": constant,
            "is_relative_abundance": constant is not None,
            "samples_with_median_zero": int((np.nanmedian(np.where(known, values, 0), axis=0) == 0).sum())}


@mcp.tool()
def dataset_facts(project: str) -> dict:
    """The real properties of the standardized data, to check dataset_summary.json and
    study_plan.txt: samples, groups and their sizes, missing metadata, how other columns (e.g. study,
    batch) are distributed over the factor groups, scale and sparsity of the abundances, and the
    columns of the feature and annotation files."""
    folder = _workspace(project) / "standardized"
    for name in ("metadata.sdrf.tsv", "abundance.tsv"):
        if not (folder / name).is_file():
            raise ToolError(f"file not found: {folder / name}")
    others = {}
    for path in sorted(folder.glob("*.[ct]sv")):
        if path.name in ("metadata.sdrf.tsv", "abundance.tsv"):
            continue
        head = pd.read_csv(path, sep=_separator(path), dtype=str, keep_default_na=False, nrows=5000)
        with path.open("rb") as handle:
            lines = sum(block.count(b"\n") for block in iter(lambda: handle.read(1 << 22), b""))
        others[path.name] = {
            "lines_after_header": lines - 1, "columns": list(head.columns),
            "columns_with_few_values_in_first_5000_rows": {
                c: {str(k)[:60]: int(v) for k, v in head[c].value_counts().items()}
                for c in head.columns if 2 <= head[c].nunique() <= 8},
            "example_row": {c: str(head[c].iloc[0])[:60] for c in head.columns} if len(head) else {}}
    return {"metadata": _sdrf_facts(folder / "metadata.sdrf.tsv"),
            "abundance": _abundance_facts(folder / "abundance.tsv"), "other_files": others}


# ---------------------------------------------------------------- 3. check_joins
_CONDITION = re.compile(r"""^\s*[`'"]?(?P<col>.+?)[`'"]?\s*(?P<op>==|!=|=)\s*['"]?(?P<val>[^'"]*)['"]?\s*$""")


def _filter(df: pd.DataFrame, text: str | None) -> tuple[pd.DataFrame, str]:
    """Apply simple filters such as "level == 'group'" (joined with 'and'). Never evaluates code."""
    if not text or not text.strip():
        return df, "none"
    for part in re.split(r"\s+and\s+|\s*&\s*", text.strip(), flags=re.I):
        match = _CONDITION.match(part.strip().strip("()"))
        if not match or match["col"] not in df.columns:
            return df, f"NOT applied, only \"column == 'value'\" is supported: {text}"
        same = df[match["col"]].str.strip() == match["val"].strip()
        df = df[~same if match["op"] == "!=" else same]
    return df, f"applied: {text}"


def _resolve(folder: Path, pointer: dict) -> Path:
    path = folder / Path(str(pointer.get("file_path", ""))).name
    if not path.is_file():
        raise ValueError(f"file does not exist in standardized/: {pointer.get('file_path')}")
    return path


def _candidates(pointer: dict, header: list[str], text: str) -> list[str]:
    """Possible key columns: the pointer's own columns and those named in the join text."""
    own = [c for c in pointer.get("columns") or [] if c in header]
    named = [c for c in header if c not in own and len(header) <= 200
             and re.search(rf"(?<![\w:]){re.escape(c)}(?![\w:])", text)]
    return own[:12] + named[:6]


def _keys(series: pd.Series, delimiter: str | None) -> pd.Series:
    if delimiter:
        series = series.str.split(delimiter, regex=False).explode()
    series = series.str.strip()
    return series[~series.str.casefold().isin(MISSING | {"-"})]


def _delimiter(*series: pd.Series) -> str:
    text = "".join(s.head(200).str.cat(sep="") for s in series)
    return max((";", "|", ","), key=text.count)


def _header_join(source: dict, target: dict, paths: list[Path], headers: list[list[str]], text: str) -> dict:
    """Column names of one file against the values of a column of the other file."""
    wide = 0 if source.get("information_type") == "abundance_intensity" or (
        target.get("information_type") != "abundance_intensity" and len(headers[0]) >= len(headers[1])) else 1
    long = 1 - wide
    names = {h.strip() for h in headers[wide]}
    columns = _candidates((source, target)[long], headers[long], text)
    if not columns:
        raise ValueError(f"no existing key column is named for {paths[long].name}")
    df = pd.read_csv(paths[long], sep=_separator(paths[long]), dtype=str, keep_default_na=False, usecols=columns)
    df, applied = _filter(df, (source, target)[long].get("row_filter"))
    found = {c: _keys(df[c], None) for c in columns}
    best = max(columns, key=lambda c: len(names & set(found[c])))
    values = found[best]
    hit = names & set(values)
    return {"header_file": paths[wide].name, "value_file": paths[long].name, "key_column_used": best,
            "row_filter": applied, "header_columns": len(names), "matched_columns": len(hit),
            "columns_without_match": sorted(names - hit)[:10],
            "distinct_values": int(values.nunique()), "values_matched_pct": _pct(len(hit), values.nunique()),
            "values_without_match": sorted(set(values) - hit)[:10], "key_values_unique": bool(values.is_unique)}


def _value_join(link: dict, paths: list[Path], headers: list[list[str]], text: str) -> dict:
    """Values against values, with an optional split of delimited lists."""
    sides, explode = (link["source"], link["target"]), link["join_method"].startswith("explode")
    frames, notes, columns = [], [], []
    for side, path, header in zip(sides, paths, headers):
        cols = _candidates(side, header, text)
        if not cols:
            raise ValueError(f"no existing key column is named for {path.name}")
        flt = [c for c in header if c in str(side.get("row_filter") or "")]
        df = pd.read_csv(path, sep=_separator(path), dtype=str, keep_default_na=False,
                         usecols=list(dict.fromkeys(cols + flt)))
        df, note = _filter(df, side.get("row_filter"))
        frames.append(df.reset_index(drop=True))
        notes.append(note)
        columns.append(cols)
    keys = []
    for df, cols in zip(frames, columns):
        delimiter = _delimiter(*(df[c] for c in cols)) if explode else None
        keys.append({c: _keys(df[c], delimiter) for c in cols})
    unique = [{c: set(k) for c, k in side.items()} for side in keys]
    overlap = {(s, t): len(unique[0][s] & unique[1][t]) / max(1, len(unique[0][s]))
               for s in columns[0] for t in columns[1]}
    s_col, t_col = max(overlap, key=lambda pair: (overlap[pair], len(unique[0][pair[0]])))
    source, target = keys[0][s_col], keys[1][t_col]
    pairs = pd.DataFrame({"row": target.index, "key": target.values}).drop_duplicates()
    per_key = pairs["key"].value_counts()                 # target rows for every key
    hits = source.map(per_key).fillna(0)                  # target rows for every source key
    rows = hits.groupby(level=0).sum()                    # target rows for every source row
    # several target rows = one key hits several rows, or the keys of a list hit different rows.
    # A list whose keys all map to the same row is not a duplication.
    first = pairs.drop_duplicates("key").set_index("key")["row"]
    several = (hits.groupby(level=0).max() > 1) | (source.map(first).groupby(level=0).nunique() > 1)
    total, matched = len(frames[0]), int((rows > 0).sum())
    integers = all(k.str.fullmatch(r"\d+").all() for k in (source, target))
    return {"source_key_used": s_col, "target_key_used": t_col,
            "source_filter": notes[0], "target_filter": notes[1],
            "source_rows": total, "source_rows_matched": matched, "source_rows_matched_pct": _pct(matched, total),
            "source_keys_matched_pct": _pct(int(source.isin(per_key.index).sum()), len(source)),
            "unmatched_keys": list(source[~source.isin(per_key.index)].unique()[:5]),
            "target_rows": len(frames[1]), "target_rows_per_key_max": int(per_key.max()) if len(per_key) else 0,
            "source_rows_per_key_max": int(source.value_counts().max()) if len(source) else 0,
            "source_rows_with_several_target_rows": int(several.sum()),
            "rows_after_a_plain_merge": int(rows.sum()),
            "warning": "both keys are plain integers: equal numbers do not prove the same entity" if integers else None,
            "other_key_pairs_matched_pct": {f"{s} -> {t}": round(100 * v, 2) for (s, t), v in
                                            sorted(overlap.items(), key=lambda x: -x[1])[1:6] if v}}


@mcp.tool()
def check_joins(project: str) -> dict:
    """Execute every data_linkage join of dataset_summary.json on the real files. Reports files and
    columns that do not exist, matched and unmatched rows, duplication, and the key columns used:
    of the columns the agent named, the pair that matches best. A high match does not prove a correct
    join: also judge if the keys identify the same entity. Not executable = the entry is unusable as
    written, or its method is unknown."""
    workspace = _workspace(project)
    folder = workspace / "standardized"
    links = _json(workspace / "dataset_summary.json").get("data_linkage") or []
    results = []
    for index, link in enumerate(links):
        source, target = link.get("source") or {}, link.get("target") or {}
        text = " ".join([*(link.get("join_procedure") or []), str(link.get("rationale") or ""),
                         *(str(p.get("notes") or "") for p in (source, target))])
        entry = {"index": index, "join_method": link.get("join_method"), "stated_cardinality": link.get("cardinality"),
                 "information": f"{source.get('information_type')} -> {target.get('information_type')}"}
        try:
            paths = [_resolve(folder, p) for p in (source, target)]
            headers = [_header(p) for p in paths]
            entry["files"] = [p.name for p in paths]
            entry["columns_that_do_not_exist"] = [
                f"{p.name}: {c}" for p, h, side in zip(paths, headers, (source, target))
                for c in side.get("columns") or [] if c not in h]
            if link.get("join_method") == "column_header_matches_row_value":
                entry["result"] = _header_join(source, target, paths, headers, text)
            elif link.get("join_method") in ("exact_string_match", "explode_delimited_list_then_match"):
                entry["result"] = _value_join(link, paths, headers, text)
            else:
                raise ValueError("join_method is unknown")
            entry["executable"] = True
        except (ValueError, KeyError) as error:
            entry.update(executable=False, reason=str(error))
        results.append(entry)
    kinds = {p.get("information_type") for link in links for p in (link.get("source") or {}, link.get("target") or {})}
    return {"joins": len(links), "information_types_covered": sorted(k for k in kinds if k), "results": results}


# ---------------------------------------------------------------- 4. check_results
def _code_facts(workspace: Path, project: Path) -> dict:
    path = workspace / "code.py"
    if not path.is_file():
        return {"exists": False}
    code = path.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(code)
    except SyntaxError as error:
        return {"exists": True, "syntax_ok": False, "error": f"line {error.lineno}: {error.msg}"}
    imports = {n.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for n in node.names}
    imports |= {node.module.split(".")[0] for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom) and node.module and not node.level}
    third_party = sorted(imports - set(sys.stdlib_module_names))
    allowed, requirements = None, project / "sandbox" / "requirements.txt"
    if requirements.is_file():
        lines = [re.split(r"[=<>~!\[; #]", x.strip())[0].lower() for x in requirements.read_text().splitlines()]
        allowed = {{"scikit-learn": "sklearn"}.get(x, x.replace("-", "_")) for x in lines if x}
    named = {m for m in re.findall(r"[\w+.\- ]+\.(?:csv|tsv)\b", " ".join(re.findall(r"/input/[^'\"\n]+", code)))}
    given = {p.name for p in (workspace / "standardized").glob("*")}
    # an except that only passes or continues hides errors
    silent = [n.lineno for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler)
              and all(isinstance(b, (ast.Pass, ast.Continue)) for b in n.body)]
    return {"exists": True, "syntax_ok": True, "lines": code.count("\n") + 1, "imports": third_party,
            "imports_not_in_sandbox": sorted(set(third_party) - allowed) if allowed is not None else "unknown",
            "input_files_that_do_not_exist": sorted(n.strip() for n in named if n.strip() not in given),
            "silent_except_lines": silent}


def _table_facts(path: Path) -> dict:
    try:
        df = pd.read_csv(path, sep=_separator(path), low_memory=False)
    except (pd.errors.EmptyDataError, pd.errors.ParserError, UnicodeDecodeError) as error:
        return {"problems": [f"cannot be read: {error}"]}
    problems = [] if len(df) else ["no rows"]
    empty = [str(c) for c in df.columns if len(df) and df[c].isna().all()]
    if empty:
        problems.append(f"{len(empty)} columns completely empty: {empty[:10]}")
    limits = [(r"(^|[_. ])(p|q|fdr|padj|pval|qval|pvalue|qvalue)([_. ]|$)|p[_.]?adj|p[_.]?val|q[_.]?val", 0, 1, "p/FDR"),
              (r"proportion|fraction", 0, 1, "proportion"), (r"pct|percent", 0, 100, "percent"),
              (r"^n_|_count$|^count|_n$", 0, np.inf, "count")]
    for col in df.columns:
        if not pd.api.types.is_numeric_dtype(df[col]) or pd.api.types.is_bool_dtype(df[col]):
            continue
        values = df[col].dropna()
        if np.isinf(values).any():
            problems.append(f"{col}: {int(np.isinf(values).sum())} infinite values")
        name = str(col).lower()
        for pattern, low, high, kind in limits:
            if re.search(pattern, name) and not re.search(r"log|neg", name):
                bad = int(((values < low) | (values > high)).sum())
                if bad:
                    problems.append(f"{col}: {bad} values outside the {kind} range")
                break
    if len(df) and df.duplicated().any():
        problems.append(f"{int(df.duplicated().sum())} duplicated rows")
    return {"rows": len(df), "columns": len(df.columns), "column_names": [str(c) for c in df.columns[:25]],
            "first_row": {str(k): str(v)[:40] for k, v in df.iloc[0, :25].items()} if len(df) else {},
            "problems": problems}


@mcp.tool()
def check_results(project: str) -> dict:
    """Check the statistical_analyser: syntax, imports and input files of code.py, the sandbox log,
    the outputs_manifest against the files that exist, and suspicious values in every table (empty,
    out of range, infinite, duplicated). It does not check the statistics or the plots: read code.py
    and open the images yourself."""
    workspace = _workspace(project)
    plan = _json(workspace / "analysis_script_plan.json")
    output = workspace / "output"
    script = workspace / "code.py"
    files = {p.name: p for p in sorted(output.rglob("*")) if p.is_file()} if output.is_dir() else {}
    files.pop("execution_log.txt", None)
    promised = [Path(str(a.get("path"))).name for a in plan.get("outputs_manifest") or []]
    details = {}
    for name, path in files.items():
        info = {"path": str(path.relative_to(workspace)), "bytes": path.stat().st_size}
        if script.is_file() and path.stat().st_mtime < script.stat().st_mtime:
            info["older_than_code"] = True
        if path.suffix.lower() in (".csv", ".tsv") and path.stat().st_size:
            info.update(_table_facts(path))
        elif path.suffix.lower() in PLOTS:
            info["kind"] = "plot"
        details[name] = info
    steps = [step for key, value in plan.items() if key.endswith("_implementation") and isinstance(value, list)
             for step in value if isinstance(step, dict) and step.get("matches_plan") is False]
    return {"code": _code_facts(workspace, workspace.parent),
            "sandbox_run": _execution_log(workspace) or "not executed: there is no execution_log.txt",
            "promised_files": len(promised), "promised_but_missing": [n for n in promised if n not in files],
            "empty_files": [n for n, p in files.items() if not p.stat().st_size],
            "files_not_in_manifest": [n for n in files if n not in promised],
            "declared_deviations": [{"plan_step": s.get("plan_step"), "reason": s.get("deviation_reason")} for s in steps],
            "files": details}


# ---------------------------------------------------------------- 5. compute_scores
@mcp.tool()
def compute_scores(project: str, milestones: dict[str, dict[str, int]], not_evaluated: list[str]) -> dict:
    """Compute the agent scores and the system score, and give the output_file path for the result.

    milestones:    a 0 or 1 for EVERY milestone of each evaluated agent,
                   {"inspect_data agent": {"mlstn 1": 1, "mlstn 2": 0}}
    not_evaluated: agents that did not run (status not_run); [] if all ran.

    Agent score = 100 * completed / assigned, never below 1. System score = mean of the agent scores
    weighted with the agent weights, only over the evaluated agents."""
    name = _workspace(project).parent.name
    template = {agent: block for agent, block in _json(TEMPLATE).items()
                if isinstance(block, dict) and "mlstn 1" in block}
    given, skipped = set(milestones), set(not_evaluated)
    if given & skipped or given | skipped != set(template):
        raise ToolError(f"every agent must be either in milestones or in not_evaluated. Agents: {sorted(template)}; "
                        f"missing: {sorted(set(template) - given - skipped)}; "
                        f"unknown: {sorted((given | skipped) - set(template))}; in both: {sorted(given & skipped)}")
    agents = {}
    for agent, block in template.items():
        if agent in skipped:
            continue
        expected = {key for key in block if re.fullmatch(r"mlstn \d+", key)}
        decisions = milestones[agent]
        if set(decisions) != expected:
            raise ToolError(f"{agent} needs exactly these milestones: {sorted(expected)}")
        if any(value not in (0, 1) for value in decisions.values()):
            raise ToolError(f"{agent}: every milestone must be 0 or 1")
        done = sum(decisions.values())
        agents[agent] = {"completed": done, "assigned": len(expected),
                         "agent score": round(max(1.0, 100 * done / len(expected)), 1),
                         "agent weight": block["agent weight"]}
    weights = sum(a["agent weight"] for a in agents.values())
    system = sum(a["agent score"] * a["agent weight"] for a in agents.values()) / weights if weights else None
    return {"output_file": str(RESULTS / f"agentic_system_{name}_{datetime.now():%Y-%m-%d_%H-%M-%S}.json"),
            "agents": agents, "not_evaluated": sorted(skipped),
            "system score": None if system is None else round(system, 1)}


if __name__ == "__main__":
    mcp.run()
