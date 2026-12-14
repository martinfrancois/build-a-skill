#!/usr/bin/env python3
"""Grade one local_screen.sh run against the scenario's criteria.json.

Writes assessment.json next to solver.json, shaped like one Tessl solution, and
prints the score with every item that lost points. Used by scripts/local_screen.sh;
can be rerun on its own to re-grade a run with another judge model:

    local_screen_judge.py <scenario-dir> <run-dir> [judge-model] [variant-label]

Omit the model or pass an empty string to select it from the environment or the default.
`--hosted-judges REPORT` prints the judges a saved Tessl run used, comma-separated.

The DeepSeek key named by DEEPSEEK_API_KEY_FILE (default ~/deepseek-api-key) is
replaced with [redacted] in everything sent to the judge. The judge sees the files the
agent wrote, as Tessl's judge does; set LOCAL_SCREEN_JUDGE_MESSAGE=1 to add the final
message.
"""
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

# Bump this when changing the grading instructions or scoring rules.
SCORER_VERSION = "3"
# Earlier versions floored the exact quotient. Their records keep that percentage in summaries.
TESSL_PERCENT_SINCE = 3

# Observed in Tessl assessments. A saved run takes precedence over this default.
DEFAULT_JUDGE = "claude-sonnet-5-5"
MAX_FILE_BYTES = 60000
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9.:_/@+-]*(?:\[1m\])?")


def entries_by_solution(run_metadata):
    # Each metadata entry names its solution in a run ID like .../solve/<solution>/...
    entries = defaultdict(list)
    for entry in run_metadata:
        solution = re.search(r"/solve/([^/]+)/", entry["runId"])
        if solution:
            entries[solution[1]].append(entry)
    return entries


def recorded_judges(entries):
    # Tessl reports name the judge only in each solution's "score" task, as recipe-runner-<model>.
    return {task["model"].removeprefix("recipe-runner-") for entry in entries for task in entry["metrics"]["tasks"]
            if task.get("name") == "score" and task.get("model")}


def scored(row):
    return bool(row.get("assessmentResults")) or row.get("score") is not None


def scored_judges(solution, entries):
    """Yield the judges recorded for each scored row of one solution group."""
    # A group's id is also one run's solution ID: the group row and that run are one solution,
    # so they share their evidence. A group-level scorerModel covers every run.
    shared = {(solution.get("assessmentMetadata") or {}).get("scorerModel")} - {None}
    runs = list(enumerate(solution.get("runs") or []))
    # Rows without an ID get a number, which no solution ID string can equal.
    rows = [(solution.get("id") or -1, solution)] + [(run.get("solutionId") or index, run) for index, run in runs]
    evidence = defaultdict(set)
    for key, run in rows[1:]:
        metadata = run.get("assessmentMetadata") or {}
        evidence[key] |= {run.get("scorerModel"), metadata.get("scorerModel")} - {None}
    # Only scored rows count: the judge of an unscored run graded nothing in the report. Its
    # metadata is never read, since it may lack the score task altogether.
    for key, row in rows:
        if scored(row):
            yield shared | evidence[key] | recorded_judges(entries.get(key, []))


def hosted_judges(source):
    """Return the judge models that graded the scored solutions of a saved Tessl run."""
    try:
        attributes = json.loads(Path(source).read_text())["data"]["attributes"]
        entries = entries_by_solution(attributes.get("runMetadata") or [])
        models, missing = set(), False
        for scenario in attributes["scenarios"]:
            for solution in scenario["solutions"]:
                for judges in scored_judges(solution, entries):
                    missing = missing or not judges
                    models |= judges
    except (OSError, ValueError, KeyError, AttributeError, TypeError) as error:
        raise ValueError(f"Cannot read the Tessl run: {error}") from error
    if missing:
        raise ValueError("A scored solution has no recorded judge")
    return models


def select_judge(override=""):
    model = override or os.environ.get("LOCAL_SCREEN_JUDGE")
    source = os.environ.get("LOCAL_SCREEN_TESSL_RUN")
    if not model and source:
        try:
            models = hosted_judges(source)
        except ValueError as error:
            sys.exit(f"{error}. Choose a judge with LOCAL_SCREEN_JUDGE.")
        if len(models) != 1:
            sys.exit("Expected one judge model in the Tessl run. Choose a judge with LOCAL_SCREEN_JUDGE.")
        model = models.pop()
    elif not model:
        return DEFAULT_JUDGE
    if not isinstance(model, str) or not MODEL_ID.fullmatch(model):
        sys.exit("Invalid judge model ID. Check LOCAL_SCREEN_JUDGE or LOCAL_SCREEN_TESSL_RUN.")
    return model


