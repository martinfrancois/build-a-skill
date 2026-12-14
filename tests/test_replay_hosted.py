import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CHECKLIST = [{"name": "Works", "description": "Does the task.", "max_score": 40},
             {"name": "Style", "description": "Reads well.", "max_score": 60}]

FAKE_TESSL = """#!/usr/bin/env python3
import json, os, shutil, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ["FAKE_CALLS"], "a") as log:
    log.write(json.dumps(args) + "\\n")
if args[:3] == ["eval", "view", "--json"]:
    print(Path(os.environ["FAKE_REPORT"]).read_text())
elif args[:2] == ["eval", "download-solutions"]:
    source = Path(os.environ["FAKE_SOLUTIONS"], args[args.index("--solution") + 1])
    shutil.copytree(source, args[args.index("-o") + 1])
else:
    sys.exit(2)
"""

# Grades follow markers in the solution files, so each test controls the local score.
FAKE_CLAUDE = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
prompt = sys.stdin.read()
log = Path(os.environ["FAKE_PROMPTS"])
with log.open("a") as handle:
    handle.write(json.dumps(prompt) + "\\n")
if "judge-fails" in prompt:
    sys.exit(1)
seen = sum(json.loads(line) == prompt for line in log.read_text().splitlines())
style = 30 if "loses-style" in prompt else 50 if "varies" in prompt and seen % 2 == 0 else 60
grades = [{"name": "Works", "max_score": 40, "score": 40, "reasoning": "Fake."},
          {"name": "Style", "max_score": 60, "score": style, "reasoning": "Fake."}]
substitute = "answered-by-another-model" in prompt or "first-by-another-model" in prompt and seen == 1
model = "stand-in" if substitute else sys.argv[sys.argv.index("--model") + 1]
usage = {model: {"outputTokens": 100}}
if "with-a-helper-call" in prompt:
    usage["helper-model"] = {"outputTokens": 1}
