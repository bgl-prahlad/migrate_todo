"""Loss-aware mapping from raw Microsoft Graph JSON records to normalized models."""

from __future__ import annotations

import copy
import re
from html.parser import HTMLParser
from typing import Any

from migrate_todo.config import GOOGLE_TASKS_MAX_NOTES_CHARS, GOOGLE_TASKS_MAX_TITLE_CHARS
from migrate_todo.models.normalized import (
    NormalizedAttachmentMeta,
    NormalizedChecklistItem,
    NormalizedLinkedResource,
    NormalizedList,
    NormalizedRecurrence,
    NormalizedTask,
    RecurrenceClassification,
)
from migrate_todo.models.raw import sha256_bytes, sha256_json
from migrate_todo.transform.timezones import parse_ms_datetime

KNOWN_LIST_FIELDS = {
    "@odata.type",
    "@odata.etag",
    "id",
    "displayName",
    "isOwner",
    "isShared",
    "wellknownListName",
}

KNOWN_TASK_FIELDS = {
    "@odata.type",
    "@odata.etag",
    "id",
    "title",
    "body",
    "bodyLastModifiedDateTime",
    "categories",
    "completedDateTime",
    "createdDateTime",
    "dueDateTime",
    "hasAttachments",
    "importance",
    "isReminderOn",
    "lastModifiedDateTime",
    "recurrence",
    "reminderDateTime",
    "startDateTime",
    "status",
    "checklistItems",
    "linkedResources",
    "attachments",
}

KNOWN_CHECKLIST_FIELDS = {
    "@odata.type",
    "@odata.etag",
    "id",
    "displayName",
    "isChecked",
    "createdDateTime",
    "checkedDateTime",
}

KNOWN_LINKED_RESOURCE_FIELDS = {
    "@odata.type",
    "@odata.etag",
    "id",
    "externalId",
    "applicationName",
    "displayName",
    "webUrl",
}

KNOWN_ATTACHMENT_FIELDS = {
    "@odata.type",
    "@odata.etag",
    "id",
    "name",
    "contentType",
    "size",
    "lastModifiedDateTime",
}

KNOWN_RECURRENCE_ROOT_FIELDS = {"pattern", "range"}
KNOWN_PATTERN_FIELDS = {
    "type",
    "interval",
    "daysOfWeek",
    "dayOfMonth",
    "month",
    "index",
    "firstDayOfWeek",
}
KNOWN_RANGE_FIELDS = {
    "type",
    "startDate",
    "endDate",
    "numberOfOccurrences",
    "recurrenceTimeZone",
}

KNOWN_PATTERN_TYPES = {
    "daily",
    "weekly",
    "absoluteMonthly",
    "relativeMonthly",
    "absoluteYearly",
    "relativeYearly",
}
KNOWN_RANGE_TYPES = {"noEnd", "endDate", "numbered"}

_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_LOSSY_FORMAT_TAGS = {
    "b",
    "strong",
    "i",
    "em",
    "u",
    "s",
    "strike",
    "del",
    "table",
    "tr",
    "td",
    "th",
    "img",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "blockquote",
    "code",
    "pre",
}


