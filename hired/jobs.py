"""Small curated set of official employer career search pages."""

from urllib.parse import quote_plus

from hired.ml_engine import resume_profile

CAREER_SITES = {
    "Google": "https://www.google.com/about/careers/applications/jobs/results/?q=",
    "Microsoft": "https://jobs.careers.microsoft.com/global/en/search?q=",
    "Amazon": "https://www.amazon.jobs/en/search?base_query=",
    "IBM": "https://www.ibm.com/careers/search?search=",
    "Adobe": "https://careers.adobe.com/us/en/search-results?keywords=",
}


ROLE_PROFILES = {
    "Software Developer": "Entry-level software developer building applications, APIs, and backend or frontend systems. Useful experience includes programming, data structures, web development, testing, databases, Git, and software projects.",
    "Data Analyst": "Entry-level data analyst exploring, cleaning, querying, and visualizing data to answer business questions. Useful experience includes SQL, Python, spreadsheets, statistics, dashboards, pandas, and analytics projects.",
    "Machine Learning Engineer": "Entry-level machine learning engineer preparing data, training and evaluating machine learning models, and deploying AI systems. Useful experience includes Python, statistics, machine learning, deep learning, PyTorch, TensorFlow, and ML projects.",
    "Cloud / DevOps Engineer": "Entry-level cloud or DevOps engineer automating deployments and operating reliable infrastructure. Useful experience includes Linux, networking, scripting, AWS, Azure, Docker, Kubernetes, CI/CD, and cloud projects.",
    "Product / UX Designer": "Entry-level product or user-experience designer researching user needs and designing accessible digital interfaces. Useful experience includes user research, wireframes, prototyping, Figma, UI, UX, usability testing, and design projects.",
}


def suggest_roles(info, ranker=None):
    """Return explainable role suggestions and official search links."""
    skills = {s.lower() for s in info.skills.skills}
    projects = " ".join(info.projects).lower()
    experience = " ".join(
        " ".join(filter(None, (entry.title, entry.employer, *entry.description)))
        for entry in info.work_experience
    ).lower()
    evidence_text = projects + " " + experience
    profile = resume_profile(info)
    roles = []
    groups = {
        "Software Developer": {"python", "java", "c++", "javascript", "software", "api", "react", "typescript", "git"},
        "Data Analyst": {"sql", "excel", "data analysis", "tableau", "power bi", "statistics", "pandas"},
        "Machine Learning Engineer": {"machine learning", "pytorch", "tensorflow", "scikit-learn", "deep learning"},
        "Cloud / DevOps Engineer": {"aws", "azure", "docker", "kubernetes", "ci/cd", "linux"},
        "Product / UX Designer": {"figma", "ui", "ux", "design"},
    }
    if ranker is not None and profile.strip():
        role_names = list(ROLE_PROFILES)
        scores = ranker.similarities(profile, [ROLE_PROFILES[name] for name in role_names])
        ranked_names = sorted(zip(role_names, scores), key=lambda item: item[1], reverse=True)[:3]
        for role, score in ranked_names:
            terms = groups[role]
            evidence = sorted(term for term in terms if term in skills or term in evidence_text)
            roles.append({
                "title": role,
                "evidence": evidence,
                "semantic_score": round(float(score), 4),
                "companies": [
                    {"name": company, "url": url + quote_plus(role)}
                    for company, url in CAREER_SITES.items()
                ],
            })
        return roles
    for role, terms in groups.items():
        evidence = sorted(term for term in terms if term in skills or term in evidence_text)
        if evidence:
            roles.append({
                "title": role,
                "evidence": evidence,
                "companies": [
                    {"name": company, "url": url + quote_plus(role)}
                    for company, url in CAREER_SITES.items()
                ],
            })
    return roles