print(json.dumps({"result": json.dumps(grades), "modelUsage": usage}))
"""


def task(name):
    return f"Write Main for {name}.\n"


def hosted_run(solution_id, score, style=60):
    items = [{"name": "Works", "max_score": 40, "score": 40, "reasoning": "Hosted."},
             {"name": "Style", "max_score": 60, "score": style, "reasoning": "Hosted."}]
    return {"solutionId": solution_id, "status": "completed", "score": score, "assessmentResults": items}


def scenario(name, arms, rubric=CHECKLIST):
    return {"path": f"evals/{name}", "task": task(name), "rubric": {"checklist": rubric},
            "solutions": [{"id": runs[0]["solutionId"], "variant": variant, "runs": runs}
                          for variant, runs in arms.items()]}


class ReplayHostedTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "repo"
        (self.repo / "scripts").mkdir(parents=True)
        for name in ("replay_hosted.py", "local_screen_judge.py", "classify_eval_result.py", "eval_common.py"):
            (self.repo / "scripts" / name).write_bytes(Path("scripts", name).read_bytes())
        for suite, name in (("evals", "alpha"), ("evals-reference", "beta")):
            directory = self.repo / suite / name
            directory.mkdir(parents=True)
            (directory / "task.md").write_text(task(name))
            (directory / "criteria.json").write_text(json.dumps({"checklist": CHECKLIST}))
        changed = [CHECKLIST[0], {**CHECKLIST[1], "description": "Reads well and stays short."}]
        unscored = {"solutionId": "a4", "score": None}
        scenarios = [
            scenario("alpha", {"baseline": [hosted_run("a1", 100), hosted_run("a2", 70, 30), unscored],
                               "usage-spec": [hosted_run("a3", 100)]}),
            scenario("beta", {"baseline": [hosted_run("b1", 100)], "usage-spec": [hosted_run("b2", 100)]}, changed),
            scenario("gamma", {"baseline": [hosted_run("g1", 100)]}),
        ]
        metadata = [{"runId": f"run-1/solve/{solution}/7-1",
                     "metrics": {"tasks": [{"name": "score", "model": "recipe-runner-judge-model"}]}}
                    for solution in ("a1", "a2", "a3", "b1", "b2", "g1")]
        self.report = self.root / "report.json"
        self.report.write_text(json.dumps({"data": {"id": "run-1", "attributes": {
            "model": "solver-model", "scenarios": scenarios, "runMetadata": metadata}}}))
        self.solutions = self.root / "hosted-solutions"
        for solution, marker in {"a1": "", "a2": "loses-style", "a3": "loses-style", "b1": "varies",
                                 "b2": "judge-fails", "g1": ""}.items():
            self.write_solution(solution, marker)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        for name, text in (("tessl", FAKE_TESSL), ("claude", FAKE_CLAUDE)):
            (bin_dir / name).write_text(text)
            (bin_dir / name).chmod(0o700)
        self.calls = self.root / "tessl-calls.log"
        self.prompts = self.root / "prompts.log"
        self.env = {key: value for key, value in os.environ.items()
                    if key not in ("LOCAL_SCREEN_JUDGE", "LOCAL_SCREEN_TESSL_RUN", "LOCAL_SCREEN_JUDGE_MESSAGE")}
        self.env.update(PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}", FAKE_CALLS=str(self.calls),
                        FAKE_PROMPTS=str(self.prompts), FAKE_REPORT=str(self.report),
                        FAKE_SOLUTIONS=str(self.solutions), DEEPSEEK_API_KEY_FILE=str(self.root / "missing-key"))
        self.out = self.root / "out"

    def write_solution(self, solution, marker):
        files = {"Main.java": f"class Main {{}} // {marker}", "test/MainTest.java": "class MainTest {}",
                 "nested/AGENTS.md": "nested-kept", ".tessl/rules.md": "harness-marker",
                 "AGENTS.md": "harness-marker", "CLAUDE.md": "harness-marker", "tessl.json": "harness-marker"}
        for name, text in files.items():
            path = self.solutions / solution / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def snapshot(self):
        return {path: path.read_bytes() for path in sorted(self.repo.rglob("*")) if path.is_file()}

    def replay(self, *args, run=None, out=None):
        before = self.snapshot()
        command = [sys.executable, str(self.repo / "scripts" / "replay_hosted.py"), run or str(self.report),
                   "--out", str(out or self.out), *args]
        result = subprocess.run(command, env=self.env, capture_output=True, text=True)
        self.assertEqual(self.snapshot(), before)
        return result

    def lines(self, result, prefix):
        return [line for line in result.stdout.splitlines() if line.startswith(prefix)]

    def downloads(self):
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []
        return [call[call.index("--solution") + 1] for call in calls if call[:2] == ["eval", "download-solutions"]]

    def test_reads_the_report_from_a_file_or_fetches_it_by_id(self):
        header = "Run run-1: hosted judge judge-model, solver solver-model, local judge judge-model"
        from_file = self.replay("--scenario", "alpha")
        self.assertEqual(from_file.returncode, 0, from_file.stderr)
        self.assertEqual(from_file.stdout.splitlines()[0], header)
        self.assertFalse(self.calls.read_text().count('"view"'))
        by_id = self.replay("--scenario", "alpha", run="run-1", out=self.root / "fetched")
        self.assertEqual(by_id.returncode, 0, by_id.stderr)
        self.assertEqual(by_id.stdout.splitlines()[0], header)
        self.assertIn('["eval", "view", "--json", "run-1"]', self.calls.read_text())
        self.assertEqual(json.loads((self.root / "fetched" / "report-run-1.json").read_text()),
                         json.loads(self.report.read_text()))

    def test_grades_solution_files_and_tests_but_not_harness_files(self):
        result = self.replay("--scenario", "alpha", "--arm", "baseline")
        self.assertEqual(result.returncode, 0, result.stderr)
        prompts = [json.loads(line) for line in self.prompts.read_text().splitlines()]
        self.assertEqual(len(prompts), 2)
        for prompt in prompts:
            self.assertIn("class Main {}", prompt)
            self.assertIn("class MainTest {}", prompt)
            self.assertIn("nested-kept", prompt)
            self.assertNotIn("harness-marker", prompt)
            self.assertNotIn("Hosted.", prompt)
        work = self.out / "baseline" / "alpha" / "run-1" / "work"
        self.assertTrue((work / "test" / "MainTest.java").is_file())
        self.assertFalse((work / "AGENTS.md").exists() or (work / ".tessl").exists())

    def test_warns_only_when_the_repo_criteria_differ_from_the_hosted_rubric(self):
        result = self.replay("--scenario", "alpha", "--scenario", "beta", "--arm", "baseline")
        self.assertEqual(len(self.lines(result, "Warning: beta: criteria.json differs")), 1)
        self.assertNotIn("Warning: alpha", result.stdout)

    def test_arm_and_scenario_filters_limit_downloads_and_grades(self):
        result = self.replay("--scenario", "alpha", "--scenario", "missing", "--arm", "skill")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.downloads(), ["a3"])
        self.assertIn("alpha skill a3: hosted 100, local 70 | Style 60 -> 30", result.stdout.splitlines())
        self.assertIn("alpha skill: 1 graded, mean difference 30.0 points, hosted 100 in 1, local 100 in 0",
                      result.stdout)
        self.assertIn("Skipped missing: not in the run.", result.stdout)
        self.assertNotIn("baseline", result.stdout)
        self.assertNotIn("beta", result.stdout)

    def test_matching_grades_show_no_item_differences(self):
        result = self.replay("--scenario", "alpha", "--arm", "baseline")
        self.assertIn("alpha baseline a1: hosted 100, local 100", result.stdout.splitlines())
        self.assertIn("alpha baseline a2: hosted 70, local 70", result.stdout.splitlines())
        self.assertIn("alpha baseline: 2 graded, mean difference 0.0 points, hosted 100 in 1, local 100 in 1",
                      result.stdout)
        self.assertNotIn("a4", result.stdout)
        self.assertNotIn("a4", self.downloads())

    def test_repeats_get_their_own_grades_and_report_the_spread(self):
        result = self.replay("--scenario", "beta", "--arm", "baseline", "--repeats", "2", "--jobs", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        for number in (1, 2):
            self.assertTrue((self.out / "baseline" / "beta" / f"run-{number}" / "assessment.json").is_file())
        self.assertIn("beta baseline b1: hosted 100, local 100/90 | Style 60 -> 60/50", result.stdout.splitlines())
        self.assertIn("beta baseline: 1 graded, mean difference 5.0 points, hosted 100 in 1, local 100 in 0,"
                      " largest repeat spread 10", result.stdout)
        self.assertEqual(self.downloads(), ["b1"])

    def test_failed_grades_are_reported_and_left_out(self):
        result = self.replay("--scenario", "beta")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("beta skill b2: hosted 100, local none | run-1 failed: judge exited with status 1",
                      result.stdout.splitlines())
        self.assertIn("beta skill: no solution graded", result.stdout.splitlines())
        self.assertIn("beta baseline: 1 graded", result.stdout)
        only_failures = self.replay("--scenario", "beta", "--arm", "skill", out=self.root / "failing")
        self.assertEqual(only_failures.returncode, 1)

    def test_scenarios_missing_from_the_repo_are_skipped(self):
        result = self.replay()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.lines(result, "Skipped gamma: not found in evals/")), 1)
        self.assertNotIn("g1", self.downloads())
        self.assertNotIn("gamma baseline", result.stdout)

    def test_a_second_replay_reuses_downloads_and_keeps_earlier_runs(self):
        self.replay("--scenario", "alpha", "--arm", "skill")
        second = self.replay("--scenario", "alpha", "--arm", "skill")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(self.downloads(), ["a3"])
        runs = sorted(path.name for path in (self.out / "skill" / "alpha").iterdir())
        self.assertEqual(runs, ["run-1", "run-2"])

    def change_report(self, change):
        data = json.loads(self.report.read_text())
        change({entry["path"].rsplit("/", 1)[-1]: entry for entry in data["data"]["attributes"]["scenarios"]})
        self.report.write_text(json.dumps(data))

    def test_an_exported_judge_does_not_replace_the_recorded_one(self):
        self.env["LOCAL_SCREEN_JUDGE"] = "exported-judge"
        result = self.replay("--scenario", "alpha", "--arm", "skill")
        self.assertTrue(result.stdout.splitlines()[0].endswith("local judge judge-model"), result.stdout)
        chosen = self.replay("--scenario", "alpha", "--arm", "skill", "--judge", "chosen", out=self.root / "chosen")
        self.assertTrue(chosen.stdout.splitlines()[0].endswith("local judge chosen"), chosen.stdout)

    def test_solution_ids_that_are_not_plain_ids_are_skipped(self):
        self.change_report(lambda scenarios: scenarios["alpha"]["solutions"][1]["runs"][0].update(solutionId="../a3"))
        # No score task names this ID, so the judge has to be given.
        result = self.replay("--scenario", "alpha", "--arm", "skill", "--judge", "judge-model")
        self.assertIn("Skipped alpha skill: invalid solution ID '../a3'.", result.stdout.splitlines())
        self.assertEqual(self.downloads(), [])

    def test_runs_that_did_not_complete_are_skipped(self):
        self.change_report(lambda scenarios: scenarios["alpha"]["solutions"][1]["runs"][0].update(status="failed"))
        result = self.replay("--scenario", "alpha", "--arm", "skill")
        self.assertIn("Skipped alpha skill a3: hosted status failed.", result.stdout.splitlines())
        self.assertEqual(self.downloads(), [])

    def test_only_the_variants_tessl_emits_are_replayed(self):
        self.change_report(lambda scenarios: scenarios["alpha"]["solutions"][0].update(variant="without-context"))
        result = self.replay("--scenario", "alpha")
        self.assertIn("Skipped alpha: unknown variant 'without-context'.", result.stdout.splitlines())
        self.assertEqual(self.downloads(), ["a3"])

    def test_a_symlinked_scripts_folder_finds_the_scenarios_of_its_own_checkout(self):
        # This repository links its scripts/ files to the copies in the template it ships.
        template = self.repo / "template" / "scripts"
        template.parent.mkdir()
        (self.repo / "scripts").rename(template)
        (self.repo / "scripts").mkdir()
        for script in template.iterdir():
            (self.repo / "scripts" / script.name).symlink_to(Path("..", "template", "scripts", script.name))
        result = self.replay("--scenario", "alpha", "--arm", "skill")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("alpha skill a3: hosted 100, local 70 | Style 60 -> 30", result.stdout.splitlines())
        refused = self.replay(out=self.repo / "replay")
        self.assertIn("outside the checkout", refused.stderr)

    def test_a_changed_rubric_context_warns_that_the_local_judge_ignores_it(self):
        self.change_report(lambda scenarios: scenarios["alpha"]["rubric"].update(context="Older context."))
        result = self.replay("--scenario", "alpha", "--arm", "skill")
        self.assertIn("Warning: alpha: the context in criteria.json differs from the rubric of the hosted run."
                      " The local judge does not read the context, so this change leaves the judge prompt as it was.",
                      result.stdout.splitlines())
        self.assertNotIn("Warning: alpha: criteria.json differs", result.stdout)

    def test_a_changed_maximum_shows_in_the_item_difference(self):
        def change(scenarios):
            scenarios["alpha"]["solutions"][1]["runs"][0]["assessmentResults"][1].update(score=30, max_score=30)
        self.change_report(change)
        result = self.replay("--scenario", "alpha", "--arm", "skill")
        self.assertIn("alpha skill a3: hosted 100, local 70 | Style 30/30 -> 30/60", result.stdout.splitlines())

    def test_a_changed_task_warns_but_trailing_whitespace_does_not(self):
        def change(scenarios):
            scenarios["alpha"]["task"] = "Write Main the old way.\n"
            scenarios["beta"]["task"] += "\n\n"
        self.change_report(change)
        result = self.replay("--scenario", "alpha", "--scenario", "beta", "--arm", "baseline")
        self.assertIn("Warning: alpha: task.md differs from the task of the hosted run", result.stdout)
        self.assertNotIn("Warning: beta: task.md", result.stdout)

    def test_a_grade_from_another_model_is_flagged(self):
        self.write_solution("a3", "answered-by-another-model")
        result = self.replay("--scenario", "alpha", "--arm", "skill")
        self.assertIn("alpha skill a3: hosted 100, local 100 | run-1 judge reported stand-in (different),"
                      " requested judge-model", result.stdout.splitlines())

    def test_the_summary_leaves_out_grades_by_another_judge(self):
        self.write_solution("b1", "varies first-by-another-model")
        result = self.replay("--scenario", "beta", "--arm", "baseline", "--repeats", "2", "--jobs", "1")
        self.assertIn("beta baseline b1: hosted 100, local 100/90 | Style 60 -> 60/50"
                      " | run-1 judge reported stand-in (different), requested judge-model", result.stdout.splitlines())
        self.assertIn("beta baseline: 1 graded, mean difference 10.0 points, hosted 100 in 1, local 100 in 0,"
                      " largest repeat spread 0, grades not confirmed as the requested judge's left out: 1",
                      result.stdout.splitlines())

    def test_a_helper_call_beside_the_requested_judge_still_counts(self):
        self.write_solution("a3", "with-a-helper-call")
        result = self.replay("--scenario", "alpha", "--arm", "skill")
        self.assertIn("alpha skill a3: hosted 100, local 100", result.stdout.splitlines())
        self.assertIn("alpha skill: 1 graded, mean difference 0.0 points, hosted 100 in 1, local 100 in 1,"
                      " 1 of the counted grades with a small helper call beside the judge",
                      result.stdout.splitlines())

    def test_a_symlink_in_the_download_cache_is_not_followed(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "Main.java").write_text("outside-marker")
        (self.out / "solutions").mkdir(parents=True)
        (self.out / "solutions" / "a3").symlink_to(outside)
        result = self.replay("--scenario", "alpha", "--arm", "skill")
        self.assertIn("alpha skill a3: hosted 100, local none | cached a3 is not a plain directory",
                      result.stdout.splitlines())
        self.assertFalse(self.prompts.exists())

    def test_a_symlinked_download_cache_is_refused(self):
        outside = self.root / "outside"
        (outside / "a3").mkdir(parents=True)
        (outside / "a3" / "Main.java").write_text("outside-marker")
        self.out.mkdir()
        (self.out / "solutions").symlink_to(outside)
        result = self.replay("--scenario", "alpha", "--arm", "skill")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{self.out / 'solutions'} is a symlink", result.stderr)
        self.assertFalse(self.prompts.exists())
        self.assertEqual(self.downloads(), [])

    def test_the_judge_comes_from_the_solutions_being_replayed(self):
        data = json.loads(self.report.read_text())
        for entry in data["data"]["attributes"]["runMetadata"]:
            if "/b1/" in entry["runId"]:
                entry["metrics"]["tasks"][0]["model"] = "recipe-runner-other-judge"
        self.report.write_text(json.dumps(data))
        for args, judge in ((["--scenario", "alpha"], "judge-model"),
                            (["--scenario", "beta", "--arm", "skill"], "judge-model"),
                            (["--scenario", "beta", "--arm", "baseline"], "other-judge")):
            with self.subTest(args=args):
                result = self.replay(*args, out=self.root / "-".join(args))
                header = f"Run run-1: hosted judge {judge}, solver solver-model, local judge {judge}"
                self.assertIn(header, result.stdout.splitlines(), result.stderr)

    def add_scenario_copy(self, suite, name, text):
        directory = self.repo / suite / name
        directory.mkdir(parents=True)
        (directory / "task.md").write_text(text)
        (directory / "criteria.json").write_text(json.dumps({"checklist": CHECKLIST}))

    def test_the_suite_in_the_hosted_path_picks_between_two_copies(self):
        self.add_scenario_copy("evals-regression", "alpha", "regression-alpha-task\n")
        self.change_report(lambda scenarios: scenarios["alpha"].update(path="evals-regression/alpha"))
        result = self.replay("--scenario", "alpha", "--arm", "skill")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("regression-alpha-task", self.prompts.read_text())

    def test_a_moved_scenario_is_found_in_its_new_suite(self):
        self.change_report(lambda scenarios: scenarios["alpha"].update(path="evals-regression/alpha"))
        result = self.replay("--scenario", "alpha", "--arm", "skill")
        self.assertIn("alpha skill a3: hosted 100, local 70 | Style 60 -> 30", result.stdout.splitlines())

    def test_two_copies_and_a_staged_path_stop_before_grading(self):
        # The suite runner stages every suite under evals/, so that path names no suite.
        self.add_scenario_copy("evals-regression", "alpha", task("alpha"))
        result = self.replay("--scenario", "alpha")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("evals/alpha and evals-regression/alpha", result.stderr)
        self.assertEqual(self.downloads(), [])
        self.assertFalse(self.prompts.exists())

    def test_an_input_report_inside_the_output_directory_is_left_alone(self):
        self.out.mkdir()
        saved = self.out / "replayed-report.json"
        saved.write_bytes(self.report.read_bytes())
        result = self.replay("--scenario", "alpha", "--arm", "skill", run=str(saved))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(saved.read_bytes(), self.report.read_bytes())

    def test_a_skipped_run_with_a_malformed_id_does_not_block_the_judge(self):
        malformed = {"solutionId": [], "status": "completed", "score": 50}
        self.change_report(lambda scenarios: scenarios["alpha"]["solutions"][1]["runs"].append(malformed))
        result = self.replay("--scenario", "alpha", "--arm", "skill")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Skipped alpha skill: invalid solution ID [].", result.stdout.splitlines())
        self.assertIn("alpha skill a3: hosted 100, local 70 | Style 60 -> 30", result.stdout.splitlines())

    def test_metadata_of_a_solution_not_replayed_is_not_read(self):
        data = json.loads(self.report.read_text())
        data["data"]["attributes"]["runMetadata"].append({"runId": "run-1/solve/other/7-1", "metrics": {}})
        self.report.write_text(json.dumps(data))
        result = self.replay("--scenario", "alpha", "--arm", "skill")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.splitlines()[0].endswith("local judge judge-model"), result.stdout)

    def test_an_ambiguous_scenario_with_nothing_to_grade_does_not_stop_the_replay(self):
        # gamma has only a baseline run, so a skill replay never needs its folder.
        for suite in ("evals", "evals-regression"):
            self.add_scenario_copy(suite, "gamma", task("gamma"))
        result = self.replay("--arm", "skill")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("alpha skill a3: hosted 100, local 70 | Style 60 -> 30", result.stdout.splitlines())

    def screen_summary(self, arm):
        command = [sys.executable, str(self.repo / "scripts" / "local_screen_judge.py"), "--summary", str(self.out / arm)]
        return subprocess.run(command, env=self.env, capture_output=True, text=True, check=True).stdout

    def test_the_screen_summary_reads_replayed_grades(self):
        result = self.replay("--scenario", "alpha", "--arm", "skill")
        self.assertEqual(result.returncode, 0, result.stderr)
        [line] = self.screen_summary("skill").splitlines()
        self.assertTrue(line.startswith("alpha\t"), line)
        self.assertIn("\truns=1\tmean=70\t", line)

    def replay_beta_from_two_suites(self):
        self.add_scenario_copy("evals-regression", "beta", "Write Main for beta. loses-style\n")
        data = json.loads(self.report.read_text())
        attributes = data["data"]["attributes"]
        attributes["scenarios"][1]["path"] = "evals-reference/beta"
        attributes["scenarios"].append({**scenario("beta", {"baseline": [hosted_run("r1", 100)]}),
                                        "path": "evals-regression/beta"})
        attributes["runMetadata"].append({"runId": "run-1/solve/r1/7-1",
                                          "metrics": {"tasks": [{"name": "score", "model": "recipe-runner-judge-model"}]}})
        self.report.write_text(json.dumps(data))
        self.write_solution("r1", "")
        return self.replay("--scenario", "beta", "--arm", "baseline")

    def test_two_suites_with_one_folder_name_stay_apart(self):
        result = self.replay_beta_from_two_suites()
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertIn("evals-reference/beta baseline b1: hosted 100, local 100", lines)
        self.assertIn("evals-regression/beta baseline r1: hosted 100, local 70 | Style 60 -> 30", lines)
        self.assertIn("evals-reference/beta baseline: 1 graded, mean difference 0.0 points, hosted 100 in 1,"
                      " local 100 in 1", lines)
        self.assertIn("evals-regression/beta baseline: 1 graded, mean difference 30.0 points, hosted 100 in 1,"
                      " local 100 in 0", lines)
        # One folder level, so the screen summary finds both and keeps them apart.
        summary = self.screen_summary("baseline").splitlines()
        for suite, mean in (("evals-reference", 100), ("evals-regression", 70)):
            self.assertTrue((self.out / "baseline" / f"{suite}.beta" / "run-1" / "assessment.json").is_file())
            [line] = [line for line in summary if line.startswith(f"{suite}.beta\t")]
            self.assertIn(f"\truns=1\tmean={mean}\t", line)

    def test_warnings_name_the_suite_when_two_suites_share_a_folder(self):
        lines = self.replay_beta_from_two_suites().stdout.splitlines()
        self.assertIn("Warning: evals-regression/beta: task.md differs from the task of the hosted run. The solutions"
                      " answered the hosted task, so the differences below include the task change.", lines)

    def test_a_fetched_report_is_saved_under_its_run_id(self):
        self.out.mkdir()
        other = self.out / "report-run-2.json"
        other.write_text("another run")
        result = self.replay("--scenario", "alpha", "--arm", "skill", run="run-1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(other.read_text(), "another run")
        self.assertTrue((self.out / "report-run-1.json").is_file())

    def test_a_symlinked_report_destination_is_refused(self):
        outside = self.root / "outside-report.json"
        outside.write_text("keep me")
        self.out.mkdir()
        (self.out / "report-run-1.json").symlink_to(outside)
        result = self.replay("--scenario", "alpha", "--arm", "skill", run="run-1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{self.out / 'report-run-1.json'} is a symlink", result.stderr)
        self.assertEqual(outside.read_text(), "keep me")

    def test_a_symlinked_staging_directory_is_refused(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        self.out.mkdir()
        (self.out / "skill").symlink_to(elsewhere)
        result = self.replay("--scenario", "alpha", "--arm", "skill")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{self.out / 'skill'} is a symlink", result.stderr)
        self.assertEqual(list(elsewhere.iterdir()), [])
        self.assertFalse(self.prompts.exists())

    def test_refuses_an_output_directory_inside_the_checkout(self):
        result = self.replay(out=self.repo / "replay")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("outside the checkout", result.stderr)
        self.assertFalse(self.calls.exists())

    def test_default_output_goes_to_the_temp_dir(self):
        self.env["TMPDIR"] = str(self.root / "tmp")
        (self.root / "tmp").mkdir()
        before = self.snapshot()
        result = subprocess.run([sys.executable, str(self.repo / "scripts" / "replay_hosted.py"), str(self.report),
                                 "--scenario", "alpha", "--arm", "skill"], env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.snapshot(), before)
        created = list((self.root / "tmp").glob("replay-hosted-*"))
        self.assertEqual(len(created), 1)
        self.assertIn(f"Output directory: {created[0]}", result.stderr)


if __name__ == "__main__":
    unittest.main()
