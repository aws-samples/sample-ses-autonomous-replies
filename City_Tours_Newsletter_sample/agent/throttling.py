# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""One more try for an AWS request that was refused, for clients that make one attempt.

The SES clients in agent/inbound.py and agent/issue_sender.py, and the Converse client in
agent/main.py, make one attempt: botocore would also retry a request that got no response, and a
SendEmail that got no response may have been sent (SendEmail takes no idempotency token), while a
Converse call cut off by its read timeout has used all its time. A throttled request got a response
that refused it, so a second try can't send an email twice, and the refusal comes quickly. main.py
also makes a Converse call once more after the other failures main._retry_model_error accepts.

Only the standard library is imported, so agent/inbound.py, which every email goes through, can
import this file whatever else fails to load.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import TypeVar

logger = logging.getLogger("city-tours")

# The codes of a throttled request. SendEmail declares TooManyRequestsException (HTTP 429, "Too many
# requests have been made to the operation") and LimitExceededException (HTTP 400, "There are too
# many instances of the specified resource type"), in the SES API v2 Reference and the sesv2 model in
# botocore 1.44.12. The SES Developer Guide says a send over the account's sending limits gets
# ThrottlingException ("Errors related to the sending quotas for your Amazon SES account"), and
# Converse declares ThrottlingException (HTTP 429). LimitExceededException is here only because
# botocore's standard retry mode counts it as throttling (botocore/retries/standard.py). A send over
# the daily quota is refused again, which costs one request. Unverified: which code SES API v2
# returns for the sending rate.
THROTTLED = frozenset({"ThrottlingException", "TooManyRequestsException", "LimitExceededException"})
# The SES Developer Guide says to wait up to 10 minutes before trying again, which no answer has time
# for. This is the most botocore's standard mode waits before its first retry of a throttled request
# whose response has no x-amz-retry-after header (botocore/retries/standard.py in 1.44.12).
WAIT_SECONDS = 1.0

Result = TypeVar("Result")


def error_code(error: BaseException) -> str:
    """The code of an AWS error response, such as MessageRejected, or "" for any other error."""
    response = getattr(error, "response", None)
    return str(((response.get("Error") or {}) if isinstance(response, dict) else {}).get("Code") or "")


def retry_if_throttled(request: Callable[[], Result], may_retry: Callable[[], bool] | None = None,
                       also: Callable[[BaseException], bool] | None = None) -> Result:
    """request(), made once more after WAIT_SECONDS when it was refused as throttled, or when also, if
    given, says yes to its error, and only if may_retry, when given, still says yes after the wait. Any
    other error is raised at once."""
    try:
        return request()
    except Exception as error:
        if error_code(error) not in THROTTLED and not (also is not None and also(error)):
            raise
        refused = error
    # Outside the except clause, so an error from the second try isn't chained to the first.
    time.sleep(WAIT_SECONDS)
    if may_retry is not None and not may_retry():
        raise refused
    # Only the code or the type: an SES error's message can name the recipient.
    logger.warning("%s: making the request once more", error_code(refused) or type(refused).__name__)
    return request()
