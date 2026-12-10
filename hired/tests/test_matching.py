import pytest

from hired.matching import match_resume_to_job
from hired.matching.models import MatchResult

# Helper to build a minimal resume text with given skill list and optional experience entries.
def build_resume_text(skills, experiences=None):
    # Build a simple resume string that the extractor can parse.
    # We'll place skills under a SKILLS heading and experience under EXPERIENCE.
    lines = [
        "John Doe",
        "john.doe@example.com",
        "+1 555-000-1111",
        "",
        "SKILLS",
        ", ".join(skills),
    ]
    if experiences:
        lines.append("\nEXPERIENCE")
        for exp in experiences:
            # exp is a tuple (employer, role, dates, description_list)
            employer, role, dates, descs = exp
            lines.append(f"{employer} - {role} ({dates})")
            for d in descs:
                lines.append(f"- {d}")
    return "\n".join(lines)


def test_strong_match():
    resume = build_resume_text(
        skills=["Python", "Machine Learning", "SQL", "Docker"],
        experiences=[
            ("Acme Corp", "Data Scientist", "Jan 2020 – Mar 2022", ["Built models", "Deployed pipelines"]),
            ("Beta Ltd", "ML Engineer", "Apr 2022 – Present", ["Optimized training"]),
        ],
    )
    job_desc = """
    Skills:
    Python, Machine Learning, SQL, Docker, AWS
    """
    result: MatchResult = match_resume_to_job(resume, job_desc)
    # Expect high score (close to 1.0). Skill overlap: 4/5 = 0.8, experience score = min(2/3,1)=0.66 => overall = 0.6*0.8+0.4*0.66=0.736 -> rounded 0.74
    assert 0.7 <= result.score <= 1.0
    assert set(result.matched_skills) == {"Python", "Machine Learning", "SQL", "Docker"}
    assert "AWS" in result.missing_skills
    assert any("experience" in s.lower() for s in result.strengths)
    assert any("missing" in r.lower() for r in result.recommendations)


def test_partial_match():
    resume = build_resume_text(
        skills=["Python", "SQL"],
        experiences=[
            ("Gamma Inc", "Developer", "2019 – 2020", ["Worked on backend"]),
        ],
    )
    job_desc = """
    Required Skills:
    Python, Machine Learning, Docker
    """
    result = match_resume_to_job(resume, job_desc)
    # Skill overlap: 1/3 = 0.33, exp score = 1/3 ≈ 0.33 -> overall ≈ 0.6*0.33+0.4*0.33 = 0.33
    assert 0.3 <= result.score <= 0.4
    assert result.matched_skills == ["Python"]
    assert set(result.missing_skills) == {"Machine Learning", "Docker"}
    assert any("experience" in s.lower() for s in result.strengths)
    assert any("missing" in r.lower() for r in result.recommendations)


def test_weak_match_no_skills_no_experience():
    resume = build_resume_text(skills=[])
    job_desc = """
    Skills:
    Java, C++, AWS
    """
    result = match_resume_to_job(resume, job_desc)
    assert result.score == 0.0
    assert result.matched_skills == []
    assert set(result.missing_skills) == {"Java", "C++", "AWS"}
    assert any("no required skills matched".lower() in s.lower() for s in result.strengths)
    assert any("no work experience".lower() in s.lower() for s in result.strengths)


def test_empty_resume_text():
    resume = ""  # empty string
    job_desc = "Skills: Python"
    result = match_resume_to_job(resume, job_desc)
    assert result.score == 0.0
    assert result.matched_skills == []
    assert result.missing_skills == ["Python"]
    # Should still contain a recommendation about missing email
    assert any("email" in r.lower() for r in result.recommendations)


def test_empty_job_description_raises():
    resume = build_resume_text(skills=["Python"])
    with pytest.raises(ValueError):
        match_resume_to_job(resume, "   \n")

def test_malformed_job_description_fallback():
    # No explicit "Skills" heading – matcher should fallback to whole text
    resume = build_resume_text(skills=["Python", "SQL"])
    job_desc = "We need Python and SQL expertise."
    result = match_resume_to_job(resume, job_desc)
    # Both skills should be matched, missing none
    assert set(result.matched_skills) == {"Python", "SQL"}
    assert result.missing_skills == []
    assert result.score > 0.5
