# Local Screening With DeepSeek

## Scope

Run the local screen when the user chooses it or when Tessl blocks hosted runs.
Check availability as described in [Workflow](workflow.md). Use hosted results for
benchmark claims, release decisions and the registry score.

## Check the solver version

Run `python3 scripts/check_screen_model.py` for a free check. The screen runs it
automatically before each run, including the baseline. It reads Tessl's current
default from `tessl eval run --list-agents` and the revision behind `deepseek-flash`
from [DeepSeek's model page](https://api-docs.deepseek.com/quick_start/pricing/).
The alias moves when DeepSeek rolls out a release. It does not pin that release.

- **Matched** means both sources named the same dated revision at the start of the run.
- **Approximate** requires the user's approval. Prefix each approved invocation with
  `LOCAL_SCREEN_ALLOW_NEWER=1`. The script checks [DeepSeek's release dates](https://api-docs.deepseek.com/updates/)
  and allows a newer revision of the same model. It still stops for an older version,
  another model or an unknown mapping. If the check fails, report why and continue
  authorized hosted checks when available.
- **Unverified** marks older results without a model record.

Each run saves both revisions and the status in `solver-model.json`. The judge copies
them into `assessment.json`. Summaries separate each pair. Use the same pair across
arms and repeat the earlier arm if the alias changed. Use approximate runs for tuning
and verify placement with Tessl. Exclude unverified runs from comparisons.

## Select and check the judge

When you have a recent hosted run for the same suite, use its recorded judge.
Save the JSON outside the work directory. Only the scorer ID goes to the judge.

```bash
mkdir -p .local-screen
tessl eval view "$run_id" --json > .local-screen/tessl-run.json
export LOCAL_SCREEN_TESSL_RUN="$PWD/.local-screen/tessl-run.json"
python3 scripts/local_screen_judge.py --judge-model
```

The last command prints the requested model without running the judge. An explicit
`LOCAL_SCREEN_JUDGE` takes priority. Otherwise the script reads the judge of each scored
run. Tessl reports name it in the run's `score` task under `runMetadata`, as
`recipe-runner-<model>`, keyed by the run's solution ID. A group's `id` is the solution ID
of one of its runs, and the group and that run share their judge records. A group-level
`assessmentMetadata.scorerModel`, where a report has one, covers every run in the group,
and a run can also carry its own `scorerModel`. Unscored runs are ignored. If the file is
unreadable or the scored runs name no judge or several different judges, the screen stops
before the solver runs. Any scored run without a judge record also requires an explicit
override, even if other runs name a judge. `python3 scripts/local_screen_judge.py --hosted-judges "$LOCAL_SCREEN_TESSL_RUN"`
prints the judges of the scored runs, comma-separated.

With neither variable set, the script requests `claude-sonnet-5-5`, a scorer observed
on Tessl. Tessl can change models. Check a fresh run when available.

The summary groups scores by the requested judge, the model reported in the Claude
CLI's `modelUsage` and the evidence for it. The `models` column lists the reported
IDs, so ambiguous calls stay separate from runs with no usage data. The `judge-status`
column distinguishes five cases.

- `reported` means the CLI named only the requested model.
- `primary` means the CLI named the requested model and smaller calls. Combined extra
  usage was at most 10% of the requested model's output tokens and cost wherever
  those measures were available. This is an estimate.
- `different` means the CLI named only a different model. Check the requested ID and
  account access before comparing runs.
- `unknown` means usage was missing or ambiguous.
- `unrecorded` marks results from older scripts.

Keep runs with different evidence separate. Even when both model names agree, local
scores are estimates. Claude Code runs the solver with restricted tools and installs
the skill in the work directory. Tessl controls the hosted environment, grading
instructions and plugin installation.

## Replay a hosted run

`scripts/replay_hosted.py` downloads the scored solutions of one hosted run, grades each with
`scripts/local_screen_judge.py` and prints the hosted and local scores side by side, with every
item where the two grades differ. Use it in two cases:

- Before changing a criterion. Edit `criteria.json`, then replay a run that used the old rubric
  to see how the edit grades real solutions. The report warns for each scenario whose checklist
  differs from the rubric stored in the run. A changed `context` gets its own warning. The
  local judge does not read `context`, so an edit to it alone leaves the judge prompt as it
  was. The report also warns when `task.md` differs from the hosted task, because the
  solutions answered the hosted one.
- After Tessl changes its judge model. Replay a run graded by the old judge with `--judge` set
  to the new one to see which items the new judge reads differently.

```bash
python3 scripts/replay_hosted.py "$run_id" --scenario <scenario> --repeats 3
```

The first argument is a run ID or a saved `tessl eval view --json` report. The script finds
each scenario by its folder name in `evals/`, `evals-reference/` and `evals-regression/`, and
skips scenarios this repository no longer has. When the hosted path names
`evals-reference/` or `evals-regression/` and that suite has the folder, it uses that one.
`scripts/run_eval_suite.sh` stages every suite under `evals/`, so that path names no suite. If
two suites then hold the same folder name, the script stops before grading and names both. It
looks for a folder only when the scenario has a run to grade under the `--scenario` and `--arm`
filters. When one replay grades the same folder name from two suites, each line and warning
names the suite, and each suite gets its own summary line.
Without `--judge` it uses the judge recorded for the solutions it replays and ignores
`LOCAL_SCREEN_JUDGE`. A grade that the requested judge did not verifiably give is flagged on
its line and left out of the summary. A `primary` status is an estimate from usage totals.
The requested model accounts for at least about 90% of the usage, beside a small helper call.
The replay counts those grades with the `reported` ones and says how many it counted. The
screen summary still keeps each status in its own row. The script replays only
completed runs of the `baseline` and `usage-spec` variants. `--repeats` grades each solution
several times and reports the largest spread. Output goes to a new directory under the system
temp dir unless `--out` names another one outside the checkout. Each run is staged in
`<arm>/<scenario>/run-N/` there, which `scripts/local_screen.sh --summary` reads, or in
`<arm>/<suite>.<scenario>/run-N/` when two suites of the replay share the folder name. A run
fetched by ID is saved as `report-<run-id>.json`. A reused `--out` stops the replay when a
file or directory it would write through is a symlink. Use an output directory for one replay
at a time, and a separate one for each of two replays whose suites hold a folder with the same
name, because a later replay adds its runs to the folder the earlier one staged. A replay spends
no Tessl credits. Every grade is one call to the judge model on your Claude login, two when the
first answer is malformed. `--jobs` sets how many grades run at once, 4 by default.

## Setup

1. Create an API key at <https://platform.deepseek.com/> and add credit.
   Check [DeepSeek pricing](https://api-docs.deepseek.com/quick_start/pricing/)
   and the selected judge's cost before starting a large batch.
2. Store the key alone, with no comment line and no trailing text, in `~/deepseek-api-key` and
   make it private:

   ```bash
   chmod 600 ~/deepseek-api-key
   ```

   Set `DEEPSEEK_API_KEY_FILE` to use another path. The scripts read the file at run time. Never
   paste the key into a shell profile, a commit, a transcript, or an issue.
3. Make sure `claude`, `jq`, and `python3` are on `PATH`, and that `claude` is logged in with the
   account that will pay for the judge calls. The judge reads no user settings, so a login that
   lives only in `~/.claude/settings.json` (an `apiKeyHelper`, or an `env` block with
   `ANTHROPIC_API_KEY` or a provider's variables) does not reach it; export those variables in
   the shell instead. Check access to the requested judge before screening.
4. Leave `CLAUDECODE` and every other Claude Code variable alone. The scripts isolate the solver
   with its own `CLAUDE_CONFIG_DIR` under the output directory, so the DeepSeek key never touches
   the regular Claude login and the regular login never leaks into the solver.

## Running

All commands run from the repository root. Output goes to `.local-screen/<mode>/<scenario>/run-N/`
(gitignored); set `LOCAL_SCREEN_OUT` to put it elsewhere, for example when comparing two skill
versions.

```bash
# baseline arm, no skill: the arm that decides suite placement
scripts/local_screen.sh -x -n 2 -p 4 evals-reference/<scenario>

# with the skill from the working tree copied into the agent's .claude/skills/
scripts/local_screen.sh -x -m skill -n 2 -p 4 evals/*/ evals-reference/*/

# more runs for a scenario whose two runs disagree
scripts/local_screen.sh -x -n 4 -s 3 evals-reference/<scenario>  # runs 3 to 6

# one line per scenario, solver pair, judge and scorer version
scripts/local_screen.sh --summary
scripts/local_screen.sh --summary -m skill
```

What one run does:

1. Creates an empty work directory, installs the scenario's files the way Tessl does (directory
   fixtures from `scenario.json`, then `resources/`, then `setup.sh` run in that directory; commit
   fixtures are not supported locally), and passes the scenario's `task.md` as the prompt (skill
   mode also copies the one skill under `skills/` into `.claude/skills/` of that directory and
   prefixes the prompt with one line asking the agent to use it). An existing run directory is
   never deleted; rerun with `-s` and new run numbers. A path in `scenario.json` must be relative
   with no `..`, and a fixture may hold no symlinks, so nothing is copied outside the work
   directory. Setup scripts run on this machine with your account, so they run only with `-x`;
   without it a scenario that has one stops with a message. Pass `-x` for scenarios you wrote,
   and read `setup.sh` first in a scenario from someone else. The script runs with an empty
   environment apart from `PATH` and a temporary `HOME`, which keeps this script's variables out
   of it, but it can still read any file your account can.
2. Runs `claude -p --model deepseek-flash` with `ANTHROPIC_BASE_URL=https://api.deepseek.com/anthropic`
   and the key from the file, `--max-turns 40`, a 15-minute timeout, JSON output saved as
   `solver.json`. The runner records the solver's process status in `solver.exit`.
   A new run needs a zero exit and a completed result with a string message.
   The message can be empty when the solver wrote files. A timeout, an unfinished
   or failed response, or a nonzero exit skips grading and excludes the attempt
   from summaries. Diagnostics omit provider output.
   Pick a fresh run number with `-s` to retry the solver. The solver runs with `--restricted --permission-mode acceptEdits
   --permission-prompts none`: it has no Bash or web tool, its file tools cannot leave the work
   directory, and anything that would ask for permission is denied. A scenario prompt from an
   untrusted contribution therefore cannot read the key file or any other host file through the
   agent; the key reaches only the DeepSeek API call. The agent cannot compile either, which
   matches Tessl's judge grading the files as written.
3. Calls `scripts/local_screen_judge.py`, which sends the task, the checklist from `criteria.json`,
   and every file in the work directory to the judge: the installed fixture files and the files
   the agent wrote. It skips symlinks, `.class` files, anything under `.claude/` or `.git/`
   inside the work directory, the work directory's own `CLAUDE.md` (the harness's copy of the
   rules), and files over 60,000 bytes, and redacts the API key if the agent
   copied it anywhere. The judge runs in an empty directory with tools, MCP servers,
   slash commands and auto-memory disabled. It uses `--setting-sources local` to keep
   your settings out of grading. It uses your regular Claude login and saves
   the item scores as `assessment.json` in the same shape as one Tessl solution, with the
   percentage in `score`. The agent's
   final message is left out, because Tessl's judge grades only the files: a task that asks for
   an explanation is only satisfied by an explanation in a file. Set
   `LOCAL_SCREEN_JUDGE_MESSAGE=1` to include the message when comparing with an older run. The
   console shows the total and one `lost` line per item that lost points, with the judge's reason.

Start with a small batch. Check usage and available memory before increasing parallelism
with `-p`. Solver and judge calls use separate accounts by default.

## Reading The Output

The judge must return one grade per checklist item, in order, with the same name and
maximum, a score between zero and that maximum, and a reason. A malformed reply triggers
one retry. If both replies fail validation, grading stops without writing a new assessment.

Each run rounds its percentage down. For example, 79 out of 80 displays as 98%.
The script computes it as Tessl does, `int(earned / maximum * 100)` in floating point,
so 58 out of 100 displays as 57%. Scorer versions before 3 floored the exact quotient, so
the summary keeps showing their 58 out of 100 as 58%.
The summary averages the displayed percentages, so 99% and 100% give a mean of 99.5%.
Each assessment records the judge and `scorerVersion`. The summary separates these
groups and labels older assessments without a version as `legacy`. It reports malformed
assessments and excludes them from the totals. Legacy scores lack a check against the
original checklist. Regrade them before comparing runs. Including the final
message adds `+message` to the version. Compare runs within a group.

### Regrade a saved run

Use the same task, criteria and solver files. Run this from the repository root after
setting `scenario` to the original scenario directory. Select the arm and run number
you want to regrade. This spends one judge call plus a retry for a malformed reply.
Once the solver output passes its check, and before the script selects the judge or reads
the key, the agent's files, the task or the criteria, it saves any previous assessment as
`assessment.previous-<id>.json`. Each backup has a unique name. The summary reads only
`assessment.json`, so a failed regrade leaves the run out of the summary, even when it
fails on a broken `criteria.json` or an unreadable file.
Regrading leaves the solver output intact. A failed solver attempt stays excluded
even if an earlier judge saved a score. Older runs without an exit status still
support grading from saved files with an empty JSON object in `solver.json`.
Summaries keep older assessment-only exports where no solver record exists.

```bash
scenario='evals-reference/<scenario>'
mode=baseline
run="${LOCAL_SCREEN_OUT:-.local-screen}/$mode/${scenario##*/}/run-1"
python3 scripts/local_screen_judge.py "$scenario" "$run" "" "$mode"
scripts/local_screen.sh --summary -m "$mode"
```

### Estimate placement

For matched runs, use the baseline arm to estimate placement.

| Baseline over the runs | Placement |
| --- | --- |
| 98 to 100 in every run | `evals-regression/` |
| at least 30 points under 100 | `evals/` candidate, once the skill arm reaches 100 (the repo's with-context rule) |
| anything else | `evals-reference/` |

Rerun a scenario four to six times before trusting a mean when two runs differ by more than ten
points; several scenarios are bimodal (the solver either writes the pipeline or writes a loop).
Read the `lost` lines, not only the totals: they say what the solver did, which is the raw material
for both scenario fixes and skill fixes.

Keep the explicit-invocation finding in mind. On this solver, a prompt that names the skill
primes the code shape the skill teaches even without the skill, so an explicit variant of a
failing natural scenario can score far higher unaided. Screen an explicit scenario in its explicit
form; do not infer its baseline from a natural variant.

Record local numbers in the suite's `NUMBERING.md` as local screening results, with run counts
and ranges. Do not present them as hosted evidence anywhere.

## Tuning The Skill Against It

1. Run the skill arm over `evals/` and `evals-reference/` and collect every `lost` line.
2. For each loss, decide whether the skill is missing a rule or the scenario is unfair. A rule
   goes into the skill only when it is one the maintainer wants in every project, written in the
   skill's own words. Never copy a checklist description, a scenario's type or method names, or a
   scenario-specific hint into the skill; that is cheating, and it also stops working on the next
   scenario of the same kind.
3. Change the skill, then rerun the skill arm with `-n 3` on the scenarios that lost points and on
   a sample of regression scenarios, with `LOCAL_SCREEN_OUT` pointing to a fresh directory so the
   two versions can be compared side by side.
4. Run a fresh baseline if either solver revision, the task or the criteria changed.
   Edits to the skill alone leave the baseline valid.
5. When every main scenario scores 100 with the skill locally, run the main suite on Tessl with
   both variants (`scripts/run_eval_suite.sh main`) as the hosted confirmation, and follow
   [Evals](evals.md) for what the hosted result must show before a release.

## References

- [Evals](evals.md)
- [Workflow](workflow.md)
