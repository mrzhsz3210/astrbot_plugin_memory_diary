# -*- coding: utf-8 -*-
"""验签原文的按需证据检索；内存 FTS 失败时回退线性关键词搜索。"""

from __future__ import annotations

import re
import unicodedata
from contextlib import ExitStack

from .constants import ANNOTATION_SELF_PLACEHOLDER
from .log import logger
from .scope import readable_scopes

EVIDENCE_LABELS = {
    "user": "用户相关记录",
    "self": "AI 私人随笔",
    "mixed": "混合段落",
    "external": "外部素材",
    "unknown": "未分级（旧记录）",
}
EVIDENCE_TYPES = frozenset((*EVIDENCE_LABELS, "all"))
USER_EVIDENCE_TYPES = frozenset(("user", "mixed", "external", "unknown"))


def normalize_evidence_type(value) -> str:
    evidence_type = str(value or "user").strip().lower()
    return evidence_type if evidence_type in EVIDENCE_TYPES else "user"


def _normalized_with_map(text: str):
    chars = []
    indexes = []
    for index, char in enumerate(str(text or "")):
        normalized = unicodedata.normalize("NFKC", char).casefold()
        chars.append(normalized)
        indexes.extend([index] * len(normalized))
    return "".join(chars), indexes


def normalize_search_text(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text or "")).casefold()


