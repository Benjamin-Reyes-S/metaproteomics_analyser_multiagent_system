
# Pipeline backbone

LangGraph pipeline wiring agents (LLM calls) and deterministic nodes
together. Run via [main.py](main.py). The graph is built in
[graph/graph.py](graph/graph.py), the standardization stage in
[graph/standardization.py](graph/standardization.py), the save nodes in
[graph/save_outputs.py](graph/save_outputs.py), and the shared state in
[graph/state.py](graph/state.py).

## Graph

**Temporary (SDRF standardization test):** the graph stops after `inspect_data`;
all later nodes are commented out in `graph/graph.py`. Normally it ends after `save_code_output`.
`outcome_auditor`/`store_results`/`write_plan`/the retry loop are
implemented but still commented out in `graph/graph.py` (see "Agents vs.
placeholders" below), pending `outcome_auditor` becoming a real agent.

### Currently wired

```
input/*.csv, *.tsv  (raw, only read)
     |
     v
=== standardization stage (graph/standardization.py) ===================
profile_files    [fixed] bounded MCP inspection tools (probe/header/preview)
classify_files   [LLM]   FileRoles: abundance / sample_metadata / annotation,
     |                   orientation, sample-ID column, first sample column
reshape          [fixed] separator + transpose copies, abundance split,
     |                   join check  --fail--> classify_files (<= 3 attempts,
     |                   then write_manifest with status "failed")
build_sdrf       [fixed] convert_abundance_to_sdrf -> SDRF skeleton
     |                   --error--> write_manifest with status "failed"
map_columns      [LLM]   ColumnMapping onto the SDRF template columns
     |                   --rejected--> map_columns (<= 3 attempts, then
     |                   continue with the raw metadata columns unmapped)
curate_terms     [fixed+LLM] SearchQueries -> OLS candidates -> TermChoices,
     |                   two LLM calls per mapped ontology column
     |                   (accessions not among the candidates are rejected)
validate_sdrf    [fixed] contract checks, structural check, parse_sdrf
write_manifest   [fixed] workspace/standardized/manifest.json
evaluate         [fixed] compare with ground_truth_benchmarking/ SDRF
     |                   -> workspace/evaluation/ (never shown to agents)
     +-- status "failed" --> END
     v
=========================================================================
inspect_data          (agent; reads ONLY workspace/standardized/ + manifest)
save_dataset_summary  -> study_planer -> save_study_plan
     -> statistical_analyser -> save_analysis_script
     -> run_code (sandbox, /input = workspace/standardized/ read-only)
     -> save_code_output -> END
```

The standardization stage follows one rule: the LLM decides (structured
output), the MCP tools in `mcp_server/mcp_data.py` act (called as plain
functions), deterministic code checks. No LLM-written code runs there, so it
runs in `multiagent-system` (internet for EBI OLS), not in the sandbox.
`workspace/standardized/` and `workspace/standardization_work/` are deleted
and rebuilt at the start of every run.

Contract in `workspace/standardized/` (the only input of every later node):

| File | Content |
|---|---|
| `metadata.sdrf.tsv` | SDRF, one row per sample, template columns (`ms-proteomics` + a metaproteomics sample template), unknown values `not available` |
| `abundance.tsv` | `feature_id` + one numeric column per sample, named by SDRF `source name` |
| `features.tsv` | `feature_id` + per-feature columns of the abundance file |
| `annotation_*.csv` | feature annotation files, comma-delimited (join not yet standardized) |
| `manifest.json` | file roles, column mapping, provenance per column, unmatched samples, validation |
| `validation.json` | contract / structural / official validator results |

`standardization_status`: `complete` (official validator passes),
`partial` (contract holds, but the official validator reports errors, e.g.
required values the raw files do not contain, or was skipped/failed to run),
`failed` (contract broken -> pipeline stops).
Working files and every LLM decision are kept in
`workspace/standardization_work/`.

### Full design (implemented, not yet wired)

```
                                                        ...
run_code
     |
     v
outcome_auditor       (agents/outcome_auditor.py — placeholder, no LLM call yet)
     |
     +-- PASS --> store_results (deterministic) --> END
     |
     +-- FAIL --> statistical_analyser (retry; END on the 3rd FAIL, MAX_RETRIES=3)
```

`statistical_analyser` does not read `evaluator_feedback` yet, so a retry
would repeat the same prompt. When wiring this in, `save_code_output` also
needs a place in the sequence: it moves the generated files to
`workspace/output/` and updates `output_files`, which `store_results` reads.

`write_plan` (renders `study_plan` + `issues` into `workspace/plan.txt`,
the file `store_results` later copies into `results/`) is also implemented
(`make_write_plan_node` in `graph/graph.py`) but not wired in, since
nothing downstream of it is wired either yet.

## Who talks to whom, and how

Nodes communicate through the in-memory LangGraph state
(`MetaproteomicsAnalysisState`), not files. Files are written only where a
human needs to read the result, or where a process outside Python (the
sandbox container) needs the data.

```
 agent / node             state it reads                       state it writes
 ────────────────────     ─────────────────────────────────    ─────────────────────
 profile_files         --> data_raw_paths                   --> std_profiles, std_attempts, std_feedback, issues
 classify_files        --> std_profiles, std_feedback       --> file_roles, std_attempts, std_feedback
 reshape               --> file_roles, data_raw_paths       --> std_paths, std_feedback
                                                             --> workspace/standardized/ abundance, features, annotations (files)
 build_sdrf            --> std_paths                        --> std_paths, std_attempts, std_feedback
                                                             --> workspace/standardized/metadata.sdrf.tsv (file)
 map_columns           --> std_paths, std_feedback          --> column_mapping, std_attempts, std_feedback, issues
 curate_terms          --> column_mapping, std_paths,
                            std_feedback                    --> std_provenance, issues (column_mapping reset to None if rejected)
                                                             --> SDRF updated in place (file)
 validate_sdrf         --> column_mapping, std_paths        --> sdrf_validation, standardization_status
                                                             --> workspace/standardized/validation.json (file)
 write_manifest        --> all of the above                 --> standardization_manifest, standardization_status,
                                                                 standardized_files, sdrf_path, issues (on failure)
                                                             --> workspace/standardized/manifest.json (file)
 evaluate              --> sdrf_path                        --> sdrf_comparison (never read by agents)
                                                             --> workspace/evaluation/sdrf_comparison.json (file)
 inspect_data          --> standardized_files,
                            standardization_manifest        --> dataset_summary, issues
 save_dataset_summary  --> dataset_summary                  --> workspace/dataset_summary.json (file, audit only)
 study_planer          --> dataset_summary                  --> study_plan, issues
 save_study_plan       --> study_plan                       --> workspace/study_plan.txt        (file, audit only)
 statistical_analyser  --> dataset_summary, study_plan,
                            standardized_files (names)      --> analysis_script_plan, issues
 save_analysis_script  --> analysis_script_plan             --> workspace/analysis_script_plan.json (file, audit only)
                                                             --> workspace/code.py    (file, sandbox needs it)
                                                             --> code_text
 run_code              --> code_text                        --> workspace/code.py    (re-written, same content)
                                                             --> code_path, execution_*, output_files
 save_code_output      --> output_files, execution_*        --> workspace/output/     (files, see "Running it")
                                                             --> output_files (new locations)
 outcome_auditor       --> execution_*                      --> evaluation, evaluator_feedback, retry_count (not wired yet)
 store_results         --> output_files                     --> results/*  (file, on PASS only)  (not wired yet)
```

`inspect_data` never reads the raw input: it profiles only the contract files
and gets the manifest (without the full validator output) as context.

`dataset_summary` (`schemas/schema_inspect_data.py: DatasetSummary`),
`study_plan` (`schemas/schema_study_planer.py: StudyPlan`), and
`analysis_script_plan` (`schemas/analysis_script_plan.py:
AnalysisScriptPlan`) are typed Pydantic models, not free text, and so are
the standardization stage's decisions (`FileRoles`, `ColumnMapping`,
`SearchQueries`, `TermChoices`) and its `StandardizationManifest`
(`schemas/schema_standardization.py`). Every LLM call uses `with_structured_output(Schema,
method="json_schema")` against these schemas so the next node gets
validated fields instead of a string to re-parse. `AnalysisScriptPlan`
mirrors both upstream schemas so a reviewer can check every cross-file join
(`data_linkage_implementation`) and every plan decision (the
`*_implementation` fields) against `DatasetSummary`/`StudyPlan` without
reading the whole generated script; the script itself is either a single
string or an ordered list of named, independently re-runnable
`ScriptSection`s. Schemas live under `schemas/`, separate from the agents
and from `graph/state.py`, to avoid an import cycle between them.

