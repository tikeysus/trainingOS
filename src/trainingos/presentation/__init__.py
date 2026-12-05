"""Coaching application services."""

from __future__ import annotations

import sqlite3
import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from trainingos.providers import (
    ChatMessage,
    ChatProvider,
    ChatRequest,
    ProviderError,
    ProviderErrorCategory,
    ProviderMetadata,
)
from trainingos.retrieval import (
    DOCUMENT_TYPES,
    RetrievalDocument,
    RetrievalResult,
    search_retrieval_documents,
)

DEFAULT_EVIDENCE_LIMIT = 20
_OPENROUTER_CLOUD_CAVEAT = "training data was sent to OpenRouter cloud for this answer"
_CONTEXT_SUBTYPES = {
    "activity": {"run", "walk", "ride", "strength", "swim", "flexibility", "other"},
    "workout": {"strength", "flexibility"},
    "race": {"run"},
    "note": {"illness", "injury", "travel", "stress", "general note"},
}
QUESTION_STOPWORDS = frozenset(
    {
        "a",
        "about",
        "am",
        "an",
        "are",
        "do",
        "for",
        "how",
        "i",
        "is",
        "me",
        "my",
        "of",
        "on",
        "should",
        "the",
        "to",
        "was",
        "what",
    }
)


@dataclass(frozen=True, slots=True)
class EvidenceReference:
    document_id: str
    document_type: str
    source_record_id: str
    title: str


@dataclass(frozen=True, slots=True)
class CoachAnswer:
    answer: str
    evidence: tuple[EvidenceReference, ...]
    evidence_counts: dict[str, int]
    caveats: tuple[str, ...]
    provider_metadata: ProviderMetadata | None = None


def _matches_context(
    result: RetrievalResult, context: dict[str, object], connection: sqlite3.Connection
) -> bool:
    document = result.document
    categories = context.get("categories", {})
    selected_types = categories.get(document.document_type, []) if isinstance(categories, dict) else []
    if document.document_type in _CONTEXT_SUBTYPES:
        if not selected_types:
            return False
        metadata = document.metadata
        subtype = {
            "activity": metadata.get("activity_type"),
            "workout": metadata.get("workout_type"),
            "race": "run",
            "note": metadata.get("note_kind"),
        }.get(document.document_type)
        if subtype == "general":
            subtype = "general note"
        if subtype not in selected_types:
            return False
    time_range = context.get("time_range", "")
    if time_range in {"last_4_weeks", "last_12_weeks", "this_block"}:
        start_value = (
            document.metadata.get("started_at")
            or document.metadata.get("occurred_at")
            or document.metadata.get("week_start_date")
            or document.metadata.get("start_date")
        )
        if not isinstance(start_value, str):
            return False
        try:
            record_date = datetime.fromisoformat(start_value.replace("Z", "+00:00")).date()
        except ValueError:
            try:
                record_date = date.fromisoformat(start_value[:10])
            except ValueError:
                return False
        today = datetime.now(UTC).date()
        if time_range == "last_4_weeks" and record_date < today - timedelta(days=28):
            return False
        if time_range == "last_12_weeks" and record_date < today - timedelta(days=84):
            return False
        if time_range == "this_block":
            block = connection.execute(
                """SELECT start_date, COALESCE(race_date, substr(ended_at, 1, 10)) AS end_date
                   FROM training_blocks ORDER BY start_date DESC LIMIT 1"""
            ).fetchone()
            if block is None:
                return False
            start_date = date.fromisoformat(block["start_date"])
            end_date = date.fromisoformat(block["end_date"]) if block["end_date"] else today
            if not start_date <= record_date <= end_date:
                return False
    return True


