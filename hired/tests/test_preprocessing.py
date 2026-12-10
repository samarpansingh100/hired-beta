# hired.tests.test_preprocessing
"""Unit tests for the preprocessing module (structured extraction)."""

import pytest

from hired.preprocessing import extract_structured_info, ResumeInfo


def test_contact_extraction():
    raw_text = """
John Doe
john.doe@example.com
+1 (555) 123-4567
https://www.linkedin.com/in/johndoe
"""
    info = extract_structured_info(raw_text)
    assert isinstance(info, ResumeInfo)
    assert info.contact.name == "John Doe"
    assert info.contact.email == "john.doe@example.com"
    assert info.contact.phone == "+1 (555) 123-4567"
    assert "linkedin.com" in (info.contact.linkedin_url or "")


def test_skill_extraction_simple():
    raw_text = """
Skills:
Python, Machine Learning; Data Analysis
"""
    info = extract_structured_info(raw_text)
    expected = ["Python", "Machine Learning", "Data Analysis"]
    assert info.skills.skills == expected


def test_skill_extraction_with_acronyms_and_bullets():
    raw_text = """
SKILLS
• Python
• AWS
• SQL
• CI/CD
• Docker
"""
    info = extract_structured_info(raw_text)
    expected = ["Python", "AWS", "SQL", "CI/CD", "Docker"]
    assert info.skills.skills == expected


def test_work_experience_extraction():
    raw_text = """
Alice Smith
alice@example.com

EXPERIENCE
Acme Corp - Senior Software Engineer (Jan 2021 – Mar 2023)
- Designed RESTful microservices using Python and FastAPI
- Reduced latency by 35% through Redis caching
Globex Inc - Junior Developer (Jun 2019 – Dec 2020)
- Maintained PostgreSQL database and ETL pipelines
"""
    info = extract_structured_info(raw_text)
    assert len(info.work_experience) == 2

    job1 = info.work_experience[0]
    assert job1.employer == "Acme Corp"
    assert job1.title == "Senior Software Engineer"
    assert job1.start_date == "Jan 2021"
    assert job1.end_date == "Mar 2023"
    assert len(job1.description) == 2
    assert "FastAPI" in job1.description[0]
    assert "Redis" in job1.description[1]

    job2 = info.work_experience[1]
    assert job2.employer == "Globex Inc"
    assert job2.title == "Junior Developer"
    assert job2.start_date == "Jun 2019"
    assert job2.end_date == "Dec 2020"


def test_education_extraction():
    raw_text = """
Bob Taylor
bob@example.com

EDUCATION
MIT - B.S. in Computer Science (2016 – 2020)
Stanford University - Master of Science in Artificial Intelligence (2020 – 2022)
"""
    info = extract_structured_info(raw_text)
    assert len(info.education) == 2

    edu1 = info.education[0]
    assert edu1.institution == "MIT"
    assert edu1.degree == "B.S."
    assert edu1.field_of_study == "Computer Science"
    assert edu1.start_date == "2016"
    assert edu1.end_date == "2020"

    edu2 = info.education[1]
    assert edu2.institution == "Stanford University"
    assert "Master of Science" in (edu2.degree or "")
    assert "Artificial Intelligence" in (edu2.field_of_study or "")
    assert edu2.start_date == "2020"
    assert edu2.end_date == "2022"


def test_missing_sections():
    raw_text = """Just some unstructured notes:
Candidate is looking for opportunities in tech.
Available immediately."""
    info = extract_structured_info(raw_text)
    assert info.contact.email is None
    assert info.contact.phone is None
    assert not info.skills.skills
    assert info.education == []
    assert info.work_experience == []


def test_partial_sections_experience_only():
    raw_text = """EXPERIENCE
XYZ Corp - Software Engineer (2020 – 2022)
- Built backend APIs
"""
    info = extract_structured_info(raw_text)
    assert info.contact.email is None
    assert not info.skills.skills
    assert info.education == []
    assert len(info.work_experience) == 1
    assert info.work_experience[0].employer == "XYZ Corp"


def test_empty_input():
    info = extract_structured_info("")
    assert info.is_empty()
    assert info.contact.name is None
    assert info.contact.email is None
    assert info.skills.skills == []
    assert info.education == []
    assert info.work_experience == []


def test_invalid_type_raises():
    with pytest.raises(TypeError):
        extract_structured_info(None)  # type: ignore
