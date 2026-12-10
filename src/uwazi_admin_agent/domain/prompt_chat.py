"""The prompt-improvement chat: its messages, its answers, and their rendering.

The chat is the operator-facing way to IMPROVE a run's prompt after the fact.
It opens with the run's ORIGINAL prompt and the validation step's resolved
clarifications (both read-only context), then the operator types free-form
requests. A request is recorded as one OPERATOR message: its text is the
prompt, and once the clarification step's answers are resolved they are folded
into that SAME text in the wizard's ``Clarifications (resolved during
validation):`` format. The clarification step's own restatement of the request
and the questions it asked are recorded as ASSISTANT messages, so the generation
LLM receives them together with the requests and every earlier turn.

The rendering helpers are PURE (no I/O) so the shapes that matter — what the
assistant sees when the chat is replayed, and what the generation LLM receives
when the operator hits Run — are unit-testable without an LLM.

``build_final_prompt_from_chat`` is the seam between the chat and the
generation agent: it folds the original prompt, the resolved clarifications and
the WHOLE conversation into the single prompt the generation LLM receives. The
clarification block is rendered with :func:`uwazi_admin_agent.domain.
prompt_validation.build_final_prompt` — the SAME formatter the wizard's
validation step uses — so both prompts are formatted identically.
"""

from __future__ import annotations

import re
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field

from uwazi_admin_agent.domain.clarifying_question import ClarifyingQuestion
from uwazi_admin_agent.domain.prompt_validation import QuestionAnswer, build_final_prompt


class ChatRole(str, Enum):
    """Who said a chat message."""

    OPERATOR = "operator"  # what the user typed
    ASSISTANT = "assistant"  # the LLM's answer
    SYSTEM = "system"  # the original prompt + the validation clarifications


class ChatPromptStatus(str, Enum):
    """Whether an operator prompt has been folded into a Run.

    The chat shows one bubble per prompt, so the operator can see WHICH request
    is still waiting to be regenerated. Only operator messages carry a
    meaningful status; a SYSTEM/ASSISTANT message's status is ignored.
    """

    PENDING = "pending"  # written by the operator, not run yet
    APPLIED = "applied"  # part of a completed Run's prompt


class ChatMessage(BaseModel):
    """One message in the prompt-improvement chat."""

    model_config = ConfigDict(frozen=True)

    role: ChatRole
    text: str
    stamp: str = ""  # ISO timestamp, for display
    status: ChatPromptStatus = ChatPromptStatus.PENDING
    questions: list[ClarifyingQuestion] = Field(default_factory=list)
    revised_prompt: str | None = None


_HEADINGS: dict[ChatRole, str] = {
    ChatRole.OPERATOR: "## Operator",
    ChatRole.ASSISTANT: "## Assistant",
    ChatRole.SYSTEM: "## System",
}

# The heading the conversation is rendered under (in the final prompt AND in a
# re-opened chat's validation message, which carries the chat-derived prompt).
_CONVERSATION_HEADING: str = "Conversation:"

# A message heading inside the conversation block, as ``build_chat_history``
# writes it. Parsing it back is what lets a re-opened chat show ONE BUBBLE PER
# PROMPT instead of one bubble holding the whole conversation.
_MESSAGE_HEADING_RE: re.Pattern[str] = re.compile(r"^## (Operator|Assistant)\s*$")
_REVISED_PROMPT_HEADING: str = "### Revised prompt"


def render_chat_message(message: ChatMessage) -> str:
    """Render ONE chat message as the plain-text block the LLM sees (pure)."""
    lines: list[str] = [_HEADINGS[message.role]]
    text = message.text.strip()
    if text:
        lines.append(text)
    if message.questions:
        lines.append("")
        for question in message.questions:
            lines.append(f"- {question.question}")
            for option in question.options:
                lines.append(f"  - {option}")
    if message.revised_prompt:
        lines.append("")
        lines.append("### Revised prompt")
        lines.append(message.revised_prompt.strip())
    return "\n".join(lines)


