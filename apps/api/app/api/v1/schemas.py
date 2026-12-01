"""Pydantic v2 request/response schemas for auth and me."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, StrictBool, model_validator


class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    name: str | None = Field(default=None, max_length=120)


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    display_name: str | None = None
    status: str
    email_verified_at: datetime | None = None


class WorkspaceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str


class MeResponse(BaseModel):
    user: UserOut
    workspace: WorkspaceOut


class UsageCountsOut(BaseModel):
    jobs_used: int
    tokens_used: int
    requests_used: int
    provider_runs: int = 0
    jobs_by_status: dict[str, int] = Field(default_factory=dict)


class UsageQuotasOut(BaseModel):
    jobs_cap: int
    tokens_cap: int
    requests_cap: int
    spend_cap_usd: float


class EstimatedCostOut(BaseModel):
    estimate_usd: float
    estimate_version: str
    is_estimate: bool = True
    disclaimer: str


class UsageResponse(BaseModel):
    """Workspace usage dashboard — costs are estimates, never live billing."""

    period: str
    counts: UsageCountsOut
    quotas: UsageQuotasOut
    estimated_cost: EstimatedCostOut
    request_id: str | None = None
    worker_metrics: dict[str, Any] = Field(default_factory=dict)


class UsageCallTotalsOut(BaseModel):
    calls: int
    tokens_in: int
    tokens_out: int
    cost_usd: float


class UsageDayOut(BaseModel):
    date: str
    cost_usd: float
    tokens: int


class UsageOperationOut(UsageCallTotalsOut):
    operation: str


class UsageModelOut(UsageCallTotalsOut):
    provider: str
    model: str


class UsageSourceOut(UsageCallTotalsOut):
    source: str


class UsagePriceGapOut(BaseModel):
    provider: str
    model: str
    calls: int


class UsageBreakdownResponse(BaseModel):
    """One month of ledger rows, aggregated. Costs are list-price estimates."""

    period: str
    totals: UsageCallTotalsOut
    by_day: list[UsageDayOut]
    by_operation: list[UsageOperationOut]
    by_model: list[UsageModelOut]
    by_source: list[UsageSourceOut]
    unpriced_models: list[UsagePriceGapOut]
    fallback_models: list[UsagePriceGapOut]
    refused_calls: int
    failed_calls: int
    is_estimate: bool = True
    estimate_version: str
    disclaimer: str
    request_id: str | None = None


class UsageRecentRequestOut(BaseModel):
    """One request (a lesson, a question...) from its ledger rows. Ids and counts only."""

    request_id: str
    operation: str
    video_id: str | None = None
    thread_id: str | None = None
    started_at: datetime
    calls: int
    failed_calls: int
    refused_calls: int
    total_tokens: int
    total_cost_usd: float
    slowest_operation: str | None = None
    slowest_latency_ms: int | None = None


class UsageRecentResponse(BaseModel):
    requests: list[UsageRecentRequestOut]
    is_estimate: bool = True
    request_id: str | None = None


class AuthOkResponse(BaseModel):
    user: UserOut
    workspace: WorkspaceOut


class VideoOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workspace_id: uuid.UUID
    youtube_video_id: str
    title: str
    status: str
    channel_title: str | None = None
    duration_seconds: int | None = None
    source_url: str | None = None
    metadata_json: dict[str, Any] | None = None
    transcript_access: bool = False
    coverage: str | None = None
    pinned: bool = False


class ImportNoticeOut(BaseModel):
    code: str
    message: str


class YoutubeImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    youtube_url: str = Field(min_length=8, max_length=2048)


class VideoImportResponse(BaseModel):
    video: VideoOut
    created: bool
    notices: list[ImportNoticeOut]
    companion_playlist_id: str | None = None
    # Explicit product constraint for clients/UI.
    transcript_from_url: bool = False


class VideoListResponse(BaseModel):
    items: list[VideoOut]
    limit: int


class PlaylistItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    playlist_position: int
    youtube_video_id: str
    video_id: uuid.UUID | None = None
    state: str


class PlaylistOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workspace_id: uuid.UUID
    youtube_playlist_id: str
    title: str
    status: str
    total_items: int
    items: list[PlaylistItemOut] = Field(default_factory=list)
    coverage: dict[str, int] | None = None
    transcript_from_url: bool = False


class PlaylistImportResponse(BaseModel):
    playlist: PlaylistOut
    created: bool
    truncated: bool
    notices: list[ImportNoticeOut]
    transcript_from_url: bool = False


class PlaylistListItemOut(BaseModel):
    """Summary row for library listings — coverage without full item payload."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workspace_id: uuid.UUID
    youtube_playlist_id: str
    title: str
    status: str
    total_items: int
    coverage: dict[str, int] | None = None
    transcript_from_url: bool = False


