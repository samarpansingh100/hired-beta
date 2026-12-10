# hired.preprocessing.parser
"""Rule-based parser that extracts structured information from raw resume text.

The implementation avoids external AI services and relies on regex and heuristics.
Extraction is conservative: fields that cannot be confidently identified are left
empty or None rather than inventing data.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

from .models import ContactInfo, EducationEntry, ResumeInfo, SkillSet, WorkEntry
from hired.utils.logger import get_logger

_logger = get_logger(__name__)

# Contact regular expressions
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?:\+?\d{1,3}[\s-]?)?(?:\(?\d{2,4}\)?[\s.-]?)?\d{3,4}[\s.-]?\d{3,4}")
_URL_RE = re.compile(r"https?://[^\s,;]+", re.IGNORECASE)

# Section header regexes
_SECTION_PATTERNS = {
    "skills": re.compile(
        r"^(?:(?:technical|core|key|required)\s+)?skills(?:\s+and\s+expertise)?\s*:?(?:\s+(.*))?$",
        re.IGNORECASE,
    ),
    "experience": re.compile(
        r"^(?:(?:work|professional|relevant)\s+)?experience\s*:?(?:\s+(.*))?$", re.IGNORECASE
    ),
    "education": re.compile(
        r"^(?:academic\s+)?education(?:\s+background)?\s*:?(?:\s+(.*))?$", re.IGNORECASE
    ),
    "projects": re.compile(
        r"^(?:academic\s+|personal\s+)?projects\s*:?(?:\s+(.*))?$", re.IGNORECASE
    ),
    "certifications": re.compile(r"^(?:licenses?\s+and\s+)?certifications?\s*:?(?:\s+(.*))?$", re.IGNORECASE),
}


def _split_into_sections(text: str) -> Tuple[List[str], Dict[str, List[str]]]:
    """Segment resume lines into header lines and mapped section lines."""
    lines = [line.strip() for line in text.splitlines()]
    header_lines: List[str] = []
    sections: Dict[str, List[str]] = {}
    current_section: Optional[str] = None

    for line in lines:
        if not line:
            continue

        matched_section = None
        inline_content = None
        for sec_name, pattern in _SECTION_PATTERNS.items():
            m = pattern.match(line)
            if m:
                matched_section = sec_name
                if m.groups() and m.group(1):
                    inline_content = m.group(1).strip()
                break

        if matched_section:
            current_section = matched_section
            if current_section not in sections:
                sections[current_section] = []
            if inline_content:
                sections[current_section].append(inline_content)
        elif current_section is None:
            header_lines.append(line)
        else:
            sections[current_section].append(line)

    return header_lines, sections


def _extract_contact(text: str, header_lines: List[str]) -> ContactInfo:
    """Extract contact information (name, email, phone, linkedin/portfolio URL)."""
    email_match = _EMAIL_RE.search(text)
    email = email_match.group(0) if email_match else None

    phone_match = _PHONE_RE.search(text)
    phone = phone_match.group(0) if phone_match else None

    urls = _URL_RE.findall(text)
    linkedin = next((u for u in urls if "linkedin.com" in u.lower()), None)
    if not linkedin and urls:
        linkedin = urls[0]

    # Name heuristic: first header line that is not email/phone/url/section title
    name = None
    name_candidates = []
    for line in header_lines:
        if len(line.split()) > 5 or not re.search(r"[A-Za-z]", line):
            continue
        if email and email in line:
            continue
        if phone and phone in line:
            continue
        if any(u in line for u in urls):
            continue
        # Avoid lines that look like generic keywords or summaries
        if any(w in line.lower() for w in ["resume", "curriculum vitae", "profile", "summary"]):
            continue
        if len(line) <= 60 and not re.search(r"\d{3,}", line):
            name_candidates.append(line)
    if name_candidates:
        # Resume headers usually begin with a short name, followed by a title/tagline.
        candidate = name_candidates[0]
        if len(candidate.split()) <= 4 and not re.search(r"\b(engineer|developer|analyst|student|manager|designer)\b", candidate, re.I):
            name = candidate

    return ContactInfo(name=name, email=email, phone=phone, linkedin_url=linkedin)


def _extract_skills(skill_lines: List[str]) -> SkillSet:
    """Normalize and deduplicate skills from extracted section lines."""
    if not skill_lines:
        return SkillSet()

    joined = " ".join(skill_lines)
    raw_tokens = re.split(r"[,;\n|•*]+", joined)
    unique_skills: List[str] = []
    seen = set()

    for token in raw_tokens:
        clean = token.strip().strip("•-* \t")
        if not clean:
            continue
        # Keep acronyms or already capitalised/mixed-case skills; otherwise title-case
        norm = clean if (clean.isupper() or any(c.isupper() for c in clean)) else clean.title()
        if norm.lower() not in seen:
            seen.add(norm.lower())
            unique_skills.append(norm)

    return SkillSet(skills=unique_skills)


def _extract_work_experience(exp_lines: List[str]) -> List[WorkEntry]:
    """Parse work experience entries (employer, role, dates, bullet points)."""
    entries: List[WorkEntry] = []
    current_entry: Optional[WorkEntry] = None

    for line in exp_lines:
        # Check for bullet points
        is_bullet = line.startswith(("-", "*", "•"))
        if is_bullet and current_entry is not None:
            bullet_text = line.lstrip("-*• ").strip()
            if bullet_text:
                current_entry.description.append(bullet_text)
            continue

        # Look for dates in parentheses, e.g. "(Jan 2020 – Mar 2022)" or "(2019 – 2020)"
        date_match = re.search(r"\(([^)]*(?:19\d\d|20\d\d|present)[^)]*)\)", line, re.IGNORECASE)
        date_str = None
        prefix = line
        if date_match:
            date_str = date_match.group(1).strip()
            prefix = line[: date_match.start()].strip() + line[date_match.end() :].strip()

        # Split prefix into employer and role
        parts = re.split(r"\s*(?:–|—|\||\bat\b)\s*|\s+-\s+", prefix)
        parts = [p.strip() for p in parts if p.strip()]

        if parts:
            if " at " in line.lower() and len(parts) >= 2:
                title = parts[0]
                employer = parts[1]
            elif len(parts) >= 2:
                employer = parts[0]
                title = parts[1]
            else:
                employer = parts[0]
                title = None

            start_date, end_date = None, None
            if date_str:
                d_parts = re.split(r"\s*(?:–|—|-|\bto\b)\s*", date_str)
                start_date = d_parts[0].strip()
                if len(d_parts) > 1:
                    end_date = d_parts[1].strip()

            current_entry = WorkEntry(
                employer=employer,
                title=title,
                start_date=start_date,
                end_date=end_date,
                description=[],
            )
            entries.append(current_entry)
        elif current_entry is not None and not is_bullet:
            current_entry.description.append(line)

    return entries


def _extract_education(edu_lines: List[str]) -> List[EducationEntry]:
    """Parse education entries (institution, degree, field of study, dates)."""
    entries: List[EducationEntry] = []

    for line in edu_lines:
        if not line or line.startswith(("-", "*", "•")):
            continue

        date_match = re.search(r"\(([^)]*(?:19\d\d|20\d\d|present)[^)]*)\)", line, re.IGNORECASE)
        date_str = None
        prefix = line
        if date_match:
            date_str = date_match.group(1).strip()
            prefix = line[: date_match.start()].strip() + line[date_match.end() :].strip()

        start_date, end_date = None, None
        if date_str:
            d_parts = re.split(r"\s*(?:–|—|-|\bto\b)\s*", date_str)
            start_date = d_parts[0].strip()
            if len(d_parts) > 1:
                end_date = d_parts[1].strip()

        parts = re.split(r"\s*(?:–|—|\||,)\s*|\s+-\s+", prefix)
        parts = [p.strip() for p in parts if p.strip()]

        if parts:
            institution = parts[0]
            degree = None
            field_of_study = None

            if len(parts) > 1:
                degree_part = parts[1]
                if " in " in degree_part.lower():
                    d_split = re.split(r"\s+\bin\b\s+", degree_part, flags=re.IGNORECASE)
                    degree = d_split[0].strip()
                    field_of_study = d_split[1].strip() if len(d_split) > 1 else None
                else:
                    degree = degree_part
                    if len(parts) > 2:
                        field_of_study = parts[2]

            entries.append(
                EducationEntry(
                    institution=institution,
                    degree=degree,
                    field_of_study=field_of_study,
                    start_date=start_date,
                    end_date=end_date,
                )
            )

    return entries


def extract_structured_info(text: str) -> ResumeInfo:
    """High-level entry point to extract structured data from resume text.

    Parameters
    ----------
    text: str
        Raw resume plain text (e.g. returned from ingestion parser).

    Returns
    -------
    ResumeInfo
        Structured resume data model.
    """
    if not isinstance(text, str):
        raise TypeError("text must be a string")

    if len(text) > 2_000_000:
        raise ValueError("text exceeds the 2 MB extraction limit")

    header_lines, sections = _split_into_sections(text)
    contact = _extract_contact(text, header_lines)
    skills = _extract_skills(sections.get("skills", []))
    work = _extract_work_experience(sections.get("experience", []))
    education = _extract_education(sections.get("education", []))
    projects = [
        line.lstrip("-*• ").strip()
        for line in sections.get("projects", [])
        if line.strip()
    ]
    certifications = [
        line.lstrip("-*• ").strip()
        for line in sections.get("certifications", [])
        if line.strip()
    ]

    resume_info = ResumeInfo(
        contact=contact,
        skills=skills,
        education=education,
        work_experience=work,
        projects=projects,
        certifications=certifications,
    )
    return resume_info