class _HtmlToPlainParser(HTMLParser):
    """Minimal stdlib HTML-to-text converter that tracks formatting loss."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._ignore_depth = 0
        self._link_href_stack: list[str | None] = []
        self.loss_flags: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in {"script", "style"}:
            self._ignore_depth += 1
            self.loss_flags.add(f"dropped_html_{lower}")
            return
        if self._ignore_depth > 0:
            return
        if lower in _LOSSY_FORMAT_TAGS:
            self.loss_flags.add(f"html_formatting_{lower}")
        if lower in {"p", "div", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self._ensure_newline()
        elif lower == "br":
            self._parts.append("\n")
        elif lower == "li":
            self._ensure_newline()
            self._parts.append("- ")
            self.loss_flags.add("html_list_flattened")
        elif lower in {"td", "th"}:
            self._parts.append("\t")
        elif lower == "a":
            href = dict(attrs).get("href")
            self._link_href_stack.append(href)
            if href:
                self.loss_flags.add("html_link_flattened")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in {"script", "style"} and self._ignore_depth > 0:
            self._ignore_depth -= 1
            return
        if self._ignore_depth > 0:
            return
        if lower == "a" and self._link_href_stack:
            href = self._link_href_stack.pop()
            if href:
                self._parts.append(f" ({href})")
        elif lower in {"p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self._ensure_newline()

    def handle_data(self, data: str) -> None:
        if self._ignore_depth == 0:
            self._parts.append(data)

    def _ensure_newline(self) -> None:
        if self._parts and not self._parts[-1].endswith("\n"):
            self._parts.append("\n")

    def get_text(self) -> str:
        text = "".join(self._parts)
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        text = _MULTI_NEWLINE_RE.sub("\n\n", text)
        return text.strip()


def html_to_plain_text(html_content: str) -> tuple[str, list[str]]:
    """Convert HTML task body to readable plain text and return formatting loss flags."""
    parser = _HtmlToPlainParser()
    parser.feed(html_content)
    parser.close()
    return parser.get_text(), sorted(parser.loss_flags)


def _extract_unknown(raw: dict[str, Any], known: set[str]) -> dict[str, Any]:
    return {k: copy.deepcopy(v) for k, v in raw.items() if k not in known}


def parse_recurrence(raw: dict[str, Any] | None) -> NormalizedRecurrence | None:
    """Parse a Graph `patternedRecurrence` while preserving unknown fields verbatim.

    No pattern is ever classified as `native_verified` during Milestone B; Milestone C
    must probe Google Tasks live with synthetic tasks first.
    """
    if not raw or not isinstance(raw, dict):
        return None

    raw_pattern = raw.get("pattern")
    pattern: dict[str, Any] = raw_pattern if isinstance(raw_pattern, dict) else {}
    raw_range = raw.get("range")
    rec_range: dict[str, Any] = raw_range if isinstance(raw_range, dict) else {}

    unknown: dict[str, Any] = _extract_unknown(raw, KNOWN_RECURRENCE_ROOT_FIELDS)
    unknown_pattern = _extract_unknown(pattern, KNOWN_PATTERN_FIELDS)
    unknown_range = _extract_unknown(rec_range, KNOWN_RANGE_FIELDS)
    if unknown_pattern:
        unknown["pattern"] = unknown_pattern
    if unknown_range:
        unknown["range"] = unknown_range

    pattern_type = pattern.get("type") if isinstance(pattern.get("type"), str) else None
    range_type = rec_range.get("type") if isinstance(rec_range.get("type"), str) else None
    interval = pattern.get("interval") if isinstance(pattern.get("interval"), int) else None
    raw_days = pattern.get("daysOfWeek")
    days_of_week = (
        [d for d in raw_days if isinstance(d, str)] if isinstance(raw_days, list) else []
    )
    day_of_month = (
        pattern.get("dayOfMonth") if isinstance(pattern.get("dayOfMonth"), int) else None
    )
    month = pattern.get("month") if isinstance(pattern.get("month"), int) else None
    week_index = pattern.get("index") if isinstance(pattern.get("index"), str) else None
    first_day = (
        pattern.get("firstDayOfWeek") if isinstance(pattern.get("firstDayOfWeek"), str) else None
    )
    raw_start_date = rec_range.get("startDate")
    range_start = raw_start_date if isinstance(raw_start_date, str) else None
    raw_end_date = rec_range.get("endDate")
    range_end = raw_end_date if isinstance(raw_end_date, str) else None
    num_occurrences = (
        rec_range.get("numberOfOccurrences")
        if isinstance(rec_range.get("numberOfOccurrences"), int)
        else None
    )

    notes: list[str] = []
    classification: RecurrenceClassification = "unverified"
    if pattern_type not in KNOWN_PATTERN_TYPES:
        classification = "unsupported"
        notes.append(f"unknown_pattern_type:{pattern_type}")
    if range_type is not None and range_type not in KNOWN_RANGE_TYPES:
        classification = "unsupported"
        notes.append(f"unknown_range_type:{range_type}")
    if unknown:
        notes.append("contains_unknown_recurrence_fields")
    if isinstance(rec_range.get("recurrenceTimeZone"), str):
        notes.append(f"recurrence_time_zone:{rec_range['recurrenceTimeZone']}")

    return NormalizedRecurrence(
        raw=copy.deepcopy(raw),
        pattern_type=pattern_type,
        interval=interval,
        days_of_week=days_of_week,
        day_of_month=day_of_month,
        month=month,
        week_index=week_index,
        first_day_of_week=first_day,
        range_type=range_type,
        range_start_date=range_start,
        range_end_date=range_end,
        number_of_occurrences=num_occurrences,
        unknown_fields=unknown,
        classification=classification,
        notes=notes,
    )


def normalize_list(raw: dict[str, Any]) -> NormalizedList:
    """Normalize a raw Graph `todoTaskList` record."""
    return NormalizedList(
        source_list_id=str(raw.get("id", "")),
        display_name=str(raw.get("displayName", "")),
        is_owner=raw.get("isOwner") if isinstance(raw.get("isOwner"), bool) else None,
        is_shared=raw.get("isShared") if isinstance(raw.get("isShared"), bool) else None,
        wellknown_list_name=(
            raw.get("wellknownListName") if isinstance(raw.get("wellknownListName"), str) else None
        ),
        unknown_fields=_extract_unknown(raw, KNOWN_LIST_FIELDS),
    )


def normalize_checklist_item(raw: dict[str, Any]) -> NormalizedChecklistItem:
    """Normalize a raw Graph `checklistItem` record."""
    return NormalizedChecklistItem(
        source_id=str(raw.get("id", "")),
        display_name=str(raw.get("displayName", "")),
        is_checked=bool(raw.get("isChecked", False)),
        created_at_utc=(
            raw.get("createdDateTime") if isinstance(raw.get("createdDateTime"), str) else None
        ),
        checked_at_utc=(
            raw.get("checkedDateTime") if isinstance(raw.get("checkedDateTime"), str) else None
        ),
        unknown_fields=_extract_unknown(raw, KNOWN_CHECKLIST_FIELDS),
    )


def normalize_linked_resource(raw: dict[str, Any]) -> NormalizedLinkedResource:
    """Normalize a raw Graph `linkedResource` record."""
    return NormalizedLinkedResource(
        source_id=str(raw.get("id", "")),
        external_id=raw.get("externalId") if isinstance(raw.get("externalId"), str) else None,
        application_name=(
            raw.get("applicationName") if isinstance(raw.get("applicationName"), str) else None
        ),
        display_name=raw.get("displayName") if isinstance(raw.get("displayName"), str) else None,
        web_url=raw.get("webUrl") if isinstance(raw.get("webUrl"), str) else None,
        unknown_fields=_extract_unknown(raw, KNOWN_LINKED_RESOURCE_FIELDS),
    )


def normalize_attachment_meta(raw: dict[str, Any]) -> NormalizedAttachmentMeta:
    """Normalize raw Graph attachment metadata (without contentBytes)."""
    raw_size = raw.get("size")
    size_bytes = raw_size if isinstance(raw_size, int) and not isinstance(raw_size, bool) else None
    return NormalizedAttachmentMeta(
        source_id=str(raw.get("id", "")),
        name=raw.get("name") if isinstance(raw.get("name"), str) else None,
        content_type=raw.get("contentType") if isinstance(raw.get("contentType"), str) else None,
        size_bytes=size_bytes,
        last_modified_at_utc=(
            raw.get("lastModifiedDateTime")
            if isinstance(raw.get("lastModifiedDateTime"), str)
            else None
        ),
        odata_type=raw.get("@odata.type") if isinstance(raw.get("@odata.type"), str) else None,
        unknown_fields=_extract_unknown(raw, KNOWN_ATTACHMENT_FIELDS),
    )


def normalize_task(
    raw_task: dict[str, Any],
    list_id: str,
    checklist_items: list[dict[str, Any]] | None = None,
    linked_resources: list[dict[str, Any]] | None = None,
    attachments_meta: list[dict[str, Any]] | None = None,
) -> NormalizedTask:
    """Normalize a raw Graph `todoTask` and its child sub-resources."""
    raw_title = raw_task.get("title")
    title = raw_title if isinstance(raw_title, str) else ""
    raw_body_obj = raw_task.get("body")
    body_obj: dict[str, Any] = raw_body_obj if isinstance(raw_body_obj, dict) else {}
    raw_body_content = body_obj.get("content")
    body_raw = raw_body_content if isinstance(raw_body_content, str) else ""
    raw_content_type = body_obj.get("contentType")
    body_content_type = raw_content_type.lower() if isinstance(raw_content_type, str) else "text"

    loss_flags: list[str] = []
    if body_content_type == "html" and body_raw:
        body_plain, loss_flags = html_to_plain_text(body_raw)
    elif body_content_type == "text":
        body_plain = body_raw.replace("\r\n", "\n").replace("\r", "\n")
    else:
        body_plain = body_raw
        if body_raw:
            loss_flags.append(f"unknown_body_content_type:{body_content_type}")

    categories_raw = raw_task.get("categories")
    categories = (
        [c for c in categories_raw if isinstance(c, str)]
        if isinstance(categories_raw, list)
        else []
    )

    effective_checklist = checklist_items
    if effective_checklist is None and isinstance(raw_task.get("checklistItems"), list):
        effective_checklist = raw_task["checklistItems"]
    effective_links = linked_resources
    if effective_links is None and isinstance(raw_task.get("linkedResources"), list):
        effective_links = raw_task["linkedResources"]
    effective_attachments = attachments_meta
    if effective_attachments is None and isinstance(raw_task.get("attachments"), list):
        effective_attachments = raw_task["attachments"]

    return NormalizedTask(
        source_list_id=list_id,
        source_task_id=str(raw_task.get("id", "")),
        raw_sha256=sha256_json(raw_task),
        title=title,
        title_char_count=len(title),
        title_exceeds_google_limit=len(title) > GOOGLE_TASKS_MAX_TITLE_CHARS,
        body_raw=body_raw,
        body_content_type=body_content_type,
        body_plain=body_plain,
        body_char_count=len(body_plain),
        body_hash_sha256=sha256_bytes(body_plain.encode("utf-8")),
        body_loss_flags=loss_flags,
        body_exceeds_google_limit=len(body_plain) > GOOGLE_TASKS_MAX_NOTES_CHARS,
        status=str(raw_task.get("status", "notStarted")),
        importance=(
            raw_task.get("importance") if isinstance(raw_task.get("importance"), str) else None
        ),
        categories=categories,
        created_at_utc=(
            raw_task.get("createdDateTime")
            if isinstance(raw_task.get("createdDateTime"), str)
            else None
        ),
        last_modified_at_utc=(
            raw_task.get("lastModifiedDateTime")
            if isinstance(raw_task.get("lastModifiedDateTime"), str)
            else None
        ),
        body_last_modified_at_utc=(
            raw_task.get("bodyLastModifiedDateTime")
            if isinstance(raw_task.get("bodyLastModifiedDateTime"), str)
            else None
        ),
        completed_at=parse_ms_datetime(raw_task.get("completedDateTime")),
        start_dt=parse_ms_datetime(raw_task.get("startDateTime")),
        due_dt=parse_ms_datetime(raw_task.get("dueDateTime")),
        reminder_dt=parse_ms_datetime(raw_task.get("reminderDateTime")),
        is_reminder_on=bool(raw_task.get("isReminderOn", False)),
        has_attachments_flag=bool(raw_task.get("hasAttachments", False)),
        recurrence=parse_recurrence(raw_task.get("recurrence")),
        checklist_items=[normalize_checklist_item(item) for item in (effective_checklist or [])],
        linked_resources=[normalize_linked_resource(item) for item in (effective_links or [])],
        attachments_meta=[
            normalize_attachment_meta(item) for item in (effective_attachments or [])
        ],
        unknown_fields=_extract_unknown(raw_task, KNOWN_TASK_FIELDS),
    )
