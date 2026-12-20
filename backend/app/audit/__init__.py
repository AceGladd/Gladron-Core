"""Approval-gated diff audit, preview, and patch application subsystem."""

from __future__ import annotations

from app.audit.diff_applier import (
    CrossModelDiffReviewer,
    DiffPreview,
    DiffReviewClient,
    DiffReviewPolicy,
    DiffRiskAssessment,
    PatchApplyOutcome,
    ProviderMapReviewClient,
    ReviewCandidateModel,
    ReviewIssue,
    ReviewVerdict,
    RiskLevel,
    apply_approved_patch,
    assess_diff_risk,
    build_review_messages,
    preview_unified_diff,
    select_reviewer_model,
)

__all__ = [
    "CrossModelDiffReviewer",
    "DiffPreview",
    "DiffReviewClient",
    "DiffReviewPolicy",
    "DiffRiskAssessment",
    "PatchApplyOutcome",
    "ProviderMapReviewClient",
    "ReviewCandidateModel",
    "ReviewIssue",
    "ReviewVerdict",
    "RiskLevel",
    "apply_approved_patch",
    "assess_diff_risk",
    "build_review_messages",
    "preview_unified_diff",
    "select_reviewer_model",
]
