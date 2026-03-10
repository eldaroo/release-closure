"""
Claude API integration for failure analysis and code repair.

This module uses claude-opus-4-6 to:
  1. Analyze CI/CD failure logs
  2. Generate a fingerprint (stable identifier for the failure type)
  3. Write a failing test (TDD)
  4. Implement a minimal fix
  5. Validate that the fix is safe and minimal
"""
from __future__ import annotations

import json
import logging
import textwrap
from dataclasses import dataclass
from typing import Optional

import anthropic

logger = logging.getLogger(__name__)


@dataclass
class FailureAnalysis:
    fingerprint: str          # stable hash-like string identifying failure type
    root_cause: str           # human-readable summary
    failure_category: str     # test_failure | build_error | runtime_error | config_error | unknown
    affected_files: list[str]
    suggested_test_code: str  # failing test to write first (TDD)
    suggested_fix: str        # minimal fix implementation
    fix_files: list[dict]     # [{"path": "...", "content": "..."}]
    test_files: list[dict]    # [{"path": "...", "content": "..."}]
    requires_escalation: bool = False
    escalation_reason: str = ""


# ------------------------------------------------------------------
# System prompts
# ------------------------------------------------------------------

_ANALYSIS_SYSTEM = textwrap.dedent("""
You are an expert software engineer and DevOps specialist embedded in an autonomous
Release Closure Agent. Your job is to analyze CI/CD failure logs and produce a
structured JSON response that the agent will use to fix the issue.

RULES:
1. Be minimal — only fix what is broken.
2. Follow TDD strictly: write a failing test first, then the minimal fix.
3. Never modify files outside the failure scope.
4. Never suggest destructive database migrations without explicit instruction.
5. Always output valid JSON matching the schema below.
6. If a fix requires credentials, environment variables, or product decisions,
   set requires_escalation=true.
7. The fingerprint must be stable — same error → same fingerprint.

OUTPUT SCHEMA (JSON only, no markdown wrapper):
{
  "fingerprint": "<short stable identifier, e.g. 'ImportError:module_not_found'>",
  "root_cause": "<1-3 sentence explanation>",
  "failure_category": "test_failure|build_error|runtime_error|config_error|unknown",
  "affected_files": ["<relative path>"],
  "suggested_test_code": "<Python or TypeScript test code as string>",
  "suggested_fix": "<1-3 sentence description of the fix>",
  "fix_files": [
    {"path": "<relative file path>", "content": "<full file content>"}
  ],
  "test_files": [
    {"path": "<relative file path>", "content": "<full test file content>"}
  ],
  "requires_escalation": false,
  "escalation_reason": ""
}
""").strip()

_NOMAD_ANALYSIS_SYSTEM = textwrap.dedent("""
You are an expert in HashiCorp Nomad deployments. Analyze the provided Nomad allocation
failure logs and return structured JSON with the same schema as below.

Focus on:
- OOM kills (memory limits)
- Port conflicts
- Missing environment variables
- Failed health checks
- Missing artifacts
- Driver errors (docker pull failures etc.)

OUTPUT SCHEMA (JSON only):
{
  "fingerprint": "<short stable identifier>",
  "root_cause": "<explanation>",
  "failure_category": "nomad_oom|nomad_port|nomad_env|nomad_health|nomad_artifact|nomad_driver|unknown",
  "affected_files": ["<relative path>"],
  "suggested_test_code": "",
  "suggested_fix": "<fix description>",
  "fix_files": [
    {"path": "<relative file path>", "content": "<full file content>"}
  ],
  "test_files": [],
  "requires_escalation": false,
  "escalation_reason": ""
}
""").strip()


