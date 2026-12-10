#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Send one issue of the AnyCompany City Tours newsletter to club members and newsletter subscribers.

Usage, from the city-tours folder, after scripts/setup_ses.py:
    python3 scripts/send_newsletter.py [--issue boston-01] [--to reader@example.com ...]
    python3 scripts/send_newsletter.py --dry-run [--tier member] [--preview preview.html]
    python3 scripts/send_newsletter.py --issue boston-01 --publish-only

It goes to every reader in the readers table whose newsletter flag is set and who has not
opted out: club members and newsletter subscribers, not guests. Each gets the version for
their tier, which differs in the Member Perks callout.

Before it sends, the script puts the issue's text in the agent's issues table, so the agent can
answer questions about what the issue said. That happens once per issue: sending the same issue
again changes nothing, and sending it after an edit updates the agent's copy. --publish-only
does only that, for an issue sent before the table existed.

The From address and the configuration set default to the ones scripts/setup_ses.py recorded
in .ses-setup.json. That configuration set has message threading turned on, so SES sets each
email's Reply-To to an address that brings replies back to the agent, and replaces a Reply-To
that the request sets. Leave out --reply-to with it.

Each reader gets their own email, sent with the SES v2 SendEmail operation. The issue's
images go inside the message as inline attachments, which needs a boto3 release that has
SES v2 attachments.

It sends nothing when a reader's HTML would be over 100 KB, or when the account's 24-hour
sending quota has no room for every reader, and it sends no faster than the account's send
rate. When SES refuses a reader, such as an address the SES sandbox hasn't verified, it prints
the address and SES's error code and goes on to the next. A send refused for the sending rate
is tried once more, a second later. At the end it lists the readers it didn't send to, with the
command that sends the issue to them alone, so that the others don't get it twice, and exits
with status 1.

botocore makes one attempt at each send, so a send that times out isn't made again. A botocore
error other than SES's refusal, such as a timeout, a dropped connection or credentials that
botocore can't find or refresh, stops the run at that reader, and the list and the command then
cover the readers after it too. After a read timeout (no answer within 10 seconds, or a TLS
handshake that stalls for 5, which botocore reports the same way), a dropped connection or a TLS
error, that reader may have the email, so the command leaves them out. After a connect timeout
(no connection within 5 seconds), or when botocore can't find or refresh credentials, the email
didn't go out, and the command includes them.
"""

from __future__ import annotations

import argparse
import copy
import pathlib
import shlex
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import archive  # noqa: E402  (beside this file)
import newsletter  # noqa: E402
from newsletter import email_request  # noqa: E402  (scripts/console.py imports it from here too)
import setup_ses  # noqa: E402

NEWSLETTER_TIERS = ("member", "subscriber")
# One attempt, as agent/issue_sender.py's SES client. SendEmail takes no idempotency token (the
# sesv2 model in botocore 1.44.12), so the SDK's retry after a timeout could send a reader a second
# copy. A send gives up after 5 seconds without a connection, or 10 without a
# response. scripts/console.py sends with the same settings. Both make their boto3 reads, such as
# GetAccount, with clients that keep botocore's retries. console.py reads the configuration set and
# the rule set with setup_ses.SignedApi, which makes one attempt.
# Not handled: a slow upload. Each request carries the issue's images, about 500 KB for boston-01 and
# 410 KB for paris-02. urllib3 writes the request with the connect timeout on the socket, and sets the
# read timeout once the write returns, which is when the operating system has buffered the rest
# (urllib3 2.8.0 under botocore 1.44.12, connectionpool.py:463-465 and :523-536).
# So a write that takes over 5 seconds ends the send with ConnectionClosedError, and the 10 seconds
# also cover uploading what was buffered.
SES_CLIENT_CONFIG = {"connect_timeout": 5, "read_timeout": 10, "retries": {"total_max_attempts": 1}}
# A send refused for the sending rate is tried once more, a second later. Past the rate, "Amazon SES
# drops the message and doesn't attempt to redeliver it" ("Errors related to the sending quotas for
# your Amazon SES account", SES Developer Guide), so this can't send a second copy.
# The daily quota gives the same error, and its second refusal is reported. That page names the
# error ThrottlingException; the sesv2 model gives SendEmail TooManyRequestsException. Unverified:
# which one SES v2 returns.
THROTTLED_CODES = ("ThrottlingException", "TooManyRequestsException")
THROTTLED_WAIT_SECONDS = 1.0


def stack_outputs(stack_name: str) -> dict[str, str]:
    import boto3

    stack = boto3.client("cloudformation").describe_stacks(StackName=stack_name)["Stacks"][0]
    return {output["OutputKey"]: output["OutputValue"] for output in stack.get("Outputs", [])}


def scan_all(table) -> list[dict]:
    items, kwargs = [], {}
    while True:
        page = table.scan(**kwargs)
        items.extend(page.get("Items", []))
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def ses_client(session=None):
    """The SES v2 client the newsletter is sent with, from session, or boto3's default session."""
    import boto3
    from botocore.config import Config

    # A copy, because botocore adds the retry mode to the retries dict it is given.
    return (session or boto3).client("sesv2", config=Config(**copy.deepcopy(SES_CLIENT_CONFIG)))


