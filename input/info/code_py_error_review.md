# Error review of `workspace/code.py`

Reviewed: 2026-11-17. Input for the code-repair agent.

Sources: `workspace/code.py`, `analysis_script_plan.json`, `dataset_summary.json`, `study_plan.txt`,
`output/execution_log.txt`, the real files in `input/`, `sandbox/run_code.py`, `graph/save_outputs.py`.

How this was checked: the script was run outside Docker on the full input data, using a scratch copy with
paths pointed at `input/` and a scratch directory. The Python environment matched the sandbox:
**pandas 3.1.1**, numpy, scipy, matplotlib. The pandas 3.x version is inferred from the line numbers
in the sandbox traceback.

## TL;DR

| Category | Count | Visible in a traceback? | Can an error-driven loop fix it? |
|---|---|---|---|
| A. Runtime crash (simple API misuse) | 1 bug, 2 lines | yes | **yes** |
| B. Silent logic bugs (code runs, results wrong/empty) | 6 | no | only if the agent checks the outputs |
| C. Data-understanding / design problems | 5 | no | no: they need the planner or a human |
| D. Environment / pipeline issues (outside code.py) | 3 | partly | no: they need infrastructure changes |

**The only fatal error is a simple pandas mistake (A1).** Fixing two lines makes the script run end to
end (exit 0, ~2 min 24 s, ~4.7 GB peak RAM). No syntax errors, missing imports or missing libraries
were found.

However, a successful run does **not** mean correct results. The main analysis (differential
abundance) is still skipped, and several reported metrics are wrong. These problems come from
categories B and C, and a traceback-driven loop will never see them.

---

## A. Runtime crash (simple: fix first)

### A1. `Series.explode()` assigned back into a column (lines 179 and 185)

```python
prot_df["accession"] = prot_df["accession_raw"].apply(split_accessions).explode()       # L179
member_acc["accession"] = member_acc[member_col].apply(split_accessions).explode()      # L185
```
`explode()` returns a Series with duplicate index labels and more rows than the frame. Assigning it to
a column forces a reindex, which fails with
`ValueError: cannot reindex on an axis with duplicate labels`. This is the error in
`output/execution_log.txt`. Line 185 has the same bug; it would fail next if line 179 were fixed alone.

**Fix (verified):**
```python
prot_df["accession"] = prot_df["accession_raw"].apply(split_accessions)
prot_df = prot_df.explode("accession")
...
member_acc["accession"] = member_acc[member_col].apply(split_accessions)
member_acc = member_acc.explode("accession")
```
With only this change, every section completes and all 18 declared outputs are written.

---

## B. Silent logic bugs (the code runs, the results are wrong)

These were confirmed by inspecting the outputs of the patched run.

### B1. Index misalignment fills columns with NaN (lines 228, 234, 260)
```python
group_acc_summary["primary_pg"] = merged.groupby("GroupID")[pg_col].agg(...)       # L228
pg_annotation["mixed_domain"]   = merged.groupby("GroupID")["domain_category"].agg(...)  # L234
pg_annotation["group_member_validation"] = merged.groupby("GroupID").apply(validate_group)  # L260
```
The right-hand side is indexed by `GroupID` (strings "1".."45432"). The target frame has a
`RangeIndex` because of `reset_index()` and `merge()`, so pandas aligns on index and every value
becomes NaN. In the output, `primary_pg`, `mixed_domain` and `group_member_validation` are
**NaN for all 45,432 groups**.
Knock-on effects:
- The group-summary merge on `primary_pg` (L241) matches nothing, so `members_count`, `min_seqlen`,
  `max_seqlen`, `min_rel_pairw_ident` and `max_rel_pairw_ident` are all NaN.
- `low_confidence_annotation` (L372) is therefore always False, and the QC flag for low-confidence
  annotations never fires.

Fix: compute these with `groupby(...).agg(...)` inside the same aggregation, or use
`.map(series)` on the `GroupID` column, or `merge` on `GroupID`.

