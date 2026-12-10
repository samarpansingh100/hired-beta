# hired.preprocessing.models
"""Data models representing structured resume information.

All fields are optional or may be empty to reflect the conservative extraction policy.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import List, Optional


@dataclass
class ContactInfo:
    """Basic contact details extracted from a resume.

    Attributes
    ----------
    name: Optional[str]
        Full name of the candidate (may be ``None`` if not detected).
    email: Optional[str]
        Primary email address.
    phone: Optional[str]
        Phone number string in the original formatting.
    linkedin_url: Optional[str]
        URL to a LinkedIn profile or other portfolio site.
    """

    name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    linkedin_url: Optional[str] = None


@dataclass
class SkillSet:
    """Container for a list of normalized skill strings."""

    skills: List[str] = field(default_factory=list)


@dataclass
class EducationEntry:
    """A single education record.

    Any of the fields may be ``None`` if the parser cannot confidently extract them.
    """

    institution: Optional[str] = None
    degree: Optional[str] = None
    field_of_study: Optional[str] = None
    start_date: Optional[str] = None  # ISO‑format ``YYYY-MM`` or free‑form string
    end_date: Optional[str] = None


@dataclass
class WorkEntry:
    """A single work‑experience record.

    ``description`` is a list of bullet‑point strings when available.
    """

    employer: Optional[str] = None
    title: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    description: List[str] = field(default_factory=list)


@dataclass
class ResumeInfo:
    """Aggregated structured data extracted from a resume.

    Missing sections are represented by ``None`` or empty collections.
    """

    contact: ContactInfo = field(default_factory=ContactInfo)
    skills: SkillSet = field(default_factory=SkillSet)
    education: List[EducationEntry] = field(default_factory=list)
    work_experience: List[WorkEntry] = field(default_factory=list)
    projects: List[str] = field(default_factory=list)
    certifications: List[str] = field(default_factory=list)

    @property
    def experience(self) -> List[WorkEntry]:
        """Convenience alias for work_experience."""
        return self.work_experience

    def is_empty(self) -> bool:
        """Return ``True`` if no useful information could be extracted."""
        return not (
            self.contact.name
            or self.contact.email
            or self.skills.skills
            or self.education
            or self.work_experience
            or self.projects
            or self.certifications
        )