`code_text` is the isolation boundary for LLM-generated code:
`save_analysis_script_node` (deterministic, not an LLM call) is the only
place that turns `analysis_script_plan.script` into an actual file
(`workspace/code.py`) and populates `code_text`; `run_code_node`
re-writes the same content and executes that file in a network-isolated
container — no agent output ever reaches a command line directly.

## MCP tools (mcp_server/mcp_data.py)

Adapted from SDRFparsing/containerized-mcp/server.py (bigbio/sdrf-skills,
MIT). FastMCP-decorated, but called as plain Python functions by the nodes in
`graph/standardization.py`, the only caller. No MCP server runs during the
pipeline and no model is given tools to call.
`python -m mcp_server.mcp_data` would serve the same tools over MCP (stdio by
default, HTTP with `MCP_TRANSPORT=http`).

| Stage node | Tools used |
|---|---|
| `profile_files` | `probe_file`, `header_columns`, `preview_table`, `first_column` |
| `reshape` | `standardize_separator`, `transpose_data_file`, `split_abundance_matrix` |
| `build_sdrf` | `convert_abundance_to_sdrf`, `annotate_samples` |
| `map_columns` | `list_sdrf_templates`, `list_template_columns`, `column_value_counts` |
| `curate_terms` | `list_template_columns`, `rename_sdrf_columns`, `column_value_counts`, `searchClasses` (EBI OLS), `annotate_samples` |
| `validate_sdrf` | `list_template_columns`, `annotate_samples`, `reorder_sdrf_columns`, `validate_sdrf`, `validate_sdrf_official` |

