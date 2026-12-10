"""Conservative, resume-specific report generation."""


def build_report(info, roles):
    skills = info.skills.skills[:5]
    project_count = len(info.projects)
    experience_count = len(info.work_experience)
    if skills:
        lead = "Resume evidence includes " + ", ".join(skills) + "."
    else:
        lead = "Few skills were confidently identified; improve resume section clarity."
    if roles:
        role_text = "Potential roles: " + ", ".join(r["title"] for r in roles[:3]) + "."
    else:
        role_text = "No role match could be established from the detected evidence."
    evidence = f"Detected {project_count} project(s) and {experience_count} experience entry/entries."
    limit = "This is a resume fit estimate, not a hiring probability or guarantee."
    report = " ".join((lead, role_text, evidence, limit))
    return " ".join(report.split()[:149])
