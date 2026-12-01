"""The note-grounded chat brain.

This module owns the answer pipeline:
    question -> session history -> keyword retrieval -> system prompt ->
    provider -> short conversation history -> JSON-ready result

``ChatService.ask`` returns one complete answer.  ``ChatService.stream`` walks
the same pipeline and yields small events so the viewer can paint the answer as
it arrives.  Keeping both paths here means retrieval, safety checks, and
persistence cannot drift apart.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import sensitivity
from .config import AppConfig, load_config
from .credentials import get_vault
from .errors import NotConfiguredError, ProviderError
from .memory import MemoryStore, is_remember_request, remember_body
from .notes import Note, load_notes
from .persona import compose_system_prompt, small_talk_reply
from .providers import ChatProvider, make_provider
from .recall import recall_reply
from .retrieval import ScoredNote, score_notes
from .router import (
    LANE_CLOUD,
    LANE_LOCAL,
    LANE_REFUSAL,
    LaneRouter,
    Route,
)
from .sessions import SessionBackend, SessionStore

SUPPORTED_PROVIDERS = {"anthropic", "nvidia", "openai_compatible", "ollama", "local"}
PROMPT_HISTORY_SHARE = 0.20
PROMPT_RETRIEVAL_SHARE = 0.75
MIN_PROMPT_CHARS = 2048

REFUSAL_ANSWER = (
    "I can't pass this to a model. It looks like secret material — a credential, "
    "financial detail, or health information — and A.S.H.R.A never sends that to a "
    "model and never automates it. Remove the secret and ask again, or handle this "
    "one yourself. Nothing left this machine."
)

LOCAL_DOWN_ANSWER = (
    "The local model isn't available right now ({detail}). I did not fall back to "
    "the cloud: this payload is {sensitivity}, and private content stays on this "
    "machine. Check Ollama, then retry."
)


@dataclass(frozen=True)
class ChatResult:
    answer: str
    nodes: list[int]
    sources: list[dict[str, object]]
    session_id: str
    model: str
    proposals: tuple[dict[str, Any], ...] = ()
    lane: str = ""
    sensitivity: str = ""
    route: dict[str, Any] | None = None
    truncated: bool = False


@dataclass(frozen=True)
class Prepared:
    """Everything retrieval and configuration decided before the model runs."""

    question: str
    session_id: str
    config: AppConfig
    history: list[dict[str, str]]
    matches: list[ScoredNote]
    memories: tuple[dict[str, Any], ...] = ()
    proposals: tuple[dict[str, Any], ...] = ()
    immediate: ChatResult | None = None
    sensitivity: str = "internal"
    history_truncated: bool = False


# Backwards-compatible alias for the original private name.
_Prepared = Prepared


class ChatService:
    def __init__(
        self,
        base_dir: Path,
        sessions: SessionBackend | None = None,
        notes_loader: Callable[[], list[Note]] = load_notes,
        provider_factory: Callable[[AppConfig], ChatProvider] = make_provider,
        memory: MemoryStore | None = None,
        router: LaneRouter | None = None,
        audit: Callable[[dict[str, Any]], None] | None = None,
        vault: object | None = None,
    ) -> None:
        self.base_dir = base_dir
        self.config_path = base_dir / "config.json"
        self.sessions = sessions or SessionStore()
        self.notes_loader = notes_loader
        self.provider_factory = provider_factory
        self.memory = memory
        self.router = router
        self.audit = audit
        self.vault = vault if vault is not None else get_vault()

    # ------------------------------------------------------------------
    # shared pipeline
    # ------------------------------------------------------------------
    def prepare(self, question: str, session_id: str | None = None) -> Prepared:
        """Run retrieval and configuration without calling the model.

        The orchestrator uses this so tool-calling and plain answers share one
        grounding path.
        """
        return self._prepare(question, session_id)

    def _prepare(self, question: str, session_id: str | None) -> Prepared:
        question = " ".join(question.split()).strip()
        if not question:
            raise ValueError("Ask a question first.")
        if len(question) > 4000:
            raise ValueError("That question is too long. Keep it under 4,000 characters.")

        config = load_config(self.config_path)
        session_id = self.sessions.ensure(session_id)

        if self.memory is not None and is_remember_request(question):
            body = remember_body(question)
            remembered: list[dict[str, Any]] = []
            if not body:
                answer = "Tell me what to remember."
            else:
                try:
                    remembered = self.memory.remember_explicit(
                        body,
                        source="chat",
                        source_ref=session_id,
                    )
                except ValueError as exc:
                    answer = f"I couldn't store that in memory: {exc}"
                else:
                    answer = "Noted. I'll remember that."
            self.sessions.append_exchange(session_id, question, answer)
            return _Prepared(
                question=question,
                session_id=session_id,
                config=config,
                history=[],
                matches=[],
                immediate=ChatResult(
                    answer=answer,
                    nodes=[],
                    sources=[],
                    session_id=session_id,
                    model=config.model,
                    proposals=tuple(remembered),
                ),
            )

        notes = self.notes_loader()
        recall = recall_reply(notes, question)
        if recall is not None:
            # A capture-history question has an exact answer in the vault, so
            # it bypasses retrieval and the provider entirely.
            self.sessions.append_exchange(session_id, question, recall.answer)
            return _Prepared(
                question=question,
                session_id=session_id,
                config=config,
                history=[],
                matches=[],
                immediate=ChatResult(
                    answer=recall.answer,
                    nodes=recall.nodes,
                    sources=recall.captures,
                    session_id=session_id,
                    model=config.model,
                ),
            )

        reply = small_talk_reply(question)
        if reply is not None:
            # Small talk reuses the session id but never enters the note history,
            # so a greeting cannot pollute later retrieval. It also works before
            # a provider key is configured, because it never calls the model.
            return _Prepared(
                question=question,
                session_id=session_id,
                config=config,
                history=[],
                matches=[],
                immediate=ChatResult(
                    answer=reply,
                    nodes=[],
                    sources=[],
                    session_id=session_id,
                    model=config.model,
                ),
            )

        if not config.configured:
            if config.provider in {"ollama", "local"}:
                raise NotConfiguredError(
                    "The local lane isn't configured. Set local.model in "
                    "config.json, start Ollama, then reload."
                )
            raise NotConfiguredError(
                "A.S.H.R.A is not configured. Store the provider key with "
                "`python -m ashra.credentials set <ref>`, set `credential_ref` "
                "in config.json, then reload."
            )
        if config.provider not in SUPPORTED_PROVIDERS:
            raise NotConfiguredError(
                f"Provider '{config.provider}' is not implemented yet. "
                f"Use one of: {', '.join(sorted(SUPPORTED_PROVIDERS))}."
            )

        proposals: tuple[dict[str, Any], ...] = ()
        if self.memory is not None:
            proposals = tuple(
                self.memory.propose_from_statement(
                    question,
                    source="chat",
                    source_ref=session_id,
                )
            )

        self.sessions.max_messages = max(2, config.max_history)
        history = self.sessions.history(session_id)
        history, history_truncated = _trim_history(
            history,
            int(_prompt_total_chars(config) * PROMPT_HISTORY_SHARE),
        )
        previous_questions = [
            message["content"]
            for message in history
            if message["role"] == "user"
        ]

        matches = score_notes(
            notes,
            question,
            history=previous_questions,
            limit=config.max_notes,
        )

        memories: tuple[dict[str, Any], ...] = ()
        if self.memory is not None and config.max_memories > 0:
            memories = tuple(
                self.memory.search(question, limit=config.max_memories)
            )

        payload_sensitivity = self.payload_sensitivity(
            question,
            matches,
            memories,
            history,
        )

        return _Prepared(
            question=question,
            session_id=session_id,
            config=config,
            history=history,
            matches=matches,
            memories=memories,
            history_truncated=history_truncated,
            proposals=proposals,
            sensitivity=payload_sensitivity,
        )

    # ------------------------------------------------------------------
    # lanes
    # ------------------------------------------------------------------
    @staticmethod
    def payload_sensitivity(
        question: str,
        matches: list[ScoredNote] = (),
        memories: tuple[dict[str, Any], ...] = (),
        history: list[dict[str, str]] = (),
    ) -> str:
        """The most private class present in anything the model would read.

        A model sees the question, the prior turns, the retrieved note bodies,
        and the recalled memories.  The class of the request is the highest of
        those, never the lowest — an email address in a retrieved note, or in a
        turn two messages back, makes the whole call private.  History matters
        most: it is resent on every turn, so a private turn must keep the
        session on the local lane until it scrolls out.
        """
        parts = [question]
        parts.extend(str(message.get("content") or "") for message in history)
        parts.extend(item.note.text for item in matches)
        parts.extend(str(memory.get("content") or "") for memory in memories)
        return sensitivity.classify("\n".join(parts))

    def route_for(self, prepared: Prepared, task: str = "general_chat") -> Route:
        router = self.router or LaneRouter(
            allow_cloud_for=prepared.config.privacy_allow_cloud,
            refuse=prepared.config.privacy_refuse,
            default_lane=prepared.config.privacy_default_lane,
        )
        route = router.decide(task, prepared.sensitivity)
        if route.lane == LANE_CLOUD and prepared.config.chat_model == "local":
            # The owner picked the local model.  Public content may still be
            # private in spirit, so the pick beats the router's cloud default;
            # a secret-class refusal is untouched because it is not a cloud
            # decision to begin with.
            return Route(
                lane=LANE_LOCAL,
                task=route.task,
                sensitivity=route.sensitivity,
                reason="the local model is selected, so this turn stays on this machine.",
                fallback=None,
            )
        if route.lane == LANE_CLOUD and not self.cloud_ready(prepared.config):
            # An unconfigured cloud lane is not a lane.  Staying local keeps the
            # audit honest and avoids a failed request on every turn.  A
            # declared reference whose vault entry is missing counts as
            # unconfigured, because there is no key to send.
            return Route(
                lane=LANE_LOCAL,
                task=route.task,
                sensitivity=route.sensitivity,
                reason="cloud lane is not configured, so the local lane applies.",
                fallback=None,
            )
        return route

    def cloud_ready(self, config: AppConfig) -> bool:
        """True when the cloud lane has a provider, a model, and a usable key."""
        if not config.cloud_configured:
            return False
        return config.for_cloud(self.vault).configured

    def _record(
        self,
        route: Route,
        *,
        model: str,
        status: str = "ok",
        detail: str = "",
    ) -> None:
        if self.audit is None:
            return
        payload = route.as_dict()
        payload["model"] = model
        payload["status"] = status
        if detail:
            payload["detail"] = detail
        try:
            self.audit(payload)
        except Exception:  # pragma: no cover - auditing must not break chat
            pass

    def _provider(self, prepared: Prepared, lane: str) -> ChatProvider:
        return self.provider_for(prepared.config, lane)

    def provider_for(self, config: AppConfig, lane: str) -> ChatProvider:
        """Build the provider for a lane from a config snapshot."""
        if lane == LANE_LOCAL:
            return self.provider_factory(config.for_local())
        return self.provider_factory(config.for_cloud(self.vault))

    def _dispatch(
        self,
        prepared: Prepared,
        system: str,
        messages: list[dict[str, str]],
        *,
        task: str = "general_chat",
    ) -> tuple[str, Route, str]:
        """Answer through the routed lane, or explain why there is no answer.

        Returns ``(answer, route, model)``.  Local failure never reaches the
        cloud; cloud failure may fall back to local because that direction is
        safe.
        """
        route = self.route_for(prepared, task)

        if route.lane == LANE_REFUSAL:
            self._record(route, model="", status="refused", detail="secret-class")
            return REFUSAL_ANSWER, route, ""

        if route.lane == LANE_LOCAL:
            model = prepared.config.for_local().model
            try:
                answer = self._provider(prepared, LANE_LOCAL).complete(system, messages)
            except ProviderError as exc:
                self._record(route, model=model, status="error", detail=str(exc))
                return (
                    LOCAL_DOWN_ANSWER.format(
                        detail=exc,
                        sensitivity=route.sensitivity,
                    ),
                    route,
                    model,
                )
            self._record(route, model=model)
            return answer, route, model

        # Cloud lane, with a local fallback that never reverses the direction.
        cloud = prepared.config.for_cloud(self.vault)
        model = cloud.model
        try:
            answer = self._provider(prepared, LANE_CLOUD).complete(system, messages)
        except ProviderError as exc:
            fallback = route.fallback
            if fallback != LANE_LOCAL:
                self._record(route, model=model, status="error", detail=str(exc))
                raise
            local_model = prepared.config.for_local().model
            try:
                answer = self._provider(prepared, LANE_LOCAL).complete(system, messages)
            except ProviderError as local_exc:
                self._record(
                    route,
                    model=local_model,
                    status="error",
                    detail=f"cloud: {exc}; local: {local_exc}",
                )
                return (
                    LOCAL_DOWN_ANSWER.format(
                        detail=local_exc,
                        sensitivity=route.sensitivity,
                    ),
                    route,
                    local_model,
                )
            self._record(
                route,
                model=local_model,
                status="degraded",
                detail=f"cloud unavailable: {exc}",
            )
            return (
                f"{answer}\n\n_Answered locally: the cloud lane was unavailable "
                f"({exc})._",
                route,
                local_model,
            )

        self._record(route, model=model)
        return answer, route, model

    @staticmethod
    def _sources(
        matches: list[ScoredNote],
        memories: tuple[dict[str, Any], ...] = (),
    ) -> list[dict[str, object]]:
        sources: list[dict[str, object]] = [
            {
                "id": item.note.id,
                "label": item.note.label,
                "title": item.note.title,
                "path": item.note.path,
                "score": item.score,
            }
            for item in matches
        ]
        for memory in memories:
            sources.append(
                {
                    "id": memory.get("id"),
                    "label": str(memory.get("kind") or "memory").title(),
                    "title": memory.get("label") or memory.get("content"),
                    "path": memory.get("source_ref") or "",
                    "kind": "memory",
                    "score": memory.get("score"),
                }
            )
        return sources

    # ------------------------------------------------------------------
    # complete answer
    # ------------------------------------------------------------------
    def ask(self, question: str, session_id: str | None = None) -> ChatResult:
        prepared = self._prepare(question, session_id)
        if prepared.immediate is not None:
            return prepared.immediate

        if not prepared.matches and not prepared.memories:
            if prepared.proposals:
                answer = (
                    "I don't have a note or memory that covers that, but I've "
                    "proposed it as a memory for your approval."
                )
            else:
                answer = "I don't have a note or memory that covers that."
            self.sessions.append_exchange(prepared.session_id, prepared.question, answer)
            return ChatResult(
                answer=answer,
                nodes=[],
                sources=[],
                session_id=prepared.session_id,
                model=prepared.config.model,
                proposals=prepared.proposals,
            )

        prompt_meta: dict[str, Any] = {}
        system = build_system_prompt(
            prepared.matches,
            prepared.config,
            prepared.memories,
            meta=prompt_meta,
            reserved_chars=_reserved_chars(prepared.history, prepared.question),
        )
        messages = prepared.history + [
            {"role": "user", "content": prepared.question}
        ]
        answer, route, model = self._dispatch(prepared, system, messages)
        self.sessions.append_exchange(prepared.session_id, prepared.question, answer)

        return ChatResult(
            answer=answer,
            nodes=[item.note.id for item in prepared.matches],
            sources=self._sources(prepared.matches, prepared.memories),
            session_id=prepared.session_id,
            model=model or prepared.config.model,
            proposals=prepared.proposals,
            lane=route.lane,
            sensitivity=route.sensitivity,
            route=route.as_dict(),
            truncated=bool(
                prompt_meta.get("truncated") or prepared.history_truncated
            ),
        )

    # ------------------------------------------------------------------
    # streaming answer
    # ------------------------------------------------------------------
    def stream(
        self,
        question: str,
        session_id: str | None = None,
    ) -> Iterator[dict[str, object]]:
        prepared = self._prepare(question, session_id)
        yield {
            "event": "start",
            "session_id": prepared.session_id,
            "model": prepared.config.model,
        }

        if prepared.immediate is not None:
            yield from self._stream_result(prepared.immediate)
            return

        if not prepared.matches and not prepared.memories:
            if prepared.proposals:
                answer = (
                    "I don't have a note or memory that covers that, but I've "
                    "proposed it as a memory for your approval."
                )
            else:
                answer = "I don't have a note or memory that covers that."
            self.sessions.append_exchange(prepared.session_id, prepared.question, answer)
            yield from self._stream_result(
                ChatResult(
                    answer=answer,
                    nodes=[],
                    sources=[],
                    session_id=prepared.session_id,
                    model=prepared.config.model,
                    proposals=prepared.proposals,
                )
            )
            return

        sources = self._sources(prepared.matches, prepared.memories)
        nodes = [item.note.id for item in prepared.matches]
        yield {"event": "sources", "sources": sources, "nodes": nodes}

        prompt_meta: dict[str, Any] = {}
        system = build_system_prompt(
            prepared.matches,
            prepared.config,
            prepared.memories,
            meta=prompt_meta,
            reserved_chars=_reserved_chars(prepared.history, prepared.question),
        )
        messages = prepared.history + [
            {"role": "user", "content": prepared.question}
        ]
        answer, route, model = self._dispatch(prepared, system, messages)
        self.sessions.append_exchange(prepared.session_id, prepared.question, answer)

        for chunk in _chunks(answer):
            yield {"event": "token", "text": chunk}

        done: dict[str, object] = {
            "event": "done",
            "answer": answer,
            "nodes": nodes,
            "sources": sources,
            "session_id": prepared.session_id,
            "model": model or prepared.config.model,
            "memories_proposed": [item.get("id") for item in prepared.proposals],
            "lane": route.lane,
            "sensitivity": route.sensitivity,
            "route": route.as_dict(),
        }
        if prompt_meta.get("truncated") or prepared.history_truncated:
            done["truncated"] = True
        yield done

    def _stream_result(self, result: ChatResult) -> Iterator[dict[str, object]]:
        yield {
            "event": "sources",
            "sources": result.sources,
            "nodes": result.nodes,
        }
        for chunk in _chunks(result.answer):
            yield {"event": "token", "text": chunk}
        done: dict[str, object] = {
            "event": "done",
            "answer": result.answer,
            "nodes": result.nodes,
            "sources": result.sources,
            "session_id": result.session_id,
            "model": result.model,
            "memories_proposed": [item.get("id") for item in result.proposals],
            "lane": result.lane,
            "sensitivity": result.sensitivity,
            "route": result.route,
        }
        if result.truncated:
            done["truncated"] = True
        yield done


def _chunks(text: str) -> Iterator[str]:
    """Split an answer into word-sized SSE chunks without losing whitespace."""
    for match in re.finditer(r"\S+\s*", text):
        yield match.group(0)


def _prompt_total_chars(config: AppConfig) -> int:
    return max(MIN_PROMPT_CHARS, int(config.local_num_ctx) * 4)


def _trim_history(
    history: list[dict[str, str]],
    limit: int,
) -> tuple[list[dict[str, str]], bool]:
    """Keep the most recent history that fits, dropping older messages."""
    if limit <= 0:
        return [], bool(history)
    kept: list[dict[str, str]] = []
    used = 0
    truncated = False
    for message in reversed(history):
        content = str(message.get("content") or "")
        cost = len(content) + 16
        if used + cost > limit:
            truncated = True
            break
        kept.append(message)
        used += cost
    kept.reverse()
    return kept, truncated


def _reserved_chars(history: list[dict[str, str]], question: str) -> int:
    return sum(len(str(item.get("content") or "")) for item in history) + len(question) + 64


def _truncate_text(text: str, limit: int) -> tuple[str, bool]:
    """Cut text to ``limit`` characters without splitting a word."""
    limit = max(1, int(limit))
    if len(text) <= limit:
        return text, False
    cut = text[: max(1, limit - 1)]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    cut = cut.rstrip()
    if not cut:
        cut = text[: max(1, limit - 1)]
    return cut + "…", True


def build_system_prompt(
    matches: list[ScoredNote],
    config: AppConfig,
    memories: tuple[dict[str, Any], ...] = (),
    *,
    meta: dict[str, Any] | None = None,
    reserved_chars: int = 0,
) -> str:
    """Build the grounded prompt within a total character budget.

    The persona, rules, history, and question are reserved first; the
    remaining space is split between notes and memory.  Whole notes are
    skipped when they do not fit; a single note is shortened only to
    ``note_chars``.
    """
    total_chars = _prompt_total_chars(config)
    base_chars = len(compose_system_prompt("", ""))
    available = max(0, total_chars - base_chars - max(0, reserved_chars))
    notes_budget = int(available * PROMPT_RETRIEVAL_SHARE)
    memory_budget = max(0, available - notes_budget)
    truncated = False

    blocks: list[str] = []
    notes_used = 0
    for index, item in enumerate(matches, start=1):
        note = item.note
        text, cut = _truncate_text(note.text.strip(), config.note_chars)
        truncated = truncated or cut
        block = f"[{index}] {note.title} ({note.path})\n{text}\n"
        if notes_used + len(block) > notes_budget:
            truncated = True
            continue
        blocks.append(block)
        notes_used += len(block)

    memory_blocks: list[str] = []
    memory_used = 0
    for memory in memories:
        kind = str(memory.get("kind") or "memory")
        confidence = float(memory.get("confidence") or 0.0)
        source = str(memory.get("source") or "memory")
        content = str(memory.get("content") or "").strip()
        if not content:
            continue
        block = f"- [{kind} · {confidence:.2f} · {source}] {content}"
        if memory_used + len(block) > memory_budget:
            truncated = True
            continue
        memory_blocks.append(block)
        memory_used += len(block)

    if meta is not None:
        meta["truncated"] = truncated
        meta["notes_chars"] = notes_used
        meta["memory_chars"] = memory_used

    return compose_system_prompt(
        "\n".join(blocks),
        "\n".join(memory_blocks),
    )
