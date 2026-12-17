from operator import add
from typing import Annotated, NotRequired, Required, TypedDict

from schemas.analysis_script_plan import AnalysisScriptPlan
from schemas.schema_inspect_data import DatasetSummary
from schemas.schema_standardization import ColumnMapping, FileRoles, StandardizationManifest
from schemas.schema_study_planer import StudyPlan


class MetaproteomicsAnalysisState(TypedDict, total=False):
    # Every CSV/TSV that belongs to the study (metadata, abundance, annotations).
    data_raw_paths: Required[list[str]]
    dataset_summary: NotRequired[DatasetSummary | None]

    # Standardization stage (graph/standardization.py), runs before inspect_data.
    # Internal working state:
    std_profiles: NotRequired[dict | None]
    std_attempts: NotRequired[int]
    std_feedback: NotRequired[list[str]]  # overwritten, not appended: current rejection reasons
    std_paths: NotRequired[dict | None]
    std_provenance: NotRequired[list[dict]]
    file_roles: NotRequired[FileRoles | None]
    column_mapping: NotRequired[ColumnMapping | None]
    # Results read by later nodes:
    standardization_status: NotRequired[str | None]  # complete | partial | failed
    standardization_manifest: NotRequired[StandardizationManifest | None]
    standardized_files: NotRequired[list[str]]  # contract files; the only input of inspect_data
    sdrf_path: NotRequired[str | None]
    sdrf_validation: NotRequired[dict | None]
    sdrf_comparison: NotRequired[dict | None]  # evaluation only, never passed to agents

    # Produced by the planner
    study_plan: Required[StudyPlan]

    # Produced by the statistical_analyser
    analysis_script_plan: NotRequired[AnalysisScriptPlan | None]

    # Produced by the auditor
    code_text: NotRequired[str | None]
    code_path: NotRequired[str | None]

    # Produced by run_code (the sandbox execution boundary)
    execution_status: NotRequired[str | None]
    execution_stdout: NotRequired[str | None]
    execution_stderr: NotRequired[str | None]
    execution_exit_code: NotRequired[int | None]

    # Produced during analysis
    output_files:list[str] | None

    evaluation: str
    evaluator_feedback:Required[str | None]

    # Multiple nodes may contribute issues, so append instead of overwrite
    issues: Annotated[list[str], add]
    retry_count: int