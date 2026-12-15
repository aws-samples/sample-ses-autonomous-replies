# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Handing an email to a person: an Amazon Connect email contact, or an email to the call centre.

With CONNECT_INSTANCE_ARN set, the runtime starts an Amazon Connect email contact with Connect's
StartEmailContact API. The contact's customer is the customer's own address, so an agent's Reply
goes to the customer, and the customer's answer comes back to Connect. The contact's email is the
customer's own text, with their email's Message-ID, so the agent's Reply joins the customer's
thread. The note for the agent (the reasons, the category, the order, the credit, the redacted
summary, the conversation so far and what the customer was sent) is in the contact's attributes,
which the guide that scripts/setup_connect.py creates shows in the agent workspace. Neither the
customer nor an agent's quoted reply sees them. The description holds the note too, but the agent
workspace doesn't show it (seen 2026-12-09). With CONNECT_FLOW_ID set, the contact starts in that
flow, which opens the guide. With CONNECT_ROLE_ARN set, the runtime assumes that role, in the
instance's account, first.

Without an instance, the runtime emails the call-centre address, with the customer as Reply-To.
Amazon Connect doesn't use Reply-To: it makes the From address, the support address, the contact's
customer, so a Connect agent would have to write to the customer in a new email. The runtime's
IAM role may send that email only from HANDOVER_FROM and only to CALL_CENTRE_ADDRESS.
"""
from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone

HANDOVER_FROM = os.environ.get("HANDOVER_FROM", "")
CALL_CENTRE_ADDRESS = os.environ.get("CALL_CENTRE_ADDRESS", "")
COMPANY_NAME = os.environ.get("COMPANY_NAME", "AnyCompany Speedy Delivery")
CONNECT_INSTANCE_ARN = os.environ.get("CONNECT_INSTANCE_ARN", "")
CONNECT_ROLE_ARN = os.environ.get("CONNECT_ROLE_ARN", "")
CONNECT_FLOW_ID = os.environ.get("CONNECT_FLOW_ID", "")

# StartEmailContact's limits (AWS SDK service model, read 2026-12-02).
MAX_DESCRIPTION = 4096
MAX_NAME = 512
MAX_SUBJECT = 998
MAX_CLIENT_TOKEN = 500
# One Message-ID, inside a header line's 998 characters (RFC 5322).
MESSAGE_ID = re.compile(r"<[^<>\s]{1,996}>")

# The guide that scripts/setup_connect.py creates shows these attributes. "To ensure reliable show
# view rendering, limit combined inputs and contact attributes to 16KB or less" (Amazon Connect
# flow language, ShowView, read 2026-12-09). The view's own text is about 1.5 KB. Unverified:
# whether the inputs count with the attributes' values filled in, so each value counts twice
# against MAX_GUIDE_BYTES, and the oldest earlier messages are left out first.
MESSAGE_SLOTS = 8
MAX_MESSAGE = 1500
MAX_SUMMARY = 1500
MAX_GUIDE_BYTES = 14000


def client_config(attempts: int):
    """Short timeouts. With three attempts, and a role to assume first, a Connect handover can still
    take about 90 seconds."""
    from botocore.config import Config

    return Config(connect_timeout=5, read_timeout=10, retries={"total_max_attempts": attempts, "mode": "standard"})


def one_line(text: str, limit: int) -> str:
    """One line, so nothing in the customer's subject can add a header."""
    return re.sub(r"[\r\n]+", " ", text or "").strip()[:limit]


def message_keys(n: int) -> tuple[str, str]:
    """The attributes of the guide's nth earlier message: its label and its text."""
    return f"message_{n}_label", f"message_{n}"


def heading(*, follow_up: bool, person_has_it: bool) -> str:
    if person_has_it:
        return "A follow-up in a conversation a person is handling"
    if follow_up:
        return "A reply in a conversation the AI was answering"
    return "An email that needs a person"


def customer_line(customer: str, authenticated: bool) -> str:
    return (customer or "(no single From address)") + (
        "" if authenticated or not customer else " (its domain didn't pass DMARC)")


