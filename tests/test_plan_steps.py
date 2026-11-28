import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLAN = ROOT / "PLAN.md"
STEP_HEADING = re.compile(r"^###\s+S\d+\b")
DAY_HEADING = re.compile(r"^##\s+Day\b")


def test_plan_md_exists() -> None:
    assert PLAN.is_file(), "PLAN.md must exist at repository root"


def test_every_step_has_acceptance_criteria() -> None:
    lines = PLAN.read_text(encoding="utf-8").splitlines()
    steps: list[tuple[str, list[str]]] = []
    current_heading: str | None = None
    current_body: list[str] = []

    for line in lines:
        if STEP_HEADING.match(line):
            if current_heading is not None:
                steps.append((current_heading, current_body))
            current_heading = line
            current_body = []
        elif DAY_HEADING.match(line):
            if current_heading is not None:
                steps.append((current_heading, current_body))
                current_heading = None
                current_body = []
        elif current_heading is not None:
            current_body.append(line)

    if current_heading is not None:
        steps.append((current_heading, current_body))

    assert steps, "PLAN.md must define at least one ### S<N> step"

    missing = [
        heading
        for heading, body in steps
        if not any(line.startswith("**Accept") for line in body)
    ]
    assert not missing, f"Steps missing **Accept acceptance criteria: {missing}"
