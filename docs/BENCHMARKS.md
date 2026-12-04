# Benchmarks

Raw results of every run, including failed and aborted ones, are in [benchmarks/results.md](../benchmarks/results.md). This page explains the method and the comparison made for 2.0.

## Method

Eleven small Python tasks, from fixing one function to a feature across four modules and a security fix. Each has a prompt, starting code with a few visible tests, and hidden tests.

- The hidden tests are copied in after the agent has ended. A task is solved only if all of them pass.
- The workspace is treated as hostile when grading: its `conftest.py` and pytest configuration are ignored, and a module that shadows pytest fails the task.
- The untouched starting code is graded too. It solves none of the tasks.
- The three newest tasks have reference solutions in `benchmarks/solutions`, and a test checks that they pass.
- Both architectures get the same tools, sandbox, model, limits and prompts.

Besides solved tasks, the runner records runs that ended as `finished` with wrong code, visible tests that passed before and fail afterwards, findings of Ruff, Bandit and the credential scan in changed lines, steps, time, tokens and estimated cost. It also records the model, settings, sandbox image, pytest version and commit.

## Single agent and multi-agent, 4 December 2026

`qwen3:8b` through Ollama on a laptop with an 8 GB GPU, one attempt per task, commit `8386fa6`:

| | Single agent | Multi-agent |
|---|---|---|
| Solved | 3 of 11 | 3 of 11 |
| Finished, but wrong | 2 | 2 |
| Visible tests broken | 2 | 2 |
| Security findings | 0 | 0 |
| Other findings | 14 | 10 |
| Average steps | 20.2 | 31.3 |
| Average time | 290 s | 916 s |
| Average tokens | 76,454 | 181,988 |
| Cost | $0 | $0 |

**What this shows.** With this model the multi-agent workflow did not solve more tasks, and it took about three times as long. One attempt per task is also far too few to tell a small difference from chance. The tasks they solved differ: both solved `03_lru_cache` and `05_word_frequency`, only the multi-agent run solved `04_median_bug`, and only the single agent solved `08_token_bucket`.

**What it doesn't show.** An 8B model is a weak basis for every role: it misdiagnoses failures and raises wrong review comments. Whether separate roles pay off with a strong model was not measured, because that needs paid API credit. This is also why the command line still uses the single agent unless you pass `--multi`.

Times are rough. The model ran partly on the CPU, other programs were in use, and the laptop slowed down when hot.

From the traces, which the [demo](https://saipavanavsp.github.io/devpilot/) replays:

- In `02_roman_numerals` the tester wrote a test that caught a real bug the project's own tests missed. The model could not fix it in three repairs, so the run ended as `unverified`.
- In `06_merge_intervals` and `08_token_bucket` neither the new tests nor the reviewer noticed the mistake, and the run ended as `finished` with wrong code. This is the failure an approver has to catch.

## Earlier runs

| Date | Setup | Result |
|---|---|---|
| 30 October 2026 | 8 tasks, 3 attempts, single agent, `qwen3:8b`, 40 steps, 32k context | 4 of 22 completed attempts |
| 15 October 2026 | 2 tasks, 1 attempt, single agent, Gemini Flash models | 2 of 2, a smoke test and no success rate |

They used different tasks and limits, so they can't be compared with the table above.

## Running it

```bash
python benchmarks/run_benchmark.py --architecture both --repeats 3
python benchmarks/run_benchmark.py --architecture multi --tasks 04 10
```

The settings come from `.env` as usual. To compare providers, run it once per provider. With a paid model, set `DEVPILOT_MAX_COST_USD` first; it limits each attempt. Results are appended to `benchmarks/results.md`, and a JSON report is written to the runs directory.
