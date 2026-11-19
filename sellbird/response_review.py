"""Structured, fail-closed independent review for generated inbox replies."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

GENERATION_PROMPT_VERSION = "rflow-response-generation-v4"
REVIEW_PROMPT_VERSION = "rflow-independent-review-v4"
REVIEW_CHECK_NAMES = (
    "factual_accuracy",
    "relevance",
    "language",
    "completeness",
    "security",
    "policy_compliance",
    "customer_intent",
)


class ReviewChecks(BaseModel):
    model_config = ConfigDict(extra="forbid")

    factual_accuracy: Literal["pass", "review", "fail"]
    relevance: Literal["pass", "review", "fail"]
    language: Literal["pass", "review", "fail"]
    completeness: Literal["pass", "review", "fail"]
    security: Literal["pass", "review", "fail"]
    policy_compliance: Literal["pass", "review", "fail"]
    customer_intent: Literal["pass", "review", "fail"]


class IndependentReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["PASS", "REVIEW", "REJECT"]
    confidence: float = Field(ge=0, le=1)
    checks: ReviewChecks
    issues: list[str] = Field(max_length=20)
    required_changes: list[str] = Field(max_length=20)
    reasoning_summary: str = Field(max_length=1000)
    approved_response: str = Field(max_length=5000)

    @model_validator(mode="after")
    def pass_requires_all_checks(self):
        if self.decision == "PASS":
            if any(getattr(self.checks, name) != "pass" for name in REVIEW_CHECK_NAMES):
                raise ValueError("PASS requires every review check to pass")
            if not self.approved_response.strip():
                raise ValueError("PASS requires an approved response")
            if self.issues or self.required_changes:
                raise ValueError("PASS cannot include issues or required changes")
        return self