The remaining tools (`search`, `getChildren`, `safe_grep`, `read_file`, ...)
are not used by the pipeline. File tools are confined to `DATA_DIR`
(the stage sets it to the common parent of `input/` and `workspace/`).
`standardize_separator` / `transpose_data_file` with `output_dir` write
copies and never touch the raw files. Templates and the official validator
come from `sdrf-pipelines` (`requirements.txt`); without it the template
tools report an error and the official validation is "skipped".

## Agents vs. placeholders

| Node | Real? |
|---|---|
| standardization stage | `classify_files`, `map_columns`, `curate_terms` make LLM calls (`agents/standardize_data.py`). If `classify_files` fails (e.g. no `DENBI_TOKEN`), the stage fails and the pipeline stops; if `map_columns` or a term choice fails, the raw metadata columns/values are kept. All other stage nodes are deterministic |
| `inspect_data` | Yes — LLM call, falls back to a structural-only `DatasetSummary` if `DENBI_TOKEN` is unset, the call fails, or the model returns no structured output |
| `study_planer` | Yes — LLM call, falls back to a minimal `StudyPlan` on the same conditions |
| `statistical_analyser` | Yes — LLM call, falls back to a two-section sandbox-connectivity-check script (lists `/input`, writes a marker file to `/workspace`) on the same conditions |
| `outcome_auditor` | Placeholder — PASS/FAIL purely from the sandbox exit code; not wired into the graph yet |
| `save_dataset_summary`, `save_study_plan`, `save_analysis_script`, `run_code`, `save_code_output` | Deterministic, not agents — implemented for real and wired in |
| `write_plan`, `store_results` | Deterministic, implemented for real, but not wired into the graph yet (nothing downstream needs them until `outcome_auditor` is real) |

## Structured-output reliability

All LLM calls go to a self-hosted, OpenAI-compatible endpoint (the
deNBI vLLM gateway), not a first-party OpenAI model, which surfaced two
failure modes now handled in code rather than left to crash the pipeline:

- **A silent `None` instead of an exception.** `with_structured_output()`
  can return `None` (not raise) when the model's response contains no
  usable tool/function call. Every caller checks for `None` after
  `invoke()` and handles it exactly like a caught exception.
  Using `method="json_schema"` (constrains decoding via `response_format`
  instead of relying on the model choosing to invoke a tool) targets the
  underlying cause rather than only the symptom.
