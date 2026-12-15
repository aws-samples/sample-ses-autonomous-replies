# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""What the engine may do by itself, in one place.

Each value here needs your own legal and security review before the sample answers real customers.
"""

# The largest credit the engine may give for one order, in cents. A request for more goes to a
# person: the engine neither gives part of it nor argues with the customer.
CREDIT_LIMIT_CENTS = 1000

# The problems a credit can be for. Anything else goes to a person.
CREDIT_REASONS = ("missing", "wrong", "damaged")

# An email without an order number is matched to the sender's orders placed within this many hours.
ORDER_LOOKBACK_HOURS = 24

# Not a setting: one credit per order, enforced by a conditional write to the credits table
# (ledger.py), so a second request for the same order goes to a person.

# Handovers to a person per sender per UTC day. Past this, the email is stored and archived, and
# the engine returns NO_REPLY: the customer isn't told a person will answer when nobody was told.
# Counted in the messages table (store.py); a mail that isn't authenticated counts separately, so a
# forged From address can't use up the real sender's handovers.
HANDOVERS_PER_SENDER_PER_DAY = 5

# Emails the AI works on (from two to seven model calls each) per sender, and across the account,
# per UTC day. Past the sender's limit, the email goes to a person, within the handover limit. Past
# the account's, the engine returns NO_REPLY and logs a line that the alarm NAME-answer-limit counts
# (scripts/setup_ses.py). Both are counted in the messages table, the sender's first, so one sender
# past their own limit uses none of the account's.
ANSWERS_PER_SENDER_PER_DAY = 20
ANSWERS_PER_ACCOUNT_PER_DAY = 1000
