"""Structured-output schemas for the standardization stage.

The stage (graph/standardization.py) turns the messy raw input into the
standardized/ contract that every later agent reads. The LLM only makes the
decisions below; deterministic code (mcp_server/mcp_data.py tools) acts on
them and checks them:

- FileRoles      (classify_files): what each raw file is and how it is laid out
- ColumnMapping  (map_columns):    raw metadata column -> SDRF template column
- TermChoices    (curate_terms):   raw value -> ontology term picked from OLS candidates
- StandardizationManifest:         written by the stage, read by inspect_data

Kept separate from agents/ and graph/state.py to avoid an import cycle, as
with the other schemas.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

FileRoleName = Literal["abundance_matrix", "sample_metadata", "feature_annotation", "other"]
Orientation = Literal["samples_as_rows", "samples_as_columns", "not_applicable"]
IdNormalization = Literal["none", "strip", "casefold", "strip_casefold"]


def _unknown_to_none(value):
    if isinstance(value, str) and value.strip().casefold() in {"unknown", "none", "null", "n/a", ""}:
        return None
    return value


# --------------------------------------------------------------------------
# classify_files
# --------------------------------------------------------------------------
class FileRole(BaseModel):
    file_name: str = Field(description="Exact file name as given in the profiles.")
    role: FileRoleName
    orientation: Orientation = Field(
        description="sample_metadata only: samples_as_rows if each row is one sample, "
        "samples_as_columns if each column is one sample (variables as rows). "
        "not_applicable for every other role."
    )
    sample_id_column: str | None = Field(
        default=None,
        description="sample_metadata only: exact name of the column holding sample IDs "
        "AFTER the file is in samples_as_rows layout. For a samples_as_columns file this is "
        "the label in its first column whose row holds the sample IDs, or the first header "
        "cell if the header itself holds the sample IDs.",
    )
    first_sample_column: str | None = Field(
        default=None,
        description="abundance_matrix only: exact header name of the first per-sample "
        "numeric column; it and every column after it must be samples.",
    )
    feature_id_column: str | None = Field(
        default=None,
        description="abundance_matrix only: exact header name of a unique per-row feature "
        "ID column (e.g. a protein-group ID), or null to number rows.",
    )
    rationale: str | None = None

    @field_validator("sample_id_column", "first_sample_column", "feature_id_column", mode="before")
    @classmethod
    def _placeholder_to_none(cls, value):
        return _unknown_to_none(value)


class FileRoles(BaseModel):
    files: list[FileRole]
    sample_id_normalization: IdNormalization = Field(
        default="none",
        description="Normalization applied to sample IDs in BOTH the abundance header and the "
        "metadata ID column so they match. Use none unless the profiles show the IDs differ "
        "only by surrounding whitespace or letter case.",
    )
    open_questions: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------
# map_columns
# --------------------------------------------------------------------------
class ColumnMap(BaseModel):
    raw_column: str = Field(description="Exact metadata column name as it appears in the SDRF skeleton.")
    target_column: str = Field(
        description="An SDRF template column name from the allowed list, or "
        "'comment[<raw name>]' to keep a column that matches no template column."
    )
    rationale: str | None = None


class ColumnMapping(BaseModel):
    sample_template: str = Field(description="One sample-layer template name from the allowed list.")
    mappings: list[ColumnMap] = Field(default_factory=list)
    factor_columns: list[str] = Field(
        default_factory=list,
        description="Target columns that hold the experimental factor(s) under comparison; "
        "each is copied to 'factor value[<inner name>]'.",
    )
    open_questions: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------
# curate_terms
# --------------------------------------------------------------------------
class SearchQuery(BaseModel):
    raw_value: str
    search_terms: list[str] = Field(
        default_factory=list,
        description="Up to 3 full-text search terms for the ontology lookup, e.g. the expanded "
        "name of an abbreviation. Empty if the value is a placeholder or a healthy/control value.",
    )


class SearchQueries(BaseModel):
    queries: list[SearchQuery]


class TermChoice(BaseModel):
    raw_value: str
    accession: str | None = Field(
        default=None,
        description="Accession copied exactly from the candidates, or null if none fits "
        "or a reserved word is used instead.",
    )
    label: str | None = Field(default=None, description="Label of the chosen candidate.")
    reserved_word: Literal["normal", "not available", "not applicable"] | None = Field(
        default=None,
        description="Use 'normal' for healthy/control values in a disease column; "
        "'not available' if the value does not identify a term.",
    )
    rationale: str | None = None

    @field_validator("accession", "label", "reserved_word", mode="before")
    @classmethod
    def _placeholder_to_none(cls, value):
        return _unknown_to_none(value)


class TermChoices(BaseModel):
    column: str
    choices: list[TermChoice]


# --------------------------------------------------------------------------
# manifest (written by the stage, read by inspect_data)
# --------------------------------------------------------------------------
class ContractFile(BaseModel):
    path: str
    kind: Literal["sdrf", "abundance", "features", "annotation", "sample_metadata"]
    source: str | None = None
    description: str
    n_rows: int | None = None
    n_columns: int | None = None


class ColumnProvenance(BaseModel):
    column: str
    source: Literal["raw_column", "ontology_lookup", "derived", "pipeline_constant", "not_available"]
    detail: str | None = None


class StandardizationManifest(BaseModel):
    status: Literal["complete", "partial", "failed"]
    standardized_dir: str
    files: list[ContractFile] = Field(default_factory=list)
    templates: list[str] = Field(default_factory=list)
    n_samples: int | None = None
    n_samples_with_metadata: int | None = None
    unmatched_samples_example: list[str] = Field(default_factory=list)
    file_roles: FileRoles | None = None
    column_mapping: ColumnMapping | None = None
    provenance: list[ColumnProvenance] = Field(default_factory=list)
    not_available_columns: list[str] = Field(
        default_factory=list, description="SDRF columns whose value is 'not available' for every sample."
    )
    validation: dict = Field(default_factory=dict)
    issues: list[str] = Field(default_factory=list)
