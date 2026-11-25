# SDRF conversion — ground truth

## Files
- `convert_to_sdrf.py` — converter (`python convert_to_sdrf.py [--input DIR] [--output FILE]`)
- `metaproteomics.sdrf.tsv` — output: **960 rows × 31 cols**, TSV
- `validation_report.txt` — `parse_sdrf validate-sdrf -t ms-proteomics -t human-gut` (sdrf-pipelines 0.1.7, ontology check on)

## How
1. **Sample universe** = abundance header, cols 4..963 (header only, no 120 MB load).
2. **Metadata** = `SupplementaryFile1.csv` → split on `;`, **transpose**, index by `SampleID` (606).
3. **Join** = exact string match sample column ↔ `SampleID`. Left join → 606 annotated + 354 `not available`.
4. **Map** raw disease → MONDO label (table below). Keep raw values in `comment[...]` (lossless).
5. **Constants** for dataset-wide fields, unknowns → `not available` (never invented).
6. **Checks**: header shape, no duplicate samples, all metadata samples in abundance, no unmapped disease label, uniqueness (`source name`+`assay name`+`comment[label]`).
7. **Validate** with official `sdrf-pipelines`.

## Templates — why
- `ms-proteomics v1.2.0` + `metaproteomics v1.0.0` + `human-gut v1.0.0` (human gut microbiome = official child template).
- Metaproteomics **replaces** `characteristics[disease]`/`cell type` with host-centred MIxS fields → `characteristics[host disease status]`.
- `characteristics[organism]` = community (`human gut metagenome`), host goes to `characteristics[host organism]`.

## Schema
| # | Column | Value | Source / why |
|---|---|---|---|
| 1 | source name | abundance column name | only per-sample ID available |
| 2 | characteristics[organism] | human gut metagenome | NCBITaxon:408170, community not host |
| 3 | characteristics[organism part] | feces | UBERON:0001988; **assumed**; required by validator |
| 4 | characteristics[sample name] | = source name | metaproteomics required (MIxS samp_name) |
| 5 | characteristics[host organism] | Homo sapiens | human-gut required; **assumed** for all |
| 6 | characteristics[host disease status] | MONDO label / normal / not available | File1 `disease` |
| 7 | characteristics[environmental medium] | feces | ENVO:00002003; **assumed** |
| 8 | characteristics[biological replicate] | 1 | 1 sample = 1 host sample |
| 9 | assay name | = source name | unique per run |
| 10 | technology type | proteomic profiling by mass spectrometry | fixed |
| 11 | comment[proteomics data acquisition method] | not available | absent in input |
| 12 | comment[label] | label free sample | 1 column per sample, no channels |
| 13 | comment[instrument] | not available | absent in input |
| 14 | comment[cleavage agent details] | NT=Trypsin;AC=MS:1001251 | **verified**: 98.7 % of peptides end K/R (first 5k groups) |
| 15 | comment[dissociation method] | not available | absent |
| 16 | comment[modification parameters] | not available | peptides carry no mod notation |
| 17–18 | comment[precursor / fragment mass tolerance] | not available | absent |
| 19 | comment[fraction identifier] | 1 | no fractionation info |
| 20 | comment[technical replicate] | 1 | see limitations |
| 21 | comment[data file] | = abundance column name | raw file names/extensions unknown; column = run label |
| 22 | comment[study] | File1 `study` | batch / cohort variable |
| 23 | comment[original condition] | File1 `condition` (control/diseased) | lossless |
| 24 | comment[original disease label] | File1 `disease` raw | lossless (OS, ND suffixes) |
| 25 | comment[use case] | File1 `UseCase` | pre-built train/validation split |
| 26 | comment[metadata source] | SupplementaryFile1 / abundance header only | flag annotated vs. not |
| 27 | comment[sdrf version] | v1.1.0 | spec |
| 28–30 | comment[sdrf template] ×3 | ms-proteomics v1.2.0 / metaproteomics v1.0.0 / human-gut v1.0.0 | repeated column, 1 value each |
| 31 | factor value[host disease status] | = col 6 | comparison variable |

Order: characteristics → assay/comment → factor value (spec).

## Disease mapping
| Raw | SDRF (MONDO) | n |
|---|---|---|
| normal | normal | 163 |
| CD, CD-OS | Crohn disease (0005011) | 252 |
| UC, UC-OS | ulcerative colitis (0005101) | 187 |
| IBD, IBD-ND, IBD-ND-OS | inflammatory bowel disease (0005265) | 4 |
| — (no metadata) | not available | 354 |

`-OS`/`-ND` suffixes: meaning undocumented → collapsed to base disease, raw kept in col 24.

## Not in SDRF — why
- `SupplementaryFile3_1.csv`: protein-group annotation (taxonomy/function/CAZy) → not sample/run metadata.
- Abundance values, `Proteins`, `Peptides`: quantitative results, not metadata. SDRF links to them via `assay name` = abundance column.

## Validation
- 2 errors, both **expected**: `comment[instrument]` and `comment[proteomics data acquisition method]` = `not available` (required, values absent from input).
- All other columns incl. ontology terms pass.
- Fix = fill from original publications/PRIDE projects per `comment[study]`.

## Limitations / assumptions
- **Assumed** dataset-wide: Homo sapiens host, feces, label-free. Change constants at top of script.
- 354 unannotated cohorts (NASH, HCC, PD_, CO_, NO_, …): disease **not inferred** from names (ambiguous; e.g. CO/NO).
- Re-injections/replicates not merged (e.g. `20151112_S32_DO_A`, `_A3`, `_B`, `…_reinj2`; `12A`/`12B`; `P18a/b/c_CD`) → each own source name, tech rep 1. Grouping by name pattern = guess.
- Wolf_2024 BL / W14-A / W14-R likely same hosts over time; no host subject ID → not linked.