### B2. Annotation-join metrics are wrong because of row fan-out (lines 191, 280–293)
`merged` is a left join of 356,113 abundance accessions onto 1,410,961 member rows. Accessions repeat
many times among member rows (see C4), so the merge fans out about 4×. The report then shows
`matched_accession_rows = 1,410,961`, `unmatched_accession_rows = -1,054,848` and
`proportion_matched = 3.96`. Fix: count matches on unique `(GroupID, accession)` pairs, or deduplicate
the member side to one row per accession before merging.

### B3. The batch-proxy ANOVA compares the wrong things (lines 407–408 and 420–421)
```python
for s in series.dropna().unique():                       # s = proxy level, e.g. "Henry"
    vals = pca_df.loc[pca_df["sample_column"] == s, pc]  # compares sample names to "Henry"
```
This selects samples whose *name* equals the proxy *level*, so the groups are always empty and every
F and p value is NaN. It should select the samples whose proxy value equals `s`.
(This is currently hidden because the block only runs when `condition_available` is True; see C1.)

### B4. The date-prefix proxy is always NaN (line 402)
`str(x).replace(".", "").isdigit()` is tested on the whole SampleID, e.g. `20190107_06_S08F_env`,
which is never all digits. Intended: `re.match(r"^(\d{8})", x)`. Many IDs use other formats
(`160901_SM-...`, `2014_10_07_...`), so the parsing needs to be per format or dropped.

### B5. The domain composition plot is always a placeholder (line 628)
`domain_category` is created on `merged` but never aggregated into `pg_annotation`, so
`domain_composition.png` is always "Domain annotation not available". Host and microbial data are
never separated, which the study plan requires.

### B6. The volume of accessions per group makes `validate_group` / `iterrows` slow
This is not wrong, but `groupby().apply(validate_group)` and `ann_group.iterrows()` over 45k groups are
the main cost of the ~2 min `data_linkage` step. It is acceptable now. Avoid adding more per-row
Python loops.

---

## C. Data-understanding / design problems (complex: need the planner or a human)

These come from wrong or incomplete statements in `dataset_summary.json` that propagated through
`study_plan.txt` and `analysis_script_plan.json` into the code. Editing code against a traceback
cannot fix them.

### C1. The sample-to-metadata join is wrong upstream, so differential abundance never runs
- `dataset_summary.json` says there is "no observed join key" between the abundance column names and
  `SampleID`. That conclusion came from 6 example column names only.
- **In reality, 606 of the 960 abundance columns match `SampleID` exactly** (all 606 metadata rows).
  The other 354 columns have no metadata.
- `code.py` (L173) sets `condition_available = True` only if **100%** of the columns match. The match
  rate is 0.631, so the following are all skipped:
  - differential abundance (the primary analysis)
  - within-condition prevalence filtering (it falls back to global)
  - batch evaluation (`batch_evaluation.csv` is empty)
  - colouring by condition in the PCA, volcano and heatmap
- Matched groups: **diseased = 443, control = 163**.
- Fix direction: restrict the analysis to the matched columns and report the 354 unmatched ones.
  This changes the plan, so it should go back to the planner or be approved by a human.

### C2. The abundance values are relative abundances (compositional), not intensities
- Every one of the 960 columns sums to **exactly 1.0**. The maximum value is 0.40, and
  **96.8% of the cells are 0**.
- The dataset summary and study plan call it "protein-group intensity … not compositional" and choose
  log2 + median centering.
- With more than 50% zeros in every sample, each sample's median after `log2(x + pseudocount)` equals
  `log2(pseudocount)`. Median centering then subtracts the same constant everywhere and normalizes
  nothing. The `already_log2` heuristic (any negative value) is also meaningless for proportions.
- The normalization method needs rethinking: for example CLR or another compositional method on
  filtered features, or a zero-aware approach. This is a statistical decision for the planner.

### C3. The data combine several studies, and `study` is not modelled
The metadata contain 8 studies (Henry, Lehmann, Lloyd-Price, Thuy-Boun, Wolf_2021, Wolf_2024_*) and
8 disease labels (CD, UC, IBD, *-OS, …). The model `intensity ~ condition` ignores study, which is a
strong source of batch and cohort effects and may be confounded with condition. `dataset_summary.json`
lists only "Henry" under `cohorts_or_studies`.