def when(timestamp: str) -> str:
    """An ISO 8601 time as 2026-12-09 16:28 UTC, or as it is if it isn't one."""
    try:
        moment = datetime.fromisoformat(timestamp)
    except (TypeError, ValueError):
        return timestamp or ""
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).strftime(
        "%Y-%m-%d %H:%M UTC")


def clip(text: str, limit: int) -> str:
    """One paragraph of at most `limit` characters. The guide's list drops line breaks (seen 2026-12-09)."""
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def note(*, customer: str, subject: str, reasons: Sequence[str], received_at: str, follow_up: bool, category: str,
         subcategory: str, summary: str, order: str, credit: str, authenticated: bool = True,
         person_has_it: bool = False) -> list[str]:
    """What the person needs to know, in both kinds of handover."""
    lines = [f"{heading(follow_up=follow_up, person_has_it=person_has_it)}.", "", "Why:",
             *[f"- {reason}" for reason in reasons], "",
             f"Customer: {customer_line(customer, authenticated)}",
             f"Subject: {subject}",
             f"Received: {received_at}"]
    if category:
        lines.append(f"Category: {category} / {subcategory or 'none'}")
    if order:
        lines.append(f"Order: {order}")
    if credit:
        lines.append(f"Credit: {credit}")
    if summary:
        lines += ["", "Summary, with personal details removed:", summary.strip()]
    return lines


def sent_lines(sent_to_customer: str) -> list[str]:
    if not sent_to_customer:
        return ["", "The customer was sent nothing."]
    return ["", "What the customer was sent:", *[f"> {line}" for line in sent_to_customer.splitlines()]]


def earlier_lines(earlier: Sequence[tuple[str, str]]) -> list[str]:
    if not earlier:
        return []
    lines = ["", "Earlier in this conversation, oldest first:"]
    for label, text in earlier:
        lines += ["", f"{label}:", *[f"> {line}" for line in (text or "(no text)").splitlines()]]
    return lines


def with_history(attributes: Mapping[str, str], earlier: Sequence[tuple[str, str]]) -> dict[str, str]:
    """The attributes and the newest earlier messages that fit the guide, oldest first. Every slot
    is set, so a contact linked to an earlier one doesn't show that contact's messages."""
    messages = [(label, clip(text, MAX_MESSAGE) or "(no text)") for label, text in earlier]
    shown = 0
    for count in range(1, min(len(messages), MESSAGE_SLOTS) + 1):
        if _bytes(_history(attributes, messages[-count:], len(messages) - count)) > MAX_GUIDE_BYTES:
            break
        shown = count
    return _history(attributes, messages[len(messages) - shown:], len(messages) - shown)


def _history(attributes: Mapping[str, str], shown: Sequence[tuple[str, str]], left_out: int) -> dict[str, str]:
    title = "Earlier in this conversation, oldest first"
    if left_out:
        title += f" ({left_out} earlier {'message' if left_out == 1 else 'messages'} left out)"
    result = {**attributes, "history_heading": title, "message_count": str(len(shown))}
    for n in range(1, MESSAGE_SLOTS + 1):
        label_key, text_key = message_keys(n)
        result[label_key], result[text_key] = shown[n - 1] if n <= len(shown) else ("", "")
    return result


def _bytes(attributes: Mapping[str, str]) -> int:
    """The size against the guide's limit: each value as an attribute and in the view's inputs."""
    return sum(len(key.encode()) + 2 * len(value.encode()) for key, value in attributes.items())


def _message_id_taken(error: Exception) -> bool:
    details = getattr(error, "response", None)
    details = details.get("Error", {}) if isinstance(details, Mapping) else {}
    return details.get("Code") == "InvalidRequestException" and "already exists" in str(details.get("Message", ""))