class PlaylistListResponse(BaseModel):
    items: list[PlaylistListItemOut]
    limit: int


class ModelCapabilitiesOut(BaseModel):
    supports_json_schema: bool
    supports_stream: bool
    supports_vision: bool
    supports_batch: bool
    max_context_tokens: int


class ChatProviderSettingsOut(BaseModel):
    provider: str
    model: str
    key_configured: bool
    capabilities: ModelCapabilitiesOut
    allowlisted_providers: list[str]
    allowlisted_models: list[str]


class EmbeddingProviderSettingsOut(BaseModel):
    provider: str
    model: str
    dimensions: int
    profile_id: str
    key_configured: bool
    capabilities: ModelCapabilitiesOut
    allowlisted_providers: list[str]
    allowlisted_models: list[str]
    deepseek_embeddings_supported: bool = False


class ProviderLimitsOut(BaseModel):
    request_timeout_seconds: int
    max_output_tokens: int
    max_input_characters: int
    max_retries: int


class ProviderSettingsResponse(BaseModel):
    """Public provider configuration — never includes API keys or secret material."""

    chat: ChatProviderSettingsOut
    embeddings: EmbeddingProviderSettingsOut
    limits: ProviderLimitsOut


class TranscriptUploadAccepted(BaseModel):
    """202 response for authorized transcript ingestion."""

    job_id: uuid.UUID
    status: str
    stage: str
    percent: int
    source_asset_id: uuid.UUID | None = None
    source_revision: int | None = None
    timecode_quality: str | None = None
    replay: bool = False


class MediaUploadAccepted(BaseModel):
    """202 response for opt-in authorized media ingestion (phase 17)."""

    job_id: uuid.UUID
    status: str
    stage: str
    percent: int
    media_asset_id: uuid.UUID | None = None
    source_asset_id: uuid.UUID | None = None
    timecode_quality: str | None = None
    media_kind: str | None = None
    replay: bool = False


class VideoDeleteResponse(BaseModel):
    """Deletion removes media blobs, frames, source assets, and index points."""

    video_id: uuid.UUID
    media_removed: int
    frames_removed: int
    storage_keys_removed: int
    index_points_removed: int


class JobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workspace_id: uuid.UUID
    video_id: uuid.UUID | None = None
    source_asset_id: uuid.UUID | None = None
    job_type: str
    status: str
    stage: str
    attempt: int
    percent: int
    last_error_code: str | None = None
    result_resource_id: uuid.UUID | None = None


class TranscriptSegmentOut(BaseModel):
    """Sanitized segment for UI — text is markup-stripped; never raw HTML."""

    id: uuid.UUID
    ordinal: int
    text: str
    start_ms: int | None = None
    end_ms: int | None = None
    content_hash: str


class SourceAssetOut(BaseModel):
    id: uuid.UUID
    video_id: uuid.UUID
    source_kind: str
    content_hash: str
    timecode_quality: str
    source_revision: int
    rights_attested_at: datetime | None = None
    segments: list[TranscriptSegmentOut] = Field(default_factory=list)


class ChapterOut(BaseModel):
    id: uuid.UUID
    video_id: uuid.UUID
    workspace_id: uuid.UUID
    source_revision: int
    title: str
    start_segment_id: uuid.UUID | None = None
    end_segment_id: uuid.UUID | None = None
    topic_json: dict[str, Any] | None = None


class ChapterListResponse(BaseModel):
    items: list[ChapterOut]
    source_revision: int | None = None


class SummaryClaimOut(BaseModel):
    text: str
    evidence_segment_ids: list[str] = Field(default_factory=list)
    provenance: str = "source_supported"


