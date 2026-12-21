"""Chat page of the Broadsheet frontend (mockup `03-chat.html`, docs/ui.md).

Three columns: a rail (mode, search scope, conversation), the reading column (question as a
headline, the answer with numbered citations, actions) and a margin column with the sources.
Fast answers come from the wiki, Deep answers from an agent that reads the originals; both
produce the same message dicts, so the view does not care which one ran.
"""

import functools
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from urllib.parse import urlparse

from nicegui import ui

import auth
import chat_agent
import classification
import db_context
import gui_cite
import gui_session
import gui_trace
import lex_index
import ontology_ui
import tools
import ui_logic
import wiki_engine

MODES = ("Fast", "Deep", gui_trace.ULTRA)


@dataclass
class Chat:
    """One browser's conversation. Lives in `Session.state`, so it is dropped with the
    session's content when a grant shrinks or the database changes."""

    messages: list[dict[str, Any]] = field(default_factory=lambda: [])
    mode: str = "Fast"
    scope: list[str] = field(default_factory=lambda: [])
    followup: dict[str, Any] | None = None  # q, a, and a Deep answer's `refs`
    live: dict[str, Any] | None = None
    pending: str | None = None  # asked on another page (Front page); run when Chat opens


def chat_state(session: gui_session.Session) -> Chat:
    chat = session.state.get("chat")
    if not isinstance(chat, Chat):
        chat = session.state["chat"] = Chat()
    return chat


def reachable(session: gui_session.Session) -> list[str]:
    """Every classification level of every database the user may search."""
    return [s for db in auth.user_dbs(session.user) for s in db_context.reachable_shards(db)]


def effective_scope(session: gui_session.Session, chat: Chat) -> list[str]:
    """The chosen scope narrowed to what is still reachable; the active DB's levels if empty."""
    allowed = reachable(session)
    default = list(db_context.reachable_shards(session.active_db))
    return [s for s in chat.scope if s in allowed] or default


def _bind_scope(session: gui_session.Session, chat: Chat) -> None:
    chat.scope = effective_scope(session, chat)
    session.scope = list(chat.scope)
    db_context.set_search_scope(session.scope)


def save_target(session: gui_session.Session) -> str | None:
    """Where a saved answer goes: the highest level searched. None above the clearance."""
    try:
        return db_context.write_target(session.active_db, db_context.search_scope())
    except db_context.AccessDenied:
        return None


# --- turns -------------------------------------------------------------------------------


def new_deep() -> dict[str, Any]:
    return {"answer": "", "raw_sources": [], "wiki_pages": [], "evidence_refs": []}


def apply_deep_step(acc: dict[str, Any], step: dict[str, Any]) -> None:
    """Fold one agent step into the answer being assembled."""
    kind = step["type"]
    if kind == "final_answer":
        acc["answer"] = step["content"]
        acc["raw_sources"] = step.get("sources", []) or []
        acc["wiki_pages"] = step.get("wiki_sources", []) or []
        acc["evidence_refs"] = step.get("evidence_refs", []) or []
    elif kind == "error" and not acc["answer"]:
        acc["answer"] = f"Error: {step['content']}"


async def _deep_message(
    chat: Chat, question: str, carry: list[str] | None, on_update: Callable[[], None]
) -> dict[str, Any]:
    acc = new_deep()
    steps: list[dict[str, Any]] = []
    agent = chat_agent.run_chat_agent
    if chat.mode == gui_trace.ULTRA:
        agent = functools.partial(agent, ultra=True)
    stream = gui_session.stream_steps(agent, question, carry, after=tools.current_run_audit)
    try:
        async for step in stream:
            steps.append(gui_trace.stamp(step))
            if chat.live is not None:
                chat.live["steps"] = list(steps)
            apply_deep_step(acc, step)
            on_update()
    except Exception as e:
        acc["answer"] = acc["answer"] or f"Error: {e}"
    return {
        "content": acc["answer"] or "(no answer)",
        "sources": acc["wiki_pages"],
        "raw_sources": acc["raw_sources"],
        "evidence_refs": acc["evidence_refs"],
        "steps": steps,
        "audit": stream.after_result,
    }


