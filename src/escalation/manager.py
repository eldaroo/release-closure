"""
Escalation Manager — notifies the developer when the agent cannot
autonomously resolve a failure.

Supports:
  - Slack (incoming webhook)
  - Email (SMTP)
  - PagerDuty (Events v2 API)

Always includes a full diagnostic bundle with:
  - event context
  - state machine history
  - CI logs
  - Nomad logs
  - fix attempts
  - reason for escalation
"""
from __future__ import annotations

import logging
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Optional

import httpx

from src.config import EscalationConfig
from src.state.machine import EventContext, StateMachine

logger = logging.getLogger(__name__)


class EscalationBundle:
    def __init__(self, ctx: EventContext, sm: StateMachine, reason: str):
        self.ctx = ctx
        self.sm = sm
        self.reason = reason

    def as_text(self) -> str:
        lines = [
            "=" * 60,
            "RELEASE CLOSURE AGENT — ESCALATION REPORT",
            "=" * 60,
            f"Event ID:    {self.ctx.event_id}",
            f"Branch:      {self.ctx.branch}",
            f"SHA:         {self.ctx.sha}",
            f"Event Type:  {self.ctx.event_type}",
            f"Elapsed:     {self.ctx.elapsed_minutes():.1f} minutes",
            "",
            "REASON FOR ESCALATION:",
            self.reason,
            "",
            "STATE MACHINE HISTORY:",
        ]
        for state, note in self.sm.history():
            lines.append(f"  → {state.value}: {note}")

        lines += [
            "",
            "RETRY COUNTS:",
            str(self.ctx.retry_counts),
            "",
            "FINGERPRINT COUNTS:",
            str(self.ctx.fingerprint_counts),
            "",
            "FIX ATTEMPTS:",
        ]
        for i, attempt in enumerate(self.ctx.fix_attempts, 1):
            lines.append(f"  Attempt {i}: {attempt}")

        if self.ctx.error_summary:
            lines += ["", "ERROR SUMMARY:", self.ctx.error_summary]

        if self.ctx.ci_logs:
            lines += ["", "CI LOGS (last 3000 chars):", self.ctx.ci_logs[-3000:]]

        if self.ctx.nomad_logs:
            lines += ["", "NOMAD LOGS (last 3000 chars):", self.ctx.nomad_logs[-3000:]]

        lines.append("=" * 60)
        return "\n".join(lines)

    def as_slack_blocks(self) -> list[dict]:
        return [
            {
                "type": "header",
                "text": {"type": "plain_text",
                         "text": "Release Closure Agent — Escalation Required"}
            },
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*Branch:* `{self.ctx.branch}`"},
                    {"type": "mrkdwn", "text": f"*SHA:* `{self.ctx.sha[:8]}`"},
                    {"type": "mrkdwn", "text": f"*Event:* {self.ctx.event_type}"},
                    {"type": "mrkdwn",
                     "text": f"*Elapsed:* {self.ctx.elapsed_minutes():.1f}m"},
                ]
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn",
                         "text": f"*Reason:*\n```{self.reason[:500]}```"}
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn",
                         "text": (f"*Retries:* {self.ctx.retry_counts}\n"
                                  f"*Fingerprints:* {self.ctx.fingerprint_counts}")}
            },
        ]


class EscalationManager:
    def __init__(self, config: EscalationConfig):
        self.config = config

    async def escalate(self, ctx: EventContext, sm: StateMachine, reason: str):
        bundle = EscalationBundle(ctx, sm, reason)
        text = bundle.as_text()

        logger.critical(f"ESCALATING event {ctx.event_id}: {reason}")

        tasks = []
        if self.config.slack_webhook_url:
            tasks.append(self._send_slack(bundle))
        if self.config.email_to:
            tasks.append(self._send_email(text, ctx))
        if self.config.pagerduty_integration_key:
            tasks.append(self._send_pagerduty(bundle, reason))

        if not tasks:
            logger.warning(
                "No escalation channel configured — logging only.\n" + text
            )
            return

        import asyncio
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for r in results:
            if isinstance(r, Exception):
                logger.error(f"Escalation channel error: {r}")

    async def _send_slack(self, bundle: EscalationBundle):
        payload = {
            "blocks": bundle.as_slack_blocks(),
            "text": f"RCA Escalation: {bundle.reason[:100]}",
        }
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                self.config.slack_webhook_url, json=payload
            )
            resp.raise_for_status()
        logger.info("Slack escalation sent")

    async def _send_email(self, text: str, ctx: EventContext):
        import asyncio
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, self._sync_send_email, text, ctx)

    def _sync_send_email(self, text: str, ctx: EventContext):
        msg = MIMEMultipart("alternative")
        msg["Subject"] = (
            f"[RCA Escalation] {ctx.branch} / {ctx.sha[:8]} — manual intervention required"
        )
        msg["From"] = self.config.email_from
        msg["To"] = self.config.email_to
        msg.attach(MIMEText(text, "plain"))

        with smtplib.SMTP(self.config.smtp_host, self.config.smtp_port) as srv:
            srv.starttls()
            if self.config.smtp_user:
                srv.login(self.config.smtp_user, self.config.smtp_password)
            srv.sendmail(self.config.email_from, [self.config.email_to],
                         msg.as_string())
        logger.info("Email escalation sent")

    async def _send_pagerduty(self, bundle: EscalationBundle, reason: str):
        payload = {
            "routing_key": self.config.pagerduty_integration_key,
            "event_action": "trigger",
            "dedup_key": f"rca-{bundle.ctx.event_id}",
            "payload": {
                "summary": f"RCA Escalation: {reason[:100]}",
                "severity": "critical",
                "source": "release-closure-agent",
                "custom_details": {
                    "branch": bundle.ctx.branch,
                    "sha": bundle.ctx.sha[:8],
                    "retry_counts": bundle.ctx.retry_counts,
                    "fingerprints": bundle.ctx.fingerprint_counts,
                },
            },
        }
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                "https://events.pagerduty.com/v2/enqueue", json=payload
            )
            resp.raise_for_status()
        logger.info("PagerDuty escalation sent")
