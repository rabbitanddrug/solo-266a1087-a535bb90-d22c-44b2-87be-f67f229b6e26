from __future__ import annotations

from pydantic import BaseModel, Field


class SubmitRequest(BaseModel):
    sha: str = Field(min_length=1, description="Commit SHA (or ref) from the developer's branch")


class ReportRequest(BaseModel):
    item_id: int
    candidate: str = Field(min_length=1, description="Candidate SHA that was tested")
    success: bool
    detail: str | None = None
