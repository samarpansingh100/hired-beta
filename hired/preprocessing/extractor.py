"""Resume information extractor module.

Exposes high-level extraction functions for converting plain text resumes
into structured :class:`ResumeInfo` objects.
"""

from .models import ResumeInfo
from .parser import extract_structured_info

# Backward and interface compatibility
extract_resume = extract_structured_info

__all__ = ["extract_resume", "extract_structured_info", "ResumeInfo"]
