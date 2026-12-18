"""
LeadGen Email Outreach Sender
Sends approved outreach emails via SMTP or SendGrid.

Features:
- Daily send limit enforcement (from touch log, timezone-aware)
- Email threading (Message-ID, In-Reply-To, References)
- Bounce and unsubscribe handling
- Dry-run mode (side-effect free after full preflight)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import make_msgid
from typing import Literal, Optional

import aiosmtplib

from leadgen.config.loader import APIKeys, LeadGenConfig, outbound_from_email, outbound_from_name
from leadgen._time import now_utc
from leadgen.crm.database import LeadDatabase
from leadgen.crm.touch_log import build_touch_row, today_start_for_config
from leadgen.models import INERT_STATUSES, Lead, LeadStatus, OutreachRecord
from leadgen.outreach.org_limits import (
    check_org_outreach_allowed,
    opening_new_round_on_send,
)
from leadgen.outreach.subject import enforce_followup_subject

logger = logging.getLogger(__name__)

SendOutcome = Literal["sent", "would_send", "blocked", "skipped", "failed"]


@dataclass
class SendResult:
    outcome: SendOutcome
    reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.outcome in ("sent", "would_send")


class DailyLimitReached(Exception):
    """Raised when the configured daily send limit has been hit."""


def plain_text_body_to_html(body: str) -> str:
    """Render plain-text email body as HTML with one paragraph per blank-line break."""
    paragraphs = [p for p in body.split("\n\n") if p.strip()]
    html_paras = [
        f"<p>{para.strip().replace(chr(10), '<br>')}</p>" for para in paragraphs
    ]
    return f"<html><body>{''.join(html_paras)}</body></html>"


def make_outbound_message_id(from_addr: str) -> str:
    domain = from_addr.split("@")[-1].strip().lower() or "localhost"
    return make_msgid(domain=domain)


class EmailSender:
    """
    Sends approved outreach emails and updates lead status.

    Supports two backends:
      - SMTP (default) — Gmail, Outlook, or any SMTP server
      - SendGrid — higher volume; open/click tracking disabled (no link rewriting)

    Always call `sync_sent_today()` before sending batches.
    """

    def __init__(
        self,
        config: LeadGenConfig,
        keys: APIKeys,
        db: LeadDatabase,
        dry_run: bool = False,
    ):
        self.config = config
        self.keys = keys
        self.db = db
        self.dry_run = dry_run
        self._sent_today: int = 0

        self.use_sendgrid = bool(keys.sendgrid)
        self.use_smtp = bool(keys.smtp_username and keys.smtp_host)

        if not self.use_sendgrid and not self.use_smtp:
            logger.warning(
                "No email backend configured. Set SMTP_* or SENDGRID_API_KEY in .env"
            )

    async def send_approved_outreach(self, lead: Lead) -> SendResult:
        record = self._next_pending_record(lead)
        if not record:
            logger.info(f"No pending approved outreach for {lead.display_name}")
            return SendResult("skipped", "no pending approved outreach")
        return await self.send_approved_record(lead, record)

    async def send_approved_record(
        self, lead: Lead, record: OutreachRecord
    ) -> SendResult:
        preflight = await self._preflight_send(lead, record)
        if preflight is not None:
            return preflight

        subject, thread = await self._resolve_subject_and_thread(lead, record)
        from_addr = outbound_from_email(self.config, self.keys)
        message_id = make_outbound_message_id(from_addr)

        if self.dry_run:
            logger.info(
                f"[DRY RUN] Would send to {lead.display_name} <{lead.contact.email}> "
                f"— '{subject}'"
            )
            self._sent_today += 1
            return SendResult("would_send")

        success = await self._send(
            to_email=lead.contact.email,
            to_name=lead.display_name,
            subject=subject,
            body=record.body,
            message_id=message_id,
            in_reply_to=thread.get("in_reply_to"),
            references=thread.get("references"),
        )

        if not success:
            return SendResult("failed", "transport send failed")

        sent_at = now_utc()
        record.sent_at = sent_at
        record.subject = subject
        lead.status = (
            LeadStatus.CONTACTED
            if record.sequence_step == 0
            else LeadStatus.FOLLOWING_UP
        )
        lead.touch()
        await self.db.upsert(lead)
        self._sent_today += 1

        day_start = today_start_for_config(self.config, sent_at)
        touch_overall = await self.db.count_touches_for_lead(lead.id) + 1
        send_index_today = await self.db.count_touches_sent_on_day(day_start) + 1
        touch_row = build_touch_row(
            config=self.config,
            lead_id=lead.id,
            record=record,
            sent_at=sent_at,
            touch_overall=touch_overall,
            send_index_today=send_index_today,
            message_id=message_id,
            in_reply_to=thread.get("in_reply_to"),
        )
        await self.db.insert_touch(touch_row)
        logger.info(
            f"Sent to {lead.display_name} <{lead.contact.email}> — '{subject}'"
        )
        return SendResult("sent")

    async def _preflight_send(
        self, lead: Lead, record: OutreachRecord
    ) -> SendResult | None:
        if not any(r.id == record.id for r in lead.outreach_history):
            return SendResult("skipped", "outreach record not on lead")
        if not record.approved_at:
            return SendResult("blocked", "outreach not approved")
        if record.sent_at:
            return SendResult("skipped", "outreach already sent")
        if lead.status in INERT_STATUSES:
            return SendResult(
                "blocked",
                f"lead is {lead.status.value} — inert",
            )
        blockers = lead.outreach_automation_blockers()
        if blockers:
            return SendResult("blocked", "; ".join(blockers))
        if not lead.contact.email:
            return SendResult("skipped", "no email address")

        opening = opening_new_round_on_send(lead, record)
        allowed, org_reason = await check_org_outreach_allowed(
            self.db, self.config, lead, opening_new_round=opening
        )
        if not allowed:
            return SendResult("blocked", org_reason)

        try:
            await self._check_daily_limit()
        except DailyLimitReached as exc:
            return SendResult("blocked", str(exc))

        if not self.dry_run and not self.use_sendgrid and not self.use_smtp:
            return SendResult("failed", "no email backend configured")

        return None

    async def _resolve_subject_and_thread(
        self, lead: Lead, record: OutreachRecord
    ) -> tuple[str, dict[str, str | None]]:
        thread: dict[str, str | None] = {
            "in_reply_to": None,
            "references": None,
        }
        subject = record.subject or "(no subject)"

        if record.sequence_step == 0:
            return subject, thread

        anchor = await self.db.get_first_touch_in_round(lead.id, record.round)
        first_subject = None
        anchor_mid = None
        if anchor:
            first_subject = anchor.get("subject")
            anchor_mid = anchor.get("message_id")
        if not first_subject:
            for hist in lead.outreach_history:
                if (
                    hist.round == record.round
                    and hist.touch_in_round == 1
                    and hist.sent_at
                ):
                    first_subject = hist.subject
                    break

        if first_subject:
            subject = enforce_followup_subject(subject, first_subject)
        if anchor_mid:
            thread["in_reply_to"] = anchor_mid
            thread["references"] = anchor_mid
        return subject, thread

    def remaining_sends_today(self) -> int:
        return max(0, self.config.outreach.daily_email_limit - self._sent_today)

    async def send_test_draft(
        self,
        *,
        subject: str,
        body: str,
        test_recipient: str,
        to_name: str = "Test Recipient",
    ) -> bool:
        test_subject = f"[TEST] {subject or '(no subject)'}"
        if self.dry_run:
            logger.info(
                f"[DRY RUN] Would send test to {to_name} <{test_recipient}>: {test_subject}"
            )
            return True
        return await self._send(
            to_email=test_recipient,
            to_name=to_name,
            subject=test_subject,
            body=body,
        )

    async def send_batch(self, leads: list[Lead]) -> dict:
        await self.sync_sent_today()

        sent = 0
        would_send = 0
        blocked = 0
        skipped = 0
        failed = 0
        blocked_details: list[dict] = []

        for lead in leads:
            try:
                result = await self.send_approved_outreach(lead)
                if result.outcome == "sent":
                    sent += 1
                elif result.outcome == "would_send":
                    would_send += 1
                elif result.outcome == "blocked":
                    blocked += 1
                    blocked_details.append(
                        {
                            "lead_id": lead.id,
                            "name": lead.display_name,
                            "reason": result.reason,
                        }
                    )
                elif result.outcome == "skipped":
                    skipped += 1
                elif result.outcome == "failed":
                    failed += 1
                if result.outcome == "blocked" and not self.dry_run:
                    continue
            except DailyLimitReached:
                logger.info("Daily limit reached mid-batch.")
                skipped += len(leads) - sent - would_send - blocked - skipped - failed
                break
            except Exception as e:
                logger.error(f"Failed to send to {lead.display_name}: {e}")
                failed += 1

        summary = {
            "sent": sent,
            "would_send": would_send,
            "blocked": blocked,
            "blocked_details": blocked_details,
            "skipped": skipped,
            "failed": failed,
        }
        if self.dry_run:
            logger.info(
                f"Dry-run batch: would send {would_send}, blocked {blocked}, "
                f"skipped {skipped}"
            )
        else:
            logger.info(f"Batch send complete: sent={sent} skipped={skipped} failed={failed}")
        return summary

    async def handle_bounce(
        self,
        lead: Lead,
        email: str,
        *,
        bounce_code: str | None = None,
    ) -> None:
        from leadgen.crm.suppression import sync_suppression_from_lead

        lead.status = LeadStatus.BOUNCED
        note = f"Bounced: {email} on {now_utc().date()}"
        if bounce_code:
            note += f" ({bounce_code})"
        lead.notes = (lead.notes + f"\n{note}").strip()
        lead.touch()
        await sync_suppression_from_lead(
            self.db, lead, evidence=(bounce_code or "").strip()
        )
        await self.db.upsert(lead)
        logger.info(f"Marked {lead.display_name} as BOUNCED")

    async def handle_unsubscribe(self, lead: Lead) -> None:
        from leadgen.crm.suppression import sync_suppression_from_lead

        lead.status = LeadStatus.UNSUBSCRIBED
        lead.touch()
        await sync_suppression_from_lead(self.db, lead)
        await self.db.upsert(lead)
        logger.info(f"Marked {lead.display_name} as UNSUBSCRIBED")

    async def _send(
        self,
        to_email: str,
        to_name: str,
        subject: str,
        body: str,
        *,
        message_id: str | None = None,
        in_reply_to: str | None = None,
        references: str | None = None,
    ) -> bool:
        if self.use_sendgrid:
            return await self._send_sendgrid(
                to_email,
                to_name,
                subject,
                body,
                message_id=message_id,
                in_reply_to=in_reply_to,
                references=references,
            )
        if self.use_smtp:
            return await self._send_smtp(
                to_email,
                to_name,
                subject,
                body,
                message_id=message_id,
                in_reply_to=in_reply_to,
                references=references,
            )
        logger.error("No email backend configured — cannot send")
        return False

    async def _send_smtp(
        self,
        to_email: str,
        to_name: str,
        subject: str,
        body: str,
        *,
        message_id: str | None = None,
        in_reply_to: str | None = None,
        references: str | None = None,
    ) -> bool:
        keys = self.keys
        cfg = self.config
        from_addr = outbound_from_email(cfg, keys)
        from_name = outbound_from_name(cfg, keys)

        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = f"{from_name} <{from_addr}>" if from_name else from_addr
        msg["To"] = f"{to_name} <{to_email}>"
        msg["Reply-To"] = from_addr
        if message_id:
            msg["Message-ID"] = message_id
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
        if references:
            msg["References"] = references

        msg.attach(MIMEText(body, "plain"))
        msg.attach(MIMEText(plain_text_body_to_html(body), "html"))

        try:
            await aiosmtplib.send(
                msg,
                sender=from_addr,
                hostname=keys.smtp_host,
                port=keys.smtp_port,
                username=keys.smtp_username,
                password=keys.smtp_password,
                use_tls=False,
                start_tls=True,
            )
            return True
        except aiosmtplib.SMTPException as e:
            logger.error(f"SMTP send failed to {to_email}: {e}")
            return False
        except Exception as e:
            logger.error(f"Unexpected SMTP error for {to_email}: {e}")
            return False

    async def _send_sendgrid(
        self,
        to_email: str,
        to_name: str,
        subject: str,
        body: str,
        *,
        message_id: str | None = None,
        in_reply_to: str | None = None,
        references: str | None = None,
    ) -> bool:
        import asyncio

        def _do_send() -> bool:
            import sendgrid
            from sendgrid.helpers.mail import (
                ClickTracking,
                Content,
                Header,
                Mail,
                OpenTracking,
                ReplyTo,
                To,
                TrackingSettings,
            )

            sg = sendgrid.SendGridAPIClient(api_key=self.keys.sendgrid)
            from_addr = outbound_from_email(self.config, self.keys)
            from_name = outbound_from_name(self.config, self.keys)
            message = Mail(
                from_email=(from_addr, from_name),
                to_emails=To(to_email, to_name),
                subject=subject,
            )
            message.reply_to = ReplyTo(from_addr, from_name)
            message.add_content(Content("text/plain", body))
            message.add_content(Content("text/html", plain_text_body_to_html(body)))
            message.tracking_settings = TrackingSettings(
                click_tracking=ClickTracking(enable=False, enable_text=False),
                open_tracking=OpenTracking(enable=False),
            )
            if message_id:
                message.add_header(Header("Message-ID", message_id))
            if in_reply_to:
                message.add_header(Header("In-Reply-To", in_reply_to))
            if references:
                message.add_header(Header("References", references))

            response = sg.client.mail.send.post(request_body=message.get())

            if response.status_code in (200, 202):
                return True
            logger.error(f"SendGrid returned {response.status_code} for {to_email}")
            return False

        try:
            return await asyncio.to_thread(_do_send)
        except Exception as e:
            logger.error(f"SendGrid send failed for {to_email}: {e}")
            return False

    def _next_pending_record(self, lead: Lead) -> Optional[OutreachRecord]:
        for record in lead.outreach_history:
            if record.approved_at and not record.sent_at:
                return record
        return None

    async def _check_daily_limit(self) -> None:
        limit = self.config.outreach.daily_email_limit
        if self._sent_today >= limit:
            raise DailyLimitReached(
                f"Daily send limit of {limit} reached. "
                f"Increase outreach.daily_email_limit in config.yaml to send more."
            )

    async def sync_sent_today(self) -> int:
        day_start = today_start_for_config(self.config)
        sent_today = await self.db.count_touches_sent_on_day(day_start)
        self._sent_today = sent_today
        logger.debug(f"Synced sent_today counter from touches: {sent_today}")
        return sent_today