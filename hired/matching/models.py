from __future__ import annotations

from dataclasses import dataclass, field
from typing import List


@dataclass
class MatchResult:
    """Result of matching a resume against a job description.

    Attributes
    ----------
    score: float
        Overall similarity score in the range ``0.0`` – ``1.0``.
    matched_skills: List[str]
        Skills present in both the resume and the job description.
    missing_skills: List[str]
        Skills required by the job but not found on the resume.
    strengths: List[str]
        Human‑readable bullet points highlighting strong aspects (e.g. years of
        experience, senior roles, matched keywords).
    recommendations: List[str]
        Concise suggestions for improving the resume with respect to the job.
    """

    score: float = 0.0
    matched_skills: List[str] = field(default_factory=list)
    missing_skills: List[str] = field(default_factory=list)
    strengths: List[str] = field(default_factory=list)
    recommendations: List[str] = field(default_factory=list)

    def __repr__(self) -> str:
        return (
            f"MatchResult(score={self.score:.2f}, "
            f"matched_skills={self.matched_skills}, "
            f"missing_skills={self.missing_skills})"
        )