class Handover:
    """The handover email to the call-centre address."""

    def __init__(self, from_address: str = HANDOVER_FROM, to: str = CALL_CENTRE_ADDRESS, client=None):
        self.from_address = from_address
        self.to = to
        self._client = client

    def send(self, *, customer: str, subject: str, reasons: Sequence[str], text: str, message_id: str,
             received_at: str, follow_up: bool = False, category: str = "", subcategory: str = "",
             summary: str = "", sent_to_customer: str = "", order: str = "", credit: str = "",
             authenticated: bool = True, related_contact_id: str = "", earlier: Sequence[tuple[str, str]] = (),
             header_message_id: str = "", person_has_it: bool = False) -> bool:
        """Sends the handover email. False when no address is configured."""
        if not self.from_address or not self.to:
            return False
        lines = note(customer=customer, subject=subject, reasons=reasons, received_at=received_at,
                     follow_up=follow_up, category=category, subcategory=subcategory, summary=summary,
                     order=order, credit=credit, authenticated=authenticated, person_has_it=person_has_it)
        lines += earlier_lines(earlier)
        lines += ["", "What the customer wrote:", *[f"> {line}" for line in (text or "(no text)").splitlines()]]
        lines += sent_lines(sent_to_customer)
        lines.append("")
        if customer:
            lines.append("Reply-To is the customer's address. If your system doesn't use Reply-To, write to the "
                         "customer at the address above.")
        lines.append(f"Mail to {self.from_address} from this address isn't answered or passed on.")
        lines += ["", f"Message ID: {message_id}"]

        if self._client is None:
            import boto3

            # One attempt: a send that timed out may have gone out, and a retry would send the call
            # centre the email twice.
            self._client = boto3.client("sesv2", config=client_config(attempts=1))
        request = {
            "FromEmailAddress": f"{COMPANY_NAME} <{self.from_address}>",
            "Destination": {"ToAddresses": [self.to]},
            "Content": {"Simple": {
                "Subject": {"Data": one_line(f"Needs a person: {subject}", 200), "Charset": "UTF-8"},
                "Body": {"Text": {"Data": "\n".join(lines), "Charset": "UTF-8"}},
            }},
        }
        # No ConfigurationSetName, so the threading set doesn't replace the customer's Reply-To. The
        # identity's default configuration set applies instead, so it must not have threading
        # (Amazon SES Developer Guide, Troubleshooting Autonomous Replies, read 2026-12-10).
        if customer:
            request["ReplyToAddresses"] = [customer]
        self._client.send_email(**request)
        return True


