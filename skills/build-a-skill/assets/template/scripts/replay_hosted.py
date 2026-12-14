#!/usr/bin/env python3
"""Regrade the solutions of one hosted Tessl eval run with the local judge.

    replay_hosted.py RUN [--scenario NAME]... [--arm baseline|skill|all] [--repeats N]
                     [--judge MODEL] [--out DIR] [--jobs N]

RUN is a hosted run ID or a saved `tessl eval view --json` report. The script
downloads every scored solution, stages it as a local_screen.sh run directory,
grades it with local_screen_judge.py and compares the local grades with the hosted
ones. Downloads spend no Tessl credits. Every grade is one call to the judge model,
two when the first answer is malformed.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# Importing a neighbouring script must not leave a bytecode cache in the checkout.
sys.dont_write_bytecode = True
from classify_eval_result import WITH_SKILL_VARIANT, WITHOUT_SKILL_VARIANT  # noqa: E402
from eval_common import MAIN_SUITE, SUITES  # noqa: E402

# The checkout the script is called from. scripts/ can be a symlink into a template copy, so
# the path keeps the link: resolving it would look for scenarios in the template instead.
REPO = Path(os.path.abspath(__file__)).parents[1].resolve()
JUDGE = REPO / "scripts" / "local_screen_judge.py"
ARMS = {WITHOUT_SKILL_VARIANT: "baseline", WITH_SKILL_VARIANT: "skill"}
# Tessl adds these to the top of every solution. The solver never wrote them.
HARNESS = {".tessl", "AGENTS.md", "CLAUDE.md", "tessl.json"}
# Run and solution IDs become file and directory names, so a report cannot point outside --out.
PLAIN_ID = re.compile(r"[A-Za-z0-9-]+")


@dataclass
class Solution:
    scenario: str
    suite: str
    scenario_dir: Path
    arm: str
    solution_id: str
    hosted: int
    hosted_items: list
    # The hosted group and run this solution comes from: the evidence for its judge.
    group: dict = field(repr=False)
    run: dict = field(repr=False)
    # Two suites of this replay hold a folder with this scenario's name.
    shared: bool = False
    run_dirs: list = field(default_factory=list)
    grades: list = field(default_factory=list)
    failures: list = field(default_factory=list)

    @property
    def label(self):
        """The scenario name in the output, with the suite when two suites share it."""
        return f"{self.suite}/{self.scenario}" if self.shared else self.scenario

    @property
    def folder(self):
        """The folder of its staged runs, one level under the arm, as the screen summary reads them."""
        return f"{self.suite}.{self.scenario}" if self.shared else self.scenario


@dataclass
class Grade:
    score: int
    results: list
    # Why the grade stays out of the summary, or None when it counts.
    note: Optional[str]
    status: str


def positive(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("run", help="hosted run ID or saved `tessl eval view --json` report")
    parser.add_argument("--scenario", action="append", default=[], help="scenario directory name, repeatable")
    parser.add_argument("--arm", choices=("baseline", "skill", "all"), default="all")
    parser.add_argument("--repeats", type=positive, default=1, help="local grades per solution")
    parser.add_argument("--judge", default="", help="judge model, default the one the hosted run used")
    parser.add_argument("--out", help="output directory, default a new one under the system temp dir")
    parser.add_argument("--jobs", type=positive, default=4, help="grades in parallel")
    return parser.parse_args()


def output_dir(requested):
    out = Path(requested).resolve() if requested else Path(tempfile.mkdtemp(prefix="replay-hosted-"))
    if out.is_relative_to(REPO):
        sys.exit(f"Choose an output directory outside the checkout {REPO}.")
    out.mkdir(parents=True, exist_ok=True)
    return out


def load_report(run, out):
    """Return the data of a saved report, or of the run fetched by its ID, saved in out."""
    if Path(run).is_file():
        return json.loads(Path(run).read_text())["data"]
    if not PLAIN_ID.fullmatch(run):
        sys.exit(f"{run} is neither a saved report nor a run ID.")
    result = subprocess.run(["tessl", "eval", "view", "--json", run], capture_output=True, text=True)
    if result.returncode:
        sys.exit(f"tessl eval view failed for {run}: {last_line(result.stderr)}")
    # Each run keeps its own copy, so fetching one run never replaces the saved report of another.
    plain_path(out, f"report-{run}.json").write_text(result.stdout)
    return json.loads(result.stdout)["data"]


def last_line(text):
    lines = text.strip().splitlines()
    return lines[-1] if lines else "no message"


def call_judge_script(*args, env=None):
    return subprocess.run([sys.executable, str(JUDGE), *map(str, args)], capture_output=True, text=True, env=env)


def metadata_solution(entry):
    # Tessl names the solution in each run ID as .../solve/<solution>/..., as local_screen_judge.py reads it.
    run_id = entry.get("runId") if isinstance(entry, dict) else None
    match = re.search(r"/solve/([^/]+)/", run_id) if isinstance(run_id, str) else None
    return match[1] if match else None


def judge_evidence(report, solutions):
    """Return the hosted records of the replayed solutions alone, shaped like a report."""
    # Skipped scenarios, arms and runs may name another judge, none, or malformed data. Only the
    # accepted runs, their groups' id and scorerModel, and their own metadata decide the judge.
    chosen = {solution.solution_id for solution in solutions}
    groups = [{"id": solution.group.get("id"), "assessmentMetadata": solution.group.get("assessmentMetadata"),
               "runs": [solution.run]} for solution in solutions]
    metadata = [entry for entry in report["attributes"].get("runMetadata") or [] if metadata_solution(entry) in chosen]
    return {"data": {"attributes": {"scenarios": [{"solutions": groups}], "runMetadata": metadata}}}


def select_judge(report, solutions, override):
    """Return the local judge and the hosted judges of the replayed solutions."""
    # The judge script reads a report file. A private directory keeps it away from --out, where it
    # could replace the input report or meet another replay's file.
    with tempfile.TemporaryDirectory(prefix="replay-judge-") as private:
        evidence = Path(private) / "report.json"
        evidence.write_text(json.dumps(judge_evidence(report, solutions)))
        return local_judge(evidence, override), hosted_judges(evidence)


def local_judge(report_path, override):
    # An exported LOCAL_SCREEN_JUDGE must not replace the judge the run recorded.
    env = {**os.environ, "LOCAL_SCREEN_TESSL_RUN": str(report_path), "LOCAL_SCREEN_JUDGE": override}
    result = call_judge_script("--judge-model", env=env)
    if result.returncode:
        sys.exit(f"{last_line(result.stderr)} For a replay, pass --judge.")
    return result.stdout.strip()


def hosted_judges(report_path):
    result = call_judge_script("--hosted-judges", report_path)
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else "unknown"


def find_suite(path):
    """Return the suite that holds the scenario of a hosted path, or None when no suite has it."""
    *parents, name = path.split("/")
    found = [suite for suite in SUITES if (REPO / suite / name / "criteria.json").is_file()]
    # The suite runner stages every suite under evals/, so only the other suite names count.
    named = parents[-1] if parents and parents[-1] != MAIN_SUITE else None
    if named in found:
        return named
    if len(found) > 1:
        both = " and ".join(f"{suite}/{name}" for suite in found)
        sys.exit(f"The hosted path {path} fits {both}. Rename one of them, or leave {name} out with --scenario.")
    return found[0] if found else None


def criteria_changes(scenario_dir, rubric):
    """Return whether the checklist and whether the context differ from the hosted rubric."""
    if rubric is None:
        return False, False
    local = json.loads((scenario_dir / "criteria.json").read_text())

    def checklist(criteria):
        return [(item.get("name"), item.get("max_score"), item.get("description"))
                for item in criteria.get("checklist") or []]
    return checklist(local) != checklist(rubric), local.get("context") != rubric.get("context")


def task_changed(scenario_dir, task):
    return isinstance(task, str) and (scenario_dir / "task.md").read_text().rstrip() != task.rstrip()


def select_solutions(report, names, arm):
    found = []
    seen = set()
    for scenario in report["attributes"]["scenarios"]:
        name = scenario["path"].rsplit("/", 1)[-1]
        seen.add(name)
        if names and name not in names:
            continue
        accepted = list(eligible_runs(name, scenario["solutions"], arm))
        # Look for the folder only when there is something to grade, so an unrelated scenario that
        # two suites share cannot stop the replay.
        if not accepted:
            continue
        suite = find_suite(scenario["path"])
        if suite is None:
            print(f"Skipped {name}: not found in {', '.join(known + '/' for known in SUITES)}.")
            continue
        found.append((scenario, name, suite, accepted))
    for name in sorted(set(names) - seen):
        print(f"Skipped {name}: not in the run.")
    suites = defaultdict(set)
    for _, name, suite, _ in found:
        suites[name].add(suite)
    solutions = []
    for scenario, name, suite, accepted in found:
        batch = [Solution(name, suite, REPO / suite / name, group_arm, run["solutionId"], run["score"],
                          run.get("assessmentResults") or [], group, run, len(suites[name]) > 1)
                 for group, group_arm, run in accepted]
        warn_about_changes(batch[0].label, batch[0].scenario_dir, scenario)
        solutions += batch
    return solutions


def warn_about_changes(label, scenario_dir, scenario):
    checklist_changed, context_changed = criteria_changes(scenario_dir, scenario.get("rubric"))
    if checklist_changed:
        print(f"Warning: {label}: criteria.json differs from the rubric of the hosted run. The hosted grades"
              " used other criteria, so the differences below include the criteria change.")
    if context_changed:
        print(f"Warning: {label}: the context in criteria.json differs from the rubric of the hosted run."
              " The local judge does not read the context, so this change leaves the judge prompt as it was.")
    # The judge grades against today's task.md, the version a criteria edit is checked with.
    if task_changed(scenario_dir, scenario.get("task")):
        print(f"Warning: {label}: task.md differs from the task of the hosted run. The solutions answered"
              " the hosted task, so the differences below include the task change.")


def eligible_runs(name, groups, arm):
    """Yield each hosted group, its arm and every run in it that the replay can grade."""
    for group in groups:
        group_arm = ARMS.get(group["variant"])
        if group_arm is None:
            print(f"Skipped {name}: unknown variant {group['variant']!r}.")
        elif arm in ("all", group_arm):
            for run in replayable(name, group_arm, group.get("runs") or []):
                yield group, group_arm, run


def replayable(name, arm, runs):
    for run in runs:
        solution_id = run.get("solutionId")
        if run.get("score") is None:
            continue
        if run.get("status") != "completed":
            print(f"Skipped {name} {arm} {solution_id}: hosted status {run.get('status')}.")
        elif not isinstance(solution_id, str) or not PLAIN_ID.fullmatch(solution_id):
            print(f"Skipped {name} {arm}: invalid solution ID {solution_id!r}.")
        else:
            yield run


def download(run_id, solution_id, root):
    target = root / solution_id
    # A symlink in a reused cache could point anywhere, so only a real directory counts.
    if target.is_symlink() or (target.exists() and not target.is_dir()):
        raise RuntimeError(f"cached {solution_id} is not a plain directory")
    if target.is_dir():
        return target
    # Download next to the target and move it in place only when complete, so a
    # later run never mistakes an interrupted download for a finished one.
    partial = Path(tempfile.mkdtemp(prefix=".partial-", dir=root))
    result = subprocess.run(
        ["tessl", "eval", "download-solutions", "--solution", solution_id, "-o", str(partial / "files"), run_id],
        capture_output=True, text=True,
    )
    if result.returncode or not (partial / "files").is_dir():
        raise RuntimeError(f"download failed: {last_line(result.stderr)}")
    (partial / "files").rename(target)
    partial.rmdir()
    return target


def plain_path(out, *parts):
    """Return out joined with parts. Stop when an existing directory on the way is a symlink."""
    # A linked directory in a reused --out could send downloads or staged runs anywhere.
    path = out
    for part in parts:
        path = path / part
        if path.is_symlink():
            sys.exit(f"{path} is a symlink. Remove it or choose another --out.")
    return path


def next_run_dir(parent):
    number = 1
    # A dangling symlink does not exist, but staging into it would follow the link.
    while os.path.lexists(parent / f"run-{number}"):
        number += 1
    return parent / f"run-{number}"


def stage(source, run_dir):
    def harness(directory, names):
        return HARNESS & set(names) if Path(directory) == source else set()
    shutil.copytree(source, run_dir / "work", symlinks=True, ignore=harness)
    # local_screen_judge.py grades a run without solver.exit when solver.json is an empty object.
    (run_dir / "solver.json").write_text("{}\n")


def prepare(solutions, run_id, out, repeats):
    downloads = plain_path(out, "solutions")
    downloads.mkdir(exist_ok=True)
    for solution in solutions:
        try:
            source = download(run_id, solution.solution_id, downloads)
        except RuntimeError as error:
            solution.failures.append(str(error))
            continue
        for _ in range(repeats):
            run_dir = next_run_dir(plain_path(out, solution.arm, solution.folder))
            stage(source, run_dir)
            solution.run_dirs.append(run_dir)


def grade(solution, run_dir, judge):
    result = call_judge_script(solution.scenario_dir, run_dir, judge, solution.arm)
    if result.returncode:
        return None, f"{run_dir.name} failed: {last_line(result.stderr)}"
    assessment = json.loads((run_dir / "assessment.json").read_text())
    reported, status = assessment.get("judgeReported"), assessment.get("judgeStatus")
    note = None
    # "primary" is an estimate from usage totals. The requested model accounts for at least about
    # 90% of the recorded usage, beside a small helper call. The replay counts it as the
    # requested judge's.
    if reported != judge or status not in ("reported", "primary"):
        note = f"{run_dir.name} judge reported {reported} ({status}), requested {judge}"
    return Grade(assessment["score"], assessment["assessmentResults"], note, status), None


def grade_all(solutions, judge, jobs):
    work = [(solution, run_dir) for solution in solutions for run_dir in solution.run_dirs]
    print(f"Grading {len(work)} runs, {jobs} at a time.", file=sys.stderr)
    with ThreadPoolExecutor(jobs) as pool:
        results = list(pool.map(lambda job: grade(*job, judge), work))
    for (solution, _), (graded, failure) in zip(work, results):
        if graded:
            solution.grades.append(graded)
        else:
            solution.failures.append(failure)


def points(value, with_max):
    if value is None:
        return "-"
    score, maximum = value
    return f"{score:g}/{maximum:g}" if with_max else f"{score:g}"


def item_differences(solution):
    def by_name(items):
        return {item["name"]: (item["score"], item["max_score"]) for item in items}
    hosted = by_name(solution.hosted_items)
    local = [by_name(grade.results) for grade in solution.grades]
    names = list(hosted) + [name for grades in local for name in grades if name not in hosted]
    differences = []
    for name in dict.fromkeys(names):
        values = [grades.get(name) for grades in local]
        if any(value != hosted.get(name) for value in values):
            # Show the maximum too when a criteria edit changed it.
            with_max = len({value[1] for value in [hosted.get(name), *values] if value}) > 1
            local_points = "/".join(points(value, with_max) for value in values)
            differences.append(f"{name} {points(hosted.get(name), with_max)} -> {local_points}")
    return differences


def solution_line(solution):
    local = "/".join(str(grade.score) for grade in solution.grades) or "none"
    parts = [f"{solution.label} {solution.arm} {solution.solution_id}: hosted {solution.hosted}, local {local}"]
    parts += item_differences(solution) if solution.grades else []
    parts += [grade.note for grade in solution.grades if grade.note]
    parts += solution.failures
    return " | ".join(parts)


def matched_grades(solution):
    # A grade the requested judge did not verifiably give stays on its solution line but out of the summary.
    return [grade for grade in solution.grades if grade.note is None]


def summary_line(scenario, arm, solutions, repeats):
    matched = [(solution, matched_grades(solution)) for solution in solutions]
    graded = [(solution.hosted, [grade.score for grade in grades]) for solution, grades in matched if grades]
    left_out = sum(len(solution.grades) - len(grades) for solution, grades in matched)
    # "primary" grades count on an estimate from usage totals, so their number stays visible.
    helped = sum(grade.status == "primary" for _, grades in matched for grade in grades)
    if graded:
        # Every successful repeat counts as one local grade against the hosted one.
        gaps = [abs(hosted - score) for hosted, scores in graded for score in scores]
        line = (f"{scenario} {arm}: {len(graded)} graded, mean difference {sum(gaps) / len(gaps):.1f} points,"
                f" hosted 100 in {sum(hosted == 100 for hosted, _ in graded)},"
                f" local 100 in {sum(all(score == 100 for score in scores) for _, scores in graded)}")
        if repeats > 1:
            line += f", largest repeat spread {max(max(scores) - min(scores) for _, scores in graded)}"
        if helped:
            line += f", {helped} of the counted grades with a small helper call beside the judge"
    else:
        line = f"{scenario} {arm}: no solution graded"
    if left_out:
        line += f", grades not confirmed as the requested judge's left out: {left_out}"
    return line


def main():
    args = parse_args()
    out = output_dir(args.out)
    print(f"Output directory: {out}", file=sys.stderr)
    report = load_report(args.run, out)
    solutions = select_solutions(report, args.scenario, args.arm)
    if not solutions:
        print("No scored solution to grade.")
        return 1
    judge, hosted = select_judge(report, solutions, args.judge)
    print(f"Run {report['id']}: hosted judge {hosted},"
          f" solver {report['attributes'].get('model', 'unknown')}, local judge {judge}", flush=True)
    prepare(solutions, report["id"], out, args.repeats)
    grade_all(solutions, judge, args.jobs)
    print()
    for solution in solutions:
        print(solution_line(solution))
    print()
    groups = {}
    for solution in solutions:
        groups.setdefault((solution.suite, solution.scenario, solution.arm), []).append(solution)
    for (_, _, arm), members in groups.items():
        print(summary_line(members[0].label, arm, members, args.repeats))
    return 0 if any(solution.grades for solution in solutions) else 1


if __name__ == "__main__":
    sys.exit(main())