- **Schema-invalid placeholder values.** Several schemas prompt heavily
  toward answering `"unknown"` via `Literal[..., "unknown"]` fields; the
  model over-generalized that onto a few plain `int | None` / `float |
  None` / `bool | None` fields with no such option, which raised a
  `ValidationError` mid-call. Those fields
  (`schema_study_planer.py`: `FilteringPlan.min_unique_peptides`,
  `FilteringPlan.prevalence_cutoff_pct`, `BatchPlan.confounded_with_biology`)
  now have a `field_validator(mode="before")` coercing that placeholder
  string to `None`, as do the optional name/accession fields in
  `schema_standardization.py`. The same class of field exists, unfixed so
  far, in `schema_inspect_data.py`.

## Running it

Normal way, with `DENBI_TOKEN` (and optionally `DENBI_MODEL`,
`DENBI_API_BASE`) in `.env`, which Docker Compose reads automatically:

```bash
sudo docker build -t metaproteomics-sandbox:latest ./sandbox
sudo docker compose build multiagent-system
sudo docker compose run --rm multiagent-system
```

Directly on the host (needs `requirements.txt` installed, a working `docker`
CLI with access to a daemon, and the variables set in the shell, since
`main.py` does not load `.env`):

```bash
DENBI_TOKEN=your-token python main.py     # uses every CSV/TSV in input/
DENBI_TOKEN=your-token python main.py --dataset input/abundance.csv --dataset input/metadata.csv
```

With `--dataset`, the files must include exactly one abundance matrix and at
most one sample metadata file, all in the same directory.

Without `DENBI_TOKEN` the standardization stage fails and the pipeline ends
before `inspect_data`. The fallbacks of the three later agents only apply when
a call fails after standardization succeeded.

Artifacts in `workspace/`:

```
standardized/               the contract (see table above)
standardization_work/       profiles.json, file_roles_attempt*.json,
                            column_mapping_attempt*.json, term_choices.json,
                            intermediate CSV copies
evaluation/                 sdrf_comparison.json (comparison with ground truth)
dataset_summary.json        inspect_data output
study_plan.txt              study_planer output
analysis_script_plan.json   statistical_analyser output
code.py                     the generated script
output/                     files code.py produced (emptied on every run)
  execution_log.txt         status, exit code, stdout and stderr
  plots/                    images code.py produced
```

`save_code_output` only collects files written directly into `/workspace`, not
into subfolders. The sandbox run times out after 1 hour
(`TIMEOUT_SECONDS` in `sandbox/run_code.py`); the container is then killed and
the exit code is -1. A failed script does not fail the pipeline: check
`output/execution_log.txt`. `store_results_node` (not wired yet) would copy
accepted artifacts into `results/` only on a PASS audit.

## Docker Compose

[docker-compose.yml](docker-compose.yml) defines two services:

- **`analysis-sandbox`** — real, built from `./sandbox`
  (`sandbox/Dockerfile`), tagged `metaproteomics-sandbox:latest` (must
  match `IMAGE_NAME` in `sandbox/run_code.py`). Runs with `network_mode:
  none` and only `sandbox/requirements.txt` (pandas/numpy/scipy/
  matplotlib/scikit-learn; the `statistical_analyser` prompt does not
  mention scikit-learn) — no LangGraph or agent dependencies. `run_code_node`
  launches it directly via a `docker run` subprocess (not `docker compose
  run`), passing `-v <workspace>/standardized:/input:ro -v <workspace>:/workspace`
  with paths resolved at runtime (the `./input:/input` mount in
  `docker-compose.yml` applies only when the service is started by hand) — this is the container that executes
  LLM-generated analysis scripts.
- **`multiagent-system`** — builds from `docker/Dockerfile`, runs `python
  main.py`. Bind-mounts the repo at the identical absolute path
  (`${PWD}:${PWD}`) inside and outside the container, and mounts the
  host's Docker socket, since this container has no daemon of its own and
  needs `run_code_node` to launch `analysis-sandbox` as a sibling
  container (Docker-outside-of-Docker). The identical-path mount is what
  lets the host daemon resolve `run_code_node`'s absolute paths correctly,
  and what lets `multiagent-system` see `analysis-sandbox`'s output files
  afterward — both containers end up bind-mounting the same physical host
  directory. Memory is capped at
  25 GB. Needs outbound internet access to reach the LLM endpoint and EBI OLS.
  The image does not `COPY mcp_server/`; it works because the repo is
  bind-mounted at `${PWD}` and used as working directory.
