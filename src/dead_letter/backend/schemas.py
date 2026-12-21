"""Pydantic API contracts for dead-letter backend."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, PlainSerializer, field_validator, model_validator
from pydantic_core import PydanticCustomError

from dead_letter.core.types import ThreadMode, ThreadOrder

JobStatus = Literal[
    "queued",
    "running",
    "succeeded",
    "completed_with_errors",
    "failed",
    "cancelled",
]


def _reject_lone_surrogates(value: str) -> str:
    # A JSON body may escape a lone surrogate (\ud800). Pydantic passes it through
    # an unconstrained ``str``, where it later breaks a path or the response;
    # length-constrained strings, Literals and enums already reject it like this.
    # Strict UTF-8 refuses every code point in U+D800..U+DFFF, including the
    # surrogate escapes (\udcff) that os.fsencode would accept.
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise PydanticCustomError(
            "string_unicode",
            "Input should be a valid string, unable to parse raw data as a unicode string",
        ) from None
    return value


RequestText = Annotated[str, AfterValidator(_reject_lone_surrogates)]
"""Caller text that can reach the filesystem or a response: valid Unicode only."""


def _escape_surrogates(value: str) -> str:
    # Exception text and names read from disk can carry surrogate escapes
    # (U+D800..U+DFFF), which no JSON response can encode. Show each one as
    # the six characters \udcff instead, so the error stays visible.
    return value.encode("utf-8", "backslashreplace").decode("utf-8")


ErrorText = Annotated[str, AfterValidator(_escape_surrogates)]

DiskText = Annotated[str, PlainSerializer(_escape_surrogates, when_used="json")]
"""A path or name read from disk: exact in memory, escaped only in the JSON response.

