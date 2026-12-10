# hired/matching/__init__.py
"""
Matching utilities for the H!red resume analyzer.

Exports:
    match_resume_to_job – main function to compare a resume with a job description.
    models – typed dataclasses for the result.
"""

from .matcher import match_resume_to_job
from . import models

__all__ = ["match_resume_to_job", "models"]