def build_chat_history(messages: list[ChatMessage]) -> str:
    """Render the chat so far as one plain-text block (pure)."""
    return "\n\n".join(render_chat_message(message) for message in messages)


def _split_validation(text: str) -> tuple[str, str]:
    """Split a validation message into its clarifications and its conversation.

    The validation message is EITHER the wizard's validated prompt (the
    original plus a ``Clarifications (resolved during validation):`` block) OR
    — after a chat Run — the chat-derived prompt (the original plus a
    ``Conversation:`` block). Splitting on the conversation heading keeps the
    two apart, so a re-opened chat does not fold the PREVIOUS conversation into
    the clarifications and repeat it.
    """
    if _CONVERSATION_HEADING in text:
        head, _, tail = text.partition(_CONVERSATION_HEADING)
        return head.strip(), tail.strip()
    return text.strip(), ""


def _split_revised_prompt(body: str) -> tuple[str, str | None]:
    """Split an assistant block into its prose/questions and its revised prompt (pure)."""
    lines = body.splitlines()
    for index, line in enumerate(lines):
        if line.strip() == _REVISED_PROMPT_HEADING:
            head = "\n".join(lines[:index]).strip()
            revised = "\n".join(lines[index + 1 :]).strip()
            return head, revised or None
    return body.strip(), None


def parse_conversation(conversation: str) -> list[ChatMessage]:
    """Parse a rendered ``Conversation:`` block back into its messages (pure).

    ``build_final_prompt_from_chat`` writes the conversation with
    :func:`render_chat_message`; this is the inverse for the parts a re-opened
    chat needs. Every parsed message is marked
    :attr:`ChatPromptStatus.APPLIED`: the conversation is part of the prompt
    that produced the run's CURRENT script, so those requests were run.
    """
    messages: list[ChatMessage] = []
    role: ChatRole | None = None
    body: list[str] = []

    def _flush() -> None:
        if role is None:
            return
        text = "\n".join(body).strip()
        if not text:
            return
        if role is ChatRole.OPERATOR:
            messages.append(ChatMessage(role=ChatRole.OPERATOR, text=text, status=ChatPromptStatus.APPLIED))
            return
        summary, revised = _split_revised_prompt(text)
        messages.append(
            ChatMessage(
                role=ChatRole.ASSISTANT,
                text=summary,
                status=ChatPromptStatus.APPLIED,
                revised_prompt=revised,
            )
        )

    for line in conversation.splitlines():
        match = _MESSAGE_HEADING_RE.match(line)
        if match is not None:
            _flush()
            role = ChatRole(match.group(1).lower())
            body = []
            continue
        if role is not None:
            body.append(line)
    _flush()
    return messages


def reconstruct_chat(original: str, validated: str) -> tuple[str, list[ChatMessage]]:
    """Rebuild a RE-OPENED chat from the run's persisted prompt fields (pure).

    Returns ``(baseline, messages)``:

    - ``baseline`` is the one bubble that describes the run itself: the
      original prompt plus the validation step's clarifications, WITHOUT any
      conversation (which gets a bubble per prompt instead);
    - ``messages`` is the history the generation LLM is replayed, and it mirrors
      :func:`build_final_prompt_from_chat`'s two inputs: the original prompt as
      the first ``SYSTEM`` message, the clarifications as a second one when
      there are any, then one ``OPERATOR`` message per prior request.

    A request found in the persisted conversation was part of the Run that
    produced the current script, so it is marked ``APPLIED``. Requests written
    in THIS dialog session stay ``PENDING`` until the Run button succeeds.
    """
    original = (original or "").strip()
    validated = (validated or "").strip()
    baseline, conversation = _split_validation(validated) if validated else ("", "")
    prior = parse_conversation(conversation)

    messages: list[ChatMessage] = []
    if original:
        messages.append(ChatMessage(role=ChatRole.SYSTEM, text=original))
    if baseline and baseline != original:
        clarifications = baseline
        if original and clarifications.startswith(original):
            clarifications = clarifications[len(original) :].strip()
        if clarifications:
            messages.append(ChatMessage(role=ChatRole.SYSTEM, text=clarifications))
    messages.extend(prior)
    return (baseline or original), messages


