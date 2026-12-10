"""Resume‑to‑Job matching utilities.

The function :func:`match_resume_to_job` implements a deterministic, rule‑based
matching algorithm that works purely on extracted resume data and a plain‑text
job description. No external AI services are used.
"""

from __future__ import annotations

import re
from typing import List, Optional, Set

from hired.preprocessing.extractor import extract_resume
from hired.preprocessing.models import ResumeInfo
from .models import MatchResult


def _extract_job_skills(
    job_desc: str, candidate_skills: Optional[List[str]] = None
) -> List[str]:
    """Extract a flat list of required skills from a job description.

    The heuristic looks for a "Skills" section (case‑insensitive) and then
    splits the following lines/paragraph on commas, semicolons or new‑lines. If no
    explicit section is found, it falls back to checking candidate skills within the
    description or splitting the description. Returned skills preserve acronyms and
    casing while removing duplicates.
    """
    lines = job_desc.splitlines()
    skill_lines: List[str] = []
    capture = False

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue

        # Matches "Skills:", "SKILLS", "Required Skills:", "Technical Skills:", etc.
        m = re.match(
            r"^(?:(?:required|technical|core|key)\s+)?skills?[:]?\s*(.*)$",
            stripped,
            re.IGNORECASE,
        )
        if m:
            capture = True
            inline = m.group(1).strip()
            if inline:
                skill_lines.append(inline)
            continue

        # Stop capture when a new section heading appears
        if capture and (stripped.isupper() or stripped.rstrip(":").isupper()):
            break
        if capture:
            skill_lines.append(stripped)

    if not skill_lines:
        if candidate_skills:
            matched_candidate_skills: List[str] = []
            for cs in candidate_skills:
                if re.search(r"\b" + re.escape(cs) + r"\b", job_desc, re.IGNORECASE):
                    matched_candidate_skills.append(cs)
            if matched_candidate_skills:
                return matched_candidate_skills
        # Fallback – treat the whole description as a skill list
        skill_lines = [job_desc]

    joined = " ".join(skill_lines)
    tokens = re.split(r"[,;\n]+", joined)
    cleaned = []
    seen: Set[str] = set()

    for token in tokens:
        skill = token.strip().strip("•-* \t")
        if not skill:
            continue
        # Preserve acronyms like SQL, AWS, or mixed case like Machine Learning
        norm = (
            skill
            if (skill.isupper() or any(c.isupper() for c in skill))
            else skill.title()
        )
        if norm.lower() not in seen:
            seen.add(norm.lower())
            cleaned.append(norm)

    return cleaned


def _score_skills(resume_skills: List[str], job_skills: List[str]) -> float:
    """Return a skill overlap score between 0.0 and 1.0.

    ``score = |matched| / max(|job|, 1)`` – if the job lists no skills, the
    function returns 0.0 (the overall matcher will then rely on experience).
    """
    if not job_skills:
        return 0.0
    resume_set = {s.lower() for s in resume_skills}
    job_set = {s.lower() for s in job_skills}
    matched = resume_set.intersection(job_set)
    return len(matched) / len(job_set)


def _score_experience(resume: ResumeInfo) -> float:
    """Simple experience score.

    The score is capped at 1.0 and is based on the number of experience entries
    (more entries imply broader experience). ``score = min(len(entries) / 3, 1)``.
    """
    count = len(resume.experience)
    return min(count / 3.0, 1.0)


def match_resume_to_job(resume_text: str, job_description: str) -> MatchResult:
    """Compare a resume with a job description.

    Parameters
    ----------
    resume_text:
        Plain text of the candidate's resume (as returned by the ingestion
        module). Empty or whitespace‑only strings are allowed – the resulting
        ``MatchResult`` will have a score of 0.0 and empty collections.
    job_description:
        Full text of the job posting. Must contain at least one non‑empty
        character; otherwise a ``ValueError`` is raised.

    Returns
    -------
    MatchResult
        Deterministic, explainable match information.
    """
    if not job_description or not job_description.strip():
        raise ValueError("Job description must be a non‑empty string.")

    # Extract resume structure (the extractor is robust to empty strings)
    resume_info: ResumeInfo = extract_resume(resume_text)

    # Extract required skills from the job posting
    job_skills = _extract_job_skills(
        job_description, candidate_skills=resume_info.skills.skills
    )

    # Skill overlap
    matched = [
        s
        for s in resume_info.skills.skills
        if s.lower() in {j.lower() for j in job_skills}
    ]
    missing = [
        s
        for s in job_skills
        if s.lower() not in {r.lower() for r in resume_info.skills.skills}
    ]
    skill_score = _score_skills(resume_info.skills.skills, job_skills)

    # Experience contribution (simple heuristic)
    exp_score = _score_experience(resume_info)

    # Weighted overall score – skill match is primary (60%)
    overall_score = round(0.6 * skill_score + 0.4 * exp_score, 2)

    # Build human‑readable strengths and recommendations
    strengths: List[str] = []
    recommendations: List[str] = []

    if matched:
        strengths.append(
            f"Matched {len(matched)} required skill(s): {', '.join(matched)}."
        )
    else:
        strengths.append("No required skills matched.")

    if resume_info.experience:
        employers = {exp.employer for exp in resume_info.experience if exp.employer}
        strengths.append(f"Relevant experience at {', '.join(employers)}.")
    else:
        strengths.append("No work experience listed.")

    if missing:
        recommendations.append(
            f"Add or highlight the following missing skill(s): {', '.join(missing)}."
        )
    if not resume_info.contact.email:
        recommendations.append(
            "Include a contact email to ensure the recruiter can reach you."
        )

    return MatchResult(
        score=overall_score,
        matched_skills=matched,
        missing_skills=missing,
        strengths=strengths,
        recommendations=recommendations,
    )