def reported_judge(requested, usage):
    if not isinstance(usage, dict) or not usage or not all(
        MODEL_ID.fullmatch(name) and isinstance(detail, dict) for name, detail in usage.items()
    ):
        return "unknown", "unknown"
    if len(usage) == 1:
        reported = next(iter(usage))
        return reported, "reported" if reported == requested else "different"
    # Some CLI sessions also report a small auxiliary call. Require a clear lead
    # on every available measure before labeling the requested model as primary.
    if requested in usage:
        evidence = False
        for measure in ("outputTokens", "costUSD"):
            values = [detail.get(measure) for detail in usage.values()]
            if all(value is None for value in values):
                continue
            if any(type(value) not in (int, float) or not 0 <= value < math.inf for value in values):
                return "unknown", "unknown"
            primary = Decimal(str(usage[requested][measure]))
            if sum(Decimal(str(value)) for value in values) > primary * Decimal("1.1"):
                return "unknown", "unknown"
            evidence = evidence or primary > 0
        if evidence:
            return requested, "primary"
    return "unknown", "unknown"


def validate_grades(results, expected=None):
    if not isinstance(results, list) or not results:
        raise ValueError("a nonempty list of grades is required")
    if expected is not None and len(results) != len(expected):
        raise ValueError(f"expected {len(expected)} grades")
    names = set()
    for index, grade in enumerate(results, 1):
        if not isinstance(grade, dict):
            raise ValueError(f"invalid grade at position {index}")
        name = grade.get("name")
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValueError(f"invalid criterion name at position {index}")
        names.add(name)
        maximum = grade.get("max_score")
        if type(maximum) not in (int, float) or not 0 < maximum < math.inf:
            raise ValueError(f"invalid max_score for criterion {index}")
        if expected is not None:
            criterion = expected[index - 1]
            if name != criterion["name"] or maximum != criterion["max_score"]:
                raise ValueError(f"wrong name or max_score for criterion {index}")
        score = grade.get("score")
        if type(score) not in (int, float) or not 0 <= score <= maximum:
            raise ValueError(f"invalid score for criterion {index}")
        if not isinstance(grade.get("reasoning"), str) or not grade["reasoning"].strip():
            raise ValueError(f"missing reasoning for criterion {index}")


def totals(results):
    earned = sum(Decimal(str(item["score"])) for item in results)
    maximum = sum(Decimal(str(item["max_score"])) for item in results)
    # Tessl truncates the float product, so 58/100 is 57.
    return earned, maximum, int(float(earned) / float(maximum) * 100)