async def _fast_message(live: dict[str, Any], question: str) -> dict[str, Any]:
    """The Fast answer; its text builds up in `live["partial"]` as it is written (the worker
    appends, a timer in the reading column shows it)."""

    def on_token(piece: str) -> None:
        live["partial"] += piece

    return await gui_session.in_worker(ui_logic.answer_fast, question, on_token)


async def run_turn(chat: Chat, prompt: str, on_update: Callable[[], None]) -> None:
    """Answer `prompt` in the current mode and append the exchange to the conversation."""
    started = time.monotonic()
    followup, chat.followup = chat.followup, None
    question = prompt
    if followup:
        question = await gui_session.in_worker(
            wiki_engine.condense_followup, followup["q"], followup["a"], prompt
        )
    interpreted = question if (followup and question.strip() != prompt.strip()) else None
    chat.messages.append({"role": "user", "content": prompt})
    chat.live = {"question": prompt, "interpreted": interpreted, "steps": []}
    chat.live["ultra"] = chat.mode == gui_trace.ULTRA
    if chat.mode == "Fast":
        chat.live["partial"] = ""  # the Fast answer as it is written
    on_update()
    try:
        if chat.mode != "Fast":
            carry = followup.get("refs") if followup else None
            message = await _deep_message(chat, question, carry, on_update)
        else:
            message = await _fast_message(chat.live, question)
    finally:
        chat.live = None
    message.update(
        role="assistant",
        question=prompt,
        interpreted=interpreted,
        mode=chat.mode,
        seconds=int(time.monotonic() - started),
    )
    chat.messages.append(message)
    on_update()


def turn_status(messages: list[dict[str, Any]]) -> str:
    """`error` when the last answer is an error message (Deep mode swallows errors into it)."""
    last = messages[-1] if messages else {}
    return "error" if str(last.get("content", "")).startswith("Error:") else "ok"


# --- rendering ---------------------------------------------------------------------------


def _read_source(ref: str, kind: str, shard: str | None = None) -> str | None:
    """Text of a cited original or wiki page (blocking: run in a worker).

    None when there is nothing to show. A denied name looks exactly like a missing one.
    """
    try:
        if kind == "wiki":
            db, name = db_context.split_ref(ref)
            with db_context.using_db(db):
                return wiki_engine.read_page_parsed(name)["content"] or None
        with db_context.using_db(shard or db_context.get_active_db()):
            previewable, data = ui_logic.resolve_raw_source(ref)
    except (db_context.AccessDenied, OSError):
        return None
    return data.decode("utf-8", errors="replace") if previewable and data is not None else None


async def open_source(
    session: gui_session.Session, ref: str, kind: str, label: str, shard: str | None = None
) -> None:
    """Show a cited original or wiki page in a dialog (a denied name looks like a missing one).
    `shard` reads the original at that level instead of the bound one."""
    session.seal()
    text = await gui_session.in_worker(_read_source, ref, kind, shard)
    with ui.dialog() as dialog, ui.card().classes("w-full").style("max-width: 760px"):
        ui.label(label).classes("file")
        if text is None:
            ui.label("This document cannot be previewed.").classes("muted")
        else:
            ui.markdown(text).classes("prose compact")
            ui.button(
                "Download", on_click=lambda: gui_session.download(session, text, ref, "source")
            ).props("flat").classes("btn small")
        ui.button("Close", on_click=dialog.close).props("flat").classes("btn text small")
    dialog.open()


def render_why(audit: dict[str, Any] | None) -> None:
    """Search-ladder audit: which sources were kept and which dropped (silent without one)."""
    if not audit:
        return
    kept: list[tuple[str, float | None]] = audit.get("kept") or []
    below: list[tuple[str, float | None]] = audit.get("below_tau") or []
    over: list[tuple[str, float | None]] = audit.get("over_cap") or []
    frames: list[dict[str, Any]] = audit.get("ontology") or []
    if not (kept or below or over or frames):
        return

    def score(s: float | None) -> str:
        return "n/a" if s is None else f"{s:.2f}"

    with ui.expansion(f"Why these sources ({len(kept)} kept)").classes("fold w-full"):
        for name, s in kept:
            ui.label(f"✓ {name} — {score(s)}").classes("file")
        for name, s in below:
            ui.label(f"✗ {name} — {score(s)} (below τ)").classes("file muted")
        for name, s in over:
            ui.label(f"✗ {name} — {score(s)} (over cap)").classes("file muted")
        for frame in frames:
            ui.label(ui_logic.ontology_line(frame)).classes("muted")


