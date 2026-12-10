"""Explainable XYZ-style impact checks for resume bullets."""

import re


_RESULT = re.compile(
    r"\b(?:increased|improved|reduced|decreased|saved|grew|generated|delivered|"
    r"launched|completed|achieved|raised|lowered|accelerated|automated|optimized|"
    r"streamlined|built|created|designed|implemented|led|developed)\b",
    re.I,
)
_MEASURE = re.compile(
    r"(?:[$£₹]\s*\d+(?:[,.]\d+)*(?:\s?(?:k|m|b|thousand|million|billion))?"
    r"|(?<!\w)\d+(?:[,.]\d+)*\s*(?:%|percent|x\b|users?\b|clients?\b|customers?\b|"
    r"projects?\b|hours?\b|days?\b|weeks?\b|months?\b|years?\b|teams?\b|requests?\b|"
    r"records?\b|sales\b|revenue\b|tasks?\b|services?\b|apps?\b|bugs?\b|tests?\b|"
    r"students?\b|transactions?\b|deployments?\b|tickets?\b|downloads?\b|visits?\b)"
    r"|(?<!\w)\d+\s+(?:of|out of)\s+\d+(?!\w)|\bfrom\s+\d+\s+(?:to|[-–])\s+\d+)",
    re.I,
)
_METHOD = re.compile(r"\b(?:by|through|using|via|with|leveraging)\s+\w+", re.I)


def assess_resume(info, limit=12):
    """Return bounded result/measure/method evidence; never create resume facts."""
    candidates = []
    for entry in info.work_experience:
        source = "Experience" + (f" · {entry.title}" if entry.title else "")
        candidates.extend((source, text) for text in entry.description)
    candidates.extend(("Project", text) for text in info.projects)

    assessments = []
    for source, raw in candidates:
        text = re.sub(r"\s+", " ", str(raw)).strip()[:500]
        if len(text) < 12:
            continue
        result = bool(_RESULT.search(text))
        measure = bool(_MEASURE.search(text))
        method = bool(_METHOD.search(text))
        missing = [label for label, present in (("result", result), ("measure", measure), ("method", method)) if not present]
        assessments.append({
            "source": source[:100],
            "text": text,
            "result": result,
            "measure": measure,
            "method": method,
            "missing": missing,
        })
        if len(assessments) >= max(0, min(int(limit), 20)):
            break
    return assessments


def conclusion(assessments):
    """Summarize detected XYZ evidence without presenting a hiring score."""
    if not assessments:
        return "No experience or project statements were detected for an XYZ check."
    complete = sum(not item["missing"] for item in assessments)
    if complete == len(assessments):
        return f"All {len(assessments)} checked statement(s) contain a result, a measure, and a method."
    return (
        f"{complete} of {len(assessments)} checked statement(s) contain all three XYZ elements. "
        "For the others, add only truthful outcomes, measures, or methods that are missing."
    )
