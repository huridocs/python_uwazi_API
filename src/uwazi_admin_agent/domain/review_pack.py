"""Portable JSON review pack models and validation.

A review pack carries tasks, their prompt conversations/versions and their
durable feedback entries across instances. Pure: no I/O.
"""

from __future__ import annotations

import json
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from uwazi_admin_agent.domain.clarifying_question import ClarifyingQuestion
from uwazi_admin_agent.domain.prompt_chat import (
    ChatMessage,
    ChatPromptStatus,
    ChatRole,
)
from uwazi_admin_agent.domain.prompt_feedback import FeedbackEntry

REVIEW_PACK_FORMAT_VERSION = 1


class ReviewPackMessage(BaseModel):
    """One prompt-chat message in portable form."""

    model_config = ConfigDict(frozen=True)

    role: ChatRole
    text: str
    stamp: str = ""
    status: ChatPromptStatus = ChatPromptStatus.APPLIED
    questions: list[ClarifyingQuestion] = Field(default_factory=list)
    revised_prompt: str | None = None
    author: str = ""

    def to_chat_message(self) -> ChatMessage:
        """Convert to the in-app chat message model (pure)."""
        return ChatMessage(
            role=self.role,
            text=self.text,
            stamp=self.stamp,
            status=self.status,
            questions=list(self.questions),
            revised_prompt=self.revised_prompt,
            author=self.author,
        )

    @classmethod
    def from_chat_message(cls, message: ChatMessage) -> ReviewPackMessage:
        """Convert one in-app chat message to its portable shape (pure)."""
        return cls(
            role=message.role,
            text=message.text,
            stamp=message.stamp,
            status=message.status,
            questions=list(message.questions),
            revised_prompt=message.revised_prompt,
            author=message.author,
        )


class ReviewPackVersion(BaseModel):
    """One applied prompt version in portable form."""

    model_config = ConfigDict(frozen=True)

    version_no: int
    validated_prompt: str
    message_count: int = 0
    created_by: str = ""
    created_at: datetime


class ReviewPackThread(BaseModel):
    """One prompt conversation in portable form."""

    model_config = ConfigDict(frozen=True)

    original_prompt: str
    baseline_prompt: str = ""
    created_by: str = ""
    created_at: datetime
    updated_at: datetime
    messages: list[ReviewPackMessage] = Field(default_factory=list)
    versions: list[ReviewPackVersion] = Field(default_factory=list)


class ReviewPackTask(BaseModel):
    """One task plus its prompt thread and feedback entries."""

    model_config = ConfigDict(frozen=True)

    run_id: str
    status: str
    created_at: datetime | None = None
    created_by: str | None = None
    prompt: str
    validated_prompt: str | None = None
    prompt_thread: ReviewPackThread | None = None
    feedback: list[FeedbackEntry] = Field(default_factory=list)
    task_deleted: bool = False


class ReviewPack(BaseModel):
    """The top-level review pack document."""

    model_config = ConfigDict(frozen=True)

    format_version: int = REVIEW_PACK_FORMAT_VERSION
    exported_at: datetime
    tasks: list[ReviewPackTask] = Field(default_factory=list)


def parse_review_pack(text: str) -> ReviewPack:
    """Parse and validate review-pack JSON text (pure)."""
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError(f"The review pack is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("The review pack is not valid JSON: expected a JSON object")
    version = data.get("format_version")
    if version != REVIEW_PACK_FORMAT_VERSION:
        raise ValueError(f"Unsupported review pack version {version!r}: expected {REVIEW_PACK_FORMAT_VERSION}")
    try:
        return ReviewPack.model_validate(data)
    except ValidationError as exc:
        raise ValueError(f"The review pack is not valid JSON: {exc}") from exc


def review_pack_json(pack: ReviewPack) -> str:
    """Serialize a review pack to pretty JSON (pure)."""
    return pack.model_dump_json(indent=2)


__all__ = [
    "REVIEW_PACK_FORMAT_VERSION",
    "ReviewPack",
    "ReviewPackMessage",
    "ReviewPackTask",
    "ReviewPackThread",
    "ReviewPackVersion",
    "parse_review_pack",
    "review_pack_json",
]
