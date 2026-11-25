#!/usr/bin/env python3
"""Convert the MPA-style metaproteomics input into an SDRF-Proteomics v1.1.0 file.

Templates: ms-proteomics v1.2.0 + metaproteomics v1.0.0 + human-gut v1.0.0.

Inputs (default: ../input):
  all_groups_abundance.csv   -> sample universe (960 run columns; header only is read)
  SupplementaryFile1.csv     -> transposed sample metadata (606 samples)
SupplementaryFile3_1.csv is protein-level annotation, not sample/run metadata,
so it is intentionally NOT part of the SDRF.

Usage:
  python convert_to_sdrf.py [--input DIR] [--output FILE]
"""
from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
NA = "not available"

# ---------------------------------------------------------------- constants
# Dataset-wide values. Facts vs. assumptions are documented in SDRF_CONVERSION.md.
ORGANISM = "human gut metagenome"            # NCBITaxon:408170
HOST_ORGANISM = "Homo sapiens"               # NCBITaxon:9606
ENV_MEDIUM = "feces"                         # ENVO:00002003 (assumed: gut cohorts)
ORGANISM_PART = "feces"                      # UBERON:0001988 (same assumption)
TECHNOLOGY = "proteomic profiling by mass spectrometry"
LABEL = "label free sample"                  # one column per sample, no channels
CLEAVAGE = "NT=Trypsin;AC=MS:1001251"        # verified: 98.7% of peptides end in K/R
SDRF_VERSION = "v1.1.0"
SDRF_TEMPLATES = ["ms-proteomics v1.2.0", "metaproteomics v1.0.0", "human-gut v1.0.0"]

# Raw disease label -> MONDO term name (written as plain label, SDRF convention).
DISEASE_MAP = {
    "normal": "normal",
    "CD": "Crohn disease",                    # MONDO:0005011
    "CD-OS": "Crohn disease",
    "UC": "ulcerative colitis",               # MONDO:0005101
    "UC-OS": "ulcerative colitis",
    "IBD": "inflammatory bowel disease",      # MONDO:0005265
    "IBD-ND": "inflammatory bowel disease",
    "IBD-ND-OS": "inflammatory bowel disease",
}

# Output column order: characteristics -> assay/comment -> factor value.
COLUMNS = [
    "source name",
    "characteristics[organism]",
    "characteristics[organism part]",
    "characteristics[sample name]",
    "characteristics[host organism]",
    "characteristics[host disease status]",
    "characteristics[environmental medium]",
    "characteristics[biological replicate]",
    "assay name",
    "technology type",
    "comment[proteomics data acquisition method]",
    "comment[label]",
    "comment[instrument]",
    "comment[cleavage agent details]",
    "comment[dissociation method]",
    "comment[modification parameters]",
    "comment[precursor mass tolerance]",
    "comment[fragment mass tolerance]",
    "comment[fraction identifier]",
    "comment[technical replicate]",
    "comment[data file]",
    "comment[study]",
    "comment[original condition]",
    "comment[original disease label]",
    "comment[use case]",
    "comment[metadata source]",
    "comment[sdrf version]",
    *["comment[sdrf template]"] * len(SDRF_TEMPLATES),
    "factor value[host disease status]",
]


def read_sample_columns(abundance: Path) -> list[str]:
    """Header only: the 960 sample/run columns after GroupID, Proteins, Peptides."""
    with abundance.open(newline="") as fh:
        header = next(csv.reader(fh))
    if header[:3] != ["GroupID", "Proteins", "Peptides"]:
        sys.exit(f"Unexpected abundance header start: {header[:3]}")
    samples = header[3:]
    if len(set(samples)) != len(samples):
        sys.exit("Duplicate sample columns in abundance file")
    return samples


def read_metadata(meta: Path) -> pd.DataFrame:
    """Transposed ';' file -> tidy table indexed by SampleID."""
    df = pd.read_csv(meta, sep=";", header=None, index_col=0, dtype=str).T
    df.columns = [c.strip() for c in df.columns]
    df = df.apply(lambda s: s.str.strip())
    if df["SampleID"].duplicated().any():
        sys.exit("Duplicate SampleID in metadata")
    unknown = set(df["disease"]) - set(DISEASE_MAP)
    if unknown:
        sys.exit(f"Unmapped disease labels: {sorted(unknown)}")
    return df.set_index("SampleID")


def build_row(sample: str, meta: pd.Series | None) -> list[str]:
    if meta is not None:
        disease = DISEASE_MAP[meta["disease"]]
        project, cond, raw_dis, use_case = (
            meta["study"], meta["condition"], meta["disease"], meta["UseCase"])
        source = "SupplementaryFile1"
    else:
        disease = project = cond = raw_dis = use_case = NA
        source = "abundance header only"
    return [
        sample, ORGANISM, ORGANISM_PART, sample, HOST_ORGANISM, disease, ENV_MEDIUM, "1",
        sample, TECHNOLOGY,
        NA, LABEL, NA, CLEAVAGE, NA, NA, NA, NA,      # acq, label, instr, enzyme, diss, mod, tols
        "1", "1", sample,                              # fraction, tech rep, data file
        project, cond, raw_dis, use_case, source,
        SDRF_VERSION, *SDRF_TEMPLATES,
        disease,
    ]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", type=Path, default=HERE.parent / "input")
    ap.add_argument("--output", type=Path, default=HERE / "metaproteomics.sdrf.tsv")
    args = ap.parse_args()

    samples = read_sample_columns(args.input / "all_groups_abundance.csv")
    meta = read_metadata(args.input / "SupplementaryFile1.csv")

    orphan_meta = set(meta.index) - set(samples)
    if orphan_meta:
        sys.exit(f"{len(orphan_meta)} metadata samples absent from abundance file")

    rows = [build_row(s, meta.loc[s] if s in meta.index else None) for s in samples]
    for r in rows:
        assert len(r) == len(COLUMNS)

    # Uniqueness rule: (source name, assay name, comment[label]) per row.
    k = [COLUMNS.index(c) for c in ("source name", "assay name", "comment[label]")]
    keys = {tuple(r[i] for i in k) for r in rows}
    assert len(keys) == len(rows), "SDRF uniqueness rule violated"

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", newline="") as fh:
        w = csv.writer(fh, delimiter="\t", lineterminator="\n")
        w.writerow(COLUMNS)  # duplicate headers kept on purpose (repeated columns)
        w.writerows(rows)

    n_ann = sum(s in meta.index for s in samples)
    print(f"Wrote {args.output}: {len(rows)} rows x {len(COLUMNS)} cols "
          f"({n_ann} annotated, {len(rows) - n_ann} without metadata)")


if __name__ == "__main__":
    main()