class ClaudeAnalyzer:
    def __init__(self, api_key: str, model: str = "claude-opus-4-6",
                 max_tokens: int = 8192, temperature: float = 0.2):
        self._client = anthropic.Anthropic(api_key=api_key)
        self.model = model
        self.max_tokens = max_tokens
        self.temperature = temperature

    async def analyze_ci_failure(
        self,
        ci_logs: str,
        repo_structure: str = "",
        relevant_files: Optional[dict[str, str]] = None,
        test_dir: str = "tests",
    ) -> FailureAnalysis:
        """
        Analyze a CI failure and produce a fix plan with TDD.
        """
        context_parts = [f"CI FAILURE LOGS:\n{ci_logs}"]
        if repo_structure:
            context_parts.append(f"REPOSITORY STRUCTURE:\n{repo_structure}")
        if relevant_files:
            for path, content in relevant_files.items():
                context_parts.append(
                    f"FILE: {path}\n```\n{content[:3000]}\n```"
                )
        context_parts.append(
            f"Test directory: {test_dir}\n"
            "Write test files under this directory using the project's test framework."
        )

        user_message = "\n\n---\n\n".join(context_parts)

        return await self._call_claude(_ANALYSIS_SYSTEM, user_message)

    async def analyze_nomad_failure(
        self,
        nomad_logs: str,
        job_spec: Optional[str] = None,
    ) -> FailureAnalysis:
        """Analyze a Nomad deployment failure."""
        parts = [f"NOMAD ALLOCATION LOGS:\n{nomad_logs}"]
        if job_spec:
            parts.append(f"NOMAD JOB SPEC:\n{job_spec[:3000]}")

        user_message = "\n\n---\n\n".join(parts)
        return await self._call_claude(_NOMAD_ANALYSIS_SYSTEM, user_message)

    async def analyze_post_deploy_failure(
        self,
        health_check_result: str,
        smoke_test_results: str,
        nomad_logs: str,
        ci_logs: str = "",
    ) -> FailureAnalysis:
        """Analyze a post-deploy verification failure."""
        parts = [
            f"HEALTH CHECK RESULT:\n{health_check_result}",
            f"SMOKE TEST RESULTS:\n{smoke_test_results}",
            f"NOMAD LOGS:\n{nomad_logs}",
        ]
        if ci_logs:
            parts.append(f"CI LOGS:\n{ci_logs}")

        return await self._call_claude(_ANALYSIS_SYSTEM, "\n\n---\n\n".join(parts))

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    async def _call_claude(self, system: str, user: str) -> FailureAnalysis:
        """Call Claude synchronously (anthropic SDK is sync; wrap for async use)."""
        import asyncio

        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            None,
            lambda: self._sync_call(system, user)
        )

    def _sync_call(self, system: str, user: str) -> FailureAnalysis:
        try:
            message = self._client.messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
            )
            raw = message.content[0].text.strip()

            # Strip markdown code fences if present
            if raw.startswith("```"):
                raw = raw.split("```", 2)[1]
                if raw.startswith("json"):
                    raw = raw[4:]
            raw = raw.rstrip("```").strip()

            data = json.loads(raw)
            return FailureAnalysis(
                fingerprint=data.get("fingerprint", "unknown"),
                root_cause=data.get("root_cause", ""),
                failure_category=data.get("failure_category", "unknown"),
                affected_files=data.get("affected_files", []),
                suggested_test_code=data.get("suggested_test_code", ""),
                suggested_fix=data.get("suggested_fix", ""),
                fix_files=data.get("fix_files", []),
                test_files=data.get("test_files", []),
                requires_escalation=data.get("requires_escalation", False),
                escalation_reason=data.get("escalation_reason", ""),
            )
        except json.JSONDecodeError as e:
            logger.error(f"Claude returned invalid JSON: {e}")
            return FailureAnalysis(
                fingerprint="claude_json_parse_error",
                root_cause="Claude returned non-JSON response",
                failure_category="unknown",
                affected_files=[],
                suggested_test_code="",
                suggested_fix="",
                fix_files=[],
                test_files=[],
                requires_escalation=True,
                escalation_reason="Claude returned unparseable response",
            )
        except Exception as e:
            logger.error(f"Claude API error: {e}")
            return FailureAnalysis(
                fingerprint="claude_api_error",
                root_cause=str(e),
                failure_category="unknown",
                affected_files=[],
                suggested_test_code="",
                suggested_fix="",
                fix_files=[],
                test_files=[],
                requires_escalation=True,
                escalation_reason=f"Claude API error: {e}",
            )
