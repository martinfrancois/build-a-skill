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

The harness differs from Tessl in three ways. The agent runs in Claude Code in restricted mode
(no Bash, no web, file tools confined to the work directory, edits accepted, 40 turns); Tessl runs
its own harness. The grader is Claude
Haiku with the scenario's `criteria.json` in the prompt; Tessl grades with its own judge. The
skill mode copies the one skill under `skills/` into `.claude/skills/` and tells the agent to use it; Tessl's
with-context arm installs the plugin. Expect a few points of drift per scenario on Tessl, in both
directions.

## Setup

1. Create an API key at <https://platform.deepseek.com/> and add credit. A run costs one to two US
   cents. DeepSeek halves the price in its off-peak window; the current window is on
   <https://api-docs.deepseek.com/quick_start/pricing/>.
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
   the shell instead. The judge defaults to Haiku; set `LOCAL_SCREEN_JUDGE` to pick another
   model.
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
   `solver.json`. The solver runs with `--restricted --permission-mode acceptEdits
   --permission-prompts none`: it has no Bash or web tool, its file tools cannot leave the work
   directory, and anything that would ask for permission is denied. A scenario prompt from an
   untrusted contribution therefore cannot read the key file or any other host file through the
   agent; the key reaches only the DeepSeek API call. The agent cannot compile either, which
   matches Tessl's judge grading the files as written.
3. Calls `scripts/local_screen_judge.py`, which sends the task, the checklist from `criteria.json`,
   and every file in the work directory to the judge: the installed fixture files and the files
   the agent wrote. It skips symlinks, `.class` files, anything under `.claude/` or `.git/`,
   files named `CLAUDE.md`, and files over 60,000 bytes, and redacts the API key if the agent
   copied it anywhere. The judge runs from an empty directory with `--setting-sources local` and
   auto-memory off, so your own `CLAUDE.md`, the project's, and your saved memories stay out of
   the grading, as they stay out of Tessl's; it still uses your regular Claude login. It saves
   the item scores as `assessment.json` in the same shape as one Tessl solution. The agent's
   final message is left out, because Tessl's judge grades only the files: a task that asks for
   an explanation is only satisfied by an explanation in a file. Set
   `LOCAL_SCREEN_JUDGE_MESSAGE=1` to include the message when comparing with an older run. The
   console shows the total and one `lost` line per item that lost points, with the judge's reason.

Six parallel runs are fine on an ordinary developer machine; each solver run is one `claude`
process waiting on the network. A full pass over fifty scenarios, two runs each, takes about
twenty minutes and under two dollars.

## Reading The Output

The judge must return one grade per checklist item, in order, with the same name and
maximum, a score between zero and that maximum, and a reason. A malformed reply triggers
one retry. If both replies fail validation, grading stops without writing a new assessment.

Each run rounds its percentage down. For example, 79 out of 80 displays as 98%.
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
Before calling the judge, the script saves any previous assessment as
`assessment.previous-<id>.json`. Each backup has a unique name. The summary reads
only `assessment.json`, so a failed regrade leaves the run out of the summary.
Regrading leaves the solver output intact.

```bash
scenario='evals-reference/<scenario>'
mode=baseline
run="${LOCAL_SCREEN_OUT:-.local-screen}/$mode/${scenario##*/}/run-1"
python3 scripts/local_screen_judge.py "$scenario" "$run" "${LOCAL_SCREEN_JUDGE:-haiku}" "$mode"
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
