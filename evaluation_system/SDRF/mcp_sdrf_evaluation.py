"""
MCP server for the SDRF evaluation (evaluation only, not part of the pipeline).

The agent judges, the tools count:
  1. compare_structure       rows and columns: shared, missing, extra
  2. compare_values          per shared column: every differing value pair and its sample count
  3. find_renamed_columns    non-shared columns that hold the same data under another name
  4. compute_scores          the five field scores and the total, from the agent's judgements

Run (stdio): python mcp_sdrf_evaluation.py
"""

import json
from datetime import datetime
from pathlib import Path

import pandas as pd
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

mcp = MCPServer("sdrf-evaluation")

TEMPLATE = Path(__file__).resolve().parent / "sdrf_evaluation_template.json"
KEY = "source name"
MISSING = {"", "not available", "not applicable"}
# Format information, not study data: a difference here is never a hallucination.
NOT_HALLUCINATED = {"comment[sdrf version]", "comment[sdrf template]"}


def _norm(value: str) -> str:
    return str(value).strip().casefold()


def _read(path: str) -> pd.DataFrame:
    """Read an SDRF; repeated headers become one column with the sorted values joined."""
    if not Path(path).is_file():
        raise ToolError(f"file not found: {path}")
    raw = pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False, header=None)
    names = [str(c).strip() for c in raw.iloc[0]]
    body = raw.iloc[1:].reset_index(drop=True)
    data = {}
    for name in dict.fromkeys(names):
        part = body[[i for i, n in enumerate(names) if n == name]]
        data[name] = part.iloc[:, 0] if part.shape[1] == 1 else part.apply(
            lambda row: " | ".join(sorted(row)), axis=1)
    df = pd.DataFrame(data)
    if KEY not in df:
        raise ToolError(f"{path} has no '{KEY}' column")
    return df


def _load(generated: str, ground_truth: str):
    """Both files indexed by sample, plus the shared samples."""
    # 2 dataframes generated
    gen, ref = _read(generated), _read(ground_truth)
    if gen[KEY].is_unique and ref[KEY].is_unique:
        gen.index, ref.index = gen[KEY], ref[KEY]
    else:  # several runs per sample
        for df in (gen, ref):
            if "assay name" not in df:
                raise ToolError("source name is not unique and there is no 'assay name' column")
            df.index = df[KEY] + " / " + df["assay name"]
        if not (gen.index.is_unique and ref.index.is_unique):
            raise ToolError("source name + assay name is not unique, rows cannot be matched")
    return gen, ref, sorted(set(gen.index) & set(ref.index))


def _overlap(gen: list, ref: list) -> dict:
    """Shared / missing / extra items and 100 * shared / (shared + missing + extra)."""
    missing = [x for x in ref if x not in set(gen)]
    extra = [x for x in gen if x not in set(ref)]
    shared = len(ref) - len(missing)
    total = shared + len(missing) + len(extra)
    return {"generated": len(gen), "ground_truth": len(ref), "shared": shared,
            "missing": missing, "extra": extra, "score": _score(100 * shared / total if total else 1)}


def _score(value: float) -> float:
    return round(min(100.0, max(1.0, value)), 1)


def _is_empty(series: pd.Series) -> bool:
    return bool(series.map(_norm).isin(MISSING).all())


def _pairs(gen, ref, shared) -> tuple[dict, list]:
    """Per shared column a table of both values per sample; and the excluded empty columns."""
    tables, excluded = {}, []
    for col in (c for c in ref.columns if c in gen.columns and c != KEY):
        g, r = gen.loc[shared, col], ref.loc[shared, col]
        if _is_empty(g) and _is_empty(r):
            excluded.append(col)
            continue
        table = pd.DataFrame({"generated": g, "ground_truth": r})
        table["same"] = table["generated"].map(_norm) == table["ground_truth"].map(_norm)
        tables[col] = table
    return tables, excluded


@mcp.tool()
def compare_structure(generated: str, ground_truth: str) -> dict:
    """Count shared, missing and extra rows (samples) and columns of two SDRF files, with the
    structure scores. Sample lists are cut to 20 names; the counts are always complete."""
    gen, ref, _ = _load(generated, ground_truth)
    rows = _overlap(list(gen.index), list(ref.index))
    for side in ("missing", "extra"):
        rows[f"{side}_count"] = len(rows[side])
        rows[side] = rows[side][:20]
    return {"rows": rows, "columns": _overlap(list(gen.columns), list(ref.columns))}


@mcp.tool()
def compare_values(generated: str, ground_truth: str, max_pairs: int = 25) -> dict:
    """For each shared column, count the samples with the same value and list each differing value
    pair with its sample count and 3 example samples. Case and outer spaces are ignored, synonyms
    are NOT resolved: decide which pairs mean the same and give them to compute_scores."""
    gen, ref, shared = _load(generated, ground_truth)
    tables, excluded = _pairs(gen, ref, shared)
    columns = {}
    for col, table in tables.items():
        groups = sorted(table[~table["same"]].groupby(["generated", "ground_truth"]),
                        key=lambda item: -len(item[1]))
        columns[col] = {
            "same": int(table["same"].sum()), "different": int((~table["same"]).sum()),
            "distinct_pairs": len(groups),
            "pairs": [{"generated": g, "ground_truth": r, "samples": len(part),
                       "examples": list(part.index[:3])} for (g, r), part in groups[:max_pairs]],
        }
    return {"shared_samples": len(shared), "excluded_empty_in_both": excluded, "columns": columns}