class CoachService:
    """Answer coaching questions from local retrieval evidence only."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        chat_provider: ChatProvider,
        *,
        evidence_limit: int = DEFAULT_EVIDENCE_LIMIT,
        token_budget: int | None = None,
    ) -> None:
        if evidence_limit <= 0:
            raise ValueError("evidence_limit must be positive")
        if token_budget is not None and token_budget <= 0:
            raise ValueError("token_budget must be positive")
        self.connection = connection
        self.chat_provider = chat_provider
        self.evidence_limit = evidence_limit
        self.token_budget = token_budget

    def answer(self, question: str, context: dict[str, object] | None = None) -> CoachAnswer:
        _require_text(question, "question")
        if _asks_for_live_or_web_evidence(question):
            return CoachAnswer(
                answer=(
                    "I can only use local TrainingOS evidence for this coach answer. "
                    "Online articles, current race updates, and live web facts were not "
                    "searched or considered."
                ),
                evidence=(),
                evidence_counts={},
                caveats=("web research is outside the local-only coach scope",),
            )
        selection = self._select_evidence(question, context)
        if not selection.results:
            return CoachAnswer(
                answer=(
                    "I do not have enough local TrainingOS evidence to answer this "
                    "with confidence. Generate retrieval documents from local "
                    "activities, weekly summaries, notes, races, or training blocks "
                    "and ask again."
                ),
                evidence=(),
                evidence_counts={},
                caveats=("no matching local retrieval evidence was found",),
            )
        try:
            response = self.chat_provider.complete(
                ChatRequest(
                    messages=(
                        ChatMessage(role="system", content=_system_prompt()),
                        ChatMessage(
                            role="user",
                            content=_user_prompt(
                                question,
                                selection.results,
                                selection.truncated,
                                selection.omitted_document_ids,
                                context,
                            ),
                        ),
                    ),
                    temperature=0.2,
                )
            )
        except ProviderError as error:
            return CoachAnswer(
                answer=(
                    "I found local TrainingOS evidence for this question, but the "
                    f"{error.provider} provider could not complete the answer. "
                    f"{_provider_recovery_guidance(error)}"
                ),
                evidence=_evidence_references(selection.results),
                evidence_counts=_evidence_counts(selection.results),
                caveats=(
                    *_answer_caveats(question, selection),
                    f"local provider failure: {error.category.value}",
                ),
            )
        caveats = _answer_caveats(question, selection)
        if response.metadata.provider == "openrouter":
            caveats = (*caveats, _OPENROUTER_CLOUD_CAVEAT)
        return CoachAnswer(
            answer=response.message.content,
            evidence=_evidence_references(selection.results),
            evidence_counts=_evidence_counts(selection.results),
            caveats=caveats,
            provider_metadata=response.metadata,
        )

    def _select_evidence(
        self, question: str, context: dict[str, object] | None = None
    ) -> "EvidenceSelection":
        if context is not None:
            categories = context.get("categories")
            if not isinstance(categories, dict) or not categories:
                return EvidenceSelection(results=(), truncated=False)
            allowed_types = set(categories)
            if not allowed_types.issubset(DOCUMENT_TYPES):
                raise ValueError("context contains an unsupported evidence category")
            results: list[RetrievalResult] = []
            queries = tuple(dict.fromkeys((question, _keyword_query(question))))
            for query in queries:
                if not query:
                    continue
                matches = search_retrieval_documents(
                    self.connection,
                    query,
                    document_types=tuple(sorted(allowed_types)),
                    limit=self.evidence_limit * 5,
                )
                results.extend(
                    result for result in matches
                    if _matches_context(result, context, self.connection)
                )
                if results:
                    break
            selection = EvidenceSelection(
                results=tuple(results[: self.evidence_limit]),
                truncated=len(results) > self.evidence_limit,
            )
            return self._apply_token_budget(selection)
        queries = tuple(dict.fromkeys((question, _keyword_query(question))))
        for query in queries:
            selection = self._search_evidence(query)
            if selection.results:
                return self._apply_token_budget(selection)
        if _asks_for_broad_training_context(question):
            return self._apply_token_budget(self._recent_evidence())
        return EvidenceSelection(results=(), truncated=False)

    def _apply_token_budget(self, selection: "EvidenceSelection") -> "EvidenceSelection":
        if self.token_budget is None:
            return selection
        included: list[RetrievalResult] = []
        omitted: list[str] = []
        total_tokens = 0
        for result in selection.results:
            doc_tokens = len(result.document.body) // 4
            if total_tokens + doc_tokens <= self.token_budget:
                included.append(result)
                total_tokens += doc_tokens
            else:
                omitted.append(result.document.document_id)
        return EvidenceSelection(
            results=tuple(included),
            truncated=selection.truncated or bool(omitted),
            fallback_reason=selection.fallback_reason,
            omitted_document_ids=tuple(omitted),
        )

    def _search_evidence(self, query: str) -> "EvidenceSelection":
        if not query:
            return EvidenceSelection(results=(), truncated=False)
        try:
            results = search_retrieval_documents(
                self.connection,
                query,
                document_types=tuple(sorted(DOCUMENT_TYPES)),
                limit=self.evidence_limit + 1,
            )
        except ValueError:
            return EvidenceSelection(results=(), truncated=False)
        truncated = len(results) > self.evidence_limit
        return EvidenceSelection(
            results=results[: self.evidence_limit],
            truncated=truncated,
        )

    def _recent_evidence(self) -> "EvidenceSelection":
        rows = self.connection.execute(
            """
            SELECT *
            FROM retrieval_documents
            WHERE stale_reason IS NULL
              AND document_type IN ('week', 'workout', 'activity', 'training_block', 'race')
            ORDER BY source_updated_at DESC, document_id DESC
            LIMIT ?
            """,
            (self.evidence_limit + 1,),
        ).fetchall()
        results = tuple(
            RetrievalResult(document=_document_from_row(row), rank=0.0)
            for row in rows[: self.evidence_limit]
        )
        return EvidenceSelection(
            results=results,
            truncated=len(rows) > self.evidence_limit,
            fallback_reason=(
                "no exact local evidence match; used recent local training evidence"
                if results
                else None
            ),
        )


@dataclass(frozen=True, slots=True)
class EvidenceSelection:
    results: tuple[RetrievalResult, ...]
    truncated: bool
    fallback_reason: str | None = None
    omitted_document_ids: tuple[str, ...] = ()


def _system_prompt() -> str:
    return (
        "You are the TrainingOS local coach. Answer only from the supplied local "
        "SQLite retrieval evidence. Do not claim to browse the web, call Garmin, "
        "call Strava, call weather services, or use live provider facts. Distinguish "
        "observed facts, computed estimates, and interpretation. Numeric training "
        "metrics must come from the supplied evidence, not your prior knowledge. "
        "Include relevant dates, units, formula versions, caveats, uncertainty, and "
        "data gaps. For pain, illness, injury, or health questions, state that this "
        "is informational and not medical diagnosis."
    )


def _user_prompt(
    question: str,
    results: tuple[RetrievalResult, ...],
    truncated: bool,
    omitted_document_ids: tuple[str, ...] = (),
    context: dict[str, object] | None = None,
) -> str:
    lines = [
        f"Question: {question}",
        "",
        "Evidence scope:",
        f"- Included {len(results)} local retrieval documents.",
    ]
    if context is not None:
        categories = context.get("categories", {})
        lines.append(f"- User-selected evidence categories and types: {json.dumps(categories, sort_keys=True)}")
        if context.get("time_range"):
            lines.append(f"- User-selected time range: {context['time_range']}")
        details = context.get("details", {})
        if details:
            lines.append(f"- User-selected evidence details to focus on: {json.dumps(details, sort_keys=True)}")
    if truncated:
        lines.append("- More matching local documents existed but were omitted by budget.")
    if omitted_document_ids:
        lines.append(f"- Omitted: {', '.join(omitted_document_ids)}")
    lines.append("")
    lines.append("Local evidence:")
    for index, result in enumerate(results, start=1):
        document = result.document
        caveats = "; ".join(document.caveats) if document.caveats else "none"
        evidence = (
            ", ".join(document.evidence_record_ids)
            if document.evidence_record_ids
            else "none"
        )
        lines.extend(
            (
                f"[{index}] {document.document_type} {document.document_id}",
                f"Title: {document.title}",
                f"Source record: {document.source_record_id}",
                f"Source updated at: {document.source_updated_at}",
                f"Document version: {document.document_version}",
                f"Evidence record IDs: {evidence}",
                f"Caveats: {caveats}",
                f"Body: {document.body}",
                "",
            )
        )
    lines.append(
        "Answer with explicit evidence references by document ID where they support "
        "the conclusion."
    )
    return "\n".join(lines)


def _evidence_references(
    results: tuple[RetrievalResult, ...],
) -> tuple[EvidenceReference, ...]:
    return tuple(
        EvidenceReference(
            document_id=result.document.document_id,
            document_type=result.document.document_type,
            source_record_id=result.document.source_record_id,
            title=result.document.title,
        )
        for result in results
    )


def _evidence_counts(results: tuple[RetrievalResult, ...]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for result in results:
        counts[result.document.document_type] = counts.get(result.document.document_type, 0) + 1
    return counts


def _answer_caveats(
    question: str,
    selection: EvidenceSelection,
) -> tuple[str, ...]:
    caveats: list[str] = []
    if selection.truncated:
        caveats.append("matching local evidence was truncated by evidence budget")
    if selection.fallback_reason:
        caveats.append(selection.fallback_reason)
    for result in selection.results:
        caveats.extend(result.document.caveats)
    if _asks_health_question(question):
        caveats.append("health and injury guidance is informational, not medical diagnosis")
    return tuple(dict.fromkeys(caveats))


def _provider_recovery_guidance(error: ProviderError) -> str:
    if error.category is ProviderErrorCategory.AUTHENTICATION:
        return (
            "OpenRouter authentication failed. Check that "
            "TRAININGOS_OPENROUTER_API_KEY is set to a valid API key and retry."
        )
    if error.category is ProviderErrorCategory.PROVIDER_UNAVAILABLE:
        return (
            "OpenRouter is not reachable. Check your internet connection and "
            "API key, then retry."
        )
    if error.category is ProviderErrorCategory.RATE_LIMIT:
        return (
            "OpenRouter rate limit reached. Check your account limits or try again "
            "in a moment."
        )
    if error.category is ProviderErrorCategory.TIMEOUT:
        return (
            "OpenRouter request timed out. Try a higher TRAININGOS_AI_TIMEOUT_SECONDS "
            "value or a smaller evidence_limit."
        )
    return (
        f"OpenRouter failed with a {error.category.value} error. Check your "
        "internet connection and API key, then retry."
    )


def _asks_for_live_or_web_evidence(question: str) -> bool:
    normalized = question.lower()
    markers = (
        "article",
        "browse",
        "current",
        "internet",
        "latest",
        "live",
        "news",
        "online",
        "research paper",
        "study",
        "today",
        "tomorrow",
        "web",
    )
    return any(marker in normalized for marker in markers)


def _asks_health_question(question: str) -> bool:
    normalized = question.lower()
    markers = ("ache", "hurt", "illness", "injury", "pain", "sick", "tightness")
    return any(marker in normalized for marker in markers)


def _asks_for_broad_training_context(question: str) -> bool:
    normalized = question.lower()
    markers = (
        "activities",
        "activity",
        "block",
        "fitness",
        "marathon",
        "race",
        "readiness",
        "ready",
        "recent",
        "training",
        "week",
        "workout",
        "workouts",
    )
    return any(marker in normalized for marker in markers)


def _document_from_row(row: sqlite3.Row) -> RetrievalDocument:
    return RetrievalDocument(
        document_id=row["document_id"],
        document_type=row["document_type"],
        source_record_id=row["source_record_id"],
        source_updated_at=row["source_updated_at"],
        title=row["title"],
        body=row["body"],
        metadata=json.loads(row["metadata_json"]),
        evidence_record_ids=tuple(json.loads(row["evidence_json"])),
        caveats=tuple(json.loads(row["caveats_json"])),
        document_version=row["document_version"],
        stale_reason=row["stale_reason"],
    )


def _keyword_query(question: str) -> str:
    tokens = [
        token
        for token in re.findall(r"[\w]+", question.lower())
        if token not in QUESTION_STOPWORDS and len(token) > 1
    ]
    return " ".join(tokens)


def _require_text(value: str, name: str) -> None:
    if not value or not value.strip():
        raise ValueError(f"{name} must not be blank")
