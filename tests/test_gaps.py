from __future__ import annotations

from jobhunter.matching.gaps import skill_gaps


def test_counts_missing_skills_once_per_job_and_skips_ones_you_have():
    jobs = [
        "Python, SQL and AWS. Amazon Web Services experience is a plus.",
        "You will excel at R&D. Go live on Kubernetes (k8s).",
        "SQL and Docker.",
    ]
    skills = ("sql", "aws|amazon web services", "kubernetes|k8s", "ms excel", "golang", "docker")

    assert skill_gaps(jobs, {"Docker"}, skills) == [("sql", 2), ("aws", 1), ("kubernetes", 1)]
    # A must-have's alternatives arrive split, so any one of them counts as had.
    assert ("sql", 2) not in skill_gaps(jobs, {"sql", "python"}, skills)
