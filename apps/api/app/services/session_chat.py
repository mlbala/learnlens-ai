"""One stored chat thread per workspace and lesson video.

Neon holds the turns and outside-search rows. Qdrant holds derived points for
the video lane and the external lane. Full passage text stays in Neon.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.contracts import ModelRequest, TextModel
from app.ai.errors import ProviderTemporarilyUnavailable
from app.ai.factory import build_text_model
from app.core.observability.llm_context import llm_operation
from app.core.settings import Settings
from app.db.models import ExternalEvidence, TranscriptSegment, Video
from app.db.models.chat import ChatMessage, ChatThread
from app.db.repositories.chat import ChatMessageRepository, ChatThreadRepository
from app.retrieval.session_lanes import (
    ABSTAIN_BODY,
    ABSTAIN_HEADING,
    ORIGIN_EXTERNAL,
    ORIGIN_VIDEO,
    SessionReranker,
)
from app.retrieval.subject_gate import SubjectGate, lesson_subject
from app.services.answer_usage import answer_usage_line
from app.services.packet_cache import packet_key, remember_packet, take_packet
from app.services.session_evidence import EvidencePacket, SearchHitInput, SessionEvidenceService
from app.services.session_judge import SessionJudge, build_judge_request, select_judge
from app.services.session_review import (
    ModelSessionReviewer,
    ReviewRequest,
    ReviewUnavailable,
    ReviewVerdict,
    SessionReviewer,
    build_review_request,
    deterministic_reasons,
    is_retired_chat_model,
    is_review_timeout,
    merge_verdict,
    rejection_note,
    withheld_answer,
)
from app.services.usage import WorkspaceQuotaExceeded

logger = logging.getLogger(__name__)

HISTORY_TURN_LIMIT = 8
SOURCE_PROVIDERS = frozenset({"tavily", "semantic_scholar", "openalex"})
FOLLOWUP_RULE = (
    'Pronouns and short follow-ups such as "explain that", "give an example", and "why" '
    "refer to the previous lesson panel. They do not refer to an earlier paper summary."
)
_SECTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["heading", "body"],
    "properties": {"heading": {"type": "string"}, "body": {"type": "string"}},
}
LESSON_FOLLOWUP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["lesson", "external"],
    "properties": {
        "lesson": {"type": "array", "items": _SECTION_SCHEMA},
        "external": {"type": "array", "items": _SECTION_SCHEMA},
    },
}


class SessionChatError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


@dataclass(frozen=True)
class FollowupSection:
    heading: str
    body: str


@dataclass(frozen=True)
class FollowupSource:
    provider: str
    title: str
    url: str


@dataclass(frozen=True)
class FollowupTurn:
    question: str
    lesson: tuple[FollowupSection, ...]
    external: tuple[FollowupSection, ...]
    sources: tuple[FollowupSource, ...]


@dataclass(frozen=True)
class StoredTurn:
    thread: ChatThread
    user_message: ChatMessage
    assistant_message: ChatMessage
    segment_ids: list[uuid.UUID]


def pack_followup(turns: list[FollowupTurn], *, external_search: bool) -> str:
    """Last 8 turns. Checkbox off keeps lesson panels and drops outside text."""
    window = turns[-HISTORY_TURN_LIMIT:]
    if not window:
        return ""
    if external_search:
        header = (
            "Earlier turns in this lesson thread. "
            "Each lesson block is video_transcript and is the video. "
            "Each outside block is external_search and is not the video. " + FOLLOWUP_RULE
        )
    else:
        header = (
            "Earlier turns in this lesson thread. "
            "Only user questions and lesson panels are included. "
            "Earlier outside-search text is omitted. " + FOLLOWUP_RULE
        )
    lines = [header, ""]
    for number, turn in enumerate(window, start=1):
        lines.append(f"Turn {number}")
        lines.append("User question:")
        lines.append(turn.question.strip())
        lines.append("Lesson panel (video_transcript):")
        lines.append(_section_text(turn.lesson) or "(no lesson panel)")
        if external_search:
            lines.append("Outside panel (external_search):")
            lines.append(_section_text(turn.external) or "(none)")
            lines.append("Outside sources (external_search):")
            lines.append(_source_text(turn.sources) or "(none)")
        lines.append("")
    return "\n".join(lines).strip()


def model_user_input(
    *,
    packed_history: str,
    question: str,
    external_search: bool,
    evidence_block: str = "",
) -> str:
    """Prompt for the new question plus the packed history. No other thread is included."""
    search_line = "external_search: on" if external_search else "external_search: off"
    current = [
        "CURRENT QUESTION:",
        question.strip(),
        search_line,
        FOLLOWUP_RULE,
    ]
    if not external_search:
        current.append(
            "The live search checkbox is off. Use the lesson panel only. "
            "Do not use an earlier paper summary."
        )
    blocks = [
        block
        for block in (packed_history.strip(), evidence_block.strip(), "\n".join(current))
        if block
    ]
    return "\n\n".join(blocks)


def answer_shape(explanation_mode: str, *, blend: bool) -> str:
    """Section rules for a rewritten answer. Same wording as the web draft prompt,
    so a regenerated answer keeps the depth the learner asked for."""
    detailed = (explanation_mode or "").strip().lower() != "simple"
    if detailed:
        lesson = (
            "lesson must contain four sections titled exactly What it is, How it works, "
            "Example, and Watch-outs. Each body is one clear paragraph of plain prose."
        )
    else:
        lesson = (
            "lesson must contain one section titled Answer. "
            "The body is one or two plain paragraphs."
        )
    if not blend:
        return f"{lesson} external must be an empty array."
    basis = "the blocks labeled external_search"
    if detailed:
        external = (
            "external must contain two to four sections with short descriptive headings. "
            "Each body is a full paragraph of four to six plain sentences that explains what the "
            "material says about the question: the main idea, how it works or how it was studied, "
            "and what it adds beyond the video. "
            f"Cover every one of {basis} that is relevant, and do not repeat the lesson panel."
        )
    else:
        external = "external must contain one section. The body is one or two plain paragraphs."
    return (
        f"{lesson} {external} Use only {basis}. "
        "Prefer academic papers and official documentation. Do not mention source numbers. "
        "No markdown, no URLs, no timestamps."
    )


def turns_from_messages(messages: list[ChatMessage]) -> list[FollowupTurn]:
    turns: list[FollowupTurn] = []
    index = 0
    while index < len(messages):
        current = messages[index]
        if current.role != "user":
            index += 1
            continue
        nxt = messages[index + 1] if index + 1 < len(messages) else None
        assistant = nxt if nxt is not None and nxt.role == "assistant" else None
        turns.append(_turn_from_messages(current, assistant))
        index += 2 if assistant is not None else 1
    return turns


class SessionChatService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        text_model: TextModel | None = None,
        reranker: SessionReranker | None = None,
        reviewer: SessionReviewer | None = None,
        judge: SessionJudge | None = None,
        subject_gate: SubjectGate | None = None,
    ) -> None:
        self._session = session
        self._settings = settings
        self._text_model = text_model
        self._reranker = reranker
        self._subject_gate = subject_gate
        self._reviewer = reviewer
        self._session_judge = judge
        self._threads = ChatThreadRepository(session)
        self._messages = ChatMessageRepository(session)
        self._turn_input_tokens: int | None = None
        self._turn_review_reasons: list[str] = []
        self._turn_output_tokens: int | None = None
        # Ids put on every lesson_chat.* ledger row of the current turn.
        self._turn_ids: dict[str, uuid.UUID] = {}

    async def get_thread(
        self,
        *,
        thread_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> ChatThread | None:
        return await self._threads.get_in_workspace(thread_id=thread_id, workspace_id=workspace_id)

    async def thread_for_video(
        self,
        *,
        workspace_id: uuid.UUID,
        video_id: uuid.UUID,
    ) -> ChatThread | None:
        await self._require_video(workspace_id, video_id)
        return await self._threads.find_for_scope(
            workspace_id=workspace_id,
            scope_kind="video",
            scope_id=video_id,
        )

    async def list_messages(
        self,
        *,
        thread_id: uuid.UUID,
        workspace_id: uuid.UUID,
    ) -> list[ChatMessage]:
        thread = await self.get_thread(thread_id=thread_id, workspace_id=workspace_id)
        if thread is None:
            raise SessionChatError(404, "NOT_FOUND", "Resource not found.")
        return await self._messages.list_for_thread(
            thread_id=thread.id,
            workspace_id=workspace_id,
            limit=200,
        )

    async def prepare(
        self,
        *,
        workspace_id: uuid.UUID,
        video_id: uuid.UUID,
        external_search: bool,
    ) -> tuple[ChatThread | None, str, list[uuid.UUID]]:
        """Pack prior turns for the new question. Does not create a thread or search."""
        await self._require_video(workspace_id, video_id)
        thread = await self._threads.find_for_scope(
            workspace_id=workspace_id,
            scope_kind="video",
            scope_id=video_id,
        )
        segment_ids = await self._segment_ids(workspace_id, video_id)
        if thread is None:
            return None, "", segment_ids
        messages = await self._messages.list_recent(
            thread_id=thread.id,
            workspace_id=workspace_id,
            limit=HISTORY_TURN_LIMIT * 4,
        )
        packed = pack_followup(turns_from_messages(messages), external_search=external_search)
        return thread, packed, segment_ids

    async def post_message(
        self,
        *,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID,
        video_id: uuid.UUID,
        question: str,
        explanation_mode: str,
        external_search: bool,
        answer: dict[str, Any] | None,
    ) -> StoredTurn:
        try:
            return await self._post_message(
                workspace_id=workspace_id,
                user_id=user_id,
                video_id=video_id,
                question=question,
                explanation_mode=explanation_mode,
                external_search=external_search,
                answer=answer,
            )
        except WorkspaceQuotaExceeded as exc:
            # A metered call took the workspace over its cap; the row is recorded.
            raise SessionChatError(exc.status_code, exc.code, exc.message) from exc

    async def _post_message(
        self,
        *,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID,
        video_id: uuid.UUID,
        question: str,
        explanation_mode: str,
        external_search: bool,
        answer: dict[str, Any] | None,
    ) -> StoredTurn:
        cleaned = question.strip()
        if not cleaned:
            raise SessionChatError(422, "INVALID_QUESTION", "A question is required.")
        self._turn_input_tokens = None
        self._turn_output_tokens = None
        self._turn_review_reasons = []
        await self._require_video(workspace_id, video_id)
        thread = await self._ensure_thread(
            workspace_id=workspace_id,
            user_id=user_id,
            video_id=video_id,
        )
        self._turn_ids = {"thread_id": thread.id, "video_id": video_id}
        prior = await self._messages.list_recent(
            thread_id=thread.id,
            workspace_id=workspace_id,
            limit=HISTORY_TURN_LIMIT * 4,
        )
        packed = pack_followup(turns_from_messages(prior), external_search=external_search)
        # Reuse the evidence retrieve chose for this turn, so the review checks the
        # draft against the passages it was written from. Rebuild only when missing.
        packet = take_packet(
            packet_key(
                workspace_id=workspace_id,
                video_id=video_id,
                thread_id=thread.id,
                question=cleaned,
                external_search=external_search,
            )
        )
        logger.info("session_packet_reused" if packet is not None else "session_packet_rebuilt")
        if packet is None:
            # Retrieve already stamped this thread on its segments when it ran.
            await self._stamp_segments(
                workspace_id=workspace_id,
                video_id=video_id,
                thread_id=thread.id,
            )
            packet = await self._packet(
                workspace_id=workspace_id,
                video_id=video_id,
                thread_id=thread.id,
                question=cleaned,
                external_search=external_search,
            )
        timings = await self._video_timings(packet.passages)
        try:
            if answer is None:
                draft = await self._draft_from_model(
                    packet,
                    packed_history=packed,
                    question=cleaned,
                    external_search=external_search,
                )
            else:
                draft = _structured_answer(answer, external_search=True)
            structured, review_status = await self._reviewed(
                packet,
                packed_history=packed,
                question=cleaned,
                explanation_mode=explanation_mode,
                external_search=external_search,
                draft=draft,
                timings=timings,
                fill_sources=answer is None,
            )
        except ReviewUnavailable:
            structured = withheld_answer()
            review_status = "withheld"
        except ProviderTemporarilyUnavailable:
            raise SessionChatError(503, "GEMINI_BUSY", "Gemini is busy.") from None
        structured["decision"] = packet.decision
        # Whether the kept video passages cover the question. The UI uses it to label
        # web results as "partly covered" or "not covered in the video".
        structured["video_covered"] = bool(packet.video_covered)
        structured["kept"] = list(packet.kept)
        structured["review_status"] = review_status
        structured["outside_lane_empty"] = bool(
            external_search and packet.decision == "lesson_only"
        )
        # Search found results, but every one was about a different subject than the video.
        structured["outside_off_subject"] = bool(
            external_search and packet.decision != "blend" and packet.external_off_subject > 0
        )
        search_plan = _web_search_plan(answer)
        if search_plan is not None and external_search:
            structured["web_search"] = search_plan
        if not structured["lesson"]:
            raise SessionChatError(
                422,
                "LESSON_PANEL_REQUIRED",
                "The answer needs a lesson panel.",
            )
        await self._record_judge_score(
            structured,
            question=cleaned,
            decision=packet.decision,
            external_search=external_search,
            passages=list(packet.passages),
            timings=timings,
        )
        user = await self._messages.create(
            thread_id=thread.id,
            workspace_id=workspace_id,
            role="user",
            content=cleaned,
            explanation_mode=explanation_mode,
            external_search_enabled=external_search,
        )
        assistant = await self._messages.create(
            thread_id=thread.id,
            workspace_id=workspace_id,
            role="assistant",
            content=_plain_text(structured),
            explanation_mode=explanation_mode,
            confidence_label="model",
            unsupported=False,
            content_json=structured,
        )
        if assistant.created_at <= user.created_at:
            assistant.created_at = user.created_at + timedelta(microseconds=1)
        if external_search:
            # Outside rows are only stored when search is on.
            await self._session.execute(
                update(ExternalEvidence)
                .where(
                    ExternalEvidence.workspace_id == workspace_id,
                    ExternalEvidence.thread_id == thread.id,
                    ExternalEvidence.message_id.is_(None),
                )
                .values(message_id=user.id)
            )
        await self._session.flush()
        segment_ids = await self._segment_ids(workspace_id, video_id)
        video_kept = sum(
            1 for passage in packet.passages if passage.evidence_origin == ORIGIN_VIDEO
        )
        outside_kept = sum(
            1 for passage in packet.passages if passage.evidence_origin == ORIGIN_EXTERNAL
        )
        logger.info(
            "%s",
            answer_usage_line(
                workspace_id=workspace_id,
                video_id=video_id,
                thread_id=thread.id,
                decision=str(packet.decision),
                review_status=review_status,
                external_search_enabled=external_search,
                review_reasons=tuple(self._turn_review_reasons),
                kept_video_passages=video_kept,
                kept_outside_passages=outside_kept,
                dropped_off_subject=packet.external_off_subject,
                input_tokens=self._turn_input_tokens,
                output_tokens=self._turn_output_tokens,
                transcript="\n".join(
                    passage.text
                    for passage in packet.passages
                    if passage.evidence_origin == ORIGIN_VIDEO
                ),
                snippet="\n".join(
                    passage.text
                    for passage in packet.passages
                    if passage.evidence_origin == ORIGIN_EXTERNAL
                ),
                source_title="\n".join(str(row.get("title") or "") for row in packet.sources),
                source_url="\n".join(str(row.get("url") or "") for row in packet.sources),
            ),
        )
        return StoredTurn(
            thread=thread,
            user_message=user,
            assistant_message=assistant,
            segment_ids=segment_ids,
        )

    async def retrieve(
        self,
        *,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID,
        video_id: uuid.UUID,
        question: str,
        external_search: bool,
        sources: list[SearchHitInput],
    ) -> tuple[ChatThread, EvidencePacket]:
        """Store this turn's search hits, index both origins, and decide the lanes."""
        try:
            return await self._retrieve(
                workspace_id=workspace_id,
                user_id=user_id,
                video_id=video_id,
                question=question,
                external_search=external_search,
                sources=sources,
            )
        except WorkspaceQuotaExceeded as exc:
            raise SessionChatError(exc.status_code, exc.code, exc.message) from exc

    async def _retrieve(
        self,
        *,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID,
        video_id: uuid.UUID,
        question: str,
        external_search: bool,
        sources: list[SearchHitInput],
    ) -> tuple[ChatThread, EvidencePacket]:
        cleaned = question.strip()
        if not cleaned:
            raise SessionChatError(422, "INVALID_QUESTION", "A question is required.")
        video = await self._require_video(workspace_id, video_id)
        thread = await self._ensure_thread(
            workspace_id=workspace_id,
            user_id=user_id,
            video_id=video_id,
        )
        self._turn_ids = {"thread_id": thread.id, "video_id": video_id}
        await self._stamp_segments(
            workspace_id=workspace_id,
            video_id=video_id,
            thread_id=thread.id,
        )
        evidence = self._evidence_service()
        if external_search and sources:
            await evidence.store_hits(
                workspace_id=workspace_id,
                video_id=video_id,
                thread_id=thread.id,
                hits=sources,
            )
        packet = await evidence.build_packet(
            workspace_id=workspace_id,
            video_id=video_id,
            thread_id=thread.id,
            question=cleaned,
            external_search=external_search,
            watch_url=video.source_url or "",
            subject=lesson_subject(video),
        )
        remember_packet(
            packet_key(
                workspace_id=workspace_id,
                video_id=video_id,
                thread_id=thread.id,
                question=cleaned,
                external_search=external_search,
            ),
            packet,
        )
        return thread, packet

    async def _packet(
        self,
        *,
        workspace_id: uuid.UUID,
        video_id: uuid.UUID,
        thread_id: uuid.UUID,
        question: str,
        external_search: bool,
    ) -> EvidencePacket:
        video = await self._require_video(workspace_id, video_id)
        return await self._evidence_service().build_packet(
            workspace_id=workspace_id,
            video_id=video_id,
            thread_id=thread_id,
            question=question,
            external_search=external_search,
            watch_url=video.source_url or "",
            subject=lesson_subject(video),
        )

    def _evidence_service(self) -> SessionEvidenceService:
        return SessionEvidenceService(
            self._session,
            self._settings,
            reranker=self._reranker,
            subject_gate=self._subject_gate,
        )

    async def _draft_from_model(
        self,
        packet: EvidencePacket,
        *,
        packed_history: str,
        question: str,
        external_search: bool,
    ) -> dict[str, Any]:
        if packet.decision == "abstain":
            return {
                "v": 1,
                "lesson": [{"heading": ABSTAIN_HEADING, "body": ABSTAIN_BODY}],
                "external": [],
                "sources": [],
            }
        prompt = model_user_input(
            packed_history=packed_history,
            question=question,
            external_search=external_search,
            evidence_block=packet.prompt_block,
        )
        payload = await self._complete(prompt, operation="lesson_chat.answer")
        structured = _structured_answer(payload, external_search=True)
        if not packet.video_covered:
            structured["lesson"] = [{"heading": ABSTAIN_HEADING, "body": ABSTAIN_BODY}]
        return structured

    async def _reviewed(
        self,
        packet: EvidencePacket,
        *,
        packed_history: str,
        question: str,
        explanation_mode: str,
        external_search: bool,
        draft: dict[str, Any],
        timings: dict[str, tuple[int | None, int | None]],
        fill_sources: bool,
    ) -> tuple[dict[str, Any], str]:
        request = build_review_request(
            question=question,
            decision=packet.decision,
            external_search=external_search,
            draft=draft,
            passages=list(packet.passages),
            timings=timings,
        )
        try:
            verdict = await self._judge(request)
        except ReviewUnavailable:
            return withheld_answer(), "withheld"
        if verdict.accept:
            return _normalize_draft(draft, packet, fill_sources=fill_sources), "accepted"
        try:
            rewritten = await self._regenerate(
                packet,
                packed_history=packed_history,
                question=question,
                explanation_mode=explanation_mode,
                external_search=external_search,
                reasons=verdict.reasons,
            )
            if packet.decision == "blend" and not rewritten.get("sources"):
                rewritten["sources"] = list(packet.sources)
            second_request = build_review_request(
                question=question,
                decision=packet.decision,
                external_search=external_search,
                draft=rewritten,
                passages=list(packet.passages),
                timings=timings,
            )
            second = await self._judge(second_request)
        except ReviewUnavailable:
            return withheld_answer(), "withheld"
        if second.accept:
            return _normalize_draft(rewritten, packet, fill_sources=True), "regenerated"
        return withheld_answer(), "withheld"

    async def _judge(self, request: ReviewRequest) -> ReviewVerdict:
        try:
            async with llm_operation("lesson_chat.review", **self._turn_ids):
                model_verdict = await self._active_reviewer().review(request)
        except ReviewUnavailable:
            self._note_review_reasons(("unavailable",))
            raise
        except Exception as exc:
            if is_review_timeout(exc):
                self._note_review_reasons(("timeout",))
                raise ReviewUnavailable("Reviewer timed out.") from exc
            raise
        verdict = merge_verdict(model_verdict, deterministic_reasons(request))
        if not verdict.accept:
            self._note_review_reasons(verdict.reasons or ("rejected",))
        return verdict

    def _note_review_reasons(self, codes: tuple[str, ...]) -> None:
        """Keep the codes for the answer log so a withheld turn can be explained."""
        for code in codes:
            if code not in self._turn_review_reasons:
                self._turn_review_reasons.append(code)

    async def _record_judge_score(
        self,
        structured: dict[str, Any],
        *,
        question: str,
        decision: str,
        external_search: bool,
        passages: list[Any],
        timings: dict[str, tuple[int | None, int | None]],
    ) -> None:
        """Store rubric numbers only when a judge actually runs. The draft stays put."""
        judge = self._active_session_judge()
        if judge is None:
            return
        request = build_judge_request(
            question=question,
            decision=decision,
            external_search=external_search,
            draft=structured,
            passages=passages,
            timings=timings,
        )
        try:
            async with llm_operation("lesson_chat.judge", **self._turn_ids):
                score = await judge.score(request)
        except WorkspaceQuotaExceeded:
            raise
        except Exception as exc:
            logger.info("session_judge_skipped", extra={"error": type(exc).__name__})
            return
        structured["judge"] = score.as_dict()

    def _active_session_judge(self) -> SessionJudge | None:
        if self._session_judge is not None:
            return self._session_judge
        try:
            model = self._chat_model()
        except ReviewUnavailable:
            return None
        return select_judge(None, model)

    def _active_reviewer(self) -> SessionReviewer:
        if self._reviewer is not None:
            return self._reviewer
        return ModelSessionReviewer(self._chat_model())

    def _chat_model(self) -> TextModel:
        model = self._text_model or build_text_model(self._settings)
        if is_retired_chat_model(str(getattr(model, "model", ""))):
            raise ReviewUnavailable("Retired chat model is skipped.")
        return model

    async def _regenerate(
        self,
        packet: EvidencePacket,
        *,
        packed_history: str,
        question: str,
        explanation_mode: str,
        external_search: bool,
        reasons: tuple[str, ...],
    ) -> dict[str, Any]:
        prompt = model_user_input(
            packed_history=packed_history,
            question=question,
            external_search=external_search,
            evidence_block=packet.prompt_block,
        )
        shape = answer_shape(explanation_mode, blend=packet.decision == "blend")
        prompt = f"{prompt}\n\n{rejection_note(reasons)}\n\n{shape}"
        payload = await self._complete(prompt, operation="lesson_chat.followup")
        structured = _structured_answer(payload, external_search=True)
        if not packet.video_covered:
            structured["lesson"] = [{"heading": ABSTAIN_HEADING, "body": ABSTAIN_BODY}]
        return structured

    async def _video_timings(
        self,
        passages: tuple[Any, ...],
    ) -> dict[str, tuple[int | None, int | None]]:
        ids = [passage.id for passage in passages if passage.evidence_origin == ORIGIN_VIDEO]
        if not ids:
            return {}
        result = await self._session.execute(
            select(TranscriptSegment).where(TranscriptSegment.id.in_(ids))
        )
        return {str(row.id): (row.start_ms, row.end_ms) for row in result.scalars().all()}

    async def _complete(self, prompt: str, *, operation: str) -> dict[str, Any]:
        model = self._chat_model()
        async with llm_operation(operation, **self._turn_ids):
            result = await model.generate_structured(
                ModelRequest(
                    purpose="lesson_followup",
                    instructions=(
                        "Return JSON with lesson and external arrays of heading and body. "
                        "Lesson text is the video. Outside text is not the video. " + FOLLOWUP_RULE
                    ),
                    user_input=prompt,
                    evidence=[],
                    response_schema=LESSON_FOLLOWUP_SCHEMA,
                    # Room for four lesson sections plus up to four web paragraphs.
                    max_output_tokens=2048,
                    temperature=0.2,
                    timeout_seconds=30,
                    prompt_version="lesson-followup-v2",
                )
            )
        self._note_usage(result.usage)
        parsed = result.parsed if isinstance(result.parsed, dict) else {}
        return parsed

    def _note_usage(self, usage: Any) -> None:
        incoming = getattr(usage, "input_tokens", None)
        outgoing = getattr(usage, "output_tokens", None)
        if isinstance(incoming, int):
            self._turn_input_tokens = (self._turn_input_tokens or 0) + incoming
        if isinstance(outgoing, int):
            self._turn_output_tokens = (self._turn_output_tokens or 0) + outgoing

    async def _ensure_thread(
        self,
        *,
        workspace_id: uuid.UUID,
        user_id: uuid.UUID,
        video_id: uuid.UUID,
    ) -> ChatThread:
        existing = await self._threads.find_for_scope(
            workspace_id=workspace_id,
            scope_kind="video",
            scope_id=video_id,
        )
        if existing is not None:
            return existing
        return await self._threads.create(
            workspace_id=workspace_id,
            scope_kind="video",
            scope_id=video_id,
            created_by=user_id,
            title="Lesson chat",
        )

    async def _stamp_segments(
        self,
        *,
        workspace_id: uuid.UUID,
        video_id: uuid.UUID,
        thread_id: uuid.UUID,
    ) -> None:
        """Set thread_id only. Segment ids, text, and timestamps stay as stored."""
        await self._session.execute(
            update(TranscriptSegment)
            .where(
                TranscriptSegment.workspace_id == workspace_id,
                TranscriptSegment.video_id == video_id,
            )
            .values(thread_id=thread_id)
        )
        await self._session.flush()

    async def _require_video(self, workspace_id: uuid.UUID, video_id: uuid.UUID) -> Video:
        result = await self._session.execute(
            select(Video).where(Video.id == video_id, Video.workspace_id == workspace_id)
        )
        video = result.scalar_one_or_none()
        if video is None:
            raise SessionChatError(
                404,
                "LESSON_NOT_IN_WORKSPACE",
                "This lesson is not in this workspace.",
            )
        return video

    async def _segment_ids(self, workspace_id: uuid.UUID, video_id: uuid.UUID) -> list[uuid.UUID]:
        result = await self._session.execute(
            select(TranscriptSegment.id)
            .where(
                TranscriptSegment.workspace_id == workspace_id,
                TranscriptSegment.video_id == video_id,
            )
            .order_by(TranscriptSegment.ordinal.asc(), TranscriptSegment.id.asc())
        )
        return list(result.scalars().all())


