# hired.preprocessing package
"""Pre‑processing utilities for extracting structured information from raw resume text.

Public API
-----------
- :func:`extract_structured_info` – Parse raw text and return a :class:`ResumeInfo` dataclass.
- :class:`ResumeInfo` and related data models are defined in ``models.py``.
"""

from .models import ContactInfo, EducationEntry, WorkEntry, ResumeInfo
from .parser import extract_structured_info

__all__ = [
    "ContactInfo",
    "EducationEntry",
    "WorkEntry",
    "ResumeInfo",
    "extract_structured_info",
]
