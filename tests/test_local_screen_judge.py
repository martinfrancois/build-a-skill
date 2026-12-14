import io
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch


CHECKLIST = [{"name": "Checks input", "max_score": 1}, {"name": "Keeps behavior", "max_score": 79}]
GRADES = [
    {**CHECKLIST[0], "score": 1, "reasoning": "Checks the input first."},
    {**CHECKLIST[1], "score": 78, "reasoning": "Misses one case."},
]


def reply(grades, usage=None):
    return json.dumps({"result": json.dumps(grades), "modelUsage": usage})


class LocalJudgeTest(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"LOCAL_SCREEN_TESSL_RUN": "", "LOCAL_SCREEN_JUDGE": ""})
        env.start()
        self.addCleanup(env.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.run_dir = self.root / "baseline" / "example" / "run-1"
        (self.run_dir / "work").mkdir(parents=True)
        (self.run_dir / "solver.json").write_text("{}")
        (self.root / "task.md").write_text("Check inputs.")
        (self.root / "criteria.json").write_text(json.dumps({"checklist": CHECKLIST}))
        self.assessment = self.run_dir / "assessment.json"

    def grade(self, *outputs):
        args = ["scripts/local_screen_judge.py", str(self.root), str(self.run_dir)]
        replies = [subprocess.CompletedProcess([], 0, stdout=out) for out in outputs]
        self.console = io.StringIO()
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY_FILE": str(self.root / "missing-key")}), \
                patch.object(sys, "argv", args), redirect_stdout(self.console), \
                patch("subprocess.run", side_effect=replies) as self.judge:
            runpy.run_path(args[0])

    def summary(self):
        return subprocess.check_output(
            ["bash", "scripts/local_screen.sh", "--summary"],
            env={**os.environ, "LOCAL_SCREEN_OUT": str(self.root)}, text=True,
        )

    def saved_run(self, *models):
        source = self.root / "run.json"
        scenarios = [{
            # A row without a judge is an unscored solution.
            "solutions": [{"score": model and 100, "assessmentMetadata": {"scorerModel": model}} for model in models]
        }]
        source.write_text(json.dumps({"data": {"attributes": {"scenarios": scenarios}}}))
        return str(source)

    def test_saved_run_selects_judge_without_giving_it_tools_or_the_run(self):
        model = "claude-sonnet-5"
        source = self.saved_run(model, model, None)
        with patch.dict(os.environ, {"LOCAL_SCREEN_TESSL_RUN": source}):
            self.grade(reply(GRADES, {model: {"outputTokens": 80}}))
        command = self.judge.call_args.args[0]
        self.assertEqual(command[command.index("--model") + 1], model)
        self.assertEqual(command[command.index("--tools") + 1], "")
        self.assertIn("--strict-mcp-config", command)
        self.assertIn("--disable-slash-commands", command)
        self.assertNotIn("scorerModel", self.judge.call_args.kwargs["input"])
        saved = json.loads(self.assessment.read_text())
        self.assertEqual((saved["judge"], saved["judgeReported"], saved["judgeStatus"]),
                         (model, model, "reported"))

    def test_explicit_override_wins_and_missing_usage_stays_unknown(self):
        with patch.dict(os.environ, {"LOCAL_SCREEN_TESSL_RUN": "missing.json", "LOCAL_SCREEN_JUDGE": "deepseek-flash"}):
            self.grade(reply(GRADES))
        saved = json.loads(self.assessment.read_text())
        self.assertEqual(saved["judge"], "deepseek-flash")
        self.assertEqual((saved["judgeReported"], saved["judgeStatus"]), ("unknown", "unknown"))

    def test_judge_override_preserves_long_context_alias(self):
        with patch.dict(os.environ, {"LOCAL_SCREEN_JUDGE": "sonnet[1m]"}):
            self.grade(reply(GRADES))
        command = self.judge.call_args.args[0]
        self.assertEqual(command[command.index("--model") + 1], "sonnet[1m]")

    def test_invalid_saved_runs_stop_before_dispatch(self):
        scripts = self.root / "scripts"
        scripts.mkdir()
        (self.root / "skills" / "example").mkdir(parents=True)
        for name in ("local_screen.sh", "local_screen_judge.py"):
            (scripts / name).write_bytes(Path("scripts", name).read_bytes())
        (scripts / "check_screen_model.py").write_text("raise SystemExit('solver started')")
        key = self.root / "key"
        key.write_text("dummy")
        for models in [(), (None,), ("claude-one", "claude-two"), ("--option",)]:
            with self.subTest(models=models):
                env = {**os.environ, "LOCAL_SCREEN_TESSL_RUN": self.saved_run(*models),
                       "DEEPSEEK_API_KEY_FILE": str(key), "LOCAL_SCREEN_OUT": str(self.root)}
                result = subprocess.run(["bash", scripts / "local_screen.sh", self.root],
                                        env=env, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("solver started", result.stderr)
                self.assertRegex(result.stderr, "LOCAL_SCREEN_JUDGE")
                self.assertFalse((self.root / "claude-config").exists())

    def test_mixed_run_with_a_missing_scorer_requires_override(self):
        for scored in (
            {"assessmentResults": GRADES}, {"score": 0}, {"runs": [{"score": 0}]},
            {"score": 0, "scorerModel": "claude-sonnet-5-5"},
            {"runs": [{"score": 0, "assessmentMetadata": {"scorerModel": "claude-sonnet-5-5"}}, {"score": 0}]},
        ):
            with self.subTest(scored=scored):
                source = Path(self.saved_run("claude-sonnet-5-5"))
                data = json.loads(source.read_text())
                data["data"]["attributes"]["scenarios"].append({"solutions": [scored]})
                source.write_text(json.dumps(data))
                with patch.dict(os.environ, {"LOCAL_SCREEN_TESSL_RUN": str(source)}):
                    with self.assertRaisesRegex(SystemExit, "LOCAL_SCREEN_JUDGE"):
                        self.grade()
                    self.judge.assert_not_called()
                    with patch.dict(os.environ, {"LOCAL_SCREEN_JUDGE": "haiku"}):
                        self.grade(reply(GRADES))
                    self.assertEqual(json.loads(self.assessment.read_text())["judge"], "haiku")

    def test_nested_runs_inherit_the_solution_judge_and_flag_conflicts(self):
        model = "claude-sonnet-5-5"
        source = Path(self.saved_run(model))
        data = json.loads(source.read_text())
        solution = data["data"]["attributes"]["scenarios"][0]["solutions"][0]
        solution["runs"] = [{"score": 0}, {"assessmentMetadata": {"scorerModel": model}}]
        source.write_text(json.dumps(data))
        with patch.dict(os.environ, {"LOCAL_SCREEN_TESSL_RUN": str(source)}):
            self.grade(reply(GRADES))
            self.assertEqual(json.loads(self.assessment.read_text())["judge"], model)
            for nested in ({"score": 0, "assessmentMetadata": {"scorerModel": "other"}},
                           {"score": 0, "scorerModel": "other"}):
                with self.subTest(nested=nested):
                    solution["runs"][-1] = nested
                    source.write_text(json.dumps(data))
                    with self.assertRaisesRegex(SystemExit, "LOCAL_SCREEN_JUDGE"):
                        self.grade()
                    self.judge.assert_not_called()
                    with patch.dict(os.environ, {"LOCAL_SCREEN_JUDGE": "chosen"}):
                        self.grade(reply(GRADES))
                    self.assertEqual(json.loads(self.assessment.read_text())["judge"], "chosen")

    def test_run_metadata_names_the_judge_as_in_real_tessl_reports(self):
        def task(solution, name, model):
            return {"runId": f"run/solve/{solution}/7-1", "metrics": {"tasks": [{"name": name, "model": model}]}}
        runs = [{"solutionId": "one", "score": 98}, {"solutionId": "two", "score": None}]
        attributes = {
            "scenarios": [{"solutions": [{"id": "one", "assessmentResults": GRADES, "runs": runs}]}],
            "runMetadata": [task("one", "solve", "recipe-runner-solver"),
                            task("one", "score", "recipe-runner-claude-sonnet-5-5")],
        }
        source = self.root / "run.json"

        def save():
            source.write_text(json.dumps({"data": {"attributes": attributes}}))
            return subprocess.run(["python3", "scripts/local_screen_judge.py", "--hosted-judges", str(source)],
                                  capture_output=True, text=True)

        self.assertEqual(save().stdout, "claude-sonnet-5-5\n")
        with patch.dict(os.environ, {"LOCAL_SCREEN_TESSL_RUN": str(source)}):
            self.grade(reply(GRADES))
            self.assertEqual(json.loads(self.assessment.read_text())["judge"], "claude-sonnet-5-5")
            runs[1]["score"] = 50
            attributes["runMetadata"].append(task("two", "score", "recipe-runner-other"))
            self.assertEqual(save().stdout, "claude-sonnet-5-5,other\n")
            with self.assertRaisesRegex(SystemExit, "Expected one judge model"):
                self.grade()
            attributes["scenarios"][0]["solutions"][0]["id"] = "unknown"
            attributes["runMetadata"].pop()
            result = save()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("no recorded judge", result.stderr)
            with self.assertRaisesRegex(SystemExit, "LOCAL_SCREEN_JUDGE"):
                self.grade()
            self.judge.assert_not_called()

    def test_each_scored_run_needs_its_own_judge_record(self):
        # Tessl gives a group the solution ID of one of its runs, here the last.
        def task(solution):
            return {"runId": f"run/solve/{solution}/7-1",
                    "metrics": {"tasks": [{"name": "score", "model": "recipe-runner-judge"}]}}
        runs = [{"solutionId": solution, "score": 90} for solution in ("one", "two", "three")]
        attributes = {"scenarios": [{"solutions": [{"id": "three", "assessmentResults": GRADES, "runs": runs}]}],
                      "runMetadata": [task("one"), task("three")]}
        source = self.root / "run.json"
        source.write_text(json.dumps({"data": {"attributes": attributes}}))
        result = subprocess.run(["python3", "scripts/local_screen_judge.py", "--hosted-judges", str(source)],
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no recorded judge", result.stderr)

    def hosted_judges(self, solutions, metadata=()):
        source = self.root / "run.json"
        attributes = {"scenarios": [{"solutions": solutions}], "runMetadata": list(metadata)}
        source.write_text(json.dumps({"data": {"attributes": attributes}}))
        return subprocess.run(["python3", "scripts/local_screen_judge.py", "--hosted-judges", str(source)],
                              capture_output=True, text=True)

    def test_a_scored_group_shares_the_judge_its_own_run_records(self):
        # The group row and the run with the same solution ID are one solution.
        runs = [{"solutionId": "one", "score": 98, "scorerModel": "judge"}]
        result = self.hosted_judges([{"id": "one", "assessmentResults": GRADES, "runs": runs}])
        self.assertEqual((result.returncode, result.stdout), (0, "judge\n"), result.stderr)

    def test_unscored_runs_name_no_judge(self):
        metadata = [{"runId": f"run/solve/{solution}/7-1",
                     "metrics": {"tasks": [{"name": "score", "model": f"recipe-runner-{model}"}]}}
                    for solution, model in (("one", "judge"), ("two", "other"))]
        runs = [{"solutionId": "one", "score": 98},
                {"solutionId": "two", "score": None, "scorerModel": "third"}]
        result = self.hosted_judges([{"id": "one", "assessmentResults": GRADES, "runs": runs}], metadata)
        self.assertEqual((result.returncode, result.stdout), (0, "judge\n"), result.stderr)

    def test_metadata_of_unscored_runs_is_not_read(self):
        metadata = [{"runId": "run/solve/one/7-1",
                     "metrics": {"tasks": [{"name": "score", "model": "recipe-runner-judge"}]}},
                    {"runId": "run/solve/two/7-1", "metrics": {}}]
        runs = [{"solutionId": "one", "score": 98}, {"solutionId": "two", "score": None}]
        result = self.hosted_judges([{"id": "one", "assessmentResults": GRADES, "runs": runs}], metadata)
        self.assertEqual((result.returncode, result.stdout), (0, "judge\n"), result.stderr)

    def test_judge_filters_files_by_their_path_inside_the_work_directory(self):
        # An output directory under a .claude folder must not hide the agent's files.
        self.run_dir = self.root / ".claude" / "out" / "run-1"
        self.assessment = self.run_dir / "assessment.json"
        work = self.run_dir / "work"
        for name, text in {"Main.java": "agent-main", "docs/CLAUDE.md": "agent-notes",
                           "CLAUDE.md": "harness-rules", ".claude/skills/rules.md": "installed-skill",
                           "big.txt": "oversized" + " " * 60000}.items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text(text)
        (self.run_dir / "solver.json").write_text("{}")
        self.grade(reply(GRADES))
        prompt = self.judge.call_args.kwargs["input"]
        self.assertIn("agent-main", prompt)
        self.assertIn("agent-notes", prompt)
        for hidden in ("harness-rules", "installed-skill", "oversized"):
            self.assertNotIn(hidden, prompt)

    def test_usage_evidence_stays_separate_in_summaries(self):
        model = "claude-sonnet-5-5"
        primary = {"outputTokens": 100, "costUSD": 1}
        cases = [
            ({model: primary}, model, "reported"),
            ({"other": primary}, "other", "different"),
            ({model: primary, "helper": {"outputTokens": 5, "costUSD": 0.03}}, model, "primary"),
            ({model: primary, "other": primary}, "unknown", "unknown"),
            ({"other": primary, "third": primary}, "unknown", "unknown"),
            (None, "unknown", "unknown"),
        ]
        for i, (usage, reported, status) in enumerate(cases, 1):
            with self.subTest(usage=usage):
                self.grade(reply(GRADES, usage))
                saved = json.loads(self.assessment.read_text())
                self.assertEqual((saved["judgeReported"], saved["judgeStatus"]), (reported, status))
                path = self.run_dir.parent / f"run-{i + 1}"
                path.mkdir()
                self.assessment.rename(path / "assessment.json")
        summary = self.summary()
        self.assertEqual(summary.count("runs=1"), len(cases))
        self.assertIn("models=other,third", summary)
        self.assertIn(f"models={model},other", summary)
        self.assertIn("models=?", summary)

    def test_percentages_round_down_in_the_console_and_summary(self):
        for points, percent in [(79, 98), (78, 97), (38, 47), (35, 43), (80, 100)]:
            with self.subTest(points=points):
                self.grade(reply([GRADES[0], {**GRADES[1], "score": points - 1}]))
                self.assertIn(f"{points}/80 ({percent}%)", self.console.getvalue())
                self.assertEqual(json.loads(self.assessment.read_text())["score"], percent)
                summary = self.summary()
                self.assertIn(f"mean={percent}\tmin={percent}\tmax={percent}", summary)

    def test_percentage_truncates_the_float_product_as_tessl_does(self):
        (self.root / "criteria.json").write_text(json.dumps({"checklist": [{"name": "Only", "max_score": 100}]}))
        self.grade(reply([{"name": "Only", "max_score": 100, "score": 58, "reasoning": "Example."}]))
        self.assertIn("58/100 (57%)", self.console.getvalue())
        self.assertIn("mean=57\tmin=57\tmax=57", self.summary())

    def test_summary_keeps_the_floored_percentage_of_older_scorer_versions(self):
        # Versions before 3 floored the exact quotient, so 58/100 stays 58 under their label.
        grades = [{"name": "Only", "max_score": 100, "score": 58, "reasoning": "Example."}]
        expected = {"legacy": 58, "1": 58, "2": 58, "2+message": 58, "3": 57, "3+message": 57}
        for number, version in enumerate(expected, 1):
            path = self.run_dir.parent / f"run-{number}"
            path.mkdir(exist_ok=True)
            data = {"assessmentResults": grades}
            if version != "legacy":
                data["scorerVersion"] = version
            (path / "assessment.json").write_text(json.dumps(data))
        lines = self.summary().splitlines()
        for version, percent in expected.items():
            with self.subTest(version=version):
                [line] = [line for line in lines if f"\tscorer={version}\t" in line]
                self.assertIn(f"\tmean={percent}\tmin={percent}\tmax={percent}", line)

    def test_summary_and_judge_agree_at_a_fractional_boundary(self):
        points = [14.8, 15, 15, 10, 14.6, 14.6, 10, 4]
        limits = [15, 15, 15, 10, 15, 15, 10, 5]
        checklist = [{"name": f"Item {i}", "max_score": limit} for i, limit in enumerate(limits)]
        (self.root / "criteria.json").write_text(json.dumps({"checklist": checklist}))
        self.grade(reply([{**item, "score": score, "reasoning": "Example."} for item, score in zip(checklist, points)]))
        self.assertIn("(98%)", self.console.getvalue())
        self.assertIn("mean=98\tmin=98\tmax=98", self.summary())

    def test_malformed_legacy_record_does_not_hide_valid_runs(self):
        self.grade(reply(GRADES))
        path = self.run_dir.parent / "run-2"
        path.mkdir()
        (path / "assessment.json").write_text('{"assessmentResults": [], "judge": "haiku"}')
        result = subprocess.run(
            ["bash", "scripts/local_screen.sh", "--summary"],
            env={**os.environ, "LOCAL_SCREEN_OUT": str(self.root)}, text=True, capture_output=True, check=True,
        )
        self.assertIn("run-2/assessment.json", result.stderr)
        self.assertIn("runs=1\tmean=98", result.stdout)
        self.assertNotIn("legacy", result.stdout)

    def test_summary_averages_the_displayed_scores_without_rounding_to_perfect(self):
        for number, score in enumerate([100, 99.8], 1):
            path = self.run_dir.parent / f"run-{number}"
            path.mkdir(exist_ok=True)
            data = {"assessmentResults": [{**GRADES[0], "score": score, "max_score": 100}]}
            (path / "assessment.json").write_text(json.dumps(data))
        summary = self.summary()
        self.assertIn("mean=99.5\tmin=99\tmax=100", summary)

    def test_summary_keeps_judges_and_scorer_versions_separate(self):
        for number, (judge, version) in enumerate([("haiku", None), ("haiku", "1"), ("other", "1")], 1):
            path = self.run_dir.parent / f"run-{number}"
            path.mkdir(exist_ok=True)
            data = {"assessmentResults": GRADES, "judge": judge}
            if version:
                data["scorerVersion"] = version
            (path / "assessment.json").write_text(json.dumps(data))
        summary = self.summary()
        self.assertEqual(summary.count("runs=1"), 3)
        for label in ("judge=haiku\tscorer=legacy", "judge=haiku\tscorer=1", "judge=other\tscorer=1"):
            self.assertIn(label, summary)

    def test_regrading_reuses_solver_output_and_takes_the_current_scorer_version(self):
        model = {"status": "matched", "deepseek": "one", "tessl": "one"}
        (self.run_dir / "solver-model.json").write_text(json.dumps(model))
        self.assessment.write_text('{"judge":"old"}')
        self.grade(reply(GRADES))
        saved = json.loads(self.assessment.read_text())
        self.assertEqual(saved["solverModel"], model)
        self.assertEqual(saved["judge"], "claude-sonnet-5-5")
        self.assertTrue(saved["scorerVersion"])
        self.assertEqual((self.run_dir / "solver.json").read_text(), "{}")

    def test_malformed_grade_gets_one_retry_and_only_valid_scores_are_saved(self):
        valid = [{**GRADES[0], "score": 0.5}, GRADES[1]]
        self.grade(reply(GRADES[:1]), reply([{**valid[0], "total": 100}, GRADES[1]]))
        self.assertEqual(self.judge.call_count, 2)
        self.assertEqual(json.loads(self.assessment.read_text())["assessmentResults"], valid)

    def test_failed_regrades_preserve_prior_results_outside_the_summary(self):
        for judge in ("old", "other"):
            self.assessment.write_text(json.dumps({"judge": judge, "assessmentResults": GRADES}))
            with self.assertRaisesRegex(SystemExit, "invalid judge reply"):
                self.grade(reply([]), reply([]))
            self.assertFalse(self.assessment.exists())
            self.assertEqual(self.summary(), "")
        backups = self.run_dir.glob("assessment.previous-*.json")
        self.assertEqual({json.loads(path.read_text())["judge"] for path in backups}, {"old", "other"})

    def test_an_invalid_checklist_retires_the_previous_grade(self):
        self.assessment.write_text(json.dumps({"judge": "old", "assessmentResults": GRADES}))
        (self.root / "criteria.json").write_text(json.dumps({"checklist": []}))
        with self.assertRaisesRegex(SystemExit, "nonempty checklist"):
            self.grade()
        self.assertFalse(self.assessment.exists())
        self.assertEqual(self.summary(), "")

    def test_malformed_criteria_retire_the_previous_grade(self):
        self.assessment.write_text(json.dumps({"judge": "old", "assessmentResults": GRADES}))
        (self.root / "criteria.json").write_text("{")
        with self.assertRaises(ValueError):
            self.grade()
        self.assertFalse(self.assessment.exists())
        self.assertEqual(self.summary(), "")

    def test_an_unreadable_work_file_retires_the_previous_grade(self):
        self.assessment.write_text(json.dumps({"judge": "old", "assessmentResults": GRADES}))
        unreadable = self.run_dir / "work" / "Main.java"
        unreadable.write_text("class Main {}")
        read_text = Path.read_text

        def refuse(path, *args, **kwargs):
            if path == unreadable:
                raise PermissionError(f"cannot read {path}")
            return read_text(path, *args, **kwargs)

        with patch.object(Path, "read_text", refuse), self.assertRaises(PermissionError):
            self.grade()
        self.assertFalse(self.assessment.exists())
        self.assertEqual(self.summary(), "")

    def test_invalid_replies_never_create_an_assessment(self):
        invalid = [
            "broken", "null", "{}", '{"result":null}', '{"result":"```"}',
            reply([]), reply(GRADES[:1]), reply(GRADES * 2), reply(GRADES[::-1]),
            reply([None, GRADES[1]]), reply([GRADES[0], GRADES[0]]),
        ]
        for field, values in {
            "name": ["unrelated"],
            "max_score": [True, "1", 2, 0, float("inf")],
            "score": [None, True, "1", -1, 2, 10**500, float("nan"), float("inf")],
            "reasoning": [None, 1, "", "  "],
        }.items():
            invalid.append(reply([{k: v for k, v in GRADES[0].items() if k != field}, GRADES[1]]))
            invalid.extend(reply([{**GRADES[0], field: value}, GRADES[1]]) for value in values)
        for response in invalid:
            with self.subTest(response=response):
                with self.assertRaisesRegex(SystemExit, "invalid judge reply"):
                    self.grade(response, response)
                self.assertEqual(self.judge.call_count, 2)
                self.assertFalse(self.assessment.exists())