class SummaryExampleOut(BaseModel):
    text: str
    origin: str = "ai_generated_illustration"


class SummaryOut(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    scope_kind: str
    scope_id: uuid.UUID
    summary_kind: str
    revision: int
    status: str
    summary: str
    key_points: list[str] = Field(default_factory=list)
    claims: list[SummaryClaimOut] = Field(default_factory=list)
    examples: list[SummaryExampleOut] = Field(default_factory=list)
    evidence_segment_ids: list[str] = Field(default_factory=list)
    origin: str | None = None
    coverage_json: dict[str, Any] | None = None
    provider_run_id: uuid.UUID | None = None
    cache_hit: bool = False


class SummaryListResponse(BaseModel):
    items: list[SummaryOut]
    blocked: bool = False
    source_revision: int | None = None


class SummarizeAccepted(BaseModel):
    video_id: uuid.UUID
    chapter_count: int
    summary_count: int
    cache_hits: int
    provider_calls: int
    blocked: bool
    source_revision: int


class CreateChatThreadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope_kind: str = Field(pattern="^(video|playlist|library)$")
    scope_id: uuid.UUID | None = None
    title: str | None = Field(default=None, max_length=300)


class ChatThreadOut(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    scope_kind: str
    scope_id: uuid.UUID | None = None
    title: str | None = None
    created_by: uuid.UUID
    created_at: datetime


class PostChatMessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=20_000)
    explanation_mode: str = Field(default="standard", pattern="^(simple|standard|technical)$")


class QaClaimOut(BaseModel):
    text: str
    citation_segment_ids: list[str] = Field(default_factory=list)


class QaAnalogyOut(BaseModel):
    text: str
    origin: str = "ai_generated_illustration"


class CitationOut(BaseModel):
    citation_id: str
    video_id: uuid.UUID
    video_title: str
    segment_id: uuid.UUID
    snippet: str
    start_ms: int | None = None
    end_ms: int | None = None
    youtube_url: str | None = None
    timing_verified: bool = False


class ChatMessageOut(BaseModel):
    id: uuid.UUID
    thread_id: uuid.UUID
    workspace_id: uuid.UUID
    role: str
    content: str
    explanation_mode: str | None = None
    confidence_label: str | None = None
    unsupported: bool = False
    claims: list[QaClaimOut] = Field(default_factory=list)
    analogies: list[QaAnalogyOut] = Field(default_factory=list)
    citations: list[CitationOut] = Field(default_factory=list)
    provider_run_id: uuid.UUID | None = None
    created_at: datetime


class PostChatMessageResponse(BaseModel):
    user_message: ChatMessageOut
    assistant_message: ChatMessageOut
    unsupported: bool
    confidence_label: str
    explanation_mode: str


class ChatMessageListResponse(BaseModel):
    items: list[ChatMessageOut]
    limit: int


class PlaylistSynthesizeAccepted(BaseModel):
    """202 response for playlist course synthesis."""

    job_id: uuid.UUID
    status: str
    stage: str
    percent: int
    playlist_id: uuid.UUID
    replay: bool = False


class PlaylistTakeawayOut(BaseModel):
    text: str
    source_video_ids: list[str] = Field(default_factory=list)
    evidence_segment_ids: list[str] = Field(default_factory=list)
    provenance: str = "source_supported"


class TopicModuleOut(BaseModel):
    title: str
    summary: str
    video_ids: list[str] = Field(default_factory=list)
    evidence_segment_ids: list[str] = Field(default_factory=list)


class LearningMapNodeOut(BaseModel):
    label: str
    video_ids: list[str] = Field(default_factory=list)
    order: int = 0


class CrossVideoConceptOut(BaseModel):
    name: str
    description: str
    video_ids: list[str] = Field(default_factory=list)
    evidence_segment_ids: list[str] = Field(default_factory=list)


class RedundantTopicOut(BaseModel):
    topic: str
    video_ids: list[str] = Field(default_factory=list)
    note: str = ""


class PlaylistCourseSummaryOut(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    playlist_id: uuid.UUID
    summary_kind: str
    status: str
    coverage_label: str
    coverage_ratio: float
    included_count: int
    excluded_count: int
    total_count: int
    included_video_ids: list[str] = Field(default_factory=list)
    excluded_video_ids: list[str] = Field(default_factory=list)
    source_revisions: dict[str, int] = Field(default_factory=dict)
    caveat: str | None = None
    overview: str
    topic_modules: list[TopicModuleOut] = Field(default_factory=list)
    learning_map: list[LearningMapNodeOut] = Field(default_factory=list)
    cross_video_concepts: list[CrossVideoConceptOut] = Field(default_factory=list)
    redundant_topics: list[RedundantTopicOut] = Field(default_factory=list)
    key_takeaways: list[PlaylistTakeawayOut] = Field(default_factory=list)
    origin: str | None = None
    cache_hit: bool = False
    video_cache_hits: int = 0
    provider_run_id: uuid.UUID | None = None


# --- Tutor / quiz / spaced review (phase 18) ---


class GenerateTutorDeckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    video_id: uuid.UUID
    presentation_language: str | None = Field(
        default=None, pattern="^(en|ta)$"
    )


class TutorEvidenceOut(BaseModel):
    segment_id: uuid.UUID
    snippet: str
    start_ms: int | None = None
    end_ms: int | None = None
    youtube_url: str | None = None
    timing_verified: bool = False


class StudyItemOut(BaseModel):
    id: uuid.UUID
    deck_id: uuid.UUID
    item_kind: str
    ordinal: int
    prompt: str
    answer: str
    explanation: str
    explanation_origin: str
    choices: list[str] = Field(default_factory=list)
    correct_choice_index: int | None = None
    evidence_segment_ids: list[str] = Field(default_factory=list)
    evidence: list[TutorEvidenceOut] = Field(default_factory=list)
    presentation: dict[str, Any] = Field(default_factory=dict)
    concept_id: uuid.UUID | None = None


class ConceptOut(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    video_id: uuid.UUID | None = None
    canonical_name: str
    description: str
    evidence_segment_ids: list[str] = Field(default_factory=list)


class ConceptEdgeOut(BaseModel):
    id: uuid.UUID
    src_concept_id: uuid.UUID
    dst_concept_id: uuid.UUID
    relation: str
    evidence_span_id: uuid.UUID | None = None


class StudyDeckOut(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    user_id: uuid.UUID
    video_id: uuid.UUID
    title: str
    presentation_language: str
    source_revision: int
    status: str
    origin: str
    items: list[StudyItemOut] = Field(default_factory=list)
    concepts: list[ConceptOut] = Field(default_factory=list)
    concept_edges: list[ConceptEdgeOut] = Field(default_factory=list)
    disclaimer: str
    created_at: datetime


class StudyDeckListResponse(BaseModel):
    items: list[StudyDeckOut]
    disclaimer: str


class QuizAttemptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_id: uuid.UUID
    selected_choice_index: int | None = None
    response_text: str | None = Field(default=None, max_length=4000)


class QuizAttemptOut(BaseModel):
    id: uuid.UUID
    deck_id: uuid.UUID
    item_id: uuid.UUID
    is_correct: bool
    evidence_resolved: bool
    evidence: list[TutorEvidenceOut] = Field(default_factory=list)
    explanation: str
    explanation_origin: str
    correct_choice_index: int | None = None
    created_at: datetime


class ReviewSubmitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    grade: str = Field(pattern="^(again|hard|good|easy)$")


class ReviewItemOut(BaseModel):
    schedule_id: uuid.UUID
    item: StudyItemOut
    due_at: datetime
    interval_days: float
    ease_factor: float
    repetitions: int
    last_result: str | None = None


class ReviewListResponse(BaseModel):
    items: list[ReviewItemOut]
    disclaimer: str


class LearnerProgressOut(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    user_id: uuid.UUID
    video_id: uuid.UUID | None = None
    deck_id: uuid.UUID | None = None
    items_seen: int
    items_correct: int
    reviews_completed: int
    last_activity_at: datetime | None = None
    disclaimer: str


class LearnerProgressListResponse(BaseModel):
    items: list[LearnerProgressOut]
    disclaimer: str


class ConceptGraphResponse(BaseModel):
    concepts: list[ConceptOut]
    edges: list[ConceptEdgeOut]


class TutorPreferencesOut(BaseModel):
    presentation_language: str


class TutorPreferencesUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    presentation_language: str = Field(pattern="^(en|ta)$")


class SaveLessonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    youtube_video_id: str = Field(min_length=11, max_length=11)
    title: str = Field(default="", max_length=500)
    channel_title: str | None = Field(default=None, max_length=300)
    summary: str = Field(default="", max_length=20_000)
    key_points: list[str] = Field(default_factory=list, max_length=8)
    transcript: str = Field(min_length=1, max_length=200_000)
    source_url: str = Field(min_length=8, max_length=2048)


class LessonSegmentOut(BaseModel):
    id: uuid.UUID
    ordinal: int
    text: str
    content_hash: str
    start_ms: int | None = None
    end_ms: int | None = None
    evidence_origin: str
    evidence_provider: str
    source_kind: str


class LessonSummaryOut(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    youtube_video_id: str
    title: str
    status: str
    channel_title: str | None = None
    duration_seconds: int | None = None
    source_url: str | None = None
    last_opened_at: datetime | None = None
    summary: str
    key_points: list[str]
    transcript_access: bool = True
    pinned: bool = False
    segment_ids: list[uuid.UUID]


class LessonListResponse(BaseModel):
    items: list[LessonSummaryOut]
    learning_history_limit: int


class LessonDetailOut(BaseModel):
    video: VideoOut
    last_opened_at: datetime | None = None
    summary: str
    key_points: list[str]
    source_kind: str
    created: bool = False
    segments: list[LessonSegmentOut]


class LearningHistorySettingsOut(BaseModel):
    learning_history_limit: int


class LearningHistorySettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    learning_history_limit: int = Field(ge=1, le=100)


class PinLessonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # JSON true/false only; "yes", 1, or "true" are rejected rather than coerced.
    pinned: StrictBool


class PinLessonOut(BaseModel):
    video_id: uuid.UUID
    pinned: bool


class LessonChatSectionIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    heading: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=8_000)


class LessonChatSourceIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str = Field(min_length=1, max_length=500)
    url: str = Field(min_length=8, max_length=2_048)
    kind: str = Field(default="other", pattern="^(paper|official|other)$")
    provider: str = Field(pattern="^(tavily|semantic_scholar|openalex)$")


class WebSearchPlanIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    queries: list[str] = Field(default_factory=list, max_length=4)
    keywords: list[str] = Field(default_factory=list, max_length=8)
    score: int = Field(default=0, ge=0, le=100)
    accepted: bool = False
    note: str = Field(default="", max_length=240)


class LessonChatAnswerIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    lesson: list[LessonChatSectionIn] = Field(default_factory=list, max_length=8)
    external: list[LessonChatSectionIn] = Field(default_factory=list, max_length=8)
    sources: list[LessonChatSourceIn] = Field(default_factory=list, max_length=8)
    web_search: WebSearchPlanIn | None = None


class PostLessonChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=8_000)
    explanation_mode: str = Field(default="standard", pattern="^(simple|standard|technical)$")
    external_search: bool = True
    answer: LessonChatAnswerIn | None = None


class PrepareLessonChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    external_search: bool = True


class LessonChatMessageOut(BaseModel):
    id: uuid.UUID
    thread_id: uuid.UUID
    workspace_id: uuid.UUID
    role: str
    content: str
    explanation_mode: str | None = None
    external_search_enabled: bool | None = None
    content_json: dict[str, Any] | None = None
    confidence_label: str | None = None
    unsupported: bool = False
    created_at: datetime


class PrepareLessonChatResponse(BaseModel):
    thread_id: uuid.UUID | None = None
    packed_history: str
    segment_ids: list[uuid.UUID]


class LessonSearchHitIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str = Field(default="", max_length=500)
    url: str = Field(min_length=8, max_length=2_048)
    snippet: str = Field(default="", max_length=4_000)
    provider: str = Field(pattern="^(tavily|semantic_scholar|openalex)$")
    kind: str = Field(default="other", pattern="^(paper|official|other)$")


class RetrieveLessonChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=8_000)
    external_search: bool = True
    sources: list[LessonSearchHitIn] = Field(default_factory=list, max_length=8)


class EvidencePassageOut(BaseModel):
    id: uuid.UUID
    evidence_origin: str
    evidence_provider: str
    text: str
    title: str = ""
    source_url: str = ""


class KeptEvidenceOut(BaseModel):
    id: uuid.UUID
    evidence_origin: str


class RetrieveLessonChatResponse(BaseModel):
    thread_id: uuid.UUID
    decision: str
    video_covered: bool
    passages: list[EvidencePassageOut]
    kept: list[KeptEvidenceOut]


class LessonChatStateResponse(BaseModel):
    thread: ChatThreadOut | None = None
    messages: list[LessonChatMessageOut]
    segment_ids: list[uuid.UUID]


class PostLessonChatResponse(BaseModel):
    thread: ChatThreadOut
    user_message: LessonChatMessageOut
    assistant_message: LessonChatMessageOut
    segment_ids: list[uuid.UUID]


class LessonChatMessageListResponse(BaseModel):
    items: list[LessonChatMessageOut]


# --- Web usage metering (session 13) -------------------------------------------------
# The Next.js server reports counts only. It never sends a cost, and no prompt, lesson,
# transcript, question, or search-result text: unknown fields are rejected.

WebUsageProvider = Literal["gemini", "tavily"]
WebUsageOperation = Literal[
    "web.lesson_build", "web.lesson_ask", "web.search_plan", "web.search_tavily"
]
WebUsageStatus = Literal["succeeded", "failed", "timeout"]

WEB_USAGE_MAX_EVENTS = 20
_WEB_PROVIDER_FOR_OPERATION: dict[str, str] = {
    "web.lesson_build": "gemini",
    "web.lesson_ask": "gemini",
    "web.search_plan": "gemini",
    "web.search_tavily": "tavily",
}
_MODEL_ID = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$"
_TOKEN_MAX = 10_000_000


def _check_operation_provider(operation: str, provider: str) -> None:
    if _WEB_PROVIDER_FOR_OPERATION[operation] != provider:
        msg = f"{operation} is not a {provider} operation"
        raise ValueError(msg)


class WebUsageReserveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: WebUsageOperation
    provider: WebUsageProvider
    model: str = Field(pattern=_MODEL_ID)
    est_input_tokens: int = Field(default=0, ge=0, le=_TOKEN_MAX)
    max_output_tokens: int | None = Field(default=None, ge=0, le=_TOKEN_MAX)
    unit_count: int | None = Field(default=None, ge=1, le=100)

    @model_validator(mode="after")
    def _one_bound(self) -> WebUsageReserveRequest:
        _check_operation_provider(self.operation, self.provider)
        if self.provider == "tavily":
            if self.unit_count is None or self.max_output_tokens is not None:
                raise ValueError("a tavily reservation takes unit_count only")
        elif self.max_output_tokens is None or self.unit_count is not None:
            raise ValueError("a gemini reservation takes max_output_tokens")
        return self


class WebUsageReserveResponse(BaseModel):
    reservation_id: uuid.UUID


class WebUsageEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idempotency_key: uuid.UUID
    provider: WebUsageProvider
    model: str = Field(pattern=_MODEL_ID)
    operation: WebUsageOperation
    attempt: int = Field(default=1, ge=1, le=WEB_USAGE_MAX_EVENTS)
    status: WebUsageStatus
    input_tokens: int | None = Field(default=None, ge=0, le=_TOKEN_MAX)
    output_tokens: int | None = Field(default=None, ge=0, le=_TOKEN_MAX)
    cached_tokens: int | None = Field(default=None, ge=0, le=_TOKEN_MAX)
    thinking_tokens: int | None = Field(default=None, ge=0, le=_TOKEN_MAX)
    unit_count: int | None = Field(default=None, ge=0, le=100)
    latency_ms: int = Field(default=0, ge=0, le=3_600_000)
    request_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._:-]{1,64}$")

    @model_validator(mode="after")
    def _matches_operation(self) -> WebUsageEvent:
        _check_operation_provider(self.operation, self.provider)
        return self


class WebUsageSettleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reservation_id: uuid.UUID
    events: list[WebUsageEvent] = Field(default_factory=list, max_length=WEB_USAGE_MAX_EVENTS)


class WebUsageSettleResponse(BaseModel):
    reservation_id: uuid.UUID
    recorded: int
