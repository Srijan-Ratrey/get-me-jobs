"""Skills the jobs that fit you ask for and your profile does not list.

The profile only names skills you have, so it cannot say what you are missing.
This counts a fixed vocabulary against the descriptions of the jobs you would
apply to, with the scorer's whole-word matching, so "what should I learn next"
is answered from the postings rather than guessed.
"""

from __future__ import annotations

from collections import Counter

from .scorer import _satisfied_by

# Pipe-separated alternatives count as one skill, named by the first. Ambiguous
# English words are spelled out: bare "r", "go", "excel" and "agents" match
# "R&D", "go live", "you will excel" and "agents of change".
# ponytail: fixed list; add a skill when postings you care about name one it lacks.
SKILLS = (
    "sql",
    "spark|pyspark",
    "airflow",
    "docker",
    "kubernetes|k8s",
    "aws|amazon web services",
    "gcp|google cloud",
    "azure",
    "mlflow",
    "kafka",
    "hadoop|hive",
    "databricks",
    "snowflake",
    "bigquery",
    "dbt",
    "tableau",
    "power bi|powerbi",
    "ms excel|microsoft excel|advanced excel",
    "statistics|statistical",
    "a/b testing|a/b test|ab testing|experimentation",
    "time series|forecasting",
    "reinforcement learning",
    "hugging face|huggingface",
    "llamaindex",
    "vllm",
    "onnx|tensorrt",
    "sagemaker",
    "vertex ai",
    "mlops",
    "generative ai|genai|gen ai",
    "ai agents|agentic|multi-agent",
    "etl",
    "data visualization|data visualisation",
    "r programming|rstudio|r language",
    "scala",
    "java",
    "c++",
    "golang",
    "javascript|typescript",
    "react",
    "git|github",
    "linux",
    "fastapi",
    "flask",
    "django",
    "rest api|restful",
    "ci/cd",
    "terraform",
    "postgresql|postgres",
    "mongodb",
    "redis",
    "elasticsearch",
    "jax",
)


def skill_gaps(
    descriptions: list[str], have: set[str], skills: tuple[str, ...] = SKILLS
) -> list[tuple[str, int]]:
    """(skill, jobs asking for it) for skills not in ``have``, most asked first."""
    have = {h.strip().lower() for h in have}
    wanted = [s for s in skills if not {a.strip() for a in s.split("|")} & have]
    counts: Counter[str] = Counter()
    for text in descriptions:
        for skill in wanted:
            if _satisfied_by(text, skill):
                counts[skill.split("|")[0]] += 1
    return counts.most_common()