def _turn_from_messages(user: ChatMessage, assistant: ChatMessage | None) -> FollowupTurn:
    raw = assistant.content_json if assistant is not None else None
    payload = raw if isinstance(raw, dict) else {}
    versioned = payload.get("v") == 1
    lesson = _sections(payload.get("lesson")) if versioned else ()
    if not lesson and assistant is not None and not versioned:
        text = (assistant.content or "").strip()
        if text:
            lesson = (FollowupSection(heading="Answer", body=text),)
    external = _sections(payload.get("external")) if versioned else ()
    sources = _sources(payload.get("sources")) if versioned else ()
    return FollowupTurn(
        question=user.content or "",
        lesson=lesson,
        external=external,
        sources=sources,
    )


def _sections(value: Any) -> tuple[FollowupSection, ...]:
    if not isinstance(value, list):
        return ()
    rows: list[FollowupSection] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        heading = str(item.get("heading") or "").strip()
        body = str(item.get("body") or "").strip()
        if heading and body:
            rows.append(FollowupSection(heading=heading[:200], body=body[:8000]))
    return tuple(rows)


def _sources(value: Any) -> tuple[FollowupSource, ...]:
    if not isinstance(value, list):
        return ()
    rows: list[FollowupSource] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        provider = str(item.get("provider") or "").strip()
        title = str(item.get("title") or "").strip()
        url = str(item.get("url") or "").strip()
        if provider not in SOURCE_PROVIDERS or not title or not url:
            continue
        rows.append(FollowupSource(provider=provider, title=title[:500], url=url[:2048]))
    return tuple(rows)


