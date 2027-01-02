"""Adapts the docling-serve document payload to the shape the builder expects.

docling-serve 1.30+ returns separate collections (texts, pictures, tables...)
with a body tree referencing items by `$ref`. These proxies expose that payload
through the attribute interface the normalization builder iterates over, so the
builder never learns about any provider's wire format.
"""

from __future__ import annotations

from typing import Any

from acessilia_toolbox.providers.table_formats import docling_table

# Collections holding renderable items, mapped to their default nesting level.
ITEM_COLLECTIONS = {
    "texts": 1,
    "pictures": 1,
    "tables": 1,
    "groups": 1,
    "key_value_items": 1,
    "form_items": 1,
}


class DoclingServeDocument:
    """Document facade over a docling-serve JSON payload."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload
        self._items: dict[bool, list[tuple[Any, int]]] = {}

    def _build_items(self, *, traverse_pictures: bool = True) -> list[tuple[Any, int]]:
        items: dict[str, tuple[dict[str, Any], str]] = {}
        fallback: list[tuple[str, dict[str, Any]]] = []
        picture_refs: set[str] = set()
        for collection in ITEM_COLLECTIONS:
            for index, item in enumerate(self._payload.get(collection) or []):
                ref = item.get("self_ref") or f"#/{collection}/{index}"
                items[ref] = (item, collection)
                if collection == "pictures":
                    picture_refs.add(ref)
                fallback.append((ref, item))

        rich_cell_roots = {
            ref
            for item, collection in items.values()
            if collection == "tables"
            for ref in _rich_table_cell_refs(item.get("table") or item.get("data") or item)
        }
        rich_cell_items = _referenced_item_subtree(rich_cell_roots, items)
        caption_parents = {
            caption_ref: picture_ref
            for picture_ref, (item, collection) in items.items()
            if collection == "pictures"
            for caption in item.get("captions") or []
            if (caption_ref := _reference_value(caption)) is not None
        }
        picture_content_parents: dict[str, str] = {}
        body_children = (self._payload.get("body") or {}).get("children") or []
        body_refs: set[str] = set()
        pending_body_refs = [
            ref
            for child in body_children
            if isinstance(child, dict)
            if (ref := _reference_value(child.get("$ref"))) is not None
        ]
        while pending_body_refs:
            ref = pending_body_refs.pop()
            if ref in body_refs:
                continue
            body_refs.add(ref)
            record = items.get(ref)
            if record is None:
                continue
            item, _collection = record
            pending_body_refs.extend(
                child_ref
                for child in item.get("children") or []
                if isinstance(child, dict)
                if (child_ref := _reference_value(child.get("$ref"))) is not None
            )

        picture_descendants: set[str] = set()
        if not traverse_pictures:

            def mark_descendants(ref: str, visited: set[str]) -> None:
                if ref in visited:
                    return
                visited.add(ref)
                record = items.get(ref)
                if record is None:
                    return
                item, _collection = record
                for child in item.get("children") or []:
                    child_ref = child.get("$ref", "")
                    if not child_ref:
                        continue
                    picture_descendants.add(child_ref)
                    mark_descendants(child_ref, visited)

            visited: set[str] = set()
            for ref in picture_refs:
                mark_descendants(ref, visited)

        seen: set[str] = set()
        ordered: list[tuple[Any, int]] = []

        def visit(ref: str, depth: int) -> None:
            if ref in seen or ref in rich_cell_items or ref not in items:
                return
            seen.add(ref)
            item, collection = items[ref]
            level = item.get("level", depth)
            if not isinstance(level, int):
                level = depth
            ordered.append(
                (
                    _ItemProxy(
                        item,
                        items,
                        collection,
                        ref,
                        caption_parents.get(ref),
                        picture_content_parents.get(ref),
                    ),
                    level,
                )
            )
            if collection == "pictures" and not traverse_pictures:
                visited_groups: set[str] = set()
                for child in item.get("children") or []:
                    child_ref = child.get("$ref", "")
                    visit_picture_child(child_ref, depth + 1, visited_groups, ref)
            else:
                for child in item.get("children") or []:
                    visit(child.get("$ref", ""), depth + 1)
            if collection == "pictures":
                for caption in item.get("captions") or []:
                    caption_ref = _reference_value(caption)
                    if caption_ref is not None and caption_ref not in body_refs:
                        visit(caption_ref, depth + 1)
            if collection == "pictures" and not traverse_pictures:
                return

        def visit_picture_child(
            ref: str, depth: int, visited_groups: set[str], picture_ref: str
        ) -> None:
            if ref in seen or ref in rich_cell_items:
                return
            record = items.get(ref)
            if record is None:
                return
            item, collection = record
            if ref in caption_parents or _is_caption(item):
                caption_parents.setdefault(ref, picture_ref)
                visit(ref, depth)
                return
            if collection == "groups":
                if ref in visited_groups:
                    return
                visited_groups.add(ref)
                for child in item.get("children") or []:
                    visit_picture_child(
                        child.get("$ref", ""), depth + 1, visited_groups, picture_ref
                    )
                return
            if collection == "texts" and not _is_structured_picture_text(item):
                return
            picture_content_parents.setdefault(ref, picture_ref)
            visit(ref, depth)

        for child in body_children:
            visit(child.get("$ref", ""), 1)
        for ref, _item in fallback:
            if ref in picture_descendants and ref not in seen:
                continue
            if ref in caption_parents and ref not in body_refs and ref not in seen:
                continue
            visit(ref, 1)
        return ordered

    def iterate_items(self, *, traverse_pictures: bool = True, **_: Any) -> Any:
        items = self._items.get(traverse_pictures)
        if items is None:
            items = self._build_items(traverse_pictures=traverse_pictures)
            self._items[traverse_pictures] = items
        return iter(items)

    def num_pages(self) -> int:
        pages = self._payload.get("pages", {})
        if isinstance(pages, dict | list):
            return len(pages)
        return 0

    @property
    def pages(self) -> dict[int, Any]:
        pages = self._payload.get("pages", {})
        if isinstance(pages, dict):
            return {int(key): _PageProxy(value) for key, value in pages.items()}
        if isinstance(pages, list):
            return {
                page.get("page_number", index): _PageProxy(page) for index, page in enumerate(pages)
            }
        return {}


class _ItemProxy:
    """Attribute access over a single docling item."""

    def __init__(
        self,
        data: dict[str, Any],
        items: dict[str, tuple[dict[str, Any], str]],
        source_collection: str,
        item_ref: str,
        caption_parent_ref: str | None = None,
        parent_override_ref: str | None = None,
    ) -> None:
        self._data = data
        self._items = items
        self._source_collection = source_collection
        self._item_ref = item_ref
        self._caption_parent_ref = caption_parent_ref
        self._parent_override_ref = parent_override_ref

    def __getattr__(self, name: str) -> Any:
        if name == "label":
            if self._caption_parent_ref is not None:
                return _LabelProxy("caption")
            return _LabelProxy(self._data.get("label", "unknown"))
        if name == "prov":
            return [_ProvProxy(entry) for entry in (self._data.get("prov") or [])]
        if name == "parent":
            if self._caption_parent_ref is not None:
                return _CrefProxy({"$ref": self._caption_parent_ref})
            if self._parent_override_ref is not None:
                return _CrefProxy({"$ref": self._parent_override_ref})
            parent = self._data.get("parent")
            return _CrefProxy(parent) if parent else None
        if name == "self_ref":
            return self._item_ref
        if name == "source_collection":
            return self._source_collection
        if name in ("level", "confidence", "score"):
            value = self._data.get(name)
            return None if isinstance(value, dict) else value
        if name in ("text", "orig", "name", "marker", "enumerated", "content_layer"):
            return self._data.get(name)
        if name == "table":
            data = self._data.get("table") or self._data.get("data")
            return docling_table(_resolve_rich_table_cells(data, self._items))
        if name in ("rows", "data", "cells"):
            return self._data.get(name)
        return None

    def model_dump(self, **_: Any) -> dict[str, Any]:
        return self._data


def _reference_value(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        ref = _CrefProxy(value).cref
        return ref if isinstance(ref, str) else None
    return None


def _is_caption(item: dict[str, Any]) -> bool:
    label = item.get("label")
    if isinstance(label, dict):
        label = label.get("value")
    return isinstance(label, str) and label.strip().lower() == "caption"


def _is_structured_picture_text(item: dict[str, Any]) -> bool:
    label = item.get("label")
    if isinstance(label, dict):
        label = label.get("value")
    return isinstance(label, str) and label.strip().lower() in {"code", "equation", "formula"}


def _rich_table_cell_refs(data: Any) -> set[str]:
    if not isinstance(data, dict):
        return set()
    cells = data.get("table_cells")
    if not isinstance(cells, list):
        grid = data.get("grid")
        cells = (
            [cell for row in grid if isinstance(row, list) for cell in row]
            if isinstance(grid, list)
            else []
        )
    return {
        ref
        for cell in cells
        if isinstance(cell, dict)
        if (ref := _reference_value(cell.get("ref"))) is not None
    }


def _referenced_item_subtree(
    roots: set[str], items: dict[str, tuple[dict[str, Any], str]]
) -> set[str]:
    refs: set[str] = set()
    pending = list(roots)
    while pending:
        ref = pending.pop()
        if ref in refs:
            continue
        record = items.get(ref)
        if record is None:
            continue
        item, collection = record
        if collection not in {"groups", "texts"}:
            continue
        refs.add(ref)
        pending.extend(
            child_ref
            for child in item.get("children") or []
            if isinstance(child, dict)
            if (child_ref := _reference_value(child.get("$ref"))) is not None
        )
    return refs


def _resolve_rich_table_cells(data: Any, items: dict[str, tuple[dict[str, Any], str]]) -> Any:
    if not isinstance(data, dict):
        return data
    cells = data.get("table_cells")
    if isinstance(cells, list):
        resolved = [_resolve_rich_table_cell(cell, items) for cell in cells]
        return {**data, "table_cells": resolved}
    grid = data.get("grid")
    if isinstance(grid, list):
        return {
            **data,
            "grid": [
                [_resolve_rich_table_cell(cell, items) for cell in row]
                if isinstance(row, list)
                else row
                for row in grid
            ],
        }
    return data


def _resolve_rich_table_cell(cell: Any, items: dict[str, tuple[dict[str, Any], str]]) -> Any:
    if not isinstance(cell, dict):
        return cell
    text = cell.get("text")
    if isinstance(text, str) and text.strip():
        return cell
    ref = _reference_value(cell.get("ref"))
    if ref is None:
        return cell
    resolved_text = _referenced_item_text(ref, items)
    return {**cell, "text": resolved_text} if resolved_text else cell


def _referenced_item_text(ref: str, items: dict[str, tuple[dict[str, Any], str]]) -> str | None:
    pending = [ref]
    seen: set[str] = set()
    text_parts: list[str] = []
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        record = items.get(current)
        if record is None:
            continue
        item, collection = record
        if collection not in {"groups", "texts"}:
            continue
        value = item.get("text")
        if not isinstance(value, str) or not value.strip():
            value = item.get("orig")
        if isinstance(value, str) and value.strip():
            text_parts.append(value.strip())
        children = [
            child_ref
            for child in item.get("children") or []
            if isinstance(child, dict)
            if (child_ref := _reference_value(child.get("$ref"))) is not None
        ]
        pending.extend(reversed(children))
    return " ".join(text_parts) or None


class _LabelProxy:
    def __init__(self, value: str) -> None:
        self.value = value


class _ProvProxy:
    def __init__(self, data: dict[str, Any]) -> None:
        page = data.get("page_no")
        self.page_no = page if page is not None else data.get("page_number", 1)
        bbox = data.get("bbox")
        self.bbox = _BboxProxy(bbox) if bbox else None
        charspan = data.get("charspan")
        if isinstance(charspan, list | tuple) and len(charspan) == 2:
            self.charspan: tuple[int, int] | None = (int(charspan[0]), int(charspan[1]))
        else:
            self.charspan = None


class _BboxProxy:
    def __init__(self, data: dict[str, Any]) -> None:
        # Coordinates are read with an explicit None check: a legitimate 0 edge
        # would be discarded by `or`.
        self.l = _first_present(data, "left", "l")
        self.t = _first_present(data, "top", "t")
        self.r = _first_present(data, "right", "r")
        self.b = _first_present(data, "bottom", "b")
        self.coord_origin = _LabelProxy(data.get("coord_origin", "TOPLEFT"))


class _CrefProxy:
    def __init__(self, data: dict[str, Any]) -> None:
        self.cref = data.get("$ref") or data.get("cref", "")


class _PageProxy:
    def __init__(self, data: dict[str, Any]) -> None:
        self.size = _SizeProxy(data.get("size") or data)


class _SizeProxy:
    def __init__(self, data: dict[str, Any]) -> None:
        self.width = data.get("width")
        self.height = data.get("height")


def _first_present(data: dict[str, Any], *names: str, default: float = 0) -> Any:
    for name in names:
        value = data.get(name)
        if value is not None:
            return value
    return default