A serializer rather than a validator, because job records hold these models and
assign to their fields while they run.
"""


def _submittable_path(value: str | None) -> str | None:
    # An escaped path can be the exact name of another file, so a path the
    # client is told to submit is left out instead of escaped.
    if value is None:
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return value

ErrorStage = Literal["validation", "backend", "core"]
DiagnosticState = Literal["normal", "degraded", "review_recommended"]
SelectedBody = Literal["html", "plain"]
SegmentationPath = Literal["html", "plain_fallback"]
ClientHint = Literal["gmail", "outlook", "front", "proton", "yahoo", "generic"] | None
ConfidenceLevel = Literal["high", "medium", "low"]
WarningSeverity = Literal["warning"]


class ErrorItem(BaseModel):
    path: ErrorText | None = None
    code: str
    message: ErrorText
    stage: ErrorStage


class Progress(BaseModel):
    total: int = Field(default=0, ge=0)
    completed: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    current: DiskText | None = None


class Summary(BaseModel):
    written: int = Field(default=0, ge=0)
    skipped: int = Field(default=0, ge=0)
    errors: int = Field(default=0, ge=0)


class DiagnosticWarning(BaseModel):
    code: str
    message: str
    severity: WarningSeverity = "warning"


class StrippedImageInfo(BaseModel):
    category: Literal["signature_image", "tracking_pixel"]
    reason: str
    reference: str


class StrippedHiddenTextInfo(BaseModel):
    count: int
    reasons: list[str] = Field(default_factory=list)


class AttachmentCounts(BaseModel):
    referenced: int
    retained: int


class QualityDiagnostics(BaseModel):
    state: DiagnosticState
    selected_body: SelectedBody
    segmentation_path: SegmentationPath
    client_hint: ClientHint = None
    confidence: ConfidenceLevel
    fallback_used: Literal[
        "plain_text_reply_parser",
        "html_failure_plain_text_fallback",
        "html_markdown_panic_repaired",
    ] | None = None
    warnings: list[DiagnosticWarning] = Field(default_factory=list)
    stripped_images: list[StrippedImageInfo] = Field(default_factory=list)
    stripped_hidden_text: StrippedHiddenTextInfo | None = None
    attachments: AttachmentCounts | None = None


class JobOptions(BaseModel):
    strip_signatures: bool = False
    strip_disclaimers: bool = False
    strip_quoted_headers: bool = False
    strip_signature_images: bool = False
    strip_tracking_pixels: bool = False
    strip_hidden_text: bool = True
    embed_inline_images: bool = False
    include_all_headers: bool = False
    include_raw_html: bool = False
    no_calendar_summary: bool = False
    allow_fallback_on_html_error: bool = False
    allow_html_repair_on_panic: bool = False
    delete_eml: bool = False
    dry_run: bool = False
    thread_mode: ThreadMode = ThreadMode.LATEST
    thread_order: ThreadOrder = ThreadOrder.OLDEST_FIRST
    report: bool = False

    model_config = ConfigDict(extra="ignore")


class JobCreateRequest(BaseModel):
    mode: Literal["file", "directory"]
    input_path: RequestText
    options: JobOptions = Field(default_factory=JobOptions)

    model_config = ConfigDict(extra="forbid")


class MboxJobOptions(BaseModel):
    """Copy-only archive options; source deletion and output paths are not inputs."""

    strip_signatures: bool = False
    strip_disclaimers: bool = False
    strip_quoted_headers: bool = False
    strip_signature_images: bool = False
    strip_tracking_pixels: bool = False
    strip_hidden_text: bool = True
    embed_inline_images: bool = False
    include_all_headers: bool = False
    include_raw_html: bool = False
    no_calendar_summary: bool = False
    allow_fallback_on_html_error: bool = False
    allow_html_repair_on_panic: bool = False
    thread_mode: ThreadMode = ThreadMode.LATEST
    thread_order: ThreadOrder = ThreadOrder.OLDEST_FIRST
    member: RequestText | None = Field(default=None, max_length=1024)
    timeout_seconds: float = Field(default=30.0, gt=0, le=300, allow_inf_nan=False, strict=True)

    model_config = ConfigDict(extra="forbid")

    @field_validator("member", mode="before")
    @classmethod
    def validate_member_name(cls, value):
        if isinstance(value, str) and (
            len(value) > 1024 or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in value)
        ):
            raise PydanticCustomError(
                "mbox_invalid_member",
                "member must be at most 1024 characters and contain no control characters",
            )
        return value


class MboxJobCreateRequest(BaseModel):
    input_path: RequestText = Field(min_length=1, max_length=4096)
    options: MboxJobOptions = Field(default_factory=MboxJobOptions)

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def validate_member(self) -> MboxJobCreateRequest:
        if self.options.member is not None and self.input_path.lower().endswith(".mbox"):
            raise PydanticCustomError(
                "mbox_member_requires_archive",
                "member is only supported for compressed MBOX archives",
            )
        return self


class MboxProgress(BaseModel):
    """Bytes cover completed records; the record total is never pre-scanned."""

    source_path: DiskText
    records_total: None = None
    records_processed: int = Field(default=0, ge=0)
    bytes_total: int = Field(ge=0)
    bytes_processed: int = Field(default=0, ge=0)
    failures_omitted: int = Field(default=0, ge=0)
    phase: Literal["queued", "converting", "publishing", "finished"] = "queued"
    # A resumed job re-verifies completed bundles; those count as reused.
    resumed: bool = False
    records_reused: int = Field(default=0, ge=0)


class MboxResumableJob(BaseModel):
    """A stopped web MBOX job whose source still has its admitted identity."""

    id: str
    origin: Literal["manual", "upload"]
    source_name: DiskText
    member: str | None = None
    reason: Literal["cancelled", "disk_space", "interrupted"]
    records_processed: int | None = None
    updated_at: datetime
    job_path: DiskText


class MboxResumableJobsResponse(BaseModel):
    jobs: list[MboxResumableJob]


class OutputLocation(BaseModel):
    strategy: Literal["cabinet"]
    cabinet_path: DiskText
    bundle_path: DiskText | None = None
    job_path: DiskText | None = None


class JobCreateResponse(BaseModel):
    id: str
    status: JobStatus
    output_location: OutputLocation


class JobRetryRequest(BaseModel):
    action: Literal["retry_with_html_fallback", "retry_with_html_repair"]

    model_config = ConfigDict(extra="forbid")


class JobStatusResponse(BaseModel):
    id: str
    status: JobStatus
    kind: Literal["eml", "mbox"] = "eml"
    origin: str = "manual"
    output_location: OutputLocation
    cancel_requested: bool
    progress: Progress
    mbox: MboxProgress | None = None
    resumable: bool = False
    summary: Summary
    errors: list[ErrorItem]
    recovery_actions: list[dict[str, str]] = Field(default_factory=list)
    diagnostics: QualityDiagnostics | None = None
    report_path: DiskText | None = None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class AggregateTotals(BaseModel):
    jobs_completed: int = Field(default=0, ge=0)
    total_written: int = Field(default=0, ge=0)
    total_skipped: int = Field(default=0, ge=0)
    total_errors: int = Field(default=0, ge=0)


class JobHistoryResponse(BaseModel):
    jobs: list[JobStatusResponse]
    totals: AggregateTotals


class ImportStartResponse(BaseModel):
    imported_path: DiskText
    id: str
    status: JobStatus
    output_location: OutputLocation


class BatchImportStartResponse(BaseModel):
    imported_paths: list[DiskText]
    id: str
    status: JobStatus
    output_location: OutputLocation


class JobCancelResponse(BaseModel):
    id: str
    status: JobStatus
    accepted: bool


class FsEntryResponse(BaseModel):
    name: DiskText
    path: DiskText
    input_path: Annotated[str | None, AfterValidator(_submittable_path)]
    type: Literal["file", "directory"]
    size: int = Field(ge=0)
    modified: str


class FsListResponse(BaseModel):
    path: DiskText
    entries: list[FsEntryResponse]


class WatchStartRequest(BaseModel):
    path: RequestText
    options: JobOptions = Field(default_factory=JobOptions)

    model_config = ConfigDict(extra="forbid")


class WatchStatusResponse(BaseModel):
    active: bool
    path: DiskText | None = None
    files_detected: int = Field(default=0, ge=0)
    jobs_created: int = Field(default=0, ge=0)
    failed_events: int = Field(default=0, ge=0)
    last_error: ErrorItem | None = None
    latest_job_id: str | None = None
    latest_job_status: JobStatus | None = None


class SettingsLoadError(BaseModel):
    code: Literal["settings_unreadable", "settings_malformed", "settings_rejected", "settings_folder_missing"]
    message: str


class SettingsResponse(BaseModel):
    configured: bool
    inbox_path: DiskText | None = None
    cabinet_path: DiskText | None = None
    load_error: SettingsLoadError | None = None


class SettingsUpdateRequest(BaseModel):
    inbox_path: RequestText
    cabinet_path: RequestText

    model_config = ConfigDict(extra="forbid")


class OpenFolderResponse(BaseModel):
    path: DiskText