### C4. The member rows of the annotation table look structurally corrupted
- The file has 1,410,961 member rows but only **356,113 unique `members_identifier`** values.
  `sum(members_count)` over the group rows is also exactly 356,113.
- Example: accession `HG2467726` appears in **7,906 member rows** of `#pg 45`, each with different
  annotation values. Group 45 has only 232 members.
- So the member rows do not map 1:1 to accessions. Either the `members_identifier` column on member
  rows was overwritten during preprocessing (the "+Separator" file), or the member rows are a
  different unit.
- Consequence: the accession-based annotation join (the method the plan prescribes) picks an
  arbitrary **mode** among thousands of conflicting annotations. Taxonomic and functional plots are
  unreliable.
- A human needs to check this against `input/original_files/`.
- Verified and correct: all 356,113 abundance accessions appear in the member rows, each accession
  maps to exactly one `#pg`, and `GroupID != #pg`. Only 4 of 45,432 member sets are identical at the
  same index, so the code correctly avoids a direct join.

### C5. The filtering thresholds collapse the feature space
38,441 of 45,432 groups (85%) have only 1 peptide, so the 2-peptide filter removes them. Combined with
the global 20% prevalence filter, only **1,015 groups** remain. This follows the plan, but given
97% zeros the planner should confirm the thresholds are intended. The plan's own suggestion was
sensitivity analyses at 10% and 50% prevalence.

---

## D. Environment / pipeline issues (outside code.py)

1. **`sandbox/requirements.txt` is unpinned**, so the sandbox runs pandas 3.x. The pandas 3 string
   dtype and Copy-on-Write behaviour differ from pandas 2. Pin versions so that the code-repair agent
   and the sandbox see the same behaviour.
2. **Stale files end up in `output/`.** `output/qc_summary.json`, `sample_qc.csv` and
   `sample_metadata_join_report.csv` are dated 15:30, from an earlier script version. The current
   `code.py` does not write `qc_summary.json` or `sample_qc.csv`. `run_code` lists *every* file in
   `workspace/`, and `save_code_output` moves them all into `output/`, so leftovers from earlier runs
   are reported as this run's results. Clean `workspace/` of non-pipeline files before each run.
3. **The output location is correct as is: do not change it.** `code.py` writes to `/workspace`, and
   `save_code_output` moves the files into `workspace/output/` (images go to `output/plots/`).
   `run_code` only collects top-level files in `workspace/`. If the repair agent changed `WORKSPACE`
   to `/workspace/output`, the outputs would not be collected and would be deleted by the `rmtree` in
   `save_code_output`.

---

## Recommendations for the iterative repair agent

1. **Traceback-driven loop:** this is enough to fix A1. After A1 the script exits with code 0, so a
   loop that stops at exit 0 will stop here and miss everything in B and C.
2. **Add post-run validation checks** as a second exit criterion, for example:
   - no output column that is entirely NaN when it should be populated (catches B1);
   - proportions within [0, 1] and counts ≥ 0 in `annotation_join_report.csv` (catches B2);
   - `analysis_status.json["da_executed"] == True` when the plan says DA is applicable (catches C1);
   - ANOVA results not all NaN when `batch_evaluation.csv` is populated (catches B3).
3. **Route C-type problems back upstream** (`inspect_data` → `study_planner`) or to a human, instead of
   letting the repair agent change the statistical design. C1, C2 and C3 change what the analysis
   means. C4 is a problem with the input data.
4. **Edit the plan, not only code.py.** `code.py` is rendered from `analysis_script_plan.json["script"]`
   (a list of named sections: setup, load_data, data_linkage, …). The repair agent should patch the
   matching section so that fixes survive the next render.
5. **Respect the constraints:** the sandbox has no network, 1 h timeout and only
   pandas/numpy/scipy/matplotlib/scikit-learn. The current runtime (~2.5 min, ~4.7 GB) is well within
   the limits.

---

## E. Design decision: one repair agent plus code-based checks (not a multi-agent system)

### Context
The upstream will be upgraded to **MCP** for communication and **SDRF** as the standard metadata
format. This should improve `dataset_summary.json` and the study plan. Expected effect on the error
classes above:

