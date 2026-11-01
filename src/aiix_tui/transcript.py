"""Transcript plumbing shared by every TUI view.

A view decides *what* an event looks like; this module only stores and reflows
what the view wrote. Entries can be keyed so a later event rewrites them in place,
and pinned so they stay after ordinary output (live task flows, for example).
"""

from __future__ import annotations

import threading
from typing import Any, Callable

from rich.segment import Segment
from rich.table import Table
from rich.text import Text
from textual.selection import Selection
from textual.strip import Strip
from textual.widgets import RichLog


class SelectableRichLog(RichLog):
    """RichLog that exposes its rendered lines to Textual text selection."""

    can_focus = False

    def render_line(self, y: int) -> Strip:
        """Render one line with selectable offsets and visible selection style."""

        scroll_x, scroll_y = self.scroll_offset
        content_y = scroll_y + y
        line = super().render_line(y)
        selection = self.text_selection
        if selection is not None:
            span = selection.get_span(content_y)
            if span is not None:
                start, end = span
                if end == -1:
                    end = scroll_x + line.cell_length
                visible_start = max(0, start - scroll_x)
                visible_end = min(line.cell_length, end - scroll_x)
                if visible_end > visible_start:
                    selection_style = self.screen.get_component_rich_style(
                        "screen--selection",
                        partial=True,
                    )
                    selected = line.crop(visible_start, visible_end)
                    selected = Strip(
                        Segment.apply_style(
                            selected,
                            post_style=selection_style,
                        ),
                        selected.cell_length,
                    )
                    line = Strip.join(
                        (
                            line.crop(0, visible_start),
                            selected,
                            line.crop(visible_end),
                        )
                    )
        return line.apply_offsets(scroll_x, content_y)

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        """Extract selected text from the log's virtual rendered lines."""

        text = "\n".join(line.text for line in self.lines)
        return selection.extract(text), "\n"


def prefixed_renderable(prefix: str, body: Text, prefix_style: str = "") -> Table:
    """Build a borderless two-column entry with a hanging body indent."""

    table = Table.grid(padding=0, expand=True)
    table.add_column(width=len(prefix), no_wrap=True)
    table.add_column(ratio=1)
    table.add_row(Text(prefix, style=prefix_style), body)
    return table


class Transcript:
    """Ordered, keyed transcript entries mirrored into one ``RichLog``.

    Each entry keeps its visible renderable and a plain-text copy. The plain copy
    backs conversation history, which the protocol reads from worker threads, so
    every mutation holds the lock.
    """

    def __init__(self, log: Callable[[], RichLog]) -> None:
        """Bind to the log lazily: the view composes it after construction."""

        self._log = log
        self.lock = threading.Lock()
        self.plain_entries: list[str] = []
        self.entries: list[Any] = []
        self._entry_indices: dict[str, int] = {}
        self._pinned_entry_ids: set[str] = set()

    def write(
        self,
        content: Text,
        *,
        entry_id: str | None = None,
        renderable: Any | None = None,
        pinned: bool = False,
    ) -> None:
        """Write content, keeping pinned status entries after ordinary output."""

        visible = content if renderable is None else renderable
        with self.lock:
            pinned_indices = (
                ()
                if pinned
                else tuple(
                    self._entry_indices[pinned_id]
                    for pinned_id in self._pinned_entry_ids
                    if pinned_id in self._entry_indices
                )
            )
            index = min(pinned_indices, default=len(self.plain_entries))
            if index == len(self.plain_entries):
                self._log().write(visible)
                self.entries.append(visible)
                self.plain_entries.append(content.plain)
            else:
                self.entries.insert(index, visible)
                self.plain_entries.insert(index, content.plain)
                for key, current in tuple(self._entry_indices.items()):
                    if current >= index:
                        self._entry_indices[key] = current + 1
                self._rerender_locked()
            if entry_id is not None:
                self._entry_indices[entry_id] = index
                if pinned:
                    self._pinned_entry_ids.add(entry_id)

    def write_prefixed(
        self,
        prefix: str,
        body: str | Text,
        *,
        prefix_style: str = "",
        body_style: str = "",
        entry_id: str | None = None,
    ) -> None:
        """Write an entry whose wrapped lines align after its fixed prefix."""

        body_text = body if isinstance(body, Text) else Text(body, style=body_style)
        plain = Text.assemble(Text(prefix), body_text)
        self.write(
            plain,
            entry_id=entry_id,
            renderable=prefixed_renderable(prefix, body_text, prefix_style),
        )

    def upsert(
        self,
        entry_id: str | None,
        content: Text,
        *,
        renderable: Any | None = None,
    ) -> None:
        """Replace a keyed entry in place, or write it when it is not present."""

        if entry_id is None:
            self.write(content, renderable=renderable)
            return
        if not self.replace(entry_id, content, renderable=renderable):
            self.write(content, entry_id=entry_id, renderable=renderable)

    def replace(
        self,
        entry_id: str,
        content: Text,
        *,
        renderable: Any | None = None,
        final: bool = False,
    ) -> bool:
        """Replace one keyed transcript entry while preserving its position."""

        with self.lock:
            index = self._entry_indices.get(entry_id)
            if index is None:
                return False
            self.entries[index] = content if renderable is None else renderable
            self.plain_entries[index] = content.plain
            if final:
                self._entry_indices.pop(entry_id, None)
                self._pinned_entry_ids.discard(entry_id)
            self._rerender_locked()
            return True

    def remove(self, entry_id: str) -> bool:
        """Remove one keyed transient entry and repair following indices."""

        with self.lock:
            index = self._entry_indices.pop(entry_id, None)
            if index is None:
                return False
            self._pinned_entry_ids.discard(entry_id)
            self.entries.pop(index)
            self.plain_entries.pop(index)
            for key, current in tuple(self._entry_indices.items()):
                if current > index:
                    self._entry_indices[key] = current - 1
            self._rerender_locked()
            return True

    def rerender(self) -> None:
        """Reflow every transcript entry for the current terminal width."""

        with self.lock:
            self._rerender_locked()

    def _rerender_locked(self) -> None:
        """Rebuild visible entries while the lock is held."""

        log = self._log()
        log.clear()
        for entry in self.entries:
            log.write(entry)

    def clear(self) -> None:
        """Clear both the visible transcript and its plain-text mirror."""

        with self.lock:
            self._log().clear()
            self.plain_entries.clear()
            self.entries.clear()
            self._entry_indices.clear()
            self._pinned_entry_ids.clear()

    def history(self) -> str:
        """Return a thread-safe snapshot of the transcript's plain text."""

        with self.lock:
            return "\n".join(self.plain_entries)