def _section_text(sections: tuple[FollowupSection, ...]) -> str:
    return "\n".join(f"{section.heading}: {section.body}" for section in sections)


def _source_text(sources: tuple[FollowupSource, ...]) -> str:
    return "\n".join(f"{source.provider} | {source.title} | {source.url}" for source in sources)


def _normalize_draft(
    draft: dict[str, Any],
    packet: EvidencePacket,
    *,
    fill_sources: bool,
) -> dict[str, Any]:
    blend = packet.decision == "blend"
    structured = _structured_answer(draft, external_search=blend)
    if fill_sources and blend and not structured["sources"]:
        structured["sources"] = list(packet.sources)
    if not blend:
        structured["external"] = []
        structured["sources"] = []
    return structured


def _clip_texts(value: Any, *, limit: int, item_limit: int) -> list[str]:
    if not isinstance(value, list):
        return []
    rows: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if not text:
            continue
        rows.append(text[:item_limit])
        if len(rows) >= limit:
            break
    return rows


def _web_search_plan(answer: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(answer, dict):
        return None
    raw = answer.get("web_search")
    if not isinstance(raw, dict):
        return None
    queries = _clip_texts(raw.get("queries"), limit=4, item_limit=180)
    keywords = _clip_texts(raw.get("keywords"), limit=8, item_limit=80)
    if not queries and not keywords:
        return None
    try:
        score = int(raw.get("score", 0))
    except (TypeError, ValueError):
        score = 0
    return {
        "queries": queries,
        "keywords": keywords,
        "score": max(0, min(score, 100)),
        "accepted": bool(raw.get("accepted")),
        "note": str(raw.get("note") or "").strip()[:240],
    }


def _structured_answer(payload: dict[str, Any], *, external_search: bool) -> dict[str, Any]:
    lesson = [
        {"heading": section.heading, "body": section.body}
        for section in _sections(payload.get("lesson"))
    ]
    if external_search:
        external = [
            {"heading": section.heading, "body": section.body}
            for section in _sections(payload.get("external"))
        ]
        sources = [
            {
                "provider": source.provider,
                "title": source.title,
                "url": source.url,
                "kind": _kind(item),
            }
            for item, source in _paired_sources(payload.get("sources"))
        ]
    else:
        external = []
        sources = []
    return {"v": 1, "lesson": lesson, "external": external, "sources": sources}


def _paired_sources(value: Any) -> list[tuple[dict[str, Any], FollowupSource]]:
    if not isinstance(value, list):
        return []
    pairs: list[tuple[dict[str, Any], FollowupSource]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        parsed = _sources([item])
        if parsed:
            pairs.append((item, parsed[0]))
    return pairs


def _kind(item: dict[str, Any]) -> str:
    kind = str(item.get("kind") or "other")
    if kind in {"paper", "official", "other"}:
        return kind
    return "other"


def _plain_text(structured: dict[str, Any]) -> str:
    chunks: list[str] = []
    for key in ("lesson", "external"):
        for section in _sections(structured.get(key)):
            chunks.append(f"{section.heading}\n{section.body}")
    return "\n\n".join(chunks) if chunks else "No lesson answer was produced."