class ConnectHandover:
    """An Amazon Connect email contact, started with StartEmailContact."""

    def __init__(self, instance_arn: str = CONNECT_INSTANCE_ARN, to: str = CALL_CENTRE_ADDRESS,
                 from_address: str = HANDOVER_FROM, role_arn: str = CONNECT_ROLE_ARN, client=None, sts=None,
                 flow_id: str = CONNECT_FLOW_ID):
        self.instance_arn = instance_arn
        self.to = to
        self.from_address = from_address
        self.role_arn = role_arn
        self.flow_id = flow_id
        self._client = client
        self._sts = sts

    @property
    def region(self) -> str:
        return self.instance_arn.split(":")[3]

    @property
    def instance_id(self) -> str:
        return self.instance_arn.rsplit("/", 1)[-1]

    def client(self):
        if self._client is not None:
            return self._client
        import boto3

        # Retries are safe here: the ClientToken stops a retried StartEmailContact starting a second
        # contact.
        config = client_config(attempts=3)
        if not self.role_arn:
            return boto3.client("connect", region_name=self.region, config=config)
        # A role in the instance's account. Assumed for each contact: the runtime lives longer
        # than the credentials.
        sts = self._sts or boto3.client("sts", config=config)
        credentials = sts.assume_role(RoleArn=self.role_arn, RoleSessionName="speedy-delivery-handover",
                                      DurationSeconds=900)["Credentials"]
        return boto3.client("connect", region_name=self.region, config=config,
                            aws_access_key_id=credentials["AccessKeyId"],
                            aws_secret_access_key=credentials["SecretAccessKey"],
                            aws_session_token=credentials["SessionToken"])

    def send(self, *, customer: str, subject: str, reasons: Sequence[str], text: str, message_id: str,
             received_at: str, follow_up: bool = False, category: str = "", subcategory: str = "",
             summary: str = "", sent_to_customer: str = "", order: str = "", credit: str = "",
             authenticated: bool = True, related_contact_id: str = "", earlier: Sequence[tuple[str, str]] = (),
             header_message_id: str = "", person_has_it: bool = False) -> str:
        """Starts the email contact, and returns its ID. "" when no instance or address is configured."""
        if not self.instance_arn or not self.to:
            return ""
        description = "\n".join(note(customer=customer, subject=subject, reasons=reasons, received_at=received_at,
                                     follow_up=follow_up, category=category, subcategory=subcategory,
                                     summary=summary, order=order, credit=credit, authenticated=authenticated,
                                     person_has_it=person_has_it)
                                + sent_lines(sent_to_customer))
        if len(description) > MAX_DESCRIPTION:
            description = description[: MAX_DESCRIPTION - 1] + "…"
        # The contact's customer is whoever it is from, and an agent's Reply goes there. A sender
        # who isn't one authenticated address gets the support address instead, so no Reply can
        # reach an address someone forged.
        sender = customer if customer and authenticated else self.from_address
        # Every attribute is set, to "none" when there is nothing: a contact linked to an earlier
        # one starts with that contact's attributes (StartEmailContact, RelatedContactId). The
        # guide's list view shows HTML in the customer's text as text, so it needs no escaping here
        # (seen 2026-12-09).
        attributes = with_history({
            "reasons": "; ".join(reasons), "category": category or "none", "subcategory": subcategory or "none",
            "order": order or "none", "credit": credit or "none", "ses_message_id": message_id,
            "follow_up": "true" if follow_up else "false",
            "note_heading": heading(follow_up=follow_up, person_has_it=person_has_it),
            "why": "Why: " + " ".join(reasons),
            "customer": customer_line(customer, authenticated),
            "received": when(received_at),
            "category_line": f"{category} / {subcategory or 'none'}" if category else "none",
            "summary": clip(summary, MAX_SUMMARY) or "none",
            "sent": clip(sent_to_customer, MAX_MESSAGE) or "Nothing.",
        }, earlier)
        raw = {"Subject": one_line(subject, MAX_SUBJECT) or "(no subject)", "Body": text or "(no text)",
               "ContentType": "text/plain"}
        if MESSAGE_ID.fullmatch(header_message_id or ""):
            # An agent's Reply has the contact's Message-ID as its In-Reply-To, so with the
            # customer's own it joins the customer's thread. Connect adds no References (seen
            # 2026-12-09).
            raw["Headers"] = {"MESSAGE_ID": header_message_id}
        request = {
            "InstanceId": self.instance_id,
            "FromEmailAddress": {"EmailAddress": sender},
            "DestinationEmailAddress": self.to,
            "Name": one_line(subject, MAX_NAME) or "(no subject)",
            "Description": description,
            "EmailMessage": {"MessageSourceType": "RAW", "RawMessage": raw},
            "Attributes": attributes,
            # A repeated delivery of the same email starts no second contact.
            "ClientToken": message_id[:MAX_CLIENT_TOKEN],
        }
        if related_contact_id:
            request["RelatedContactId"] = related_contact_id
        if self.flow_id:
            # The flow that opens the guide, then passes the contact to the address's own flow.
            request["ContactFlowId"] = self.flow_id
        client = self.client()
        try:
            return client.start_email_contact(**request)["ContactId"]
        except Exception as error:
            if "Headers" not in raw or not _message_id_taken(error):
                raise
        # Connect starts one contact for each Message-ID ("Contact for this email messageID
        # already exists", 2026-12-09). Without it, the agent's Reply starts a new thread.
        del raw["Headers"]
        return client.start_email_contact(**request)["ContactId"]


def from_environment() -> Handover | ConnectHandover:
    """The runtime's handover, from its settings."""
    return ConnectHandover() if CONNECT_INSTANCE_ARN else Handover()