def evidence_snippet(text: str, keywords: list[str], limit: int = 240) -> str:
    normalized, indexes = _normalized_with_map(text)
    positions = [normalized.find(keyword) for keyword in keywords if keyword]
    positions = [position for position in positions if position >= 0]
    if not positions:
        return str(text or "")[:limit]
    start_normalized = min(positions)
    start = indexes[start_normalized] if start_normalized < len(indexes) else 0
    half = max(20, limit // 3)
    left = max(0, start - half)
    right = min(len(text), left + limit)
    left = max(0, right - limit)
    return ("…" if left else "") + text[left:right].strip() + ("…" if right < len(text) else "")


def classify_search_segment(
    raw_text: str,
    *,
    mode: str = "",
    header: str = "",
    provenance: dict | None = None,
    source_status: str = "ok",
    evidence_type: str = "user",
) -> dict:
    raw_text = str(raw_text or "")
    requested = normalize_evidence_type(evidence_type)
    status = str(source_status or "missing")
    record = provenance if isinstance(provenance, dict) else {}
    spans = record.get("self") if status in ("ok", "partial") else []
    if not isinstance(spans, list):
        spans = []
    matched = [str(span) for span in spans if str(span or "") and str(span) in raw_text]
    display_text = raw_text
    for span in matched:
        display_text = display_text.replace(span, ANNOTATION_SELF_PLACEHOLDER)
    self_masked = display_text != raw_text

    if status in ("tampered", "no_key"):
        classified, status = "unknown", "tampered"
    elif status == "partial":
        classified = "unknown"
    elif mode == "life":
        classified = "self"
    elif spans and not matched:
        classified, status = "unknown", "partial"
    elif "外部" in str(header or "") or mode == "external":
        classified = "external"
    elif matched:
        classified = "mixed"
    elif mode == "legacy":
        classified, status = "unknown", "missing"
    elif status == "ok":
        classified = "user"
    else:
        classified, status = "unknown", "missing"

    search_text = (
        raw_text
        if requested in ("self", "all") and classified in ("self", "mixed")
        else display_text
    )
    explicit = record.get("explicit") if status in ("ok", "partial") else []
    has_explicit = isinstance(explicit, list) and any(
        str(note or "") and str(note) in raw_text for note in explicit
    )
    return {
        "raw_text": raw_text,
        "search_text": search_text,
        "display_text": display_text,
        "evidence_type": classified,
        "source_status": status,
        "has_explicit": has_explicit,
        "self_masked": self_masked,
    }


def _evidence_selected(classified: str, requested: str) -> bool:
    if requested == "all":
        return True
    if requested == "user":
        return classified in USER_EVIDENCE_TYPES
    if requested == "self":
        return classified in ("self", "mixed")
    return classified == requested


def _collect_search_documents(plugin, sender_id: str, **filters):
    """正文、签名和侧车来自同一份快照；旧格式迁移写回后重开新包。"""
    path = plugin._diary_path(sender_id)
    with ExitStack() as stack:
        try:
            archive = stack.enter_context(plugin._diary_zip(path)) if path.exists() else None
            migration = plugin._migrate_legacy(sender_id, archive=archive)
            if migration == "migrated":
                stack.close()
                archive = stack.enter_context(plugin._diary_zip(path))
        except Exception as exc:
            logger.warning(f"[memory_diary] 搜索读取日记包失败: {exc}")
            return [], True
        if archive is None:
            return [], migration == "tampered"
        documents, tampered = _documents_from_archive(plugin, sender_id, archive, **filters)
        return documents, tampered or migration == "tampered"


def _documents_from_archive(
    plugin,
    sender_id: str,
    archive,
    *,
    scope: str = "",
    day: str = "",
    mode: str = "",
    origin: str = "",
    has_annotations=None,
    has_images=None,
    evidence_type: str = "user",
):
    requested = normalize_evidence_type(evidence_type)
    allowed = set(readable_scopes(scope, plugin.config.get("group_share_map", ""))) if scope else None
    annotations, ann_status = plugin.load_annotations(sender_id, archive=archive)
    annotated_days = {
        str(item.get("entry") or "")[:8]
        for item in (annotations.get("annotations") or [])
        if isinstance(item, dict)
    } if ann_status in ("ok", "missing") else set()
    try:
        provenance, provenance_status = plugin.load_provenance(sender_id, archive=archive)
    except Exception:
        provenance, provenance_status = {"entries": {}}, "tampered"
    provenance_entries = provenance.get("entries") if provenance_status == "ok" else {}
    documents = []
    tampered_any = ann_status == "tampered" or provenance_status == "tampered"
    entries = sorted(
        {name for name in archive.namelist() if plugin.ENTRY_NAME_RE.match(name)},
        reverse=True,
    )
    for entry in entries:
        entry_day = plugin._entry_day(entry)
        if day and entry_day != str(day).replace("-", ""):
            continue
        content, tampered = plugin._load_entry(sender_id, entry, archive=archive)
        if tampered:
            tampered_any = True
            continue
        record = provenance_entries.get(str(entry).split("/")[-1], {})
        day_spans = record.get("self") or []
        segments = plugin._segments(content)
        segment_spans = [
            [span for span in day_spans if str(span or "") and span in segment["text"]]
            for segment in segments
        ]
        matched_spans = {span for spans in segment_spans for span in spans}
        unmatched_spans = [span for span in day_spans if span not in matched_spans]
        for segment_index, (segment, local_spans) in enumerate(zip(segments, segment_spans), 1):
            info = plugin._segment_info(segment["header"])
            if allowed is not None and info["scope"] not in allowed:
                continue
            segment_mode = info["mode"]
            header = segment["header"] or ""
            if "外部" in header:
                segment_mode = "external"
            elif not header:
                segment_mode = "legacy"
            local_record = dict(record)
            local_record["self"] = local_spans if matched_spans else day_spans
            source_status = provenance_status
            if unmatched_spans and (not matched_spans or local_spans):
                source_status = "partial"
            prepared = classify_search_segment(
                segment["text"], mode=segment_mode, header=header,
                provenance=local_record, source_status=source_status,
                evidence_type=requested,
            )
            if not _evidence_selected(prepared["evidence_type"], requested):
                continue
            if mode and segment_mode != mode:
                continue
            if origin and info["origin"] != origin and info["scope"] != origin:
                continue
            images = bool(re.search(r"!\[[^\]]*\]\(images/[^)]+\)", segment["text"]))
            annotated = entry_day in annotated_days
            if has_annotations is not None and annotated != bool(has_annotations):
                continue
            if has_images is not None and images != bool(has_images):
                continue
            source = "私聊" if info["origin"] == "private" else info["scope"]
            external = re.search(r"外部·([^）]+)", header)
            if external:
                source = external.group(1)
            private_text = (
                prepared["raw_text"]
                if prepared["evidence_type"] in ("self", "mixed")
                else prepared["display_text"]
            )
            documents.append({
                "segment_id": f"{entry}#{segment_index}",
                "entry": entry,
                "day": entry_day,
                "segment_header": header,
                "scope": info["scope"],
                "origin": info["origin"],
                "mode": segment_mode,
                "source": source,
                "text": prepared["display_text"],
                "private_text": private_text,
                "display_text": prepared["display_text"],
                "evidence_type": prepared["evidence_type"],
                "has_explicit": prepared["has_explicit"],
                "self_masked": prepared["self_masked"],
                "has_annotations": annotated,
                "has_images": images,
                "source_status": prepared["source_status"],
            })
    return documents, tampered_any


def _linear_documents(documents: list[dict], keywords: list[str], evidence_type: str):
    from .search_index import document_matches

    private = evidence_type in ("self", "all")
    return [
        doc for doc in documents
        if document_matches(doc, keywords, private=private)
    ]


def _result_document(doc: dict, keywords: list[str]) -> dict:
    snippet_keywords = keywords
    if doc["self_masked"]:
        display_normalized = normalize_search_text(doc["display_text"])
        if any(keyword not in display_normalized for keyword in keywords):
            snippet_keywords = [normalize_search_text(ANNOTATION_SELF_PLACEHOLDER)]
    return {
        "entry": doc["entry"],
        "segment_id": doc["segment_id"],
        "day": doc["day"],
        "segment_header": doc["segment_header"],
        "scope": doc["scope"],
        "mode": doc["mode"],
        "source": doc["source"],
        "snippet": evidence_snippet(doc["display_text"], snippet_keywords),
        "has_annotations": doc["has_annotations"],
        "has_images": doc["has_images"],
        "evidence_type": doc["evidence_type"],
        "evidence_label": EVIDENCE_LABELS[doc["evidence_type"]],
        "has_explicit": doc["has_explicit"],
        "self_masked": doc["self_masked"],
        "source_status": doc["source_status"],
    }


def search_diaries(plugin, sender_id: str, query: str = "", **filters):
    """返回一条查询的证据结果。"""
    return search_diary_queries(plugin, sender_id, [query], **filters)[0]


def search_diary_queries(
    plugin,
    sender_id: str,
    queries: list[str],
    *,
    scope: str = "",
    day: str = "",
    mode: str = "",
    origin: str = "",
    has_annotations=None,
    has_images=None,
    offset: int = 0,
    limit: int = 20,
    evidence_type: str = "user",
):
    """在同一份验签原文上分别检索原查询及其扩展词组。"""
    allowed = plugin._is_allowed(sender_id)
    if not allowed:
        plugin._invalidate_search_index(sender_id)
    if not allowed or not bool(plugin.config.get("local_search_enabled", True)):
        return [
            {"results": [], "total": 0, "tampered": False, "disabled": True}
            for _ in queries
        ]
    requested = normalize_evidence_type(evidence_type)
    documents, tampered_any = _collect_search_documents(
        plugin, sender_id, scope=scope, day=day, mode=mode, origin=origin,
        has_annotations=has_annotations, has_images=has_images,
        evidence_type=requested,
    )
    start = max(0, int(offset or 0))
    size = min(100, max(1, int(limit or 20)))
    responses = []
    for query in queries:
        ranked, keywords = _rank_search_query(plugin, sender_id, documents, query, requested)
        responses.append({
            "results": [_result_document(doc, keywords) for doc in ranked[start:start + size]],
            "total": len(ranked),
            "tampered": tampered_any,
            "disabled": False,
        })
    return responses


def _rank_search_query(plugin, sender_id, documents, query, requested):
    keywords = [normalize_search_text(part) for part in str(query or "").split() if part]
    ranked = documents
    if keywords:
        try:
            ranked = plugin._search_index.search(
                sender_id, documents, query, evidence_type=requested
            )
        except Exception as exc:
            plugin._search_index.invalidate(sender_id)
            plugin._search_index.note_fallback()
            logger.warning(f"[memory_diary] 内存检索索引不可用，已回退线性搜索: {exc}")
            ranked = _linear_documents(documents, keywords, requested)
    return ranked, keywords


def search_diaries_multi(
    plugin,
    sender_id: str,
    terms: list[str],
    *,
    scope: str = "",
    limit: int = 3,
    evidence_type: str = "all",
    max_terms: int = 16,
    deadline: float | None = None,
):
    """在一份文档快照上执行多词 OR 检索，并按快照 IDF 合并候选。"""
    import math
    import time
    from .search_index import document_matches, searchable_document_text

    if not plugin._is_allowed(sender_id):
        plugin._invalidate_search_index(sender_id)
        return {"results": [], "total": 0, "tampered": False, "disabled": True}
    if not bool(plugin.config.get("local_search_enabled", True)):
        return {"results": [], "total": 0, "tampered": False, "disabled": True}
    requested = normalize_evidence_type(evidence_type)
    documents, tampered_any = _collect_search_documents(
        plugin, sender_id, scope=scope, evidence_type=requested,
    )
    candidates = list(dict.fromkeys(
        normalize_search_text(term) for term in terms if str(term or "").strip()
    ))
    if not candidates:
        size = min(100, max(1, int(limit or 3)))
        results = [_result_document(doc, []) for doc in documents[:size]]
        return {
            "results": results,
            "total": len(documents),
            "tampered": tampered_any,
            "disabled": False,
        }

    private = requested in ("self", "all")
    searchable = [
        normalize_search_text(searchable_document_text(doc, private=private))
        for doc in documents
    ]
    frequencies = {
        term: sum(term in text for text in searchable)
        for term in candidates
    }
    ordered = sorted(
        (
            (df, index, term)
            for index, (term, df) in enumerate(frequencies.items())
            if 0 < df <= max(1, int(len(documents) * 0.6))
        ),
        key=lambda item: (item[0], item[1]),
    )
    selected = [term for _, _, term in ordered[:max(1, int(max_terms or 16))]]
    merged = {}
    document_count = len(documents)
    for term in selected:
        if deadline is not None and time.monotonic() >= deadline:
            break
        df = frequencies[term]
        idf = math.log1p((document_count - df + 0.5) / (df + 0.5))
        try:
            ranked = plugin._search_index.search(
                sender_id, documents, term, evidence_type=requested,
            )
        except Exception as exc:
            plugin._search_index.invalidate(sender_id)
            plugin._search_index.note_fallback()
            logger.warning(f"[memory_diary] 内存检索索引不可用，已回退线性搜索: {exc}")
            ranked = _linear_documents(documents, [term], requested)
        for rank, doc in enumerate(ranked[:max(1, int(limit or 3))]):
            key = (str(doc.get("day") or ""), str(doc.get("entry") or ""))
            score, kept = merged.get(key, (0.0, None))
            merged[key] = (score + idf / (rank + 1), kept or (doc, term))
    ranked_results = sorted(
        merged.values(),
        key=lambda pair: (-pair[0], str(pair[1][0].get("day") or "")),
    )
    size = min(100, max(1, int(limit or 3)))
    results = [
        _result_document(doc, [term])
        for _, (doc, term) in ranked_results[:size]
    ]
    return {
        "results": results,
        "total": len(merged),
        "tampered": tampered_any,
        "disabled": False,
    }
