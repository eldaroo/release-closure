# Release Closure Agent

An autonomous CI/CD supervisor that monitors a GitHub repository and ensures every push
reaches a healthy production state without developer intervention.

---

## System Overview

The Release Closure Agent (RCA) is a persistent background service that:

1. Listens for GitHub webhook events (push, pull_request, workflow_run, check_run)
2. Tracks the full CI/CD lifecycle for every relevant event
3. When a failure occurs: collects logs, invokes Claude API to analyze and generate fixes
4. Commits fixes, pushes, and re-triggers the pipeline (TDD-first)
5. Verifies Nomad deployment health post-deploy
6. Escalates to the developer only when retry budget is exhausted or safety is at risk

---

## Quick Start

```bash
cp config/settings.example.yaml config/settings.yaml
# fill in secrets
pip install -r requirements.txt
python -m src.main
```

---

## Architecture

```
GitHub Repo
    │
    │  webhooks (push / PR / workflow_run / check_run)
    ▼
┌─────────────────────────────────────────────────────┐
│                 Webhook Listener                     │
│          (FastAPI, HMAC-SHA256 validation)           │
└──────────────────────┬──────────────────────────────┘
                       │
                       ▼
┌─────────────────────────────────────────────────────┐
│                  Event Queue                         │
│         (asyncio.Queue, persistent SQLite)           │
└──────────────────────┬──────────────────────────────┘
                       │
                       ▼
┌─────────────────────────────────────────────────────┐
│               State Machine Worker                   │
│   Idle → EventReceived → CIRunning → CIFailed →     │
│   FixingCI → DeployRunning → DeployFailed →          │
│   NomadAllocationFailure → PostDeployVerification →  │
│   RecoveryLoop → Escalate                            │
└──────┬───────────────┬──────────────────────────────┘
       │               │
       ▼               ▼
┌────────────┐  ┌──────────────────────────────────────┐
│  GitHub    │  │           Repair Engine               │
│  Actions   │  │  1. Collect CI + Nomad logs           │
│  Monitor   │  │  2. Fingerprint failure               │
└────────────┘  │  3. Claude API → write failing test   │
                │  4. Claude API → implement minimal fix │
                │  5. git commit + push                  │
                │  6. Re-trigger pipeline                │
                └──────────────────────────────────────┘
                       │
                       ▼
┌─────────────────────────────────────────────────────┐
│              Nomad Monitor                           │
│  job status / allocation health / log parsing        │
└──────────────────────┬──────────────────────────────┘
                       │
                       ▼
┌─────────────────────────────────────────────────────┐
│           Post-Deploy Verifier                       │
│  health endpoint / API smoke tests / rollback        │
└──────────────────────┬──────────────────────────────┘
                       │
                       ▼
┌─────────────────────────────────────────────────────┐
│            Escalation Manager                        │
│  Slack/email notification + full diagnostic bundle   │
└─────────────────────────────────────────────────────┘
```