def recorded_percent(results, version):
    earned, maximum, percent = totals(results)
    number = re.match(r"\d+", version)
    if number and int(number[0]) >= TESSL_PERCENT_SINCE:
        return percent
    return int(100 * earned // maximum)


def graded_file(path, work):
    # CLAUDE.md is the harness's copy of the rules bundle, not the agent's work.
    # A symlink could point at a file outside the work directory, so none is read.
    # Only the path inside the work directory counts: the output directory may sit under .claude/.
    relative = path.relative_to(work)
    return (not path.is_symlink() and path.is_file() and path.suffix != ".class"
            and not {".claude", ".git"} & set(relative.parts) and relative != Path("CLAUDE.md")
            and path.stat().st_size <= MAX_FILE_BYTES)


def read_solver(run_dir, *, summary=False):
    status = run_dir / "solver.exit"
    output = run_dir / "solver.json"
    recorded = status.exists()
    if recorded:
        if status.read_bytes().strip() != b"0":
            raise ValueError("solver failed or did not finish")
    elif summary and not output.exists():
        # Legacy exports sometimes contain just the assessment.
        return {}
    try:
        solver = json.loads(output.read_text())
    except (OSError, ValueError) as error:
        raise ValueError("missing or invalid solver output") from error
    if not isinstance(solver, dict):
        raise ValueError("invalid solver response")
    if recorded and (solver.get("type", "result") != "result" or not isinstance(solver.get("result"), str)):
        raise ValueError("missing completed solver result")
    if (solver.get("is_error", False) is not False or solver.get("success", True) is not True
            or solver.get("subtype", "success") != "success"
            or solver.get("status", "success") not in ("success", "succeeded", "completed", "ok")
            or solver.get("type") in ("error", "failed", "failure")
            or solver.get("error") or solver.get("errors")):
        raise ValueError("solver did not report a successful result")
    return solver


def summarize(out):
    groups = defaultdict(list)
    for path in sorted(out.glob("*/run-*/assessment.json")):
        try:
            read_solver(path.parent, summary=True)
            saved = json.loads(path.read_text())
            if not isinstance(saved, dict) or not isinstance(saved.get("solverModel", {}), dict):
                raise ValueError("invalid assessment or model metadata")
            results = saved.get("assessmentResults")
            validate_grades(results)
            model = saved.get("solverModel", {})
            models = saved.get("judgeModels", [])
            if not isinstance(models, list) or not all(isinstance(name, str) and MODEL_ID.fullmatch(name) for name in models):
                raise ValueError("invalid judge model list")
            key = (path.parent.parent.name, model.get("status", "unverified"),
                   model.get("deepseek", "?"), model.get("tessl", "?"),
                   saved.get("judge", "unknown"), saved.get("scorerVersion", "legacy"),
                   saved.get("judgeReported", "unknown"), saved.get("judgeStatus", "unrecorded"),
                   ",".join(sorted(models)) or "?")
            if not all(isinstance(field, str) for field in key):
                raise ValueError("invalid model or scorer metadata")
            groups[key].append(recorded_percent(results, key[5]))
        except (OSError, ValueError) as error:
            print(f"Skipping {path}: {error}", file=sys.stderr)
    for (name, status, local, hosted, judge, version, reported, evidence, models), scores in groups.items():
        mean = str(sum(scores) / len(scores)).removesuffix(".0")
        print(f"{name}\tlocal {status}\t{local} vs {hosted}\tjudge={judge}\tscorer={version}"
              f"\treported={reported}\tjudge-status={evidence}\tmodels={models}"
              f"\truns={len(scores)}\tmean={mean}\tmin={min(scores)}\tmax={max(scores)}")


if sys.argv[1] == "--summary":
    summarize(Path(sys.argv[2]))
    sys.exit(0)

if sys.argv[1] == "--judge-model":
    print(select_judge())
    sys.exit(0)

if sys.argv[1] == "--hosted-judges":
    try:
        print(",".join(sorted(hosted_judges(sys.argv[2]))))
    except ValueError as error:
        sys.exit(str(error))
    sys.exit(0)

scenario_dir = Path(sys.argv[1]).resolve()
run_dir = Path(sys.argv[2]).resolve()
try:
    solver = read_solver(run_dir)
except (OSError, ValueError) as error:
    sys.exit(f"Skipping judge: {error}")
# Every later step can fail. Retire the previous grade first so a failed regrade never leaves
# it counting in the summary.
assessment_path = run_dir / "assessment.json"
if assessment_path.exists():
    previous = run_dir / f"assessment.previous-{uuid4().hex}.json"
    assessment_path.rename(previous)
    print(f"Saved the previous assessment in {previous}", file=sys.stderr)
judge_model = select_judge(sys.argv[3] if len(sys.argv) > 3 else "")
variant = sys.argv[4] if len(sys.argv) > 4 else "local"
work = run_dir / "work"
key_file = Path(os.environ.get("DEEPSEEK_API_KEY_FILE", Path.home() / "deepseek-api-key"))
secret = key_file.read_text().strip() if key_file.is_file() else ""
files = []
for path in sorted(work.rglob("*")):
    if not graded_file(path, work):
        continue
    text = path.read_text(errors="replace").replace("\x00", "")
    if secret:
        text = text.replace(secret, "[redacted]")
    files.append(f"### {path.relative_to(work)}\n```\n{text}\n```")
artifacts = "\n\n".join(files) or "(no files written)"
# Tessl's judge grades only the files the agent wrote; it never sees the final message. Match
# that by default, and include the message only when LOCAL_SCREEN_JUDGE_MESSAGE=1.
include_message = os.environ.get("LOCAL_SCREEN_JUDGE_MESSAGE") == "1"
final_message = str(solver.get("result", "")) if include_message else "(not shown to the judge; grade the files)"
if secret:
    final_message = final_message.replace(secret, "[redacted]")
criteria = json.loads((scenario_dir / "criteria.json").read_text())
task = (scenario_dir / "task.md").read_text()
items = criteria.get("checklist")
if not isinstance(items, list) or not items:
    sys.exit("criteria.json needs a nonempty checklist")
for index, item in enumerate(items, 1):
    if (not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"].strip()
            or type(item.get("max_score")) is not int or item["max_score"] <= 0):
        sys.exit(f"criterion {index} needs a name and positive integer max_score")
checklist = json.dumps(items, indent=2)
prompt = f"""You are grading an AI coding agent's solution against a weighted checklist.
Score each checklist item from 0 to its max_score. Be strict: award full points only
when the description is clearly met by the artifacts. Partial credit is allowed.

## Task given to the agent
{task}

## Checklist
{checklist}

## Files the agent wrote
{artifacts}

## Agent's final message
{final_message}

Reply with only a JSON array, one object per checklist item in order:
[{{"name": "...", "score": <number>, "max_score": <number>, "reasoning": "<one sentence>"}}]
Inside "reasoning" use no double quotes; quote identifiers with backticks instead.
"""


def ask_judge() -> tuple:
    # The prompt goes on stdin: with a fixture and a copied template it can exceed the
    # per-argument size limit of execve. Tessl's judge sees only the task, the checklist and the
    # files, so the user's own CLAUDE.md, the project's, and auto-memory stay out: a personal
    # coding rule would otherwise grade the solution. The login still comes from the regular
    # config. An empty directory as cwd keeps the judge from reading anything beside the prompt.
    with tempfile.TemporaryDirectory() as judge_cwd:
        out = subprocess.run(
            ["claude", "-p", "--model", judge_model, "--output-format", "json",
             "--tools", "", "--strict-mcp-config", "--disable-slash-commands",
             "--setting-sources", "local", "--settings", '{"autoMemoryEnabled": false}'],
            input=prompt, capture_output=True, text=True, cwd=judge_cwd, check=False,
        )
    if out.returncode != 0:
        sys.exit(f"judge exited with status {out.returncode}")
    response = json.loads(out.stdout)
    if not isinstance(response, dict) or not isinstance(response.get("result"), str) or response.get("is_error"):
        raise ValueError("missing judge result")
    text = response["result"].strip()
    if text.startswith("```"):
        opening, _, body = text.partition("\n")
        if opening.strip().lower() not in ("```", "```json") or not body.endswith("```"):
            raise ValueError("invalid JSON fence")
        text = body[:-3]
    results = json.loads(text)
    validate_grades(results, items)
    grades = [{key: grade[key] for key in ("name", "max_score", "score", "reasoning")} for grade in results]
    usage = response.get("modelUsage")
    models = sorted(name for name in usage if MODEL_ID.fullmatch(name)) if isinstance(usage, dict) else []
    return grades, reported_judge(judge_model, usage), models


for attempt in range(2):
    try:
        results, (reported, evidence), models = ask_judge()
        break
    except ValueError as error:
        if attempt:
            sys.exit(f"invalid judge reply after two attempts: {error}")

if evidence != "reported":
    print(f"Judge requested {judge_model}, reported {reported} ({evidence}).", file=sys.stderr)

earned, maximum, percent = totals(results)
assessment = {
    "score": percent,
    "judgeModels": models,
    "judgeReported": reported,
    "judgeStatus": evidence,
    "variant": variant,
    "judge": judge_model,
    "scorerVersion": SCORER_VERSION + ("+message" if include_message else ""),
    "assessmentResults": results,
}
model_file = run_dir / "solver-model.json"
if model_file.exists():
    assessment["solverModel"] = json.loads(model_file.read_text())
assessment_path.write_text(json.dumps(assessment, indent=2) + "\n")
status = assessment.get("solverModel", {}).get("status", "unverified")
print(f"[local {status}] [judge {reported} ({evidence})] {scenario_dir.name} {run_dir.name}: {earned}/{maximum} ({percent}%)")
for item in results:
    if item["score"] < item["max_score"]:
        print(f"  lost {item['name']}: {item['score']}/{item['max_score']} {item['reasoning']}")