def send_email(ses, request: dict, sleep=None) -> str:
    """Sends one email and returns its message ID. A send refused for the sending rate is tried
    once more, after THROTTLED_WAIT_SECONDS. Anything else is raised."""
    from botocore.exceptions import ClientError

    try:
        return ses.send_email(**request)["MessageId"]
    except ClientError as error:
        if setup_ses.error_code(error) not in THROTTLED_CODES:
            raise
    (sleep or time.sleep)(THROTTLED_WAIT_SECONDS)
    return ses.send_email(**request)["MessageId"]


def may_have_been_sent(error: Exception) -> bool:
    """True when a send raised after its request may have gone out, so the email may have been sent.

    botocore can raise an HTTPClientError, such as ReadTimeoutError or ConnectionClosedError, after
    it sends a request. It raises an SSLError for a TLS error before the request leaves, and also
    for one while it reads the answer (urllib3 2.8.0, connectionpool.py), so an
    SSLError counts as may have gone. A TLS handshake that stalls past connect_timeout is reported
    as a ReadTimeoutError too, before the request leaves (connectionpool.py, _make_request), so it
    counts though SES has nothing. Another ConnectionError, such as ConnectTimeoutError, or an
    error finding or refreshing credentials comes before the request leaves, and a ClientError is
    SES's own refusal."""
    from botocore.exceptions import HTTPClientError, SSLError

    return isinstance(error, (HTTPClientError, SSLError))


def publish_to_agent(table, issue_id: str, issue: dict) -> str:
    """Puts the issue's text in the agent's issues table: "added", "updated" or "unchanged".

    Sending an issue again changes nothing, and sending it after an edit replaces the agent's
    copy. publishedAt keeps the time of the first send.
    """
    return archive.put_versioned(table, "issueId", newsletter.archive_item(issue_id, issue),
                                 first_attribute="publishedAt")


