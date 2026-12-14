import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


class FailedSolverTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        scripts = self.root / "scripts"
        scripts.mkdir()
        (self.root / "skills" / "example").mkdir(parents=True)
        for name in ("local_screen.sh", "local_screen_judge.py"):
            (scripts / name).write_bytes(Path("scripts", name).read_bytes())
        (scripts / "check_screen_model.py").write_text("print('{}')")
        self.scenario = self.root / "case"
        self.scenario.mkdir()
        (self.scenario / "task.md").write_text("Test")
        self.items = [{"name": "example", "max_score": 1, "score": 1, "reasoning": "Example."}]
        (self.scenario / "criteria.json").write_text(json.dumps({"checklist": self.items}))
        (self.root / "key").write_text("private-value")
        fake = self.root / "claude"
        fake.write_text("""#!/bin/bash
if [[ "$*" == *"--model deepseek-flash "* ]]; then
    echo "$SOLVER_JSON"
    echo "private-value" >&2
    exit "$SOLVER_EXIT"
fi
touch "$LOCAL_SCREEN_OUT/judge-called"
exit 1
""")
        fake.chmod(0o700)
        self.env = {**os.environ, "LOCAL_SCREEN_OUT": str(self.root), "LOCAL_SCREEN_JUDGE": "stub",
                    "PATH": str(self.root) + os.pathsep + os.environ["PATH"],
                    "DEEPSEEK_API_KEY_FILE": str(self.root / "key")}

    def invoke(self, *args):
        (self.root / "judge-called").unlink(missing_ok=True)
        result = subprocess.run(args, env=self.env, cwd=self.root, text=True, capture_output=True)
        self.assertNotIn("private-value", result.stdout + result.stderr)
        self.assertFalse((self.root / "judge-called").exists())
        return result

    def test_solver_failures_never_reach_the_judge_or_the_summary(self):
        for i, (code, payload) in enumerate([
            (1, '{"subtype":"success","result":"done"}'),
            (124, '{"is_error":false,"result":"done"}'),
            (0, '{"is_error":true,"result":"private-value"}'),
            (0, '{"subtype":"error_max_turns","is_error":false,"result":"private-value"}'),
            (0, '{"subtype":"failed","result":"private-value"}'),
            (0, '{"type":"error","error":"private-value"}'),
            (0, '{"status":"failed","result":"private-value"}'),
            (0, '{"type":"result","errors":["private-value"],"result":"private-value"}'),
            (0, '{"success":false,"result":"private-value"}'),
            (0, '{"type":"assistant","result":"private-value"}'),
            (0, '{"session_id":"abc"}'),
            (0, '{"type":"result","result":null}'),
            (0, '{}'),
            (0, 'private-value'),
        ], 1):
            with self.subTest(code=code, case=i):
                self.env.update(SOLVER_EXIT=str(code), SOLVER_JSON=payload)
                run = self.root / "baseline" / "case" / f"run-{i}"
                result = self.invoke("bash", "scripts/local_screen.sh", "-n", "1", "-s", str(i), "case")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual((run / "solver.exit").read_text().strip(), str(code))
                self.assertFalse((run / "assessment.json").exists())
                self.assertFalse((run / "solver.err").exists())
                # An older version already graded a failed attempt. Keep the file for inspection.
                saved = json.dumps({"assessmentResults": self.items})
                (run / "assessment.json").write_text(saved)
                retry = self.invoke("python3", "scripts/local_screen_judge.py", "case", str(run))
                self.assertNotEqual(retry.returncode, 0)
                self.assertEqual((run / "assessment.json").read_text(), saved)
                self.assertEqual(self.invoke("bash", "scripts/local_screen.sh", "--summary").stdout, "")

    def test_completed_runs_with_empty_or_nonempty_messages_still_count(self):
        for i, solver in enumerate([{"result": "done"}, {"type": "result", "subtype": "success", "result": ""}]):
            run = self.root / "baseline" / "case" / f"run-{i}"
            run.mkdir(parents=True)
            (run / "solver.exit").write_text("0")
            (run / "solver.json").write_text(json.dumps(solver))
            (run / "assessment.json").write_text(json.dumps({"assessmentResults": self.items}))
        self.assertIn("runs=2", self.invoke("bash", "scripts/local_screen.sh", "--summary").stdout)

    def test_interrupted_solver_cannot_be_regraded(self):
        run = self.root / "baseline" / "case" / "run-1"
        run.mkdir(parents=True)
        (run / "solver.exit").write_text("pending")
        (run / "solver.json").write_text('{"subtype":"success","result":"done"}')
        (run / "assessment.json").write_text(json.dumps({"assessmentResults": self.items}))
        retry = self.invoke("python3", "scripts/local_screen_judge.py", "case", str(run))
        self.assertNotEqual(retry.returncode, 0)
        self.assertEqual(self.invoke("bash", "scripts/local_screen.sh", "--summary").stdout, "")

    def test_legacy_summary_ignores_error_json_but_keeps_saved_work(self):
        for i, solver in enumerate([None, {}, {"subtype": "success"}, {"is_error": True}, {"subtype": "failed"}]):
            run = self.root / "baseline" / "case" / f"run-{i}"
            run.mkdir(parents=True)
            if solver is not None:
                (run / "solver.json").write_text(json.dumps(solver))
            (run / "assessment.json").write_text(json.dumps({"assessmentResults": self.items}))
        summary = self.invoke("bash", "scripts/local_screen.sh", "--summary")
        self.assertIn("runs=3", summary.stdout)
        self.assertIn("run-3", summary.stderr)
        self.assertIn("run-4", summary.stderr)