def opener(session: gui_session.Session, note: gui_cite.Note) -> Callable[[], Any]:
    async def open_it() -> None:
        await open_source(session, note.ref, note.kind, note.label)

    return open_it


def render_note(session: gui_session.Session, note: gui_cite.Note, title: str = "") -> None:
    """One numbered margin note (Chat and Research); a web note shows its page title and site."""
    with ui.element("div").classes("note").props(f"data-n={note.n}"):
        ui.label(str(note.n)).classes("n")
        with ui.column().classes("gap-0"):
            if note.kind == "web":
                ui.link(title or note.label, note.file, new_tab=True).classes("t")
                hint = urlparse(note.file).netloc
            else:
                label = ui.label(note.label).classes("t file cursor-pointer").mark(f"note-{note.n}")
                label.on("click", gui_session.guarded(session)(opener(session, note)))
                hint = "Wiki page" if note.kind == "wiki" else ontology_ui.source_badge(note.ref)
            if hint:
                ui.label(hint).classes("w")


class ChatView:
    """The three columns and the handlers that change them."""

    def __init__(self, session: gui_session.Session) -> None:
        self.session = session
        self.chat = chat_state(session)
        self._guard = gui_session.guarded(session)

    def build(self) -> None:
        _bind_scope(self.session, self.chat)
        if not lex_index.index_health()["wiki"]:
            ui.label(
                "No search index for this database. Answers will come back empty until it is "
                "rebuilt: Maintenance → Search index → Rebuild."
            ).classes("text-negative q-pa-md")
        with ui.element("div").classes("chat-grid"):
            self.rail = ui.column().classes("rail").mark("chat-run")
            with ui.column().classes("chat-col"):
                self.convo = ui.column().classes("w-full gap-2")
                self._ask_row()
            self.notes = ui.column().classes("notes-col")
        self.refresh()
        if self.chat.pending:
            ui.timer(0.05, self._guard(self._run_pending), once=True)

    async def _run_pending(self) -> None:
        prompt, self.chat.pending = self.chat.pending, None
        if prompt:
            await self._submit(prompt)

    def refresh(self) -> None:
        for box, render in (
            (self.rail, self._render_rail),
            (self.convo, self._render_convo),
            (self.notes, self._render_notes),
        ):
            box.clear()
            with box:
                render()

    # --- rail ---------------------------------------------------------------------------

    def _render_rail(self) -> None:
        asked = self.chat.live is not None or bool(self.chat.messages)
        places = ", ".join(classification.label(s) for s in self.chat.scope)
        options = ui.expansion(f"{self.chat.mode} · {places}", value=not asked)
        with options.classes("fold w-full").mark("chat-options"):
            self._render_options()
        gui_trace.render_timeline("How the answer ran", self._steps())
        ui.label("This conversation").classes("label q-mt-md")
        for m in (m for m in self.chat.messages if m["role"] == "user"):
            ui.label(m["content"]).classes("hist")
        ui.button("New conversation", on_click=self._guard(self._new)).props("flat").classes(
            "btn small q-mt-md"
        ).mark("new-chat")

    def _render_options(self) -> None:
        """How to answer and where to search; folded once a question is asked (docs/ui.md)."""
        ui.label("How to answer").classes("label")
        toggle = ui.toggle(list(MODES), value=self.chat.mode, on_change=self._guard(self._set_mode))
        toggle.classes("toggle").mark("mode")
        ui.label(
            "Deep reads the original documents and cites them by section. It takes about a minute."
            " Ultra deep does the same with a larger LLM that thinks longer: several minutes."
        ).classes("hint")
        ui.label("Search in").classes("label q-mt-md")
        for shard in reachable(self.session):
            box = ui.checkbox(
                classification.label(shard),
                value=shard in self.chat.scope,
                on_change=self._scope_handler(shard),
            )
            box.mark(f"scope-{shard}")
        target = save_target(self.session)
        if target:
            ui.label(
                f"Answers you save go to {classification.label(target)}, the top level searched."
            ).classes("hint")

    def _steps(self) -> list[dict[str, Any]]:
        """The steps of the answer being made, else of the last answer (Fast has none)."""
        if self.chat.live is not None:
            return self.chat.live["steps"]
        last = next((m for m in reversed(self.chat.messages) if m["role"] == "assistant"), None)
        return last.get("steps", []) if last else []

    def _scope_handler(self, shard: str) -> Callable[[Any], Any]:
        def on_change(event: Any) -> None:
            self._toggle_scope(event, shard)

        return self._guard(on_change)

    def _set_mode(self, event: Any) -> None:
        self.chat.mode = event.value

    def _toggle_scope(self, event: Any, shard: str) -> None:
        picked = [s for s in self.chat.scope if s != shard] + ([shard] if event.value else [])
        if not picked:  # a chat must search somewhere
            event.sender.set_value(True)
            return
        self.chat.scope = picked
        _bind_scope(self.session, self.chat)
        self._refresh_convo()

    def _new(self) -> None:
        self.chat.messages, self.chat.followup = [], None
        self.refresh()

    # --- reading column -------------------------------------------------------------------

    def _refresh_convo(self) -> None:
        self.convo.clear()
        with self.convo:
            self._render_convo()

    def _render_convo(self) -> None:
        if len(self.chat.scope) > 1:
            labels = ", ".join(map(classification.label, self.chat.scope))
            ui.label(f"Searching in {len(self.chat.scope)} places: {labels}").classes("hint")
        pairs = self.chat.messages
        earlier = pairs[:-2] if not self.chat.live else pairs[:-1]
        for m in (m for m in earlier if m["role"] == "user"):
            ui.label(f"Earlier: {m['content']}").classes("earlier")
        if self.chat.live is not None:
            self._render_live(self.chat.live)
        elif pairs and pairs[-1]["role"] == "assistant":
            self._render_answer(pairs[-1])

    def _render_live(self, live: dict[str, Any]) -> None:
        ui.label(live["question"]).classes("headline m")
        if live["interpreted"]:
            ui.label(f"Interpreted as: {live['interpreted']}").classes("muted")
        with ui.row().classes("items-center no-wrap gap-2"):
            ui.spinner(size="1.4em").mark("working-spinner")
            if "partial" not in live:
                ui.label("Working… the steps appear on the left.").classes("muted")
                if live.get("ultra"):
                    ui.label(gui_trace.ULTRA_WAIT).classes("muted").mark("ultra-wait")
                return
            hint = ui.label("Searching the wiki and the originals…").classes("muted")
        text = ui.markdown("").classes("prose")

        def show() -> None:
            hint.set_visibility(not live["partial"])
            text.set_content(live["partial"])

        ui.timer(0.25, show)

    def _render_answer(self, msg: dict[str, Any]) -> None:
        text, notes = gui_cite.number_citations(msg["content"])
        ui.label(msg["question"]).classes("headline m")
        if msg.get("interpreted"):
            ui.label(f"Interpreted as: {msg['interpreted']}").classes("muted")
        with ui.row().classes("meta"):
            ui.label(f"{msg['mode']} answer")
            ui.label(f"{len(notes)} cited")
            ui.label(f"{msg['seconds']} seconds")
        ui.markdown(gui_cite.render_math(text)).classes("prose")
        if not msg["content"].startswith("Error:"):
            self._render_actions(msg)

    def _render_actions(self, msg: dict[str, Any]) -> None:
        with ui.row().classes("actions items-center"):
            target = save_target(self.session)
            if self.session.can_maintain and target and not msg.get("saved"):
                ui.button("Save to wiki", on_click=self._guard(lambda: self._save(msg))).props(
                    "flat"
                ).classes("btn small").mark("save-answer")
            ui.button("Export .md", on_click=lambda: self._export(msg)).props("flat").classes(
                "btn text small"
            ).mark("export-md")
            ui.button(
                "Copy with citations", on_click=lambda: ui.clipboard.write(msg["content"])
            ).props("flat").classes("btn text small")
            ui.button("Follow up", on_click=self._guard(lambda: self._follow(msg))).props(
                "flat"
            ).classes("btn text small").mark("follow-up")
        if msg.get("saved"):
            ui.label(msg["saved"]).classes("muted")
        elif self.session.can_maintain and save_target(self.session) is None:
            ui.label(
                "This answer searched a level above your clearance; narrow 'Search in' to save it."
            ).classes("hint")

    def _export(self, msg: dict[str, Any]) -> None:
        meta = f"{msg['mode']} answer, {self.session.active_db}, {date.today().isoformat()}"
        text = gui_cite.answer_markdown(msg["question"], msg["content"], meta)
        gui_session.download(self.session, text, gui_cite.export_name(msg["question"]), "chat")

    async def _save(self, msg: dict[str, Any]) -> None:
        target = save_target(self.session)
        if target is None:
            return
        try:
            rel = await gui_session.in_worker(
                ui_logic.save_answer,
                msg["question"],
                msg["content"],
                msg.get("sources", []),
                msg.get("raw_sources", []),
                target,
            )
            msg["saved"] = f"Filed as {rel} in {classification.label(target)}"
        except RuntimeError as e:
            msg["saved"] = str(e)
        self.refresh()

    def _follow(self, msg: dict[str, Any]) -> None:
        self.chat.followup = {
            "q": msg["question"],
            "a": msg["content"],
            "refs": msg.get("evidence_refs") or None,
        }
        self._render_followup()

    # --- ask row ----------------------------------------------------------------------------

    def _ask_row(self) -> None:
        self.follow_box = ui.row().classes("items-center w-full")
        with ui.row().classes("ask items-end no-wrap w-full"):
            # A textarea that grows, so a long question wraps instead of scrolling out of
            # view; Enter asks, Shift+Enter adds a line break.
            self.field = ui.textarea(placeholder="Ask something…")
            self.field.props("borderless autogrow rows=1").classes("field").mark("chat-input")
            self.field.on("keydown.enter.exact.prevent", self._guard(self._ask))
            ui.button("Ask", on_click=self._guard(self._ask)).props("flat").classes(
                "btn primary"
            ).mark("ask")
        self._render_followup()

    def _render_followup(self) -> None:
        self.follow_box.clear()
        if not self.chat.followup:
            return
        with self.follow_box:
            ui.label(f"Follow-up to: {self.chat.followup['q']}").classes("muted")
            ui.button("Cancel", on_click=self._guard(self._cancel_followup)).props("flat").classes(
                "btn text small"
            ).mark("cancel-follow-up")

    def _cancel_followup(self) -> None:
        self.chat.followup = None
        self._render_followup()

    async def _ask(self) -> None:
        prompt = (self.field.value or "").strip()
        if prompt:
            self.field.set_value("")
            await self._submit(prompt)

    async def _submit(self, prompt: str) -> None:
        if self.chat.live is not None:
            return
        self.follow_box.clear()
        started, status = time.monotonic(), "error"
        try:
            await run_turn(self.chat, prompt, self.refresh)
            status = turn_status(self.chat.messages)
        finally:
            seconds = round(time.monotonic() - started, 1)
            gui_session.track(
                self.session, "chat", mode=self.chat.mode, status=status, duration_s=seconds
            )

    # --- margin ------------------------------------------------------------------------------

    def _render_notes(self) -> None:
        last = next((m for m in reversed(self.chat.messages) if m["role"] == "assistant"), None)
        ui.label("Sources").classes("section-label")
        if last is None:
            ui.label("Sources appear here after each answer.").classes("muted")
            return
        _, notes = gui_cite.number_citations(last["content"])
        for note in notes:
            render_note(self.session, note)
        used = [*last.get("sources", []), *last.get("raw_sources", [])]
        rest = gui_cite.uncited(notes, used)
        if rest:
            with ui.expansion(f"Also read ({len(rest)})").classes("fold w-full"):
                for ref in rest:
                    ui.label(ref).classes("file")
        render_why(last.get("audit"))


def build(session: gui_session.Session) -> None:
    """Page body of `/chat`."""
    ChatView(session).build()
