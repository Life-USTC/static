"""Adapt Client Core's Blackboard guest HTML to Static's storage records."""

from __future__ import annotations

from dataclasses import dataclass, field

from ..models.blackboard import (
    CATEGORY_ANSWER,
    CATEGORY_HOMEWORK,
    CATEGORY_LAB,
    CATEGORY_OTHER,
    CATEGORY_REFERENCE,
    CATEGORY_REPORT,
    CATEGORY_SLIDES,
)
from ..school_core import decide_sync

_CATEGORY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (CATEGORY_ANSWER, ("answer", "solution", "答案", "参考答案", "key")),
    (
        CATEGORY_HOMEWORK,
        ("homework", "assignment", "exercise", "作业", "习题", "练习"),
    ),
    (CATEGORY_LAB, ("labwork", "lab", "experiment", "实验", "上机")),
    (CATEGORY_REPORT, ("report", "报告")),
    (CATEGORY_SLIDES, ("slide", "lecture", "ppt", "pptx", "课件", "讲义")),
    (CATEGORY_REFERENCE, ("reference", "material", "参考", "资料", "阅读")),
)


@dataclass(frozen=True)
class ContentArea:
    """A course-menu entry pointing at a content listing."""

    content_id: str
    title: str


@dataclass(frozen=True)
class ResourceLink:
    """A `/bbcswebdav/` entry point found on a content page."""

    url: str
    title: str


@dataclass(frozen=True)
class ContentItem:
    """One `li` of a Blackboard content listing."""

    item_id: str | None
    title: str
    kind: str
    description: str = ""
    folder_content_id: str | None = None
    resources: tuple[ResourceLink, ...] = field(default_factory=tuple)


def content_id_of(url: str) -> str | None:
    return decide_sync("blackboard.content_id", {"url": url})


def course_id_of(url: str) -> str | None:
    return decide_sync("blackboard.course_id", {"url": url})


def is_login_url(url: str) -> bool:
    return decide_sync("blackboard.is_login_url", {"url": url})


def is_login_document(html: str) -> bool:
    return decide_sync("blackboard.is_login_document", {"html": html})


def is_not_found_document(html: str) -> bool:
    return decide_sync("blackboard.is_not_found_document", {"html": html})


def parse_course_title(html: str) -> str | None:
    return decide_sync("blackboard.course_title", {"html": html})


def parse_page_title(html: str) -> str | None:
    return decide_sync("blackboard.page_title", {"html": html})


def parse_course_menu(html: str, *, course_id: str) -> list[ContentArea]:
    return [
        ContentArea(**area)
        for area in decide_sync(
            "blackboard.course_menu", {"html": html, "course_id": course_id}
        )
    ]


def parse_content_items(html: str, *, course_id: str) -> list[ContentItem]:
    items = decide_sync(
        "blackboard.content_items", {"html": html, "course_id": course_id}
    )
    return [
        ContentItem(
            **(
                item
                | {
                    "resources": tuple(
                        ResourceLink(**link) for link in item["resources"]
                    )
                }
            )
        )
        for item in items
    ]


def classify_page(*, status: int, final_url: str, html: str, item_count: int) -> str:
    return decide_sync(
        "blackboard.classify_page",
        {"status": status, "url": final_url, "html": html, "item_count": item_count},
    )


def classify_resource(*texts: str | None) -> str:
    """Categorise a resource from its item title, link text and filename."""

    haystack = " ".join(text.lower() for text in texts if text)
    for category, keywords in _CATEGORY_KEYWORDS:
        if any(keyword in haystack for keyword in keywords):
            return category
    return CATEGORY_OTHER


def filename_from_url(url: str) -> str | None:
    return decide_sync("blackboard.filename", {"url": url})