| Error class | Fixed by MCP + SDRF? |
|---|---|
| C1 wrong sample mapping | **Yes.** SDRF states the sample-to-file mapping explicitly. |
| C3 study not modelled | **Yes.** Study and batch become explicit SDRF factor columns. |
| C2 relative abundance treated as intensity | **Partly.** Only if the summary records the quantification type and scale. |
| C4 corrupted annotation member rows | **No.** Problem in the input file; needs a data check or a human. |
| A crash, B silent bugs | **No.** The LLM wrote bad code. |

So a repair loop is still needed. It must catch silent wrong results as well as crashes, because exit
code 0 does not mean the results are correct.

### Decision
Keep it simple for now: the goal is good output on **this dataset** first, and generalising later.

- Most logic checks are **plain Python, not an LLM**. Only the patching step uses an LLM.
- Use **one LLM node**. A separate critic agent (in the commented-out `outcome_auditor` node) is
  deferred until the single loop works.

```
code_writer → run_code → validate (plain Python) ──pass──→ save_code_output / audit
                   ↑             │ fail (traceback or failed check)
                   └── repair_agent (LLM, patches one script section)
                                 │ after max 5 iterations, or a design-level failure
                                 └──→ stop: escalate to a human / planner
```

- **`validate` node (no LLM).** It reads `execution_log.txt`, `analysis_status.json` and the output
  CSVs. It checks them against what the plan and SDRF expect:
  - exit code is 0;
  - no output column is entirely empty when it should be filled (catches B1);
  - proportions are in [0, 1] and counts are ≥ 0 (catches B2);
  - the number of samples and the group sizes match the SDRF or plan (catches C1);
  - `da_executed` is true when the plan says differential abundance applies;
  - batch ANOVA values are not all NaN when proxies exist (catches B3).
- **`repair_agent` (one LLM node).** Input: the failing check or traceback, plus the matching section
  of `analysis_script_plan.json["script"]`. Output: the patched section, rendered back into `code.py`.
  It must not change the statistical design, the output location (`/workspace`) or the allowed
  libraries.
- **Escalation.** Stop on max iterations. Stop immediately on design-level failures such as "group
  sizes don't match the SDRF" or "the data look compositional", and report them; do not patch them.

### Cheap prevention (do these first)
1. Pin the versions in `sandbox/requirements.txt` (pandas 2 and 3 behave differently).
2. Delete non-pipeline files from `workspace/` before each run (see D2).
3. Add a known-pitfalls list to the `code_writer` prompt:
   - `explode` assigned back to a column;
   - index misalignment after `groupby` + `reset_index`;
   - merges that multiply rows.

### Order of work
1. Pin versions, clean the workspace, implement `validate`.
2. Add the single `repair_agent` loop and reach a clean, validated run on this dataset.
3. Fix C4 by hand by checking against `input/original_files/`.
4. Generalise: derive the checks from the SDRF and plan instead of this dataset's specific values.

### Implementation prompt (for the next agent)
```
Implement a self-repair loop in graph/graph.py: run_code → validate → (pass) save_code_output | (fail) repair_agent → run_code.
Add a deterministic `validate` node (plain Python, no LLM) that checks exit code, execution_log.txt, analysis_status.json and output CSVs against the plan: no all-NaN expected columns, proportions in [0,1], counts ≥ 0, sample/group sizes as expected, da_executed when DA is applicable.
Add one LLM `repair_agent` node that receives the traceback or failed checks plus the matching section of analysis_script_plan.json["script"] and returns only that patched section; re-render code.py from the plan.
The repair agent must not change the statistical design, the WORKSPACE path (/workspace) or the allowed libraries (sandbox/requirements.txt).
Stop after 5 iterations, or immediately on design-level failures (sample mapping, group sizes, data scale), and write the reason to workspace/output/repair_report.md for a human.
Before the loop: pin versions in sandbox/requirements.txt, delete non-pipeline files from workspace/ before each run, and add the pandas pitfalls (explode assignment, groupby index misalignment, merge fan-out) to the code_writer prompt.
Keep the state additions minimal (iteration count, validation_report, repair_history) and do not touch agents or files outside this scope without asking.
Done when this dataset produces a run that passes `validate` with DA executed; generalisation comes later.
```