def main() -> None:
    import boto3

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stack-name", default="CityTours")
    parser.add_argument("--issue", default="boston-01", help="A folder under newsletter/.")
    setup = setup_ses.load_state()
    parser.add_argument("--from", dest="from_address", default=setup.get("fromHeader"),
                        help="Verified SES identity to send from. Defaults to the one setup_ses.py recorded.")
    parser.add_argument("--reply-to", help="Address replies go to. A threading configuration set replaces it.")
    parser.add_argument("--configuration-set", default=setup.get("configurationSet"),
                        help="SES configuration set to send with. Defaults to the one setup_ses.py created.")
    parser.add_argument("--to", action="append", default=[], metavar="EMAIL",
                        help="Send only to this reader, for example to try an issue, or to the readers an "
                             "earlier run didn't send to. Repeat for more.")
    parser.add_argument("--dry-run", action="store_true", help="Print the first email instead of sending.")
    parser.add_argument("--tier", choices=NEWSLETTER_TIERS,
                        help="With --dry-run, show the first reader of this tier.")
    parser.add_argument("--preview", type=pathlib.Path,
                        help="With --dry-run, also write the first email's HTML here, with the images as file links.")
    parser.add_argument("--publish-only", action="store_true",
                        help="Give the agent the issue's text without sending it, for an issue sent before.")
    args = parser.parse_args()
    if not args.publish_only and not args.dry_run and not args.from_address:
        parser.error("--from is required to send an issue. Run scripts/setup_ses.py, or pass --from.")
    if not args.publish_only and not args.dry_run and not args.configuration_set:
        print("Note: no configuration set, so replies to this issue do not reach the agent.")

    issue = newsletter.load_issue(args.issue)
    outputs = stack_outputs(args.stack_name)
    dynamodb = boto3.resource("dynamodb")
    issues_table = dynamodb.Table(outputs["IssuesTableName"])
    if args.publish_only:
        print(f"Issue {args.issue} in the agent's newsletter archive: {publish_to_agent(issues_table, args.issue, issue)}")
        return
    tours = newsletter_tours(scan_all(dynamodb.Table(outputs["ToursTableName"])))
    readers = sorted(recipients(scan_all(dynamodb.Table(outputs["ReadersTableName"]))), key=lambda reader: reader["email"])
    if args.to:
        wanted = {address.strip().lower() for address in args.to}
        missing = sorted(wanted - {reader["email"] for reader in readers})
        if missing:
            raise SystemExit(f"Not a member or subscriber, or opted out: {', '.join(missing)}. "
                             "Add them with scripts/seed_data.py.")
        readers = [reader for reader in readers if reader["email"] in wanted]
    if args.dry_run and args.tier:
        readers = [reader for reader in readers if reader["tier"] == args.tier]
    if not readers:
        raise SystemExit("No members or subscribers to send to. Add some with scripts/seed_data.py.")
    perks = newsletter.member_perks()

    def email_for(reader: dict) -> dict:
        return newsletter.render(issue, reader.get("firstName") or "there", tours, tier=reader["tier"], perks=perks)

    if args.dry_run:
        reader = readers[0]
        email = email_for(reader)
        print(f"To: {reader['email']} ({reader['tier']})\nSubject: {email['subject']}\n"
              f"Images: {', '.join(image['path'].name for image in email['images'])}\n"
              f"HTML: {len(email['html'].encode('utf-8'))} bytes\n\n{email['text']}")
        if args.preview:
            preview = newsletter.render(issue, reader.get("firstName") or "there", tours, tier=reader["tier"], perks=perks,
                                        image_src=lambda image: image["path"].resolve().as_uri())
            args.preview.write_text(preview["html"], encoding="utf-8")
            print(f"Wrote {args.preview}")
        return

    # Every reader's version is measured before anything is published or sent, so that one over the
    # limit can't stop the run after earlier readers got the issue. Each is rendered again to send,
    # rather than kept, so that a long list of readers isn't held in memory.
    big = [reader for reader in readers if len(email_for(reader)["html"].encode("utf-8")) > newsletter.MAX_HTML_BYTES]
    if big:
        tiers = ", ".join(sorted({reader["tier"] for reader in big}))
        raise SystemExit(f"Nothing was sent: the HTML is over 100 KB for {len(big)} of {len(readers)} readers "
                         f"({tiers}), and Gmail would cut it short. Shorten the issue.")

    ses = ses_client()
    if "Attachments" not in ses.meta.service_model.shape_for("Message").members:
        raise SystemExit(f"boto3 {boto3.__version__} has no SES v2 attachments. Upgrade boto3.")
    # Read with botocore's default retries: a read can't send anything twice.
    quota = boto3.client("sesv2").get_account().get("SendQuota", {})
    problem = quota_problem(quota, len(readers))
    if problem:
        raise SystemExit(problem)
    # Before the first email goes out, so the agent can quote the issue to the first reply.
    print(f"Issue {args.issue} in the agent's newsletter archive: {publish_to_agent(issues_table, args.issue, issue)}")

    def request_for(reader: dict) -> dict:
        return email_request(email_for(reader), reader["email"], args.from_address, args.configuration_set,
                             args.reply_to)

    gap = 1 / quota["MaxSendRate"] if quota.get("MaxSendRate", 0) > 0 else 1.0
    not_sent, stopped = send_to_readers(ses, readers, request_for, args.issue, gap)
    summary = [stopped] if stopped else []
    if not_sent:
        summary.append(f"Not sent to {len(not_sent)} of {len(readers)} readers: {', '.join(not_sent)}. To send this "
                       f"issue to them alone, run this from the city-tours folder:\n"
                       f"    {rerun_command(parser, args, not_sent)}")
    if summary:
        raise SystemExit(" ".join(summary))