@mcp.tool()
def find_renamed_columns(generated: str, ground_truth: str, min_match_pct: float = 90) -> dict:
    """Compare the content of every missing column with every extra column and list the pairs that
    hold the same data. It also lists the non-shared columns without any data."""
    gen, ref, shared = _load(generated, ground_truth)
    missing = [c for c in ref.columns if c not in gen.columns]
    extra = [c for c in gen.columns if c not in ref.columns]
    empty = [c for c in missing if _is_empty(ref[c])] + [c for c in extra if _is_empty(gen[c])]
    found = []
    for m in missing:
        for e in extra:
            if not shared or m in empty or e in empty:
                continue
            pct = 100 * (ref.loc[shared, m].map(_norm) == gen.loc[shared, e].map(_norm)).mean()
            if pct >= min_match_pct:
                found.append({"ground_truth": m, "generated": e, "match_pct": round(float(pct), 1)})
    return {"candidates": found, "columns_without_data": empty}


@mcp.tool()
def compute_scores(generated: str, ground_truth: str, relevancy: dict[str, float],
                   synonyms: list[dict[str, str]]) -> dict:
    """Compute the five field scores (1-100), weighted scores and total score, and give the dated
    output_file path for the result.

    relevancy: biological relevancy % (0-100) of EVERY non-shared column, {column: percent};
               0 for renamed columns with the same data.
    synonyms:  value pairs from compare_values that mean the same ontology term,
               [{"column": "", "generated": "", "ground_truth": ""}]; [] if there are none.

    All other differing pairs count as a mismatch. They also make the row hallucinated, unless the
    generated value is 'not available' or the column is the SDRF version/template."""
    gen, ref, shared = _load(generated, ground_truth)
    tables, excluded = _pairs(gen, ref, shared)
    structure = {"rows": _overlap(list(gen.index), list(ref.index)),
                 "columns": _overlap(list(gen.columns), list(ref.columns))}

    non_shared = structure["columns"]["missing"] + structure["columns"]["extra"]
    if set(relevancy) != set(non_shared):
        raise ToolError(f"relevancy must cover exactly the non-shared columns. Not rated: "
                        f"{sorted(set(non_shared) - set(relevancy))}; unknown: "
                        f"{sorted(set(relevancy) - set(non_shared))}")
    if any(not 0 <= v <= 100 for v in relevancy.values()):
        raise ToolError("relevancy values must be between 0 and 100")

    for pair in synonyms:
        col = pair.get("column")
        if col not in tables:
            raise ToolError(f"synonym for an unknown or excluded column: {pair}")
        table = tables[col]
        hit = ((table["generated"] == pair.get("generated"))
               & (table["ground_truth"] == pair.get("ground_truth")))
        if not hit.any():
            raise ToolError(f"this value pair does not occur: {pair}")
        if _norm(pair["generated"]) in MISSING or _norm(pair["ground_truth"]) in MISSING:
            raise ToolError(f"a missing value cannot be a synonym: {pair}")
        table.loc[hit, "same"] = True

    agreement, invented = {}, {}
    hallucinated = set(structure["rows"]["extra"])
    for col, table in tables.items():
        if len(table):
            agreement[col] = round(100 * float(table["same"].mean()), 1)
        if col not in NOT_HALLUCINATED:
            bad = table.index[~table["same"] & ~table["generated"].map(_norm).isin(MISSING)]
            if len(bad):
                invented[col] = len(bad)
                hallucinated |= set(bad)

    raw = {
        ("structure_of_the_file", "rows"): structure["rows"]["score"],
        ("structure_of_the_file", "columns"): structure["columns"]["score"],
        ("content_of_the_file", "per_column_agreement"):
            sum(agreement.values()) / len(agreement) if agreement else 1,
        ("content_of_the_file", "per_column_disagreement"): 100 - sum(relevancy.values()) / 10,
        ("content_of_the_file", "per_row_disagreement"):
            100 * (1 - len(hallucinated) / len(gen)) if len(gen) else 1,
    }
    template = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    scores = {}
    for (stage, field), value in raw.items():
        score, weight = _score(value), template[stage][field]["weight"]
        scores[field] = {"score": score, "weight": weight, "weighted_score": round(score * weight, 2)}
    return {
        "output_file": f"workspace/evaluation/sdrf_evaluation_{datetime.now():%Y-%m-%d_%H-%M-%S}.json",
        "scores": scores,
        "total_score": round(sum(s["weighted_score"] for s in scores.values()), 1),
        "details": {"agreement_pct": agreement, "excluded_empty_in_both": excluded,
                    "hallucinated_rows": len(hallucinated), "generated_rows": len(gen),
                    "invented_values_per_column": invented},
    }


if __name__ == "__main__":
    mcp.run()
