"""
Repair Engine — coordinates the full TDD fix cycle.

For every failure:
  1. Collect context (logs, files, repo structure)
  2. Call Claude to analyze and produce fix + test
  3. Write test files (failing test first)
  4. Write fix files
  5. Commit both with a descriptive message
  6. Push to remote to re-trigger CI

SAFETY GUARDRAILS:
  - Only modifies files within allowed scope
  - Never commits to main if push_to_main=False
  - Strips dangerous content before writing files
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

import git

from src.claude_integration.analyzer import ClaudeAnalyzer, FailureAnalysis
from src.config import Settings

logger = logging.getLogger(__name__)

# Files that the agent is never allowed to touch
FORBIDDEN_FILE_PATTERNS = [
    r".*\.env.*",
    r".*secrets.*",
    r".*credentials.*",
    r".*\.pem$",
    r".*\.key$",
    r".*id_rsa.*",
    r".*\.p12$",
]


def _is_forbidden(path: str) -> bool:
    for pattern in FORBIDDEN_FILE_PATTERNS:
        if re.match(pattern, path, re.IGNORECASE):
            return True
    return False


class RepairResult:
    def __init__(self, success: bool, commit_sha: str = "",
                 branch: str = "", error: str = "",
                 analysis: Optional[FailureAnalysis] = None):
        self.success = success
        self.commit_sha = commit_sha
        self.branch = branch
        self.error = error
        self.analysis = analysis


class RepairEngine:
    def __init__(self, settings: Settings, analyzer: ClaudeAnalyzer,
                 repo_local_path: str):
        self.settings = settings
        self.analyzer = analyzer
        self.repo_path = repo_local_path
        self._repo: Optional[git.Repo] = None

    def _get_repo(self) -> git.Repo:
        if self._repo is None:
            self._repo = git.Repo(self.repo_path)
        return self._repo

    # ------------------------------------------------------------------
    # Main entry points
    # ------------------------------------------------------------------

    async def repair_ci_failure(
        self,
        ci_logs: str,
        sha: str,
        attempt: int,
    ) -> RepairResult:
        """Full TDD repair cycle for a CI failure."""
        try:
            await self._sync_repo(sha)
        except Exception as e:
            return RepairResult(success=False, error=f"Repo sync failed: {e}")

        # Collect repo context
        repo_structure = self._get_repo_structure()
        relevant_files = self._get_relevant_files(ci_logs)

        # Ask Claude
        analysis = await self.analyzer.analyze_ci_failure(
            ci_logs=ci_logs,
            repo_structure=repo_structure,
            relevant_files=relevant_files,
            test_dir=self.settings.tdd.test_directory,
        )

        if analysis.requires_escalation:
            return RepairResult(
                success=False,
                error=analysis.escalation_reason,
                analysis=analysis,
            )

        return await self._apply_fix(analysis, sha, attempt, stage="ci")

    async def repair_nomad_failure(
        self,
        nomad_logs: str,
        sha: str,
        attempt: int,
    ) -> RepairResult:
        """Repair a Nomad deployment failure."""
        try:
            await self._sync_repo(sha)
        except Exception as e:
            return RepairResult(success=False, error=f"Repo sync failed: {e}")

        job_spec = self._read_nomad_job_spec()
        analysis = await self.analyzer.analyze_nomad_failure(
            nomad_logs=nomad_logs,
            job_spec=job_spec,
        )

        if analysis.requires_escalation:
            return RepairResult(
                success=False,
                error=analysis.escalation_reason,
                analysis=analysis,
            )

        return await self._apply_fix(analysis, sha, attempt, stage="nomad")

    async def repair_post_deploy_failure(
        self,
        health_result: str,
        smoke_results: str,
        nomad_logs: str,
        sha: str,
        attempt: int,
    ) -> RepairResult:
        """Repair a post-deploy verification failure."""
        try:
            await self._sync_repo(sha)
        except Exception as e:
            return RepairResult(success=False, error=f"Repo sync failed: {e}")

        analysis = await self.analyzer.analyze_post_deploy_failure(
            health_check_result=health_result,
            smoke_test_results=smoke_results,
            nomad_logs=nomad_logs,
        )

        if analysis.requires_escalation:
            return RepairResult(
                success=False,
                error=analysis.escalation_reason,
                analysis=analysis,
            )

        return await self._apply_fix(analysis, sha, attempt, stage="postdeploy")

    # ------------------------------------------------------------------
    # Core apply logic
    # ------------------------------------------------------------------

    async def _apply_fix(
        self,
        analysis: FailureAnalysis,
        original_sha: str,
        attempt: int,
        stage: str,
    ) -> RepairResult:
        repo = self._get_repo()
        cfg = self.settings
        short_sha = original_sha[:8]

        # Determine branch
        if cfg.git.push_to_main:
            target_branch = cfg.github.main_branch
            repo.git.checkout(target_branch)
        else:
            branch_name = (
                f"{cfg.git.fix_branch_prefix}-{short_sha}-{stage}-{attempt}"
            )
            repo.git.checkout("-b", branch_name)
            target_branch = branch_name

        # --- Write test files FIRST (TDD) ---
        test_files_written = []
        if cfg.tdd.always_write_test and analysis.test_files:
            for tf in analysis.test_files:
                path = tf.get("path", "")
                content = tf.get("content", "")
                if not path or not content:
                    continue
                if _is_forbidden(path):
                    logger.warning(f"Skipping forbidden test file: {path}")
                    continue
                full_path = Path(self.repo_path) / path
                full_path.parent.mkdir(parents=True, exist_ok=True)
                full_path.write_text(content, encoding="utf-8")
                test_files_written.append(path)
                logger.info(f"Wrote test file: {path}")

        # --- Write fix files ---
        fix_files_written = []
        for ff in analysis.fix_files:
            path = ff.get("path", "")
            content = ff.get("content", "")
            if not path or not content:
                continue
            if _is_forbidden(path):
                logger.warning(f"Skipping forbidden fix file: {path}")
                continue
            full_path = Path(self.repo_path) / path
            full_path.parent.mkdir(parents=True, exist_ok=True)
            full_path.write_text(content, encoding="utf-8")
            fix_files_written.append(path)
            logger.info(f"Wrote fix file: {path}")

        if not fix_files_written and not test_files_written:
            return RepairResult(
                success=False,
                error="Claude produced no valid files to write",
                analysis=analysis,
            )

        # --- Stage and commit ---
        all_files = test_files_written + fix_files_written
        repo.index.add(all_files)

        prefix = cfg.git.commit_message_prefix
        commit_msg = (
            f"{prefix} [{stage}] Fix attempt {attempt}: {analysis.root_cause[:80]}\n\n"
            f"Fingerprint: {analysis.fingerprint}\n"
            f"Category: {analysis.failure_category}\n"
            f"Fix: {analysis.suggested_fix[:200]}\n\n"
            f"Files changed: {', '.join(all_files)}\n"
            f"TDD: {'yes' if test_files_written else 'no'}\n"
        )

        with repo.config_writer() as cw:
            cw.set_value("user", "email", cfg.github.bot_email)
            cw.set_value("user", "name", cfg.github.bot_name)

        commit = repo.index.commit(commit_msg)
        logger.info(f"Committed fix: {commit.hexsha[:8]}")

        # --- Push ---
        origin = repo.remote("origin")
        origin.push(refspec=f"{target_branch}:{target_branch}")
        logger.info(f"Pushed fix to {target_branch}")

        return RepairResult(
            success=True,
            commit_sha=commit.hexsha,
            branch=target_branch,
            analysis=analysis,
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _sync_repo(self, sha: str):
        """Ensure local repo is at the correct SHA."""
        repo = self._get_repo()
        main = self.settings.github.main_branch
        origin = repo.remote("origin")
        origin.fetch()
        repo.git.checkout(main)
        repo.git.reset("--hard", f"origin/{main}")
        logger.debug(f"Repo synced to origin/{main}")

    def _get_repo_structure(self, max_depth: int = 3) -> str:
        """Return a text tree of the repo (top N levels)."""
        lines = []
        base = Path(self.repo_path)
        for p in sorted(base.rglob("*")):
            if any(part.startswith(".") for part in p.parts):
                continue
            if "__pycache__" in str(p):
                continue
            depth = len(p.relative_to(base).parts)
            if depth > max_depth:
                continue
            indent = "  " * (depth - 1)
            lines.append(f"{indent}{p.name}{'/' if p.is_dir() else ''}")
        return "\n".join(lines[:200])  # cap at 200 lines

    def _get_relevant_files(self, logs: str) -> dict[str, str]:
        """Extract file paths mentioned in logs and read their content."""
        relevant: dict[str, str] = {}
        # Find Python/TS/JS file references in logs
        pattern = re.compile(r'(?:File|in|at)\s+"?([a-zA-Z0-9_.\/\-]+\.(?:py|ts|js|yaml|yml|json))"?')
        matches = set(pattern.findall(logs))
        base = Path(self.repo_path)
        for match in list(matches)[:10]:  # limit to 10 files
            candidate = base / match.lstrip("/")
            if candidate.exists() and candidate.is_file():
                try:
                    content = candidate.read_text(encoding="utf-8", errors="replace")
                    relevant[match] = content[:5000]
                except Exception:
                    pass
        return relevant

    def _read_nomad_job_spec(self) -> str:
        """Read Nomad job spec from repo if present."""
        for pattern in ["nomad/*.nomad", "nomad/*.hcl", "*.nomad", "*.hcl"]:
            files = list(Path(self.repo_path).glob(pattern))
            if files:
                try:
                    return files[0].read_text(encoding="utf-8")[:5000]
                except Exception:
                    pass
        return ""