def rerun_command(parser: argparse.ArgumentParser, args, addresses: list[str]) -> str:
    """The command that sends this run's issue to these addresses alone, with the other sending
    options this run was given. Each value follows its option after "=", so that an address that
    starts with "-" isn't read as an option."""
    command = ["python3", "scripts/send_newsletter.py", f"--issue={args.issue}"]
    for option, dest in (("--stack-name", "stack_name"), ("--from", "from_address"),
                         ("--configuration-set", "configuration_set"), ("--reply-to", "reply_to")):
        if getattr(args, dest) != parser.get_default(dest):
            command.append(f"{option}={getattr(args, dest)}")
    return shlex.join(command + [f"--to={address}" for address in addresses])


def quota_problem(quota: dict, count: int) -> str:
    """Why the account's 24-hour sending quota has no room for count more emails, or ""."""
    # "A value of -1 signifies an unlimited quota" (SES API v2 reference, SendQuota). A response
    # without the field is read the same way.
    limit = quota.get("Max24HourSend", -1)
    if limit == -1:
        return ""
    left = max(limit - quota.get("SentLast24Hours", 0), 0)
    if count <= left:
        return ""
    return (f"Nothing was sent: {count} readers would get this issue, and the 24-hour sending quota has room for "
            f"{left:g} more. Send to some of them with --to, or wait: the quota counts the last 24 hours.")


def send_to_readers(ses, readers: list[dict], request_for, issue_id: str, gap: float) -> tuple[list[str], str]:
    """Sends each reader their email, gap seconds apart. Returns the addresses known not to have
    been sent the issue, and why the run stopped early, or "".

    A refusal from SES is printed, and the next reader still gets theirs. Any other botocore error,
    such as a timeout, a dropped connection or credentials it can't find or refresh, stops the run
    at that reader: the next send would most likely fail the same way."""
    from botocore.exceptions import BotoCoreError, ClientError

    not_sent = []
    for index, reader in enumerate(readers):
        if index:
            time.sleep(gap)
        request = request_for(reader)
        try:
            message_id = send_email(ses, request)
        except ClientError as error:
            not_sent.append(reader["email"])
            # The code without SES's message, which can list other addresses.
            code = setup_ses.error_code(error) or type(error).__name__
            print(f"Not sent to {reader['email']} ({reader['tier']}): {code}")
            continue
        except BotoCoreError as error:
            # botocore's own message, which names the endpoint or the credentials, not a reader.
            stopped = (f"The run stopped at {reader['email']} ({reader['tier']}): "
                       f"{type(error).__name__}: {str(error).strip().rstrip('.')}.")
            if may_have_been_sent(error):
                # Left out of the list, so the command it gives can't send them a second copy.
                stopped += (f" SES gave no answer, so that email may have gone out. Send it to {reader['email']} "
                            "again only if it didn't arrive.")
            else:
                stopped += " That email didn't go out."
                not_sent.append(reader["email"])
            if index + 1 < len(readers):
                stopped += " The readers after it weren't tried."
            return not_sent + [later["email"] for later in readers[index + 1:]], stopped
        print(f"Sent issue {issue_id} to {reader['email']} ({reader['tier']}): {message_id}")
    return not_sent, ""


def recipients(readers: list[dict]) -> list[dict]:
    """Members and subscribers who get the newsletter and have not opted out."""
    return [reader for reader in readers
            if reader.get("tier") in NEWSLETTER_TIERS and reader.get("newsletter") and not reader.get("optedOut")]


def newsletter_tours(items: list[dict]) -> list[dict]:
    """Tours from DynamoDB with its Decimal numbers as int or float, as data/tours.json has them."""
    def plain(value):
        if hasattr(value, "to_integral_value"):
            return int(value) if value == value.to_integral_value() else float(value)
        return value
    return [{key: plain(value) for key, value in item.items()} for item in items]


if __name__ == "__main__":
    main()