def mark_prompts_applied(messages: list[ChatMessage]) -> list[ChatMessage]:
    """Return ``messages`` with every operator prompt marked applied (pure).

    Called after a successful Run: the requests the operator just wrote are now
    part of the script's prompt, so their bubbles must stop saying "not run
    yet". Idempotent: already-applied prompts and non-operator messages are
    returned unchanged.
    """
    return [
        message.model_copy(update={"status": ChatPromptStatus.APPLIED})
        if message.role is ChatRole.OPERATOR and message.status is not ChatPromptStatus.APPLIED
        else message
        for message in messages
    ]


def discard_message(
    messages: list[ChatMessage],
    target: ChatMessage,
    follow_up: ChatMessage | None = None,
) -> list[ChatMessage]:
    """Return ``messages`` without ``target`` (and optionally its ``follow_up``) (pure).

    Matching is by IDENTITY, never equality: two prompts may carry the same
    text, and discarding one must not drop the other. ``follow_up`` is the
    clarification understanding recorded for the discarded request, which is
    meaningless once its prompt is gone.
    """
    dropped = {id(target)} | ({id(follow_up)} if follow_up is not None else set())
    return [message for message in messages if id(message) not in dropped]


def pending_prompt_count(messages: list[ChatMessage]) -> int:
    """How many operator prompts are written but not folded into a Run (pure)."""
    return sum(1 for message in messages if message.role is ChatRole.OPERATOR and message.status is ChatPromptStatus.PENDING)


def build_compaction_input(messages: list[ChatMessage]) -> str:
    """The text the compaction LLM receives: the WHOLE chat, labeled (pure).

    It reuses :func:`build_final_prompt_from_chat` — the SAME folding the
    generation LLM receives — and splits it back into its two parts, so the
    compactor sees the original prompt (with its resolved clarifications) and
    the conversation as SEPARATE sections. The compactor needs that split: the
    conversation alone does not say what the run was, and the original prompt
    alone does not say what changed.
    """
    folded = build_final_prompt_from_chat(messages)
    head, _, conversation = folded.partition(_CONVERSATION_HEADING)
    sections: list[str] = []
    if head.strip():
        sections.append(f"ORIGINAL PROMPT (with its resolved clarifications):\n{head.strip()}")
    if conversation.strip():
        sections.append(f"CONVERSATION:\n{conversation.strip()}")
    return "\n\n".join(sections)


def compacted_history(compacted_text: str, stamp: str = "", *, applied: bool = False) -> list[ChatMessage]:
    """The chat history AFTER a compaction: ONE operator prompt (pure).

    The compaction replaces the WHOLE conversation with the LLM's rewrite, so
    the history becomes a single ``OPERATOR`` message holding the final logic:
    the original prompt, the resolved clarifications and every request are now
    stated by that one text.

    It is an ``OPERATOR`` message (not a ``SYSTEM`` one) so it stays visible as
    a PROMPT bubble. ``applied`` says whether that logic was ALREADY part of
    the script's prompt (every operator request was applied): the compaction
    rewrites the prompt WITHOUT regenerating the table, so an already-run chat
    stays "Run" and an unrun one stays "Not run yet".
    """
    return [
        ChatMessage(
            role=ChatRole.OPERATOR,
            text=compacted_text.strip(),
            stamp=stamp,
            status=ChatPromptStatus.APPLIED if applied else ChatPromptStatus.PENDING,
        )
    ]


def apply_compaction(messages: list[ChatMessage], compacted_text: str, stamp: str = "") -> list[ChatMessage]:
    """The chat history with the WHOLE conversation replaced by the rewrite (pure).

    The run's own context survives — the original prompt and its resolved
    clarifications (the ``SYSTEM`` messages) — because they are what the run
    IS; the CONVERSATION (every operator request and every clarification turn)
    is what the compaction collapses into one prompt.

    The compacted prompt's status follows the conversation it replaces: it is
    ``APPLIED`` when every request it summarizes was already folded into a Run
    (the compaction changes no logic), and ``PENDING`` when any of them was
    still waiting for the Run button.
    """
    system = [message for message in messages if message.role is ChatRole.SYSTEM]
    applied = not any(
        message.role is ChatRole.OPERATOR and message.status is ChatPromptStatus.PENDING for message in messages
    )
    return [*system, *compacted_history(compacted_text, stamp, applied=applied)]


