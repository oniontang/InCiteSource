from __future__ import annotations

from fastapi import APIRouter, Request

from app.api.dependencies import require_document
from app.curation.issues import (
    compute_doc_stats,
    doc_summaries as _doc_summaries,
    quality_groups as _quality_groups,
    note_counts_by_issue as _note_counts_by_issue,
)


router = APIRouter()


@router.get("/api/overview")
def api_overview(request: Request) -> dict:
    db_path = request.app.state.db_path
    documents = _doc_summaries(db_path, request.app.state.data_dir)
    ready = sum(1 for doc in documents if doc["status"] == "ready")
    failed = sum(1 for doc in documents if doc["status"] == "failed")
    pending = sum(
        1 for doc in documents if doc["status"] not in ("ready", "failed")
    )
    alerts = _quality_groups(db_path, request.app.state.data_dir)
    note_counts = _note_counts_by_issue(db_path)
    for alert in alerts:
        alert["noteCount"] = note_counts.get(alert["id"], 0)
    return {
        "stats": {
            "docs": len(documents),
            "ready": ready,
            "pending": pending,
            "failed": failed,
            "pages": sum(doc["pages"] for doc in documents),
            "contentPages": sum(doc["contentPages"] for doc in documents),
            "chunks": sum(doc["chunks"] for doc in documents),
            "errors": sum(doc["errors"] for doc in documents),
            "warnings": sum(doc["warnings"] for doc in documents),
            "issues": sum(alert["count"] for alert in alerts),
            "issueGroups": len(alerts),
            "tracedIssues": sum(1 for alert in alerts if alert["noteCount"]),
        },
        "alerts": alerts[:20],
    }


@router.get("/api/quality")
def api_quality(request: Request) -> dict:
    db_path = request.app.state.db_path
    documents = _doc_summaries(db_path, request.app.state.data_dir)
    groups = _quality_groups(db_path, request.app.state.data_dir)
    note_counts = _note_counts_by_issue(db_path)
    for group in groups:
        group["noteCount"] = note_counts.get(group["id"], 0)
    checks: dict[str, list[dict]] = {}
    labels = [
        "无直接切片",
        "叶子无切片",
        "未归属切片",
        "短切片",
        "未定位节点",
        "缺失页",
    ]
    for doc in documents:
        stats = compute_doc_stats(db_path, require_document(db_path, doc["id"]), request.app.state.data_dir)
        values = [
            stats["nodesWithoutDirect"],
            stats["leafNodesWithoutChunks"],
            stats["orphanChunks"],
            stats["shortChunks"],
            stats["unplacedNodes"],
            stats["missingPages"],
        ]
        checks[doc["id"]] = [
            {
                "label": label,
                "value": value,
                "tone": "" if value == 0 else ("danger" if label in ("缺失页", "叶子无切片") else "warn"),
            }
            for label, value in zip(labels, values)
        ]
    # One summary, so the quality page and the overview cannot drift
    # apart: `issues` counts every complaint (a doc with 13 missing
    # pages contributes 13), `groups` counts the complaint rows
    # themselves, and `tocWarnings` is the subset that came from TOC
    # structure validation (sibling overlap, duplicate numbers, …).
    # The page previously showed `sum(doc.warnings)` next to the group
    # totals, which are different things and never matched.
    by_kind: dict[str, int] = {}
    for group in groups:
        by_kind[group["kind"]] = by_kind.get(group["kind"], 0) + group["count"]
    summary = {
        "issues": sum(group["count"] for group in groups),
        "groups": len(groups),
        "byKind": by_kind,
        "tocWarnings": sum(doc["warnings"] for doc in documents),
        "tocErrors": sum(doc["errors"] for doc in documents),
        "traced": sum(1 for group in groups if group["noteCount"]),
    }
    return {"groups": groups, "checks": checks, "summary": summary}
