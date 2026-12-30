# Release closure agent

A small service that reacts when the build of your main branch fails. It asks a model for a patch,
tests that patch in a throwaway git worktree, and opens a draft pull request if the tests pass.
If it cannot get there in a few attempts, it opens an issue so a person takes over.

## How it works

1. GitHub sends a signed `workflow_run` webhook. Only failed push builds of the main branch count.
2. The agent runs the tests at the failing commit. If the failure does not reproduce, it calls a person.
3. The model gets the log and the related files. It returns text only; it has no tools and no access.
4. The patch is applied in a new worktree, checked against the rules below, committed, then tested.
5. The tested commit is pushed to a new `rca/fix-...` branch as a draft pull request.

## What it refuses

| Rule | Why |
| --- | --- |
| It never pushes to main and never force-pushes | A person merges |
| Edits only in allowed directories; no workflows, build config, `conftest.py`, dotfiles, links or deletions | A log can carry instructions for the model, so the limits are in code, not in the prompt |
| Existing tests cannot be changed, only new test files added | Otherwise the easy fix is to weaken the test |
| At most 5 files and 200 lines | A person has to be able to review it |
| Every test that ran before must still run, and none may be newly skipped | Exit code 0 alone proves little |
| At most 3 attempts per commit, counted across restarts | Then a person is called |

Each step is written to an append-only SQLite log, including the patch (known secret formats are
masked). Read it with `python -m release_closure log`.

## Run the demo

Needs Python 3.12+, git and a virtual environment (the agent hides user-level packages from the tests
it runs). It uses a fake model and a local repository; no network or keys.

    pip install -r requirements-dev.txt
    python -m demo      # one build gets fixed, one hostile log is refused and escalated
    python check.py     # linter, tests and demo: the only gate, run it before each commit

## Run it for real

Copy `config.example.toml` to `config.toml`, give the agent its own clone, set the three environment
variables named there, put HTTPS in front, and run `python -m release_closure serve`. Use a token
limited to one repository (contents, pull requests and issues: write; actions: read) and protect main.

## Limits

- The worktree is not a sandbox. Proposed code runs as the agent's user, without its tokens in the
  environment, but it can reach the disk and the network. Set `test_command` to start a container.
- Pushing the proposal branch can start your CI on it before anyone reviews it. Keep secrets out of
  workflows that run on every branch.
- Passing tests do not prove a fix is right. A patch can still special-case a test. Review it.
- One repository, one worker. The path and test rules assume Python and a JUnit XML report.
- It handles failed builds only, not failed deployments.
- The GitHub and model adapters are tested against fakes, not against the live services.

## History

The first version (March 2026) wrote the model's files and pushed them, to main by default, without
running tests. It also covered Nomad deployments and rollback. This version (December 2026) replaces
that flow and drops the deployment part. Nothing in this repository shows that either version ran in
production.