def build_final_prompt_from_chat(messages: list[ChatMessage]) -> str:
    """The prompt the generation LLM receives: the original + the whole chat.

    Pure: no I/O. The result carries

    1. the original prompt (the FIRST ``SYSTEM`` message),
    2. the resolved clarifications from the validation step — verbatim when the
       validation message carries the wizard's already-formatted block, and
       rendered with :func:`build_final_prompt` when it carries structured
       answers, so the two paths are formatted identically, and
    3. the conversation: every operator request and every revised prompt the
       assistant proposed, under a ``Conversation:`` heading. A validation
       message that already carries a conversation (a re-opened chat after a
       Run) contributes it as the PRIOR conversation, so the history is
       continued rather than repeated.
    """
    system_messages = [m for m in messages if m.role is ChatRole.SYSTEM]
    original = system_messages[0].text.strip() if system_messages else ""

    # The clarifications: either the wizard's already-formatted block (the
    # message's text) or structured answers (the message's questions), rendered
    # by the SAME formatter the wizard uses so both prompts read identically.
    clarifications = ""
    prior_conversation = ""
    for message in system_messages[1:]:
        text = message.text.strip()
        if text:
            text, conversation = _split_validation(text)
            if original and text.startswith(original):
                text = text[len(original) :].strip()
            if text:
                clarifications = text
            if conversation:
                prior_conversation = conversation
            continue
        answers = [QuestionAnswer(question=q.question, selected=list(q.options)) for q in message.questions]
        if not answers:
            continue
        rendered = build_final_prompt(original, answers, notes="").strip()
        block = rendered[len(original) :].strip() if rendered.startswith(original) else rendered
        if block:
            clarifications = f"{clarifications}\n\n{block}" if clarifications else block

    parts = [original] if original else []
    if clarifications:
        parts.append(clarifications)

    conversation = build_chat_history([m for m in messages if m.role in (ChatRole.OPERATOR, ChatRole.ASSISTANT)])
    if prior_conversation:
        conversation = f"{prior_conversation}\n\n{conversation}" if conversation else prior_conversation
    if conversation:
        parts.append(f"{_CONVERSATION_HEADING}\n{conversation}")

    return "\n\n".join(parts)


def append_operator_note(original: str, validated: str | None, note: str, stamp: str = "") -> str:
    """Fold one pre-run remark into the prompt as a chat turn (pure).

    "Prepare task" lets the operator add a note BEFORE the generation runs.
    The note is stored exactly like a request typed in the prompt chat: as one
    ``OPERATOR`` message after the run's existing history (the original prompt,
    its clarifications and any prior conversation), rendered by
    :func:`build_final_prompt_from_chat`. A re-opened prompt chat therefore
    shows it as a normal "Prompt" bubble instead of burying it in the script.

    An empty/blank note returns the prompt unchanged (``validated`` when it
    exists), so preparing without a remark keeps the previous behavior.
    """
    text = (note or "").strip()
    if not text:
        return validated or original
    _, history = reconstruct_chat(original, validated or "")
    history.append(ChatMessage(role=ChatRole.OPERATOR, text=text, stamp=stamp))
    return build_final_prompt_from_chat(history)


__all__ = [
    "ChatMessage",
    "ChatPromptStatus",
    "ChatRole",
    "append_operator_note",
    "apply_compaction",
    "build_chat_history",
    "build_compaction_input",
    "build_final_prompt_from_chat",
    "compacted_history",
    "discard_message",
    "mark_prompts_applied",
    "parse_conversation",
    "pending_prompt_count",
    "reconstruct_chat",
    "render_chat_message",
]
