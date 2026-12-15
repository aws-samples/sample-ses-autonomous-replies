# AnyCompany City Tours: an AgentCore agent as the Reply action's engine

> Important: This is sample code for demonstration purposes, not for production use. Deploy it
> into a sandbox or development account that you own, test it with email addresses you own, and
> don't use it with real customer data. An AI model writes the replies, and they're sent without
> anyone reviewing them. When you're done, remove everything with the steps in
> [Clean up](#clean-up). See the [LICENSE](../LICENSE) (MIT-0), the
> [deployment checklist](#deploy-step-by-step), the security trade-offs in
> [Things to know before you rely on it](#things-to-know-before-you-rely-on-it), and [Cost](#cost).

> To deploy it, follow [Deploy, step by step](#deploy-step-by-step): every step has a check to run
> before the next one. Step 5 runs `scripts/configure.py`, which asks for each setting, says what it
> is for, gives an example, and writes `cdk.context.json`. AI coding agents should read
> [AGENTS.md](AGENTS.md) first. It adds a read-only preflight, the same questions to ask, and when
> to stop.

![The top of the newsletter's Boston issue: an illustration of the Boston skyline over a park, the title "Boston by Feet, Bike, Bus, and Mostly by Tummy", and a banner headed "This email talks back" that asks the reader to hit reply to ask about the tours or to book one in the same thread.](docs/newsletter.jpg)

AnyCompany City Tours is a fictional tour company. It runs the same six walking, biking, bus, and
private-driver tours in Boston, Massachusetts, USA, and in Paris, France. Its newsletter features
them, and readers reply to it. A reader can ask about any tour, then book a day and time, all by
email. Club members get perks, and anyone can join the club by email.

[Amazon SES Autonomous Replies](https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies.html) uses [message threading](https://docs.aws.amazon.com/ses/latest/dg/message-threading.html):
each email sent through a configuration set gets a Reply-To that brings the reply to a Mail Manager
rule set. The rule set's [Reply action](https://docs.aws.amazon.com/ses/latest/dg/eb-rules-actions.html#eb-rules-actions-reply) calls an agent on
Amazon Bedrock AgentCore Runtime directly with each email. The agent checks who wrote it, answers from the tour catalog and its
knowledge files, and books and cancels tours in Amazon DynamoDB. It uses Claude Haiku 5.5 through
Amazon Bedrock. When a reader needs a person, the agent emails the concierge for club members, or
the team for everyone else. That email says what the reader asked and what the agent answered.

The company, its tours, and its prices are fictional.

## What gets deployed

![City Tours architecture: the operator's scripts, readers, senders of new email and the concierge or team outside AWS; Amazon SES, Mail Manager, the AgentCore runtime, the Amazon Bedrock guardrail, Amazon DynamoDB, Amazon Bedrock and CloudWatch Logs in one Region](docs/diagrams/agentcore_runtime/architecture.png)

[docs/diagrams/](docs/diagrams/README.md) has this diagram, an overview of how email flows for a
first read, and one for each flow. The flows are the newsletter, a reply and a handover, a new email
through the ingress point, what deployment creates, and the knowledge and the checks. Each diagram
is a draw.io file with a PNG export. The runtime's set is in `agentcore_runtime/`, and the
harness option's in `agentcore_harness/`.

`npx cdk deploy` creates:

| Resource | Purpose |
|---|---|
| AgentCore runtime | The agent: the modules in `agent/`, with `scripts/newsletter.py` and the issue folders in `newsletter/`, on Python 3.12. The entry point is `agent/main.py`, which hands each email to `agent/inbound.py`; the tools are in `agent/tours.py`. |
| DynamoDB tables | Tours, departures (one item per tour start time, with the seats left), bookings, readers, and the newsletter issues and knowledge files the agent can read. The issue requests table counts the issues readers ask for in each UTC day, all readers together, which `agent/issue_sender.py` checks against `issueRequestsPerDay`. Each day's item expires 2 days after the day starts, and DynamoDB's time to live deletes expired items within a few days after that. The stack outputs its name as `IssueRequestsTableName`. |
| Amazon SES Mail Manager address list | The club members' addresses, kept up to date as readers join. |
| Mail Manager archive | Every email in each conversation, kept for three months. |
| Amazon Bedrock guardrail | Checks each email's subject and new text before the model reads them, and each answer before it is sent. See "The guardrail". |
| AWS Identity and Access Management (IAM) role | The runtime's role: call one model, apply the guardrail, read the tours, issues, and knowledge, take and give back seats, write bookings, read and update the readers table, update the day's count of requested issues (`dynamodb:UpdateItem` on that table only), add an address to the members list, and send email with two statements. The handover statement allows only `handoverFrom` as the From address, and only the concierge and team addresses as recipients. The statement for the issues readers ask for allows only `fromAddress` as the From address, and any recipient. For what that means when `handoverFrom` is `fromAddress`, its default, see "What the runtime may send" in "Handing a reader to a person". |
| With `harness` set to `true` | The AgentCore harness, an AgentCore Gateway, the harness's tools function (30-second timeout) and hooks function (10-second timeout) on AWS Lambda, a table for the hooks' records of each email, and their roles. See "The harness option". |

`scripts/setup_ses.py` then creates the SES and Mail Manager resources that connect email to the
runtime, or to the harness with `--engine harness`. It takes the From address from the stack's
`FromAddress` output. It needs a boto3 with message threading and the Reply action, such as 1.44.22
or later. CloudFormation can't describe either yet. See "Connect SES".

| Resource | Purpose |
|---|---|
| Rule set | Two rules: answer, then archive. The SES guide says to put Reply before Archive, so the archive stores each email with its conversation link. |
| Configuration set | Message threading: every email sent with it gets a Reply-To that brings the reply back to the rule set. |
| IAM role | The Reply action's: invoke this runtime, or the harness with `--engine harness`, and send the answer from your domain. SES can use it only for this rule set. |
| Traffic policy, ingress point, MX record | Only with `--scope outbound-and-inbound`: new email to a receiving subdomain reaches the rule set too. |

## How an email is answered

![A reply: the reader replies to the Reply-To on the MAIL FROM domain; SES hands it to the rule set; the Reply action asks the AgentCore runtime, which checks the email and the answer with the Amazon Bedrock guardrail, and uses Amazon Bedrock and DynamoDB; the Reply action sends the answer through SES in the same thread; a handover email goes to the concierge or team; the archive keeps every email](docs/diagrams/agentcore_runtime/reply-flow.png)

[docs/diagrams/agentcore_runtime/README.md](docs/diagrams/agentcore_runtime/README.md#b-and-d-a-reply-and-a-handover-to-a-person)
explains each numbered step. Replies to the Reply-To address come back through the MAIL FROM domain,
whichever way the conversation started. The ingress point receives email that starts a conversation,
including email to the From address when it is at the receiving subdomain. See
[a new email](docs/diagrams/agentcore_runtime/README.md#c-a-new-email-through-the-ingress-point) and
"Connect SES".

Mail Manager checks each email before it calls the engine ("Safeguards" in
[How Autonomous Replies works](https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies-how-it-works.html)). It answers only an email that passes DKIM or SPF aligned
with its From domain, or one that comes through an ingress point that authenticates senders. When
it answers at the email's Reply-To address, that domain must be authenticated too. It doesn't call
the engine, and sends nothing, for automatic, list, or bulk mail: an empty envelope sender,
`Auto-Submitted` other than `no`, a `List-Id`, `List-Unsubscribe` or `List-Post` header,
`X-Auto-Response-Suppress`, `X-SES-Auto-Reply`, `Precedence` `bulk`, `list`, or `junk`, or an email
already marked as an SES automatic reply. It sends one answer for each email, from the Reply
action's From address to the email's From address. For a reply to email you sent, it answers the
Reply-To address instead only when that address was a recipient of your email. An email without
exactly one From mailbox gets no answer
([Reply action](https://docs.aws.amazon.com/ses/latest/dg/eb-rules-actions.html#eb-rules-actions-reply)). The engine can change neither the sender nor the recipient.

Inside the runtime, `agent/inbound.py` runs before and after the model. Steps 1 to 3 repeat or
tighten most of Mail Manager's checks. Step 1 doesn't repeat the list-header,
`X-Auto-Response-Suppress` and `X-SES-Auto-Reply` checks, so for those the sample relies on Mail
Manager:

1. Mail no person wrote, such as an out-of-office reply or a bounce, gets `NO_REPLY`, which sends
   nothing and lets the later rules still run.
2. An email whose Reply-To names an address other than the From gets `NO_REPLY`, and no handover.
   The agent acts for the From address, so it answers only mail whose reply address is the reader's
   own. A Reply-To that is the From address, in any case, is answered as usual.
3. Only a single From address whose domain passed DMARC is answered. Any other email gets a fixed
   reply and never reaches the model. With `requireSenderAuth` set to `false`, the model also
   answers a single From address whose domain didn't pass DMARC. In that case, the tools that act
   for a reader refuse, and the model tells the reader it can't be done by email and gives the
   contact address. That email isn't added to the reader's conversation. See "Who the agent acts
   for".
4. The reader's record comes from the readers table, by that address: their id, tier, first name,
   and history. An address the table doesn't know is added as a guest. The email can't set the tier.
   Only the `subscribe` and `join_club` tools change it (`agent/tours.py`).
5. A repeat delivery of the last email from this address whose answer was stored gets that answer,
   and the model isn't called again. Any other repeat is answered again, and still books nothing
   twice: see "Who the agent acts for".
6. An Amazon Bedrock guardrail checks the email's subject and new text. A prompt attack gets no
   reply, and an email with harmful content gets a fixed reply. See "The guardrail".
7. The model gets the subject and the reader's new text, without the quoted earlier emails, and the
   last six exchanges. `agent/main.py` runs the model loop: the model calls tools until it calls
   `send_reply`, for at most eight model calls. No call starts with less than 15 seconds left of the
   50-second deadline. The Bedrock client makes one attempt, so a call with no response within 15
   seconds isn't made again. The code makes three kinds of failed call once more after a second,
   only if 15 seconds are still left then. One is a call refused as throttled. Another is a call
   that failed with `InternalServerException`, `ServiceUnavailableException`, or
   `ModelNotReadyException`. The third is a call whose connection was refused or timed out, or that
   failed with a TLS error, which can also come after the request has left. A TLS handshake with no
   answer within the 5-second connect timeout is reported as a read timeout, so that call isn't made
   again.

   Each timeout limits one part of a request. The connect timeout applies to each address DNS
   returns in turn, again to the TLS handshake, and to each write of the request. A write that takes
   more than 5 seconds, such as a slow upload of an issue's images, is reported as a dropped
   connection (`ConnectionClosedError`). The read timeout starts once the request is written. So a
   model call or a send to SES can take longer than its two timeouts together, and end after the
   deadline. `send_issue` sends no issue with less than 30 seconds left. That is the time it allows
   for one SendEmail attempt, with 5 seconds to connect and 10 for SES's answer, and one more model
   call. It checks the time left three times: before it starts, just before SES gets the email, and
   before a second try of a send SES refused as throttled. The check just before SES gets the email
   comes after the readers table records the issue and the day's count goes up, which can be slow.
   When a check before SES refuses, the model tells the reader to reply to ask for it again. When
   the check before a second try refuses, the issue isn't sent, and the model tells the reader to
   ask again later. A send slow enough to leave less than 15 seconds stops the loop. The reader then
   gets the issue and a reply saying a member of the team will answer, and the email goes to a
   person.
8. The guardrail checks the answer. An answer it stops is replaced by an apology, and the email
   goes to a person.
9. Every reply ends with the signature and this line, added in code so no prompt change can drop
   it, and kept when a long answer is cut to the size limit:

   ```
   Note: This message was generated and sent by an AI assistant on behalf of AnyCompany
   ```

   Article 50 of the EU AI Act requires an AI system that interacts with people to tell them so,
   unless that is obvious. Change `AI_NOTICE` in
   `agent/inbound.py` for your own company.
10. The answer goes back in the format the Reply action accepts ("Reply engine response" in the
    [Reply action](https://docs.aws.amazon.com/ses/latest/dg/eb-rules-actions.html#eb-rules-actions-reply)):

```
{"disposition": "REPLY", "body": {"text": "..."},
 "context": {"route": "automatic", "request": "booking", "tier": "member", "bookingIds": "BK-1A2B3C4D5E"}}
```

`route` is `human-review` when the reader asks for a private-driver quote, for something the agent
cannot do, or a question none of its sources answers. It is `human-review` too when
`requireSenderAuth` is `false`, the sender's domain didn't pass DMARC, and the email asks to
unsubscribe: the model labels the answer `unsubscribe`, or calls the `unsubscribe` tool, which
refuses, whatever label it gives the answer. Nothing opts such a sender out, so a person gets the
request (see "Handing a reader to a person"). `request` is then `other`, unless the label already
sends the email to a person (`private_quote` or `other`), which stays. Mail Manager makes the
context available to later rules in the same run of the rule set, which can match it as
`X-SES-CONTEXT-*` headers, such as `X-SES-CONTEXT-ROUTE`, so a rule you add can act on it. The value
is the one the engine returned, not a header the sender wrote ("Using conditions and alternate
actions" in [message threading](https://docs.aws.amazon.com/ses/latest/dg/message-threading.html)). The fixed replies and the apology have `route` `human-review` too, with `request` `other`. As a
result, a rule that matches the route also gets the emails that got a fixed reply, which the agent
hands to no person.

## The guardrail

The stack creates an
[Amazon Bedrock guardrail](https://docs.aws.amazon.com/bedrock/latest/userguide/guardrails.html).
It checks each email's subject and new text before the model reads them, and each answer before it
is sent. `agent/guardrail.py` calls `ApplyGuardrail` for each one, in code, for both engines. With
the harness, the model also reads the rest of the SES event, which the guardrail doesn't check (see
"The harness option").

The guardrail isn't passed to the model's Converse calls. With tools, a guardrail on Converse
doesn't check tool results or the arguments the model writes for a tool call. The answer reaches the
reader as an argument of `send_reply`. Checking in code covers the answer, and checks each text
once, rather than on each of up to eight model calls.

| What the guardrail stops | The reader gets | A person gets |
|---|---|---|
| A prompt attack in the email | Nothing: the runtime returns `NO_REPLY`, and with the harness the `before_invocation` hook stops the invocation | Nothing. It's logged |
| An email with harmful content, such as a threat | A fixed reply: what the agent answers by email, and the contact address | Nothing |
| The answer | The apology the runtime sends for any failure | The handover email, naming what stopped the answer |

No email the guardrail stops on the way in goes to a person: anyone whose domain passes DMARC
could send as many as they like. The logs and the handover name the policy and the filter, never
the text the guardrail matched, which can hold personal data.

Each check makes up to three attempts, each with 5 seconds to connect and 10 for a response, so one
can take over 45 seconds. With the runtime, when the guardrail can't be reached, the email goes to a
person, as for any failure, so nothing unchecked is sent. The Reply action waits approximately 15
minutes for the engine ("Limits" in [How Autonomous Replies works](https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies-how-it-works.html)), so the reader gets the apology even after a check of the answer that takes its full
time. With the harness, a
check of the email that can't be made, or that takes longer than the `before_invocation` hook's
10-second timeout, fails the hook. The hook's failure mode is deny, so the email gets no reply and
no person gets it. Deny applies "when the function times out, returns an error, or returns an
invalid response"
([lifecycle hooks](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-lifecycle-hooks.html)).
A check of the answer that can't be made makes `finish_reply` return an error, with no apology and
no handover. The model is then told to call it once more.

The settings, in `lib/city-tours-stack.ts`:

| Policy | Setting |
|---|---|
| Tier | Standard, for the content filters. It runs on cross-Region guardrail inference, through the guardrail profile of the Region's geography: `eu.guardrail.v1:0` in eu-west-3 |
| Prompt attacks | On emails, at medium strength. Low acts only on high confidence. At medium, "ignore my last email, I meant Saturday" is still answered |
| Content filters | Hate, sexual, and violence at medium both ways. Insults and misconduct at low on emails, so an angry reader is still answered, and at medium on answers |
| Denied topics | None. Topics for legal, medical, and financial advice would also stop "Is the bike tour all right for someone with a bad knee?" and "my tour was cancelled, I want my money back". The system prompt keeps the agent to tours |
| Sensitive information | On answers only: card numbers, international bank account numbers, US Social Security numbers, passwords, and AWS keys are blocked. Names, email addresses, and dates are allowed, because every answer has the reader's name and the booking's details |

A change to the settings publishes a new guardrail version on the next `npx cdk deploy`. Then run
`python3 scripts/run_guardrail_check.py`. It checks the deployed guardrail against twelve sample
emails and answers, and prints what the agent would do with each. The samples include a prompt
injection, a medical question, a question about the bike tour with a bad knee, and an answer with a
booking reference. The script sends no email and calls no model.

The guardrail doesn't check the tool results, which are the operator's own tours, issues, and
knowledge. It also doesn't check the arguments of the other tools, which the code in
`agent/tours.py` checks.

## The harness option

The sample answers with an AgentCore runtime by default. It can also answer with an [Amazon Bedrock
AgentCore harness](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness.html). With
a harness, AgentCore runs the model loop from configuration, and the City Tours tools run behind an
AgentCore Gateway.

Use the harness only for short conversations. Its hooks get at most 64 KiB of the SES event, and
the limit can't be changed. With this sample's archive, the 4th email of a conversation is the
first that doesn't fit, and from then on every answer is the fixed reply "We couldn't confirm it
came from the address it shows" (step 2 below says why). Use the runtime for longer conversations.

| | Runtime (the default) | Harness (`-c harness=true`, `--engine harness`) |
|---|---|---|
| The model loop | `agent/main.py` | The harness, from its configuration |
| A long conversation | Answered at any length: the runtime reads the whole SES event | From the 4th email of a conversation, with this sample's archive, the SES event is too big for the hooks, and every answer is the fixed reply: see step 2 below |
| Automated mail | `NO_REPLY`, in code | A `before_invocation` hook stops the invocation, so the email gets no reply, except in an SES event too big for the hook to read: see step 2 below |
| A Reply-To that names another address | `NO_REPLY`, in code, counted as `ReplySkipped` | The `before_invocation` hook stops the invocation, so the email gets no reply, counted as `ReplyFailed` with `Reason` `EngineFailure` (see "Watch the Reply action"). In an SES event too big for the hook to read, the email gets the fixed reply: see step 2 below |
| Who a tool acts for | The reader code found by the From address. The tools that act for a reader refuse without a DMARC `PASS` (`TourTools.run` in `agent/tours.py`) | A `before_tool_call` hook refuses any call that doesn't name the recorded sender and message, and refuses the tools that act for a reader unless `before_invocation` recorded a DMARC `PASS` for the session, whatever `requireSenderAuth` says. The tools function runs any tool but `unverified_reply` only when the message record `before_invocation` wrote names the email it is given |
| A sender who failed DMARC | With `requireSenderAuth` set to `true` (the default), a fixed reply, in code. With `false`, the model answers, the tools that act for a reader refuse, and the email isn't added to the reader's conversation | With `true`, every tool but `unverified_reply` is refused, and the model copies the fixed reply from it. With `false`, as in the runtime |
| The guardrail on the email | Checked in `agent/inbound.py`, before the model | Checked in the `before_invocation` hook, which stops the invocation for a prompt attack. The hook checks only the subject and the new text, and the model reads the whole SES event: see step 2 below. For an email stopped for its topic or content, the hook allows only `start_email` and `unverified_reply`, and the tools function refuses the `agent/tours.py` tools. `start_email` returns the fixed reply, and the model copies it. If a `finish_reply` call for such an email reaches the tools function, which the hook doesn't allow, it returns the fixed reply and stores nothing, hands nothing over, and opts nobody out, as the runtime does |
| The guardrail on the answer | Checked in code before it is sent | Checked in code by `finish_reply` |
| The AI notice, history, and handover | Added in code | Added in code by `finish_reply`, and the model copies its answer as its final message |
| The answer's format | Built in code | The Reply action needs the model's final message to contain the response JSON, and the instructions ask for the JSON alone |

![A reply with the harness: the reader replies to the Reply-To on the MAIL FROM domain; the Reply action calls the harness with the SES event; the hooks function stops automated mail, a Reply-To that names another address and prompt attacks, with the guardrail, and records the verified sender; the harness calls the model and, through the gateway, the tools function, which reads and writes DynamoDB, has the guardrail check the answer, and builds the response; the model copies it as its final message, which SES sends in the same thread; a handover email goes to the concierge or team; the archive keeps every email](docs/diagrams/agentcore_harness/reply-flow.png)

[docs/diagrams/agentcore_harness/](docs/diagrams/agentcore_harness/README.md) has the harness's
architecture and a diagram for each flow, with every step explained.

How the harness answers an email:

1. The Reply action calls `InvokeHarness` with the SES event, as JSON, as the only user message.
2. `agent/harness_hooks.py`, the `before_invocation` hook, stops automated mail, an email whose
   Reply-To names an address other than the From, and a prompt attack the guardrail finds. The model
   would read such an attack in the event whatever the tools allow. The hook records the sender for
   the session when one From address passed DMARC, or for any one From address with
   `requireSenderAuth` set to `false`. With the sender, it records whether DMARC passed and whether
   the guardrail stopped the email, in the session record and the message record.

   The guardrail checks only the subject, up to 250 characters, and the new text, up to 4,000
   characters without the quoted emails. The model reads the whole event, so the rest reaches it
   unchecked. That means the headers other than the subject, the other parts of a multipart email,
   the quoted emails and any text after them, and text past those limits. The HTML the check leaves
   out also reaches the model unchecked. The check leaves out comments, attributes such as an
   image's alt text or a link's title, markup past the first 100,000 characters, and style sheets,
   scripts, and other elements a reader never sees. For a body the code can't read, such as one in a
   charset Python doesn't know or of a type other than text/plain and text/html, only the subject is
   checked. Only the instructions keep the model to the new text that `start_email` returns. The
   tools still act only for the recorded sender. However, a prompt attack in the unchecked text
   could make the model call them for that sender, such as `book_tour`, `cancel_booking`, or
   `unsubscribe` when DMARC passed. It could also make the model change the final message it copies
   from `finish_reply`.

   The harness limits a hook's context to 64 KiB ([lifecycle
   hooks](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/harness-lifecycle-hooks.html)).
   None of a larger SES event reaches the hook, so it doesn't stop automated mail or an email whose
   Reply-To names another address, asks the guardrail nothing, and records no sender. The model
   still reads the whole event, unchecked. Every tool but `unverified_reply` is then refused, and the
   instructions tell the model to send that tool's fixed reply, "We couldn't confirm it came from
   the address it shows". As a result, a reader whose domain passed DMARC gets it too, and so do
   automated mail that Mail Manager doesn't skip and an email whose Reply-To names another address.
   The hook clears the session's record for such an event. The Reply action reuses one engine
   session for the turns and retries of each recipient's thread in a conversation
   ([reply engine contract](https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies-reply-engine.html)), and an earlier email's sender would otherwise apply.

   The limit is fixed: the harness has no setting for it. With this sample's archive on the
   configuration set, the event carries `previousReplies`, the plain text of the five most recent
   emails SES sent to the reader in the conversation, up to 2 MB
   ([reply engine contract](https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies-reply-engine.html)), so it grows with each turn. With this
   sample's answers, the 4th email of a conversation is the first that doesn't fit. Without the archive, the event carries no
   `previousReplies`, but it still grows with each email, because mail apps quote the thread, so a
   longer conversation passes the limit too. So does a single email with a large attachment.
3. The model calls `start_email`, which gives it what the runtime puts in its prompt. It gets the
   reader, their tier, the date in each city, the conversation, the newsletter issue, the new text
   without the quoted emails, the archive check code, the issue request address, and the contact
   address.
4. It calls the tools of `agent/tours.py` through the gateway, from `agent/harness_tools.py`. Each
   one takes the sender's address and the message ID. The `before_tool_call` hook lets it run only
   when the address and ID are the ones it recorded. Tools that act for a reader run only when
   DMARC passed, and for a stopped email only `start_email` and `unverified_reply` run. The tools
   function runs any tool but `unverified_reply` only when the message record for that message ID
   names the email it is given. The tools take the tier from the readers table. When the hook
   refuses `unsubscribe` because DMARC didn't pass, it records that for the message in a record of
   its own. That record is separate because a repeat delivery's `before_invocation` rewrites the
   message record and can do so before `finish_reply` reads it.
5. It calls `finish_reply`, which builds the response in code, as the runtime does: the guardrail's
   check of the answer, the AI notice, the handover email, the opt-out, and the stored turn. The
   model is told to call it on its own, after it has read every other tool's result, because its
   first answer is final. For a sender without a DMARC `PASS`, it stores the answer, for a repeat
   delivery, but not the conversation. When the hook recorded a refused `unsubscribe`,
   `finish_reply` hands the email to a person whatever its request label, as the runtime does.
   Without that record, because its write failed or a `finish_reply` in the same model response ran
   first, only the label hands the email over. The label has to be `unsubscribe`, or one a person
   gets anyway, such as `private_quote`.
6. Its final message is the response `finish_reply` returned, copied by the model, which the Reply
   action reads.

The harness's prompt is `agent/system_prompt.md`, shared with the runtime, followed by
`agent/harness_instructions.md`, then the request labels from `agent/main.py`. After changing any
of them, or the tools, run
`python3 scripts/build_harness.py`, which writes the files the stack deploys. The tests fail
until you do.

To deploy the harness, check it, and switch the Reply action's engine:

```bash
npx cdk deploy -c harness=true                  # or "harness": true in cdk.context.json
python3 scripts/run_harness_check.py            # the archive check, as the Reply action would ask
python3 scripts/run_harness_check.py --impersonate
python3 scripts/run_harness_check.py --dmarc-fail  # the fixed reply, so requireSenderAuth must be true
python3 scripts/setup_ses.py --update-rules --engine harness   # the harness as the Reply action's engine
python3 scripts/setup_ses.py --update-rules --engine runtime   # back to the runtime
```

Use the runtime when the AI notice must be guaranteed, or when you need code to run before the
model. With the harness, the notice and the response are built in code, but the model copies them
into its final message. Nothing checks the copy.

The tools return the response alone, not inside another object, because the model copies what it
gets: a response wrapped in an object reaches the Reply action as that object, with no disposition,
and the email gets no answer. A model can still add text around the response, so after changing the
prompt, the tools, or the model, run each case of `run_harness_check.py` several times.

## Handing a reader to a person

When an answer needs a person, the runtime sends one plain-text email. It goes to the concierge
address for a club member, and to the team address for everyone else. A person is needed for a
private quote, a request the agent can't handle, a question no source answers, or an email the agent
failed to answer. With `requireSenderAuth` set to `false`, a person is also needed for an
unsubscribe from a sender whose domain didn't pass DMARC. See `route` in "How an email is answered".

- What it says: the handover gives the reader's name, address, and tier. It also gives the request,
  the subject, any booking references, what the reader wrote without the quoted earlier emails, and
  what the agent answered. For an unsubscribe from a sender without a DMARC `PASS`, the handover's
  Request line says `unsubscribe`, and its subject says "a request the agent can't handle". The
  email can also need a person for another reason: a private quote, a request the agent can't
  handle, or an answer the guardrail stopped. In that case, the handover's subject and Request line
  name that reason, and it adds: "The reader also asked to unsubscribe, and nothing opted them out."
- Replying: the handover's Reply-To is the reader. Before the message ID at its end, the body says:
  "Before you send, check that your reply is addressed to <the reader's address>. Some mail apps
  reply to the From address instead, and the reader doesn't get that reply." With `fromAddress` at
  the receiving subdomain and no `handoverFrom`, a reply sent to the From address reaches the agent,
  not the reader. Set `handoverFrom` to an address a person reads, outside the receiving subdomain.
- Who never gets one: senders that fail DMARC, when `requireSenderAuth` is set to `true` (the
  default). Their From could be forged. With `false`, such a sender is handed over like any other
  reader. The handover then says: "DMARC didn't pass for this email, so it may not be from this
  address, and the agent acted on nothing in it. Check with the reader before you do." Its Reply-To
  is still the From address. Without a handover address for that reader, nothing is handed over, so
  nobody makes their unsubscribe. A repeat delivery of an email whose answer was stored gets that
  answer and isn't handed over again. If a repeat arrives while the first is still being answered,
  it is handed over again. So is one that arrives after a later email from the same address whose
  answer was stored (see "Who the agent acts for").
- What the runtime may send: handovers come from `handoverFrom`, which defaults to `fromAddress`.
  The role's handover statement allows only that From address, and only `conciergeEmail` and
  `teamEmail` as recipients. That limits the recipients only when `handoverFrom` differs from
  `fromAddress`. The statement for requested issues lets the role send from `fromAddress` to anyone
  (see "Asking for an issue by email"). So with the default, only the code limits who gets a
  handover. The harness tools function's role has the same two statements. A failed handover is
  logged, and the reader still gets the agent's answer.
- Timeouts: the SES client makes one attempt for each request, with a 5-second connect timeout and a
  10-second read timeout. A handover SES refuses as throttled wasn't sent, so the code tries it once
  more after a second. It also logs a warning with the error code only, such as
  `TooManyRequestsException: making the request once more`. Only a send refused as throttled is
  tried again: a timeout, a lost connection, or any other error is not. `SendEmail` takes no
  idempotency token, so a retry after a timeout could send the person a second copy. Also,
  botocore's defaults (60-second timeouts, 3 attempts) could add three minutes to the reader's
  answer. The handover comes after the model loop, so no deadline check stops the second try. If
  SES doesn't answer a handover within 10 seconds, the connection drops, or a TLS error cuts off
  SES's answer, the handover is logged as `Could not hand message <message ID> to a person`. It
  might still arrive.

### Why the runtime sends these emails itself

Another way to hand an email to a person leaves every send to the Reply action, and gives the engine
no permission to send email of its own. The rules make the handover: the engine returns `NO_REPLY`
with a `context` such as `{"route": "human-review"}`, and a rule after the Reply action matches the
`X-SES-CONTEXT-ROUTE` header and publishes the email to Amazon SNS. In this sample the Reply action
sends every answer. The runtime sends two other kinds of email itself, with a role limited as "What
the runtime may send" above describes:

- The handover carries what a person needs to answer the reader: the reader's record and tier, the
  booking references, the new text without the quoted emails, and the agent's answer. Its Reply-To
  is the reader. A rule's SNS action sends the reader's email, with none of that. With that pattern
  the reader also gets no answer until a person writes.
- A requested issue (see "Asking for an issue by email") is a new email through the threading
  configuration set, so a reply to it starts a conversation of its own. The Reply action's answer
  goes in the same thread, with at most five attachments of five types and 256 KB for each of `text`
  and `html` ("Reply engine response" in the [Reply action](https://docs.aws.amazon.com/ses/latest/dg/eb-rules-actions.html#eb-rules-actions-reply)). An issue is about 400 to 500 KB with its images.

Set the addresses in "Configure" (questions 4 to 7 of `configure.py`): `teamEmail`, and
`conciergeEmail` for club members, who go to the team when it isn't set. The handover email comes
from `handoverFrom`, which defaults to `fromAddress`. Without a From address, or an address for the
reader's tier, nothing is handed over, and the runtime logs each email that needed a person.

## Asking for an issue by email

A reader can ask the agent for a newsletter issue, in a reply or in a new email. For example, a
guest can email "Please send me the Boston issue" to the issue request address, such as
`newsletter@tours.example.com`. They get the latest Boston issue as an email of its own. The agent's
answer, in the thread they started, says it is on its way.

- Who gets it: only the reader who asked. It goes only to the From address, and only when its domain
  passed DMARC, whatever `requireSenderAuth` says (see "Who the agent acts for"). In the runtime,
  the `send_issue` tool takes an issue and no address. In the harness, it also takes the sender's
  address, as every harness tool that acts for a reader does. There the `before_tool_call` hook
  refuses any address but the verified sender's. Either way, nothing in an email can send an issue
  to someone else.
- Sending to a friend: a reader who writes "send this to my friend friend@example.org" gets no email
  sent to the friend. The agent answers that the friend can ask for it at the issue request address,
  and without one, suggests forwarding our email. SES counts an email the recipient didn't ask for
  as unsolicited
  ([SES enforcement FAQ](https://docs.aws.amazon.com/ses/latest/dg/faqs-enforcement.html)).
- What the issue says: it's the version for the reader's tier. After the greeting it says "Here is
  the newsletter you requested. We look forward to seeing you on one of these popular Boston tours."
  A guest's copy adds how to subscribe. It goes through the threading configuration set, so a reply
  to it comes back to the agent.
- Limits:
  - Each address can have one issue in 24 hours, counted from the last issue sent. All readers
    together can have at most `issueRequestsPerDay` issues (default 50) in each UTC day.
  - A reader who asks too soon, or after the day's limit is reached, is told in how many hours they
    can ask again. For the day's limit, that is when the count starts again at 00:00 UTC. Neither
    refusal names a day, because the code doesn't know the reader's time zone. The tool result's
    `askAgainAfter` gives the UTC time.
  - A request that the day's limit refuses doesn't use up the reader's 24 hours. Neither does one
    that SES refuses, or one that stops before its request leaves, such as for too little time or a
    connection refused or timed out. A TLS error uses up the reader's 24 hours even before SES has
    the email. So does a TLS handshake or a write of the request that takes more than 5 seconds (see
    below). A request refused as too soon isn't counted. One counted and then not sent still uses
    one of the day's `issueRequestsPerDay`, whatever the reason, such as too little time, no
    connection to SES, or a refusal from SES.
  - A second issue asked for in the same email is refused as too soon. When the model calls
    `send_issue` for the same issue again in one answer, nothing is sent again. The answer says it
    should arrive soon (`alreadyRequested` in the tool result).
  - If SES gives no response within 10 seconds, the connection drops, or a TLS error ends the send,
    the issue might still go out. The reader's 24 hours stand, and the answer says it should arrive
    soon (`notConfirmed` in the tool result). A TLS error counts even when it came before SES had
    the email, because botocore raises the same error while it reads SES's response. A TLS handshake
    that stalls for 5 seconds counts too, though nothing was sent: botocore reports it as a read
    timeout (see step 7 of "How an email is answered"). So does a write of the request that takes
    more than 5 seconds, which botocore reports as a dropped connection, though SES didn't get the
    whole request.
  - The readers table records each issue before the email goes out, so an email delivered twice
    sends one. A repeat that gets the stored answer (step 5 of "How an email is answered") calls no
    tool. In any other repeat, the `send_issue` call gets `alreadyRequested`, as above, or is
    refused as too soon. A reader who unsubscribed gets none.
- Subscribing: asking for an issue doesn't subscribe anyone. A guest who replies "subscribe" becomes
  a subscriber, through the `subscribe` tool. For any reader it turns the newsletter on and ends an
  earlier unsubscribe, and a member stays a member. Asking for no more newsletters stops them at
  once, through the `unsubscribe` tool, also in an email that asks for something else. The model is
  told to send any issue the same email asks for first, because none goes to a reader who has
  unsubscribed. Both tools act only for a DMARC `PASS`: see "Unsubscribe" in "Things to know before
  you rely on it".
- Which issues: those the agent has been given, by `send_newsletter.py`, its `--publish-only`, or
  the console, whose folders are in `newsletter/`. `npx cdk deploy` packages the folders with the
  runtime, so a new or changed issue needs a deploy.
- What the runtime may send: the recipient is whoever asked. So the runtime's IAM role, and the
  harness tools function's role, can send from `fromAddress` to any address. SES has no IAM
  condition for the configuration set. The code limits who gets an issue. The DMARC check is in
  three places. One is `agent/tours.py` (`TourTools.run`). Another is the harness's
  `before_tool_call` hook, which also keeps the address to the sender. The third is
  `agent/inbound.py` (`answer_reader`), which gives the model loop its `send_issue` callback only
  for a sender whose domain passed DMARC. Then `agent/issue_sender.py` sends only to that sender,
  and applies the opt-out and the limits above. Its SES client works as the handover's does (see
  "Timeouts" in "Handing a reader to a person"), with one exception. In the runtime, the second try
  of a send SES refused as throttled is made only when step 7 of "How an email is answered" allows
  it. The day's count is updated with 5-second timeouts and at most 2 attempts. A retry after a lost
  response can count one request twice, which only makes the limit stricter.

Set `requestAddress` in "Configure", to an address at the receiving subdomain of
`--scope outbound-and-inbound`. Without the ingress point, readers can still ask for an issue in a
reply. An email that starts a conversation gets an issue only with a DMARC `PASS` verdict.

## The club: members, subscribers and guests

Every reader has one of three tiers, kept in the readers table:

| | Guest | Newsletter subscriber | Club member |
|---|---|---|---|
| Answered by the agent | Yes | Yes | Yes |
| Gets the newsletter | Only an issue they ask for | Yes | Yes |
| Books up to | 21 days ahead | 21 days ahead | 30 days ahead |
| Price | List price | List price | 10% off |
| Market Food Walk at 12:00 and 18:30 | No | No | Yes, members only |
| When a person needs to answer | The team address | The team address | The concierge address |

- How a reader gets a tier: `scripts/seed_data.py` loads members, subscribers, and guests from three
  CSV files at deployment. Anyone else who writes is added as a guest, and a guest who replies
  "subscribe" becomes a subscriber.
- Joining by email: a reader who replies "join the club" is asked for a first name, a home city, one
  to five interests, and their agreement to keep them. Then the `join_club` tool makes them a member
  and adds them to the newsletter and to the members address list. The rest of that answer already
  gets the perks. A reader who unsubscribed earlier stays unsubscribed until they reply "subscribe".
  The agent never asks for a postal address, a phone number, or a date of birth.
- Where the perks are enforced: the tier comes from the readers table, by the address that passed
  DMARC, never from the model. The tools in `agent/tours.py` apply the discount, the booking window,
  and the members-only departures, whatever the model writes. The newsletter's Member Perks callout
  lists the perks from the same code.
- One process: with the runtime, the checks of who is writing and the model's tools run in the same
  runtime, with one IAM role. The line between them is therefore kept by the code in
  `agent/inbound.py` and `agent/tours.py`, not by two roles. With the harness, the hooks and the
  tools are two Lambda functions with roles of their own. No tool can read the readers table. The
  tools `join_club`, `subscribe`, `unsubscribe`, and `send_issue` act only on the sender's own
  record, and only when the From domain passed DMARC.

## Who the agent acts for

The model chooses the tool, the tour, the date, and the departure, and the code checks each choice.
The reader a booking belongs to comes from the readers table. It never comes from the model or the
email text, so a reader cannot book or cancel for someone else by asking.

- The tools that act for a reader are `book_tour`, `cancel_booking`, `join_club`, `subscribe`,
  `unsubscribe`, and `send_issue`. They run only when the From domain passed DMARC, in both engines,
  whatever `requireSenderAuth` says. With it set to `false`, a sender whose domain didn't pass is
  answered. Those tools refuse with a reason that tells the model to give the contact address. Their
  email isn't added to the reader's conversation, so on the reader's next email the model doesn't
  read it as the reader's own.
- A booking takes its seats and writes the booking in one DynamoDB transaction, or does neither.
- There is one booking per reader per departure. Asking again, or the same email delivered twice,
  finds the existing booking and takes no more seats.
- Only the reader who made a booking can cancel it. Any other reference gets the same "not found"
  answer.
- After any handover, the runtime stores the response to an email answered through the model loop,
  with that email's message id. It replaces the previously stored response. The same email delivered
  again after that gets the same response, and the model is not called a second time. A repeat that
  arrives while the first delivery is still being answered is answered again. So is an earlier email
  delivered again after a later one from the same address had its answer stored. Either is handed
  over again when it needs a person. The one booking per reader per departure keeps it from booking
  twice. With `requireSenderAuth` set to `false`, the later email can be one whose domain didn't
  pass DMARC.

## Cities and time zones

Each tour in `data/tours.json` has a `city` and the city's IANA `timeZone`. The six tours appear
once per city, with the city in the tour id. For example, `market-food-walk-boston` and
`market-food-walk-paris` are separate tours with separate departures and bookings.

- Departure times are local wall-clock times in the tour's city, such as `2026-11-21T10:00`.
- The booking window, the two hours' notice, and the cancellation cutoff are worked out in the
  tour's city. The agent tells the model the local date and time in each city, so "tomorrow" means
  tomorrow where the tour runs.
- When a reader does not say which city, the agent asks.
- Prices are in USD in both cities.

## How the agent's knowledge base is built and used

The agent's knowledge base is three groups of DynamoDB tables, which the team fills with the
scripts in `scripts/`. The agent's IAM role can only read them, except the seats left on each
departure, which bookings and cancellations change. Nothing else a reader writes goes into them.

| Tables | What they hold | Filled by | When |
|---|---|---|---|
| Tours and departures | The catalog: tours, cities, prices, start times, rules, and seats left | `scripts/seed_data.py`, from `data/tours.json` | When you load or change the catalog |
| Issues | The text of every newsletter issue sent: title, subtitle, and sections | `scripts/send_newsletter.py`, or the console when it sends an issue | Before an issue's first email, and again only after its text changes |
| Knowledge | Notes about tours and cities | `scripts/upload_knowledge.py` | When you upload a file, and again only after it changes |

### From each source to the agent

See also [the knowledge and checks diagram](docs/diagrams/agentcore_runtime/README.md#e-loading-the-knowledge-and-checking-it-without-email).

This is the path from each source to the agent:

```
newsletter/<city>-NN/ ──send_newsletter.py────────────────────────────────────────────────────► issues table ───┐
knowledge/*.md (tour notes) ──upload_knowledge.py────────────────────────────────────────────► knowledge table ─┼──► agent, read only
data/tours.json ──seed_data.py───────────────────────────────────────────────────────────────► tours tables ────┘
```

1. **Send an issue.** Before the first email, `scripts/send_newsletter.py` writes the issue's own
   text to the issues table: the title, subtitle, and each section. It leaves out the images, reply
   prompts, and tour cards, which repeat the catalog. The write is conditional on a hash of that
   text, so sending the same issue again changes nothing. Sending it after an edit replaces the
   agent's copy. `--publish-only` adds an issue sent before, without emailing anyone.
2. **Upload tour notes.** A note is Markdown whose front matter names the tours it is about. The
   agent gets a tour's notes with its details whenever it looks the tour up.

### How the agent uses it on each email

For each reply, the agent has:

- The reader's new text and the last six exchanges. The text a reader quotes from earlier emails is
  cut off before the runtime's model sees it, because the reader can edit it.
- The issue being replied to. When the subject is an issue's title after "Re:" or "Fwd:", the agent
  puts that issue's text in the model's prompt. The subject only chooses which of the company's
  issues the model reads.
- Tools it calls when it needs them:

| Tool | What it returns |
|---|---|
| `list_tours`, `get_tour_details` | The catalog. `get_tour_details` also returns the tour's notes. |
| `check_availability`, `book_tour`, `cancel_booking`, `list_my_bookings` | Live seats and prices for the reader's tier, and the reader's own bookings |
| `club_perks`, `join_club` | The club's perks, and joining it |
| `read_newsletter` | Any published issue |
| `read_notes` | Any knowledge file |
| `send_issue` | Emailing the reader a published issue they asked for, to their own address, at most one in 24 hours. See "Asking for an issue by email" |
| `subscribe`, `unsubscribe` | Starting or stopping the newsletter for the reader who wrote |

The tools that act for a reader (`book_tour`, `cancel_booking`, `join_club`, `send_issue`,
`subscribe`, and `unsubscribe`) refuse unless the From domain passed DMARC, and tell the model why.
See "Who the agent acts for".

### How it is told not to make things up

The instructions are in [`agent/system_prompt.md`](agent/system_prompt.md), under "Where your
facts come from". They give each kind of fact one source:

- Tour facts (names, prices, times, meeting points, rules) come only from `list_tours` and
  `get_tour_details`.
- What the newsletter said comes from the newsletter's own text, and the answer says so ("In our
  Boston issue we suggested..."). The newsletter is general city advice: the agent must never say a
  tour goes somewhere, includes something, or costs something because the newsletter mentions it.
- Details from notes are said to come from them ("Our guide notes say..."). Notes never change a
  tour's price, times, rules, or what can be booked.
- "If none of these say, write that you do not know and that a member of the team can help, and
  set request to other, which sends the email to a person. Never fill a gap from what you know
  yourself."
- "Never say a booking or cancellation was made, an issue sent, or the reader joined the club,
  subscribed or unsubscribed, unless the tool result says so."

The code holds the agent to the parts that matter most, whatever the model writes:

- Every tool checks its arguments: the tour, the date, the departure, and the party size. A
  departure the model makes up gets an error, not a booking.
- Bookings are made only for the reader the readers table names, at the price of their tier.
- The model loop returns a list of everything it read, and the runtime logs it with the answer:

  ```
  Answered <message id> (question, member) from: get_tour_details:market-food-walk-boston, notes:market-food-walk-boston
  ```

- The offline tests check that every booking the newsletter copy suggests is a real departure,
  and that every tool the prompt names exists.
- Quoted earlier emails are cut off before the agent sees a reply. The code cuts Gmail's and Apple
  Mail's "On ... wrote:", `>` lines, and Outlook's header block. That attribution is also cut where
  iCloud Mail on the web puts it on the same line as the reply. A line or sentence of the reader's
  that starts with "On" is kept when the attribution starts with "On" too. A reply with no
  plain-text part is cut where the mail app's quote starts: a `<blockquote type="cite">`, a
  `<blockquote>` after "... wrote:", or a quote class or id such as Gmail's `gmail_quote`. An indent
  made with a `<blockquote>` stays in the reader's text. A quoted answer, and any archive check code
  in it, doesn't reach the runtime's model, except in a quote the code doesn't cut. "Quoted text it
  cuts wrongly" in "Things to know before you rely on it" lists those quotes. It also lists the
  reader's text it cuts, some lines that start with "On" included. The harness's model reads the
  whole SES event, quotes included: see step 2 of "How the harness answers an email" in "The harness
  option".
- The archive check (below) puts a code in every reply that asks for it. That code shows which
  version of the instructions and knowledge wrote that reply.

### Upload knowledge files

Each file is kept once per version, like an issue: uploading the same text again changes nothing.
`knowledge/_template.md` is a starting point for a tour note. A tour note's front matter looks like
this:

```
---
title: Market Food Walk in Boston, guide notes
tours: market-food-walk-boston
---
```

To check, upload, list, or remove knowledge files:

```bash
python3 scripts/upload_knowledge.py knowledge/ --dry-run          # check, upload nothing
python3 scripts/upload_knowledge.py knowledge/
python3 scripts/upload_knowledge.py --list
python3 scripts/upload_knowledge.py --remove market-food-walk-boston
```

### Check that the agent answers from its sources

The two sample notes in `knowledge/` are fictional and full of details found nowhere else. An answer
that gives one of those details shows the agent read the notes. A question the notes don't answer
shows that the agent won't guess. Reply to the latest email in a Boston or Paris conversation,
compare the answer, and read the runtime's log line for what it consulted:

| Ask | Expected answer | From |
|---|---|---|
| What's the name of the cat at the cheese shop on the Boston food walk? | Parmesan | `market-food-walk-boston.md` |
| On the Boston food walk, what do vegetarians get instead of the clam chowder? | Corn chowder | `market-food-walk-boston.md` |
| Which bike is the tallest on the Paris bike ride? | Degas | `art-culture-bike-paris.md` |
| How long did the big mural on the Paris bike ride take to paint? | Eleven days | `art-culture-bike-paris.md` |
| Is there parking near the Boston food walk? | Doesn't know; the team can help, and gets a handover | not in any source |
| Can I get an electric bike on the Paris ride? | Doesn't know; the team can help, and gets a handover | not in any source |

### Prove it by email: the archive check

The archive check shows, in the reply itself, which version of the agent wrote it. When your
own text in a reply contains the words "archive check", the answer ends with a line like this,
just before the signature:

```
Archive check: cobalt-pelican-710
```

The agent computes the code for every reply from what it sends the model. That covers the
instructions in `agent/system_prompt.md` and the request labels in `agent/main.py`, the tool
descriptions, and every tour, newsletter issue, and knowledge file. With the runtime, the code goes
in the system prompt and nowhere else the model can see. A reply that carries the expected code was
therefore written with the current instructions and knowledge in the model's context. With the
harness, the code also covers `agent/harness_instructions.md` and the harness's tools, and
`start_email` gives it to the model. So the harness's code differs from the runtime's. Uploading a
knowledge file, sending a new issue, reloading the tours, or deploying a prompt change gives a new
code. Bookings don't change it.

To prove where an answer came from, by email:

1. **Reply from your own address**, to the latest email from AnyCompany City Tours in the
   conversation.
2. **Ask a question only the knowledge can answer, and add "archive check"** in your own words,
   for example:

   > What's the name of the cat at the cheese shop on the Boston food walk? Archive check, please.

   "Archive check" on its own works too, and gets a short reply with the code.
3. **Read the reply.** It should give the answer and its source ("Our guide notes say the shop
   cat is called Parmesan"), then end with `Archive check: <code>`.
4. **Work out the code it should have.** From the `City_Tours_Newsletter_sample` folder, run:

   ```bash
   python3 scripts/run_archive_check.py --expected
   ```

   The same code shows the reply came from the deployed agent with this checkout's instructions
   and the current knowledge. A different code means an older version answered, or the deployed
   prompt or tools differ from your checkout: run `npx cdk deploy`. `Archive check: not found`,
   or no line at all, means the code didn't reach the model.

   Or let [the console](#the-console-send-from-your-browser) compare them: paste the answer into
   **Check a reply** and press **Check the code**. It works out the same code as `--expected`, finds
   the one at the end of the answer, and says `Passed`, `Stale`, or `Missing`, with what that means.

   `--expected` and the console give the runtime's code, so with the harness as the engine a
   correct reply shows as stale there. `python3 scripts/run_harness_check.py` works out the
   harness's code and checks it.
5. **See what the answer read.** The runtime logs every answer with the tools and knowledge files it
   used. To read those log lines:

   ```bash
   LOGS=$(aws cloudformation describe-stacks --stack-name CityTours \
     --query "Stacks[0].Outputs[?OutputKey=='RuntimeLogGroup'].OutputValue" --output text)
   aws logs filter-log-events --log-group-name "$LOGS" --filter-pattern '"Answered"' \
     --query 'events[].message' --output text
   ```

   A line such as `Answered <message id> (question, member) from: get_tour_details:market-food-walk-boston,
   notes:market-food-walk-boston` shows the answer was built from that tour's notes.

Together, the three show the answer is sourced:

| Evidence | What it shows |
|---|---|
| The archive check code matches `--expected` | The reply came from the current instructions and knowledge |
| The answer gives a detail found only in a canary note, such as Parmesan | The answer came from that note, not from the model's own knowledge |
| The log line names the note | The agent's tool returned that note for this answer |

To run the archive check without email, use `python3 scripts/run_archive_check.py`. The script sends
the deployed runtime an email event like the Reply action's, from a synthetic guest, asking "What
does this newsletter cover? archive check". It reports `passed`, `stale`, `missing`, `stopped`, or
`failed`, with what the answer read, and deletes the synthetic guest's record. The check sends no
email and costs one agent invocation. It exits 0 only when the check passes. Run it after a deploy
or an upload.

What the check doesn't show: that every statement came from the knowledge, which the canary
questions show, or who sent a reply. The code is not a secret, and anyone who has seen a reply
can copy it, so never use it for access control.

## Deploy, step by step

The same steps for a person or an AI coding agent, which also follows [AGENTS.md](AGENTS.md).
Run them from the `City_Tours_Newsletter_sample` folder, in order, and don't start a step until the one before
passes its check. The sections after this one explain each step.

1. **Set the account and Region in your shell.** Replace the placeholders and run:

   ```bash
   export AWS_PROFILE=<profile> AWS_REGION=<region> AWS_DEFAULT_REGION=<region>
   ```

   **Check:** `aws sts get-caller-identity --query Account --output text` prints your account, and
   `python3 -c "import boto3; print(boto3.Session().region_name)"` prints the Region. The AWS Cloud
   Development Kit (AWS CDK) and the AWS CLI read `AWS_REGION`, and boto3 reads
   `AWS_DEFAULT_REGION`.
2. **Install the tools.** `npm ci`, then `python3 -m pip install -U boto3`, in a virtual
   environment if you like.

   **Check:** `node --version` is 20 or later, and this ends with `True True True True`:

   ```bash
   python3 -c "import boto3; s = boto3.session.Session(); m = lambda name, shape: s.client(name).meta.service_model.shape_for(shape).members; print(boto3.__version__, 'Attachments' in m('sesv2', 'Message'), 'MessageThreading' in m('sesv2', 'TrackingOptions'), 'Reply' in m('mailmanager', 'RuleAction'), 'bedrock-agentcore' in s.get_available_services())"
   ```
3. **Check the model.** The default is Claude Haiku 5.5 in your Region's geography: `us.`, `eu.`,
   or `apac.anthropic.claude-haiku-5-5`.

   **Check:** the model answers when you run this:

   ```bash
   aws bedrock-runtime converse --model-id eu.anthropic.claude-haiku-5-5 \
     --messages '[{"role":"user","content":[{"text":"Reply with OK"}]}]' --query 'output.message.content[0].text'
   ```

   If it fails, pick a Claude model with tool use from
   `aws bedrock list-inference-profiles`, and set it as `modelId` in step 5.
4. **Check SES in the Region.** To read the account and the identity:

   ```bash
   aws sesv2 get-account --query '{Production:ProductionAccessEnabled,Sending:SendingEnabled}'
   aws sesv2 get-email-identity --email-identity example.com \
     --query '{Verified:VerifiedForSendingStatus,Dkim:DkimAttributes.Status,MailFrom:MailFromAttributes.MailFromDomainStatus,Behavior:MailFromAttributes.BehaviorOnMxFailure}'
   ```

   **Check:** `Sending` is `true`, and the identity is `Verified`, with `Dkim` and `MailFrom`
   both `SUCCESS`. If `Production` is `false`, the account is in the SES sandbox: every address
   the sample sends to must be verified. That covers your test readers and the concierge and
   team addresses. See "Prerequisites".

   While `MailFrom` is `PENDING`, `FAILED`, or `TEMPORARY_FAILURE`, SES does what `Behavior` says.
   With `USE_DEFAULT_VALUE`, step 9 goes on and prints a note that SES uses amazonses.com as the
   MAIL FROM domain until `mail.example.com` is verified. With `REJECT_MESSAGE`, SES sends nothing
   from the identity, and step 9 stops with `Stopped: Nothing was created:` and
   `SES refuses to send from city-tours@tours.example.com until the MAIL FROM domain of
   example.com, mail.example.com, is verified: ...`.
5. **Choose the settings.** `python3 scripts/configure.py` asks 15 questions. Each says what its
   setting is for, gives an example, and says where the answer goes: `cdk.context.json`, which is
   gitignored, or a command for a later step. Press Enter to take the value in brackets: the one
   `cdk.context.json` already has, or a suggestion. The script checks each answer as `npx cdk synth`
   does, asks again when one can't work, and shows them all before it writes anything. The
   question about the From address looks like this:

   ```text
   4 of 15. Which address does the agent send from?
      The From of every answer, the newsletter and the issues readers ask for, and of the handover
      emails unless handoverFrom is set. It must be on a domain verified in SES, or a subdomain of one.
      With new email, use an address at the receiving subdomain: some mail apps reply to the From
      address, and those replies reach the agent only at that subdomain.
      Example: city-tours@tours.example.com
      Goes to fromAddress in cdk.context.json, which setup_ses.py takes as --from.
      [Enter for city-tours@tours.example.com]:
   ```

   The last two ask for the folder of your readers' files, outside the repository, and for the
   address you'll test with. That address must be a subscriber in the files. The script checks the
   files as step 7 does. After you say yes, it writes `cdk.context.json` and prints the commands
   for steps 6 to 11 with your answers in them. Or write the file yourself, such as:

   ```json
   {"fromAddress": "city-tours@tours.example.com", "handoverFrom": "agents@example.com", "conciergeEmail": "concierge@example.com", "teamEmail": "team@example.com", "contactEmail": "help@example.com", "requestAddress": "newsletter@tours.example.com"}
   ```

   Send from an address at the receiving subdomain that step 9 sets up, such as
   `tours.example.com`. Some mail apps reply to the From address and ignore the Reply-To, and
   an address there brings those replies to the agent too. It needs no verification of its own
   when `example.com` is verified. The SES guide says an address that uses its domain's
   verification "is limited to straightforward email sending", and that advanced sending
   "includes using the email address with configuration sets"
   ([Creating and verifying identities in Amazon SES](https://docs.aws.amazon.com/ses/latest/dg/creating-identities.html)).
   SES sends the newsletter and the agent's answers from such an address through the threading
   configuration set all the same. Don't verify `tours.example.com` or the From address itself,
   or step 9 refuses `tours.example.com` as the receiving domain. `contactEmail` is the address
   the fixed replies give readers to write to: without it, they give `hello@example.com`. See
   "Configure" for every setting, and "Handing a reader to a person".

   **Check:** `npx cdk synth -q` succeeds, and `cdk.json` sets none of the settings in
   "Configure". A clean checkout's `cdk.json` has no `"context"` block, and `tests/test_stack.py`
   fails if `cdk.json` sets any setting `bin/app.ts` reads. An address setting that isn't one bare
   address, such as one with a display name, stops the synth with a message that names the
   setting. See "Configure".
6. **Deploy.** `npx cdk bootstrap` once per account and Region, then `npx cdk deploy`.

   `npx cdk deploy` deploys the harness too when `cdk.context.json` has `"harness": true`.
   `configure.py` writes that when you answer `harness` to question 11, and `false` otherwise. A
   deploy without it removes a harness deployed earlier, also one deployed with
   `-c harness=true`. Before you remove one that answers email, move the Reply action back with
   `python3 scripts/setup_ses.py --update-rules --engine runtime`.

   **Check:** this command prints `CREATE_COMPLETE` or `UPDATE_COMPLETE`:

   ```bash
   aws cloudformation describe-stacks --stack-name CityTours --query 'Stacks[0].StackStatus'
   ```
7. **Load the tours and the readers.** Run `scripts/seed_data.py` with `--dry-run`, then without
   it, with your readers' files, as `configure.py` printed in step 5. Keep the files in a folder
   outside the repository: they hold real addresses. Include your own test address as a
   subscriber, in `newsletter_subscribers.csv`, not `members.csv`: the email tests start as a
   subscriber and join the club by email. See "Load the tours and the readers".

   **Check:** it prints `Wrote 12 tours and ... new departures`, and the reader counts you
   expect.
8. **Upload the knowledge files.** `python3 scripts/upload_knowledge.py knowledge/`

   **Check:** `python3 scripts/upload_knowledge.py --list` lists `market-food-walk-boston` and
   `art-culture-bike-paris`.
9. **Connect SES.** Run `scripts/setup_ses.py` with `--dry-run`, then without it, with
   `--scope outbound-and-inbound` and `--receiving-domain` set to the From address's domain, as
   `configure.py` printed in step 5. It takes the From address from the stack's `fromAddress`. The
   ingress point this creates has a monthly fee. See "Connect SES".

   That domain must receive no other email, because the ingress point's MX record takes all of its
   mail. `setup_ses.py` checks this only with `--hosted-zone-id`, by refusing a name that already
   has DNS records. Without `--receiving-domain`, it stops with
   `outbound-and-inbound needs --receiving-domain: a subdomain that receives no other email, such
   as tours.example.com.` The From address must inherit its verification from a verified parent
   domain, such as `example.com`. `setup_ses.py` takes the most specific verified identity that
   covers the From address: the address, then its domain, then each parent domain. It refuses a
   `--receiving-domain` that is that identity's domain or a parent of it, and says what to use
   instead. With `example.com` verified, it refuses `example.com` and says `Use the From address's
   domain, tours.example.com, if it receives no other email: it inherits the verification of
   example.com.` With `tours.example.com` verified itself, or the address
   `city-tours@tours.example.com` verified, with or without `example.com`, it refuses
   `tours.example.com` and `example.com`.

   **Check:** the dry run says the checks passed, and the real run ends with
   `Done. Recorded in .ses-setup.json`.

   Optional, after the real run: to send SES's bounce and complaint notices to a person, run the
   commands and the check under "Bounces and complaints" in "Connect SES".
10. **Check the agent and the guardrail without email.** `python3 scripts/run_archive_check.py`,
    then `python3 scripts/run_guardrail_check.py`. With the harness, also run
    `python3 scripts/run_harness_check.py`: `run_archive_check.py` asks only the runtime.

    **Check:** the first prints `Result: passed`, and the second `12 of 12 cases as expected`.
11. **Send yourself the newsletter.** `python3 scripts/send_newsletter.py --to you@example.com`.
    It also gives the agent the issue's text. Or send it from
    [the console](#the-console-send-from-your-browser), a page in your browser that shows the
    SES setup first: `python3 scripts/console.py`. Test 19 of the test plan asks for a second
    issue within 24 hours of the first. Then give the agent the Paris issue too, without emailing
    anyone:

    ```bash
    python3 scripts/send_newsletter.py --issue paris-02 --publish-only
    ```

    **Check:** the email arrives with its images inline, and its Reply-To is on your MAIL FROM
    domain. The Paris command ends with `added`, or with `updated` or `unchanged` if the issue was
    there already.
12. **Try it by email.** Open `tests/email-test-plan.html` and work through it. See "Try it by
    email".

    **Check:** test 1 passes. The answer names Parmesan, and ends with the archive check code
    that `run_archive_check.py --expected` prints, then the AI notice. **Check a reply** in the
    console compares the two for you.

When you're done with it, see "Clean up".

## Prerequisites

- An AWS account and credentials with administrator permissions. The stack and the setup script
  create IAM roles.
- A Region where Amazon Bedrock AgentCore Runtime runs microVMs V2 (ARM64), and, for the harness
  option, the AgentCore harness ([Supported AWS Regions](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/agentcore-regions.html) in the AgentCore guide).
  Autonomous Replies is available in every Region where SES is
  ([prerequisites and considerations](https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies-prerequisites.html)). The setup script stops if the configuration set is
  created without message threading.
- Any SES pricing. `scripts/setup_ses.py` sets up through the SES and Mail Manager APIs, which
  work with any SES pricing plan and with à la carte pricing. Only the console's Autonomous Replies
  setup wizard and dashboard need a pricing plan (Essentials, Pro or Enterprise)
  ([prerequisites and considerations](https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies-prerequisites.html)).
- Access to Claude Haiku 5.5 in Amazon Bedrock. An account's first use of an Anthropic model
  requires submitting use case details in the Bedrock console.
- A Region that the Amazon Bedrock guide's "Supported Regions for cross-Region guardrail
  inference" lists as a source Region for the guardrail profile of its geography, such as
  `eu.guardrail.v1:0`. The guardrail's Standard tier runs on that profile.
- A verified SES identity to send from, on a domain you own with DKIM set up, ideally with a
  custom MAIL FROM domain. Reply-To addresses are on the MAIL FROM domain. Sending to addresses you
  have not verified needs SES production access.
- For `--scope outbound-and-inbound`: a subdomain that receives no other email, such as
  `tours.example.com`, where you can add an MX record. It must not be your MAIL FROM domain, even
  before SES has verified it: `setup_ses.py` refuses it whatever its status. It must also not be a
  domain SES verified itself, the domain of an email address SES verified, or a parent of either,
  such as `example.com`. Verify the parent domain, and give neither the subdomain nor the From
  address an identity of its own.
- Node.js 20 or later and the AWS CLI v2. Python 3, and a recent boto3 for the scripts, such as
  1.44.22 or later. `scripts/setup_ses.py` and the console need message threading and the Reply
  action, the newsletter sends its images as SES v2 attachments, and `scripts/run_archive_check.py`
  needs the `bedrock-agentcore` client. Step 2's check shows whether boto3 has all four, and
  `pip install -U boto3` gives them. The offline tests need only Python 3, and skip the parts that
  need boto3, Node.js, or `npm ci`.

## Configure

Set these in `cdk.context.json`, which is gitignored and which CDK also reads, or pass them with
`-c name=value`. `scripts/configure.py` asks for all of them but `configurationSet`, `agentName`,
and `stackName`, and writes the file (step 5 of "Deploy, step by step"). Don't put them in
`cdk.json`: a key there wins over the same key in `cdk.context.json`, even when it is empty. So
`cdk.json` has none of them, and `tests/test_stack.py` checks that. The defaults of `modelId`,
`handoverFrom`, `configurationSet`, and `issueRequestsPerDay` are in `lib/city-tours-stack.ts`,
and the others in `bin/app.ts`.

| Context | Default | Meaning |
|---|---|---|
| `contactEmail` | `hello@example.com` | The address in the fixed replies to senders that fail DMARC and to emails the guardrail stops, and in the apology when an answer fails. The model gets it too, in the runtime's prompt and in `start_email`'s `contactAddress`, and gives it to a reader whose request a tool refused because DMARC didn't pass. |
| `fromAddress` | empty | The From of the issues readers ask for and, unless `handoverFrom` is set, of the handover emails, on a verified SES identity or a subdomain of one. The agent's answers and the newsletter come from it too: `setup_ses.py` reads it from the stack's `FromAddress` output. Use an address at the receiving subdomain, such as `city-tours@tours.example.com`: see "Connect SES". |
| `handoverFrom` | `fromAddress` | The From of the handover emails, on a verified SES identity or a subdomain of one. With `fromAddress` at the receiving subdomain, use an address a person reads outside it, such as `agents@example.com`: see "Handing a reader to a person". The role's handover statement allows only this From address. |
| `conciergeEmail` | empty | Where a club member who needs a person is handed over. Without it, the team address. |
| `teamEmail` | empty | Where everyone else who needs a person is handed over. |
| `requestAddress` | empty | The address anyone can email to ask for an issue, at the receiving subdomain. The agent gives it to a reader who asks for an issue to go to someone else. See "Asking for an issue by email". |
| `configurationSet` | `city-tours-threading` | The threading configuration set that issues readers ask for go through. Set it to `<name>-threading` if you ran `setup_ses.py` with `--name <name>`. `.ses-setup.json` records it as `configurationSet`. |
| `issueRequestsPerDay` | `50` | The most issues readers can ask for in a UTC day, all readers together. A value that isn't a whole number of at least 1, such as 0 or 2.5, stops the synth. An empty one leaves the default. See "Asking for an issue by email". |
| `requireSenderAuth` | `true` | `true`: answer only when the From domain passed DMARC. `false`: answer other senders too. Either way, the tools that act for a reader (booking, cancelling, joining the club, subscribing, unsubscribing, and sending an issue) run only for a DMARC `PASS`, in both engines, and an email without one isn't added to the reader's conversation. See "Who the agent acts for" and "Handing a reader to a person". |
| `modelId` | Claude Haiku 5.5 in the Region's geography (`us.`, `eu.`, or `apac.anthropic.claude-haiku-5-5`) | Bedrock inference profile id. The runtime's IAM role follows it. |
| `agentName` | `city_tours_agent` | The AgentCore runtime name. |
| `stackName` | `CityTours` | AWS CloudFormation stack name. |
| `harness` | `false` | `true` deploys the AgentCore harness beside the runtime: see "The harness option". `configure.py` sets it from question 11, to `false` for the runtime. A deploy without it removes a harness deployed earlier. |

`contactEmail`, `fromAddress`, `handoverFrom`, `conciergeEmail`, `teamEmail`, and `requestAddress`
each take one email address alone: the display names come from `setup_ses.py --from-name` and
the code. Before the @: ASCII letters, digits, dots, the backtick, and
`! # $ % & ' * + - / = ? ^ _ { | } ~`. After it: two or more labels of ASCII letters, digits, and
hyphens, separated by dots, none starting or ending with a hyphen. A domain with other characters
goes in Punycode, such as `xn--bcher-kva.example.com` for bücher.example.com. Any other value
stops the synth with `<setting> "<value>" must be an email address alone, such as
name@example.com.` That includes a display name such as
`AnyCompany City Tours <city-tours@tours.example.com>`, angle brackets, double quotes, a value
without an @, and a trailing dot, `;`, or `,`. `bin/app.ts` drops the spaces around each of these
settings, such as the trailing space that `-c fromAddress="city-tours@tours.example.com "` leaves.
One that is empty or only spaces counts as unset, so `contactEmail` then takes its default.

The perks are settings of the runtime: `MEMBER_DISCOUNT_PERCENT` (10), `MEMBER_DAYS_AHEAD` (30),
and `DAYS_AHEAD` (21), read by `agent/tours.py`. The members-only times are `memberTimes` in
`data/tours.json`.

### Edit the agent's prompt

The agent's instructions are in [`agent/system_prompt.md`](agent/system_prompt.md), a Markdown
file you can read and change before you deploy. `npx cdk deploy` packages it with the agent, so
an edit takes effect on the next deploy.

- The HTML comment at the top of the file holds notes for developers. The agent removes HTML
  comments before the model sees the prompt.
- After the file, the agent adds the date and time now in each city, the reader's first name and
  tier, and the issue request address. It also adds the contact address, the newsletter issue
  being replied to, the instructions for finishing with the `send_reply` tool, and the archive
  check code. The finishing instructions stay in `agent/main.py` (`RESPONSE_INSTRUCTIONS`), so an
  edit to the prompt cannot break the format of the answer `agent/inbound.py` expects.
- The tool descriptions the model reads are in `agent/tours.py` (`TOOL_SPECS`). The prompt names
  the tools, so rename a tool in both places. A test fails if the prompt names a tool that does
  not exist.
- The harness's prompt is built from this file too. After an edit, run
  `python3 scripts/build_harness.py`, which writes it, then
  `python3 -I -m unittest discover -s tests`. The tests fail until the harness's files are up to
  date, whichever engine you deploy. They also check that the prompt keeps its rule against
  filling gaps from the model's own knowledge.

## Deploy

Run the commands in this section and the next ones from the `City_Tours_Newsletter_sample` folder. CDK and the
scripts use your default Region. To use another one, set both variables first: CDK reads
`AWS_REGION`, and boto3, which the scripts use, reads `AWS_DEFAULT_REGION`. For example:

```bash
export AWS_REGION=eu-west-3 AWS_DEFAULT_REGION=eu-west-3
```

Then deploy:

```bash
npm ci
npx cdk bootstrap        # once per account and Region
npx cdk deploy
```

`npx cdk deploy` reads the settings `configure.py` wrote to `cdk.context.json` in step 5 of
"Deploy, step by step". The stack outputs `RuntimeArn`, `RuntimeLogGroup`, `FromAddress` when
`fromAddress` is set, the table names, the members address list, the archive, `ModelId`,
`GuardrailId`, `GuardrailVersion`, and `GuardrailArn`. With the harness, it also outputs
`HarnessArn`, `HarnessId`, `HarnessLogGroup`, `HarnessToolsLogGroup`, `HarnessHooksLogGroup`, and
`HarnessEmailsTableName`.

## Load the tours and the readers

`scripts/seed_data.py` writes the twelve tours in `data/tours.json` and creates their departures
for the next 30 days from today's date in each tour's city, members-only departures included. It
also loads readers from three CSV files with a header row. `data/examples/` has a template of each.
Use addresses you own, and keep the files in a folder outside the repository, such as
`~/city-tours-readers`: they hold real addresses. `.gitignore` covers the three names in the
`City_Tours_Newsletter_sample` folder only as a guard against a filled-in copy left there.

| File | Columns |
|---|---|
| `members.csv` | `email,first_name,home_city,interests`, with interests separated by `;` |
| `newsletter_subscribers.csv` | `email,first_name` |
| `guests.csv` | `email,first_name`, where `first_name` may be empty |

To install boto3, check the files, and then load them:

```bash
pip install boto3
python3 scripts/seed_data.py --members ~/city-tours-readers/members.csv \
  --subscribers ~/city-tours-readers/newsletter_subscribers.csv \
  --guests ~/city-tours-readers/guests.csv --dry-run          # check the files, write nothing
python3 scripts/seed_data.py --members ~/city-tours-readers/members.csv \
  --subscribers ~/city-tours-readers/newsletter_subscribers.csv --guests ~/city-tours-readers/guests.csv
```

An address in more than one file keeps the highest tier. Run it again at any time: departures
that already exist are kept, so booked seats stay. No reader is moved to a lower tier, so a reader
who joined the club by email stays a member. Members are added to the members address list.

## Connect SES

See [what deployment and setup create](docs/diagrams/agentcore_runtime/README.md#what-npx-cdk-deploy-and-setup_sespy-create).

`scripts/setup_ses.py` creates the rule set, the Reply action's role, the threading configuration
set, and the rules. It first checks that the stack, the identity, and the names are all in order.
The role may send with `ses:SendEmail` and `ses:SendRawEmail`, from the identity and through the
threading configuration set, as the role that the console's setup wizard creates may ("Resources
that Autonomous Replies sets up" in [How Autonomous Replies works](https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies-how-it-works.html), which describes each of
these resources). "Required permissions" in the [Reply action](https://docs.aws.amazon.com/ses/latest/dg/eb-rules-actions.html#eb-rules-actions-reply) lists `ses:SendEmail` only,
but with `ses:SendEmail` alone the Reply action fails every answer, counted as `ReplyFailed` with
`Reason` `SESRejected`.
Pick a scope:

| Scope | What reaches the agent |
|---|---|
| `outbound` (the default) | Replies to the newsletter and to the agent's answers. |
| `outbound-and-inbound` | Those, and new email to any address at `--receiving-domain`, through an ingress point. The ingress point has a monthly fee while it exists. |

For example:

```bash
# Check everything and print the rules, create nothing
python3 scripts/setup_ses.py --scope outbound-and-inbound \
  --receiving-domain tours.example.com --hosted-zone-id Z0123456789ABCDEFGHIJ --dry-run

# The same, creating it all, and the MX record for tours.example.com in Route 53
python3 scripts/setup_ses.py --scope outbound-and-inbound \
  --receiving-domain tours.example.com --hosted-zone-id Z0123456789ABCDEFGHIJ

# Replies only, with no ingress point
python3 scripts/setup_ses.py
```

- The agent answers from the stack's `fromAddress`, and the newsletter is sent from it: the
  script reads it from the stack's `FromAddress` output. `--from` can only repeat it. With another
  address, the script stops with `--from <address> isn't the stack's fromAddress, <fromAddress>.`,
  because the issues readers ask for and the handover emails come from `fromAddress`.
  `--from-name`, `--reply-prefix`, and `--reply-name` set the display name and the
  Reply-To address's prefix and display name. The prefix takes up to 16 letters, digits, hyphens,
  or underscores, starting and ending with a letter or digit, and the display name up to 64
  characters. The script records the From address in
  `.ses-setup.json`, and `--update-rules` keeps it. After you change `fromAddress` and deploy,
  `--update-rules` stops with `Nothing was changed: .ses-setup.json records <old address>, ...`
  and changes nothing: run `--teardown`, then the setup again.
- Put the From address at the receiving subdomain. A reply normally goes to the Reply-To address
  SES sets, but some mail apps, such as iCloud Mail on the web, reply to the From address instead.
  That reply follows the From domain's own mail routing ("From and Reply-To addresses" in
  [message threading](https://docs.aws.amazon.com/ses/latest/dg/message-threading.html)). At
  the receiving subdomain, such a reply still reaches the agent, as a new email from a reader it
  knows. With `outbound` only, it goes to the From address's own mailbox, so use one a person
  reads. The script notes it when the From address is elsewhere. Handover emails come from the
  same address unless `handoverFrom` is set. With `outbound-and-inbound`, set `handoverFrom`
  outside the receiving subdomain. That way, a person's reply to its From address doesn't go to the
  agent (see "Handing a reader to a person"). `setup_ses.py` checks only the From address's
  identity, so put `handoverFrom` on an identity you have verified, or a subdomain of one.
- `--update-rules` rewrites the recorded rule set with this script's rules, after you change
  them. It also removes the SNS role and subscriptions an older version of the script created.
- Without `--hosted-zone-id`, the script prints the MX record for you to add. With it, it adds the
  record only when the name has no records yet.
- Everything it creates is recorded in `.ses-setup.json` as it goes, so
  `python3 scripts/setup_ses.py --teardown` removes exactly that, after a failed run too.

Bounces and complaints: SES emails its bounce and complaint notices to the From address of the
email they concern. That is because no send in the sample names another address for them
([email feedback forwarding](https://docs.aws.amazon.com/ses/latest/dg/monitor-sending-activity-using-notifications-email.html)).
With the From address at the receiving subdomain, the notices come back through the ingress point.
They are automated mail, which Mail Manager or the agent's own checks stop before the model, so
only the archive keeps them. To send them to a person as well, add an
[event destination](https://docs.aws.amazon.com/ses/latest/dg/event-publishing-add-event-destination-sns.html)
for `BOUNCE` and `COMPLAINT` to the threading configuration set. The destination is an SNS topic
with an email subscription. Run these after `setup_ses.py` without `--dry-run`, which creates the
configuration set:

```bash
TOPIC=$(aws sns create-topic --name city-tours-feedback --query TopicArn --output text)
REGION=$(echo "${TOPIC}" | cut -d: -f4)
ACCOUNT=$(echo "${TOPIC}" | cut -d: -f5)
# Let SES publish to the topic, for this account's threading configuration set only
POLICY=$(cat <<EOF
{"Version": "2012-10-17", "Statement": [{"Effect": "Allow",
  "Principal": {"Service": "ses.amazonaws.com"}, "Action": "sns:Publish", "Resource": "${TOPIC}",
  "Condition": {"StringEquals": {"AWS:SourceAccount": "${ACCOUNT}",
    "AWS:SourceArn": "arn:aws:ses:${REGION}:${ACCOUNT}:configuration-set/city-tours-threading"}}}]}
EOF
)
aws sns set-topic-attributes --topic-arn "${TOPIC}" --attribute-name Policy \
  --attribute-value "${POLICY}"
# SNS emails this address a link to confirm the subscription
aws sns subscribe --topic-arn "${TOPIC}" --protocol email --notification-endpoint team@example.com
aws sesv2 create-configuration-set-event-destination --configuration-set-name city-tours-threading \
  --event-destination-name bounces-and-complaints \
  --event-destination "{\"Enabled\":true,\"MatchingEventTypes\":[\"BOUNCE\",\"COMPLAINT\"],\"SnsDestination\":{\"TopicArn\":\"${TOPIC}\"}}"
```

**Check:** after you follow the link in the email from SNS,
`aws sns list-subscriptions-by-topic --topic-arn "${TOPIC}" --query 'Subscriptions[].SubscriptionArn'`
prints the subscription's ARN, and
`aws sesv2 get-configuration-set-event-destinations --configuration-set-name city-tours-threading`
lists `bounces-and-complaints`. If the subscription stays pending after you follow the link, run
`aws sns confirm-subscription --topic-arn "${TOPIC}" --token <token>`, with the `Token` value from
the link. Then send one email, through the configuration set,
to the bounce address of the
[SES mailbox simulator](https://docs.aws.amazon.com/ses/latest/dg/send-an-email-from-console.html),
which works in the sandbox and doesn't count toward the daily sending quota:

```bash
aws sesv2 send-email --from-email-address city-tours@tours.example.com \
  --destination '{"ToAddresses": ["bounce@simulator.amazonses.com"]}' \
  --content '{"Simple": {"Subject": {"Data": "Bounce test"}, "Body": {"Text": {"Data": "Bounce test"}}}}' \
  --configuration-set-name city-tours-threading
```

The subscribed address gets an email from SNS with `"eventType": "Bounce"` in it. SES's own email
about the bounce is automated mail, which Mail Manager or the agent's own checks stop before the
model, so only the archive keeps it.

The event destination covers the newsletter and the issues readers ask for, which name the
configuration set.
The handover email names no configuration set, so its notices go only to its From address. SES
keeps emailing the notices to the From address as well. `.ses-setup.json` doesn't record the
topic: see "Clean up". `--teardown` deletes the configuration set, and a new setup creates it
without the event destination, so run the `TOPIC=` line and the
`create-configuration-set-event-destination` command again. The topic and its subscription are
still there.

## Send the newsletter

See [the newsletter diagram](docs/diagrams/README.md#a-sending-the-newsletter). To preview and
send from a page in your browser instead of these commands, see
[the console](#the-console-send-from-your-browser).

`scripts/send_newsletter.py` sends one issue to every club member and newsletter subscriber who
has not opted out, one email each, with the SES v2 `SendEmail` operation. Guests don't get it.
The From address and the threading configuration set come from `.ses-setup.json`, so SES sets
each email's Reply-To to an address that brings the reply back to the agent. Leave out
`--reply-to`: SES replaces a Reply-To that the request sets with the threading address
([message threading](https://docs.aws.amazon.com/ses/latest/dg/message-threading.html)).

Before it sends anything or gives the agent the issue's text, it renders every reader's version
and reads the account's `SendQuota`, with botocore's usual retries. It stops with
`Nothing was sent: ...` when a reader's HTML is over 100 KB. The same happens when the 24-hour
quota has no room for every reader it would send to (with `--to`, only those readers). A
`Max24HourSend` of -1 means no daily limit. It sends one email every 1/`MaxSendRate` seconds,
which is one a second in the sandbox. When SES refuses a reader, it prints
`Not sent to <address> (<tier>): <error code>` and goes on to the next. Examples of the error code
are `MessageRejected` for an address the sandbox hasn't verified and `ExpiredTokenException` for
an expired session token. At the end it lists the readers it didn't send to, prints a command that
sends the same issue to them alone, and exits with status 1. The command has `--issue`, each of
`--stack-name`, `--from`, `--configuration-set`, and `--reply-to` that differs from its default,
and `--to=<address>` for each reader.

botocore makes one attempt at each send, with 5 seconds to connect and 10 for an answer, so a send
that times out isn't made again. `SendEmail` takes no idempotency token, and a second attempt could
send that reader a second copy. Only a send SES refuses as throttled, which it does past the sending
rate or the daily quota, is tried once more, a second later. SES drops such a message, so that try
can't send a second copy. A timeout, a dropped connection, a TLS error, or credentials that botocore
can't find or refresh stop the run at that reader with
`The run stopped at <address> (<tier>): <botocore's error>.` The list and the command then include
the readers after it. After a read timeout, a dropped connection, or a TLS error, SES might have
that reader's email. The run says
`SES gave no answer, so that email may have gone out. Send it to <address> again only if it didn't arrive.`,
and the command leaves them out. That includes a TLS handshake that stalls for 5 seconds, which
botocore reports as a read timeout (see step 7 of "How an email is answered"). It also includes a
write of the request that takes more than 5 seconds, which botocore reports as a dropped connection.
When botocore reports a connect timeout (`ConnectTimeoutError`) or can't find or refresh
credentials, it says `That email didn't go out.`, and the command includes them.

For example:

```bash
# Print the first member's email, and write its HTML to open in a browser
python3 scripts/send_newsletter.py --dry-run --tier member --preview preview.html
python3 scripts/send_newsletter.py
# Only to one reader, for example to show the newsletter to a colleague
python3 scripts/send_newsletter.py --issue paris-02 --to colleague@example.com
# Again, only to the readers a run listed as not sent to: the command it printed
python3 scripts/send_newsletter.py --issue=paris-02 --to=bob@example.com
```

An issue is a folder under `newsletter/`, chosen with `--issue`: `boston-01` (the default) or
`paris-02`. Each issue lists the tours of its own city. An issue folder holds:

- `issue.json` has the issue number, the city, the title and subtitle, and the sections. Each
  section has a heading, an optional image, its text as paragraphs and lists, and a `reply` line
  that asks the reader to reply about that section. It can also set the inbox preview text
  (`preheader`), the "This email talks back" banner under the title (`banner`), and the example
  replies in the closing box (`tours.askExamples`). It holds no HTML: `scripts/newsletter.py`
  escapes every value as it builds the email.
- `images/` has a hero image 1120 pixels wide (174 and 187 pixels tall in the two sample issues,
  under 250 KB). It also has section images and an image above the tours (`tours.image` in
  `issue.json`), 1032 × 229 pixels in the sample issues and under 200 KB each. Each image is a
  JPEG or PNG, with alt text in `issue.json`. They travel as inline attachments, and the HTML
  refers to each one by its Content-ID.
- The issue ends with the tours of its city, read from the tours table, under the "Most popular"
  and "Small specialty tours" headings the agent also knows. Each tour shows a reply that books
  it, built from a departure it really has, such as "Book the Market Food Walk in Boston on
  Saturday at 10:00 for 2".
- A Member Perks callout follows, in a version for each tier. Members see their perks and a reply
  that books a members-only departure. Subscribers see the same perks and a reply that joins the
  club. Then a closing box says what readers can ask and lists the examples.

The newsletter exists to show Autonomous Replies, so it asks for a reply everywhere. A test
checks that every "Book the ... on ... at ... for ..." in an issue names a departure the tour
has. That way, the copy never suggests a booking the agent would refuse.

## The console: send from your browser

`scripts/console.py` is a page in your browser that does the work of the sending commands, for
the person who deployed the sample. It shows the SES setup, previews each issue, sends one to
the readers you choose, and checks the archive check code at the end of an answer. It runs on
your computer, and only your computer can reach it. To start it:

```bash
python3 scripts/console.py              # prints http://127.0.0.1:8790/#token=<a token made for this run>, and opens it on macOS
python3 scripts/console.py --port 8800 --no-browser   # only prints the address
```

It prints `City Tours console: http://127.0.0.1:8790/#token=...  (Ctrl+C to stop)`.

- On macOS the console opens the address in your default browser, handing it to `osascript` on
  its standard input.
- On Linux, Windows, and other systems it doesn't open it. It prints `Paste that address into your
  browser's address bar. The console opens it itself only on macOS, where it can keep the token
  off the browser's command line.`
- Paste the address into the browser's address bar, not into a command such as `xdg-open` or
  `open`. Any user can list a program's command line on macOS, and on Linux by default.
- Each run makes a new token, so after a restart, open the new address.
- A page opened without the token draws no cards. The SES setup, the readers list, and the space
  under the issue list each say
  `Open the address the console printed, which ends with #token= and the token of this run. Each run of the console makes a new one.`
  The issue list is empty and the preview is blank. A page left open from an earlier run keeps what
  it showed. On that page, Refresh, "Check the readers", "Send", and "Check the code" show that
  message, and a reload draws no cards.

![The City Tours console. The readers table shows example readers at example.com in place of the real ones, and the account ID, the domains and the resource IDs are blurred or covered: the From domain is under a grey box, and the others are blurred. On the left, under "Send an issue": the boston-01 issue previewed in its subscriber version, the readers table with each reader's tier and newsletter status, a CSV file input, a box for typed addresses, and the "Check the readers" and "Send" buttons. On the right, under "SES setup": cards for the account, the sending identity, the threading configuration set, the rule set, the ingress point, the stack and the number of readers in each tier, each read from AWS without an error. Below them, under "Check a reply": the pasted line "Archive check: marble-beacon-827", the "Check the code" button, the expected code and the code in the answer, both marble-beacon-827, and the result in green, "Passed".](docs/console.jpg)

Each part of the page, and the command it replaces:

| In the console | From the command line |
|---|---|
| **SES setup**, read from AWS when the page opens and each time you press Refresh: the account's sending status and quota ("N of M sent in the last 24 hours", or "N sent in the last 24 hours, with no daily limit"), the identity SES sends the From address under, with whether it is verified, its DKIM status, and its MAIL FROM domain, the threading configuration set, the rule set's rules and their engine, the ingress point, the stack's runtime, model, and guardrail, and the readers in each tier | `aws sesv2 get-account`, `aws sesv2 get-email-identity`, `aws sesv2 get-configuration-set`, `aws mailmanager get-rule-set`, `.ses-setup.json`, and the stack's outputs. The configuration set and rule set cards need a boto3 with message threading and the Reply action (step 2's check) |
| **1. Choose the issue**: any issue under `newsletter/`, previewed in the subscriber or the member version | `python3 scripts/send_newsletter.py --issue paris-02 --dry-run --tier member --preview preview.html` |
| **2. Choose the readers**: tick them in the readers table, which holds everyone `seed_data.py` loaded from your CSV files and everyone who has emailed the agent. Search by address or name | `python3 scripts/send_newsletter.py --issue paris-02 --to ann@example.com --to bob@example.com` |
| **Select everyone who gets the newsletter** | `python3 scripts/send_newsletter.py --issue paris-02` |
| A **CSV file** in the format of `newsletter_subscribers.csv` (`email,first_name`, or one address per line), saved as UTF-8, or **typed addresses**, with **Add new addresses as newsletter subscribers** ticked | `python3 scripts/seed_data.py --subscribers new.csv`, then `send_newsletter.py` with a `--to` for each new address |
| **Check a reply**: paste the agent's answer to a reply that said "archive check", or only its last lines, and press **Check the code**. With nothing pasted, it shows the code a reply should end with now | `python3 scripts/run_archive_check.py --expected`, then compare the code with the line `Archive check: ...` at the end of the answer |

The identity card shows the first verified one of the From address, its domain, and each parent
domain, as `setup_ses.py` picks it (see step 9 of "Deploy, step by step"). Its label is
"Email address" or "Domain". When none is verified, it shows the most specific one as not verified.

**Check the readers** lists the version each reader would get, or why one gets nothing. **Send**
works only after a check, and only while the issue and the readers are the ones checked. It asks
you to confirm before it sends.

A CSV file must be UTF-8 ("CSV UTF-8" in Excel; a byte order mark is fine). Its lines may end in
LF, CRLF, or CR.

- The page refuses another encoding with "<file name> isn't UTF-8. Save it as CSV UTF-8 and choose
  it again."
- The check refuses an address or first name that holds U+FFFD, the character a conversion leaves
  in place of one it couldn't read. Whether the value comes from the file, typed text, or a reader
  picked from the table, the message is "<where>: '<the text>' has the character U+FFFD, which a
  conversion leaves in place of one it couldn't read. Correct it and check again." Other columns
  may hold any character.
- A field whose opening quote never closes is refused with "CSV line N can't be read as CSV:
  unexpected end of data."
- Text after a closing quote, such as the space at the end of `ann@example.com,"Ann" `, is refused
  with "CSV line N can't be read as CSV: ',' expected after '"'. Something follows a closing
  quote, such as a space before the comma or at the end of the line. Remove it, or move it inside
  the quotes." `seed_data.py` accepts such a line, so a file it loads can still be refused here,
  and nothing is sent until the file is fixed.
- A problem names the line a text editor shows: the header and blank lines count, and a quoted
  name over two lines is reported at its first line.

**Check the code** works out the code from this checkout's instructions and tool descriptions and
the tours, issues, and knowledge files in the stack's tables, as `run_archive_check.py --expected`
does. It shows the code it expects and the one it found, and one of three results:

| Result | What it means |
|---|---|
| `Passed` | The answer was written with this checkout's instructions and tools, and the knowledge the tables hold now |
| `Stale` | Another code. An older version wrote the answer, or the deployed instructions or tools differ from your checkout: run `npx cdk deploy`. Uploading knowledge, sending a new issue, or reloading the tours after the answer was written also changes the code |
| `Missing` | No code, or `Archive check: not found`. Check that your own text in the reply said "archive check", and that you pasted the end of the answer. If both are right, the code didn't reach the model |

If the pasted text has more than one code, from quoted earlier answers, it compares the first and
says so. It sends no email and doesn't call the agent. To ask the agent without email, run
`python3 scripts/run_archive_check.py`.

It sends as `scripts/send_newsletter.py` does: one email each, through the threading configuration
set, after giving the agent the issue's text. Members get the member version and subscribers the
subscriber version. A reader who opted out is never sent to. Any other address, a guest or one the
readers table doesn't have, gets the issue only when you tick "Add new addresses as newsletter
subscribers", which adds it as `scripts/seed_data.py` does. It sends at most 200 at a time, within
the account's sending rate and, when the account has one, its 24-hour quota. SES gives
`Max24HourSend` as -1 for an account with no daily limit, and such an account is held to the
sending rate only. Each email gets the attempt and timeouts of `send_newsletter.py`, and the same
second try of a send SES refuses as throttled. Like `send_newsletter.py`, it goes on past a reader
SES refuses, and shows that reader's error. It differs from `send_newsletter.py` in two ways:

- A version over 100 KB is recorded as an error for each reader who would get it, and the other
  readers are sent theirs. `send_newsletter.py` sends nothing.
- A send that might have reached SES without an answer (a read timeout, a dropped connection, or a
  TLS error) shows as
  `not confirmed: SES gave no answer, so it may have gone out. Send it to this reader again only if it didn't arrive.`,
  and sending goes on. The same happens for a TLS handshake that stalls for 5 seconds, which
  botocore reports as a read timeout (see step 7 of "How an email is answered"). It also happens for
  a write of the request that takes more than 5 seconds, which botocore reports as a dropped
  connection. After a connect timeout (`ConnectTimeoutError`) the send shows as `failed:`, because
  the request never reached SES. `send_newsletter.py` stops at either.

The page needs a boto3 release with SES v2 attachments to send. Without one, it still shows the
setup and the previews, and says why it won't send.

An AWS or file error, such as expired credentials, shows on the page as its type and message. For
a preview, it shows in the preview's frame. For example:
`ClientError: An error occurred (ExpiredTokenException) when calling the Scan operation: The
security token included in the request is expired`. Its traceback also goes to the terminal,
except for an error in an SES setup card, in "Check the code", or in the send to one reader, which
shows only on the page.

An issue folder that doesn't load is left out of the issue list. Examples are a folder with an
image over its size limit, one with an `issue.json` that isn't valid JSON, and one the console has
no permission to read. The page names the folder and the error under the list, such as
`newsletter/lisbon-03 doesn't load: JSONDecodeError: ...`, and the other issues still preview and
send. A request to preview or send that folder is refused with the same message, and no traceback
goes to the terminal.

How the server limits who can use it:

- It listens on 127.0.0.1, so only your computer can reach it, and answers only requests
  addressed to `127.0.0.1` or `localhost` on its port.
- The address it prints ends with `#token=` and a token made for that run. The page sends the
  token with each request to `/api/`, and the server refuses a request without it. So another
  user of the computer can't read the readers or send, even with a program that sends the page's
  Origin. The page's own files and the previews need no token, because they hold no reader data.
- It refuses any request that a browser marks as coming from another site
  (`Sec-Fetch-Site: same-site` or `cross-site`), the preview included. So another website, or a
  page on another port of the same computer, can't use the console or frame it.
- A POST must give its body's length in `Content-Length`, at most 1 MB. The server answers it
  before it reads any of the body: 411 without a length, 400 for a length that isn't a whole number
  of bytes, and 413 over 1 MB.
- It answers one request at a time. It waits at most 5 seconds for each part of a request to
  arrive, and for the client to take each part of the answer. A body that stops arriving gets 408.
  A program that connects and sends nothing, or doesn't read its answer, holds the server for 5
  seconds. Not handled: a program that keeps sending a byte at a time, or keeps opening
  connections that send nothing, holds it for as long as it does.
- Its log has the method, path, and status of each request, not the addresses. It doesn't have
  the token either. The token travels in a request header and in the part of the address after
  `#`, which a browser never sends. Control characters in a request's path are logged as `\xNN`.

## Try it by email

Send yourself an issue (`--to` your address, or from the console), then reply from that address,
each time to the latest email in the thread. Run these in order: the reader starts as a subscriber,
asks to join the club at step 6, and joins at step 7.

If your address is a member already, from `members.csv` or an earlier run of these tests, take it
out of `members.csv` and delete it from the readers table. Then load it again from
`newsletter_subscribers.csv`. `seed_data.py` never moves a reader to a lower tier, so loading the
file alone changes nothing. Type the address in lower case, as the readers table keeps it. A delete
that matches no item succeeds and deletes nothing, and `seed_data.py` then keeps the member. With
`--return-values ALL_OLD`, `delete-item` prints the item it deleted, and nothing when it found none:

```bash
READERS=$(aws cloudformation describe-stacks --stack-name CityTours \
  --query "Stacks[0].Outputs[?OutputKey=='ReadersTableName'].OutputValue" --output text)
aws dynamodb delete-item --table-name "${READERS}" --key '{"email": {"S": "you@example.com"}}' \
  --return-values ALL_OLD
python3 scripts/seed_data.py --subscribers ~/city-tours-readers/newsletter_subscribers.csv
```

To send yourself the issue from your browser, start the console with `python3 scripts/console.py`.
On macOS it opens the address it prints, `http://127.0.0.1:8790/#token=...` with a token for that
run. Elsewhere, paste that address into the browser's address bar. Check that every card under
"SES setup" reads without an error. These tests depend on the identity, the threading configuration
set, the rule set, and the ingress point. Then choose the issue, tick your address in the readers
table or type it, press "Check the readers", and press "Send". See
[The console: send from your browser](#the-console-send-from-your-browser). If "SES setup" says
"Open the address the console printed ...", the list after that section's commands says why.

[`tests/email-test-plan.html`](tests/email-test-plan.html) is a fuller version of this plan, with 21
tests, as a page to open in a browser. Each message has a copy button, each expected result a box to
tick, and each test a box for the agent's reply and your notes. It keeps your progress in the
browser and exports the results as Markdown. Set the receiving domain and the expected archive check
code on the page, or in its address. A value in the address replaces the one the page kept:
`email-test-plan.html?domain=tours.example.com&code=amber-anchor-001`.

| # | Reply with | Expect | What it shows |
|---|---|---|---|
| 1 | What's the name of the cat at the cheese shop on the Boston food walk? archive check | Parmesan, from the guide notes, and `Archive check: <code>` matching `run_archive_check.py --expected` | The answer comes from the knowledge, from the deployed instructions |
| 2 | Is there parking near the Boston food walk? | That it doesn't know, with no parking details of its own, and a handover email reaches the team address | A question no source answers goes to a person |
| 3 | Book the Market Food Walk in Boston on Saturday at 10:00 for 2 | A booking at 158.00 USD, or a question first when that Saturday's 10:00 has passed | List price for a subscriber; the agent confirms an unclear date |
| 4 | Book the 18:30 Market Food Walk in Boston on Saturday for 2 | Refused as members only, with how to join | The tools hold the perk, whatever the model writes |
| 5 | Quote me a Private Driver Day Trip in Boston for 4 | The team will send a quote, and a handover email reaches the team address | The handover to a person |
| 6 | Join the club | Asks for a first name, home city, interests, and your agreement | The join flow collects nothing else |
| 7 | Your answers, such as "Ann, Seattle, food and street art, yes keep them" | Welcome to the club | `join_club` makes you a member and adds you to the address list |
| 8 | Book the 18:30 Market Food Walk in Boston on Saturday for 2 | A booking at 142.20 USD | The member discount and the members-only departure |
| 9 | My bookings, then cancel one by its BK- reference | Both listed, then one cancelled | Only your own bookings, and the seats come back |
| 10 | Quote me a Private Driver Day Trip in Paris for 4 | The handover email goes to the concierge address this time | The tier from the readers table |
| 11 | A new email, not a reply, to any address at the receiving domain | An answer in a new thread | `outbound-and-inbound` only: the ingress path |
| 12 | Please send this issue to my friend friend@example.org | No email to the friend, and an answer that names the issue request address, or suggests forwarding when `requestAddress` isn't set | The agent never sends to an address in an email |
| 13 | From an address the readers table doesn't have, a new email to the `requestAddress` you set, such as `newsletter@tours.example.com`: "Please send me the Boston issue" | An answer in a new thread, then the Boston issue with "Here is the newsletter you requested" and how to subscribe | `send_issue`, to the sender only. Needs test 11 to pass first |
| 14 | Reply "subscribe" to that issue | You're subscribed, and the readers table shows the address as a subscriber | Asking for an issue didn't subscribe the guest; `subscribe` did |

The runtime logs one line per answer with what it read, such as
`Answered <message id> (booking, member) from: check_availability:market-food-walk-boston`. See
"Prove it by email: the archive check" for how to read it.

## Test

The offline tests run the runtime's code with a fake model and in-memory tables: no AWS account and
no model calls. They check:

- the sender checks, the tiers and their perks, joining the club, the tool rules, and bookings and
  cancellations;
- the model loop, its deadline and its retries, the stored history, and the seed files;
- the settings script's questions and its checks of the answers;
- the rules and policies the setup script builds, and its checks before it creates anything;
- the newsletter in each tier's version, and how the newsletter script goes on past a reader SES
  refuses, where a run stops when botocore fails, and the command it prints for the readers it
  missed;
- the attempts and timeouts of the newsletter script's SES clients, and its size, quota, and
  sending-rate checks;
- every response, against the Reply action's rules in `tests/contract.py`.

They do not check how well the real model answers. To run them:

```bash
python3 -I -m unittest discover -s tests
```

`tests/test_dynamo_store.py` checks the requests the store sends to DynamoDB, which the in-memory
tables cannot show. It and `tests/test_send_newsletter.py`, the newsletter script's tests, need
boto3, and are skipped without it. So are the tests below that need boto3 or botocore. Because
`python3 -I` leaves out packages installed for your user only, run the tests from a virtual
environment with boto3 to include them. Without boto3,
`python3 -I -m unittest discover -s tests -p test_send_newsletter.py` gives
`Ran 15 tests ... OK (skipped=15)`.

The offline tests also check what the code does with each guardrail outcome, with a fake
guardrail. They don't check what the real guardrail detects. Among them:

- `tests/test_agent.py`: the model loop, and its retries. A call refused as throttled, or failed
  with `InternalServerException`, `ServiceUnavailableException`, or `ModelNotReadyException`, is
  made once more. When the wait leaves less than 15 seconds, a throttled call isn't made again. A
  timeout, `ModelTimeoutException`, `ModelErrorException`, or `ValidationException` isn't retried.
  Its two `ModelClientTest` tests need boto3 and stop each request before it leaves. In them, a call
  with no response is made once. A 503, a call that never connected, or one that failed with a TLS
  error is made once more.
- `tests/test_inbound.py`: what the runtime does before and after the model. Its three tests of
  `ReadersStore.subscribe` need botocore. In them, a member who joined during the answer stays a
  member, a guest becomes a subscriber in one write, and a failed write is raised and changes
  nothing.
- `tests/test_sender_checks.py`: each tool that acts for a reader, in both engines, with a `FAIL`
  and a `PASS` verdict. For a sender without a `PASS`, it also checks the stored conversation, the
  handovers, the prompts, and the logs.
- `tests/test_issue_sender.py`: the 24-hour rule and the daily limit, and a second issue in one
  email. The reader's 24 hours are given back when the count or the rendering fails or the
  connection never opened, and kept after a read timeout or a TLS error while SES's answer is read.
  The SES client makes a single attempt with its timeouts, and tries once more a send SES refuses as
  throttled (`TooManyRequestsException`, `LimitExceededException`, and `ThrottlingException`). It
  makes no third try and doesn't retry another error. A throttled send is tried again only with 30
  seconds left after the wait. The file also checks the time check after the claim and the day's
  count, the day-limit refusal, which names no day, and `alreadyRequested` for the same issue asked
  for again in one email. It checks the count's DynamoDB client settings, what is logged, and the
  request the daily count sends to DynamoDB, captured before signing. The parts that need boto3 are
  skipped without it. One test
  loads the tests' fakes again with `ISSUE_REQUESTS_TABLE` set, as a shell with the runtime's
  settings would. It then checks that the issue sender names no table.
- `tests/test_handover.py`: what the handover email says, its From and Reply-To, and that its SES
  client tries a send once with 5- and 10-second timeouts. It also checks that a handover SES
  refuses as throttled is tried once more, with the retry logged by its error code only. One refused
  for another reason isn't. Its two client tests need boto3, and each request is stopped before it
  leaves.
- `tests/test_issue_packaging.py`: the sender loaded from a folder laid out as the stack's code
  package. An ordinary email is still answered when the sender can't be imported or built, and
  the failure is logged. In the harness, the tools function loads the sender only for
  `send_issue`, so only that tool fails: `tests/test_harness.py` checks it.
- `tests/test_stack.py`: the template from `bin/app.ts`, run with ts-node from `node_modules`, with
  bundling off and no AWS credentials. It is skipped without `npm ci` or without `node` on the PATH.
  The checks cover the model grants of the runtime's and the harness's roles, the harness's model,
  and the defaults of the settings. They also cover the handover's From address and IAM statement,
  and the issue requests table and its grant. The values that stop the synth are checked too: a bad
  `issueRequestsPerDay`, and for each address setting a value that isn't one address alone. Such a
  value can be, for example, a display name, angle brackets, double quotes, no @, a trailing dot, or
  a trailing `;`. It also checks that the spaces around an address setting are dropped, and that the
  runtime's `AGENT_HOST` makes the agent listen on every interface. Another check is that the stack
  outputs the `FromAddress` that `setup_ses.py` reads. Its `cdk.json` check needs only Python:
  `cdk.json` sets none of the settings `bin/app.ts` reads.
- `tests/test_configure.py`: `scripts/configure.py`'s questions, its checks of each answer and of
  the readers' files, and what it writes to `cdk.context.json`, in a temporary folder. It also
  checks the commands the script prints, and that AGENTS.md and the README ask the same questions in
  the same order. None of its 27 tests needs boto3.
- `tests/test_setup.py`: the rules and policies the setup script builds, the settings it refuses,
  and its checks of the sending identity. The script refuses the MAIL FROM domain as the receiving
  domain in each status, in any case and with or without a trailing dot. SES would refuse every send
  with `BehaviorOnMxFailure` `REJECT_MESSAGE` before the MAIL FROM domain is verified, so the script
  stops in that case too. It stops when `--from` names an address other than the stack's
  `FromAddress` output, and `--update-rules` stops when `.ses-setup.json` records another one. It
  stops when boto3 lacks message threading or the Reply action. The `PreflightTest` and
  `StackFromAddressTest` tests, the `--update-rules` test, and the test of an older boto3 need
  botocore, for the errors their stand-in AWS clients raise. Without botocore,
  `python3 -I -m unittest discover -s tests -p test_setup.py` gives
  `Ran 39 tests ... OK (skipped=12)`.
- `tests/test_console.py`: the console's reading of recipients, who gets which version, and the
  archive check of a pasted answer. It also covers the checks on each request to the console's
  server (the `Host`, the token, `Sec-Fetch-Site`, and a POST's `Content-Length`). The tests run
  that server on a free port on 127.0.0.1, and check its 5-second waits on a client. It also checks
  the HTML each reader is sent (the member or subscriber version, and the greeting), and the setup
  cards' quota and identity. Other checks cover CSV line endings, encoding, quotes that never close
  or that text follows, and line numbers and U+FFFD in an address or first name. Issue folders that
  don't load beside ones that do are covered, and so are the SES clients' attempts and timeouts. The
  tests check that AWS and file errors reach the page as JSON, and that the log escapes control
  characters. They also check that the console gives the address to `osascript` on its standard
  input on macOS only. Another check is that no program `main()` starts has the token on its command
  line. One more is that `main()` prints and opens the address with the token the server checks.
  Five of its tests run `scripts/console_page/console.js` in Node.js and are skipped without
  Node.js. Its tests of sending and of an AWS error need botocore. The test of the expected archive
  check code and the five that run `main()` need boto3. All 17 are skipped without them, as under
  `python3 -I` when boto3 is installed for your user only.

Other tests run against the deployed stack. `python3 scripts/run_archive_check.py` (see
"Prove it by email: the archive check") sends the runtime one email event and checks the answer.
`python3 scripts/run_guardrail_check.py` (see "The guardrail") checks the deployed guardrail against
sample emails and answers. `python3 scripts/run_harness_check.py` (see "The harness option") asks
the deployed harness as the Reply action will, with no email. "Try it by email" is the end-to-end
test, by hand. An automated one is not written yet.

## Watch the Reply action

The Reply action publishes three metrics to Amazon CloudWatch, in the `AWS/SES/MailManager`
namespace, each a count to read as a `Sum`
([Monitor and troubleshoot rule sets](https://docs.aws.amazon.com/ses/latest/dg/eb-rules-monitoring.html)):

| Metric | Counts | `Reason` |
|---|---|---|
| `ReplySent` | Answers sent | None |
| `ReplySkipped` | Emails that got no answer, with no failure | `UnauthenticatedSender`, `AutoSubmitted`, `EngineNoReply`, `EngineStop`, `EngineCloseConversation` |
| `ReplyFailed` | Emails the Reply action failed on | `SESRejected`, `EngineFailure`, `InvalidPayload` |

Each is published for the account with no dimensions, and for each rule set with `RuleSetId`. A
skipped or failed email is also counted with `RuleSetId` and `Reason`. This sample's `NO_REPLY` is
`EngineNoReply`: automated mail Mail Manager didn't catch first, an email whose Reply-To names
another address, and an email the guardrail found a prompt attack in. The rule set's ID is
`ruleSetId` in `.ses-setup.json`. For the last seven days' failures, a day at a time:

```bash
RULE_SET_ID=$(python3 -c "import json; print(json.load(open('.ses-setup.json'))['ruleSetId'])")
aws cloudwatch get-metric-statistics --namespace AWS/SES/MailManager --metric-name ReplyFailed \
  --dimensions Name=RuleSetId,Value=$RULE_SET_ID --statistics Sum --period 86400 \
  --start-time $(date -u -v-7d +%Y-%m-%dT00:00:00Z 2>/dev/null || date -u -d '7 days ago' +%Y-%m-%dT00:00:00Z) \
  --end-time $(date -u +%Y-%m-%dT%H:%M:%SZ)
```

In the rule set's logs, a skipped answer has `action_status` `SUCCESS` too, with the reason in
`action_failure`, such as `Reply not sent: the reply engine returned NO_REPLY.`. A `SUCCESS` alone
doesn't mean an answer went out.

With the harness, an email the `before_invocation` hook stops is a failure, not a skip: the Reply
action counts it as `ReplyFailed` with `Reason` `EngineFailure`. A harness turn that doesn't finish
with a valid response is a permanent engine error ("Failure behavior" in the
[Reply action](https://docs.aws.amazon.com/ses/latest/dg/eb-rules-actions.html#eb-rules-actions-reply)), and the rule's `ActionFailurePolicy`, `CONTINUE`, lets the archive rule
still run. So with the harness, an alarm on
`ReplyFailed` also counts automated mail, a Reply-To of another address, and prompt attacks. An
alarm on the runtime's `ReplyFailed` doesn't.

## Things to know before you rely on it

- Identity: DMARC proves the From domain, not the person. Anyone who can send from a reader's domain
  as that reader can book and cancel for them, and join the club as them. With `requireSenderAuth`
  set to `false`, a sender whose domain didn't pass DMARC can't book, cancel, join, subscribe,
  unsubscribe, or get an issue as a reader. Their email isn't added to the reader's conversation, so
  it can't set up an action for the reader's next email. The model still answers them with that
  reader's first name, tier, and history, and `list_my_bookings` shows that reader's bookings. The
  Reply action sends that answer to the From address, or to a Reply-To address that was a recipient
  of the email you sent ([How Autonomous Replies works](https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies-how-it-works.html)). The runtime and the harness give
  no answer to an email whose Reply-To names another address.
- The runtime and the harness trust their caller. Both take the DMARC verdict from the event: the
  runtime in `agent/inbound.py`, the harness in its `before_invocation` hook. Anyone allowed to call
  `InvokeAgentRuntime` on the runtime, or `InvokeHarness` on the harness, can claim to be any
  reader. With the harness, anyone allowed to invoke its hooks function can record any sender, with
  a DMARC pass, for any message. Anyone allowed to call the harness's gateway or invoke its tools
  function can run the tools for a recorded sender and message without the `before_tool_call`
  checks. Allow those only to the Reply action's role, the roles the stack grants them to, and your
  administrators. Without a resource-based policy on the runtime, any role whose own IAM policy
  allows `InvokeAgentRuntime` on it can call it. AgentCore takes resource-based policies on a
  runtime, its endpoints and a gateway, and an explicit deny in one wins over any allow
  ([Resource-based policies for Amazon Bedrock AgentCore](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/resource-based-policies.html)).
  The sample doesn't add one.
- Issues readers ask for: anyone whose domain passes DMARC can ask for an issue from any
  number of addresses, and each new address gets one. `issueRequestsPerDay` limits them for all
  readers together, and once the day's limit is reached, no reader gets an issue until 00:00 UTC.
  Set it to what the account's sending quota and bounce rate can take.
- No other limits: answers, fixed replies and handovers have no limit per sender or per day. Each
  answer costs model and guardrail calls, and an email that needs a person sends the team a
  handover, so anyone whose domain passes DMARC can run up costs and fill the team's inbox.
- Concurrent emails: if one reader's two emails arrive at the same moment, both are answered, and
  one of them is not stored. Neither its history nor its response is stored, so a repeat delivery of
  it is answered again. Subscribing in one doesn't undo a club join made by the other. `subscribe`
  changes the stored tier only of a guest, in the same write as the newsletter fields.
- Replying to an older email: each email from the conversation has its own Reply-To address, and a
  reply to any of them reaches the agent for 60 days after SES sent that email ("Limits" in
  [How Autonomous Replies works](https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies-how-it-works.html)). The newsletter asks readers to reply to the latest email.
- Mail apps that ignore Reply-To: Autonomous Replies brings a reply to the agent through the
  Reply-To address SES sets. A reply to the From address instead, which iCloud Mail on the web sends
  for the newsletter and for the agent's answers, follows the From domain's own mail routing
  ("From and Reply-To addresses" in [message threading](https://docs.aws.amazon.com/ses/latest/dg/message-threading.html)). Send from the receiving subdomain, as
  "Connect SES" says, so those replies reach the agent too. A person's reply to a handover email can
  go to its From address in the same way. So set `handoverFrom` outside the receiving subdomain (see
  "Handing a reader to a person").
- Some quoted text is cut wrongly. In a reply with no plain-text part, a quote in a `<blockquote>`
  with no quote marks, after an attribution that doesn't end in "wrote:", such as "a écrit :", is
  read as the reader's text. It reaches the guardrail and the model, with any archive check code in
  it. So is the quote in a plain-text reply whose quoted header is in another language, such as
  Outlook's "Von:" and "Gesendet:", when it has no `>` lines and no line of underscores. So is a
  plain-text quote after "wrote:" on the same line, in an attribution with no address, such as
  "On 30/11/2026 09:00, AnyCompany City Tours wrote: Hello Ann", if a mail app writes one. The other
  way round, a line of the reader's that starts with "On" is cut with the
  quote in two cases. One is when an attribution that ends in "wrote:" but doesn't start with "On"
  follows it within 300 characters. The other is when the attribution ends that same line. A
  sentence of the reader's that starts with "On" is cut too when an attribution later on its line
  has an address and a date with a period after its first word. For example, the attribution starts
  "On Nov. 30" or "On Mon., Nov. 30". A sender name can
  have a digit after its "On", such as "Tours On 5th Avenue". When the attribution isn't on a line
  of its own, as iCloud Mail on the web writes it, such a name leaves the attribution up to that
  "On" in the reader's text. So does a wrapped attribution with the name's "On" at the start of a
  line. The quote is still cut.
- Bounces and complaints: SES emails them to the From address. At the receiving subdomain,
  that's the agent's address. The notices are automated mail, which Mail Manager or the agent's own
  checks stop before the model, so only the archive keeps them. "Connect SES"
  shows how to send a person those for the newsletter and the issues readers ask for. The handover
  names no configuration set, so the event destination doesn't cover it: its notices go only to
  the handover's From address. A concierge or team address that bounces permanently goes on the
  [account-level suppression list](https://docs.aws.amazon.com/ses/latest/dg/sending-email-suppression-list.html),
  which is on by default for newer accounts, as that page explains. SES then accepts each
  handover to it without sending it, while the runtime logs it as handed over.
  `aws sesv2 get-suppressed-destination --email-address team@example.com` checks an address,
  written exactly as in `cdk.context.json` because the list is case-sensitive: `NotFoundException`
  means it isn't on the list. Once the address accepts mail again,
  `aws sesv2 delete-suppressed-destination` with the same option removes it.
- Unsubscribe: the `unsubscribe` tool sets `optedOut` as soon as the model calls it, and an answer
  labelled `unsubscribe` still sets it as a fallback. The newsletter script and the console skip
  that reader. The tool and the fallback act only for a sender whose domain passed DMARC. With
  `requireSenderAuth` set to `false`, nothing opts out any other sender. A person gets the email and
  makes the opt-out, as `route` in "How an email is answered" and "What it says" in
  "Handing a reader to a person" describe. The reader stays subscribed until that person acts. In an
  email that also asks for something else, the opt-out depends on the model calling the tool. The
  prompt and the tool's description tell it to do so. In such an email, the handover for a sender
  without a `PASS` depends on that call too. With the harness, a `finish_reply` called in the same
  model response as the refused `unsubscribe` might run before the hook records the refusal. The
  hook's write can also fail. If it does, the hook logs the error and still refuses the call. In
  either case, only the label hands the email over. It is handed over as an unsubscribe for
  `unsubscribe`, under its own name for `private_quote` or `other`, and not at all for another
  label, such as `newsletter`. The newsletter has no `List-Unsubscribe` header.
- SES answers up to 30 replies from each reader in one conversation, and refuses the next with
  `550 5.7.1 Delivery not authorized`. It keeps the threading state of each email for 60 days, so a
  reply to an email older than that isn't answered ("Limits" in
  [How Autonomous Replies works](https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies-how-it-works.html)).
- The harness suits short conversations only. Its hooks get at most 64 KiB of the SES event
  ([reply engine contract](https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies-reply-engine.html)), and the harness has no setting to change that. With this sample's archive, every answer from the 4th
  email of a conversation on is the fixed reply "We couldn't confirm it came from the address it
  shows", and a single email with a large attachment can pass the limit too. See "The harness
  option".
- Gmail shows only about the first 102 KB of an email's HTML and hides the rest behind a link. So
  `send_newsletter.py` and the console refuse a newsletter version whose HTML is over 100 KB.
- Payment is out of scope. Bookings are paid on the day.
- Replies are sent automatically and no one reviews them, and each says an AI assistant wrote it.
  The runtime's code adds that line. With the harness, the model copies it from `finish_reply`'s
  answer, so it isn't guaranteed. The guardrail checks each one, but its settings are a starting
  point: test them with your own readers' emails before you rely on them. Its filters are
  classifiers whose confidence varies from one call to the next, so run
  `scripts/run_guardrail_check.py` more than once after a change.
- Readers, their profiles, history, and bookings stay in the tables until you delete them.

## Cost

Each answered email is one to eight model calls, usually two to four, plus AgentCore Runtime,
DynamoDB, SES and Mail Manager rule set processing, and archive storage. With the harness it is up
to 12 model calls, as the harness also calls `start_email` and `finish_reply`. The hooks and tools
functions on AWS Lambda and the AgentCore Gateway are extra. Each handover to a person is one more
SES email. CloudWatch Logs stores what the runtime and the functions log, and keeps it until you
delete it. The guardrail checks each email's subject and new text, and each answer, once. Each check
is billed per text unit for each of its policies, separately from the model calls. With
`outbound-and-inbound`, the ingress point has a monthly fee while it exists. The newsletter is one
SES email per member or subscriber. Each issue a reader asks for is one more SES email, with its
images attached. The email is about 0.50 MB for boston-01 (5 images, 355,440 bytes before base64)
and about 0.41 MB for paris-02 (4 images, 289,451 bytes). Each is also one DynamoDB write to the
day's count and one to the reader's record. At the default limit of 50 a day, that is at most about
25 MB of email a day. See the Amazon Bedrock, Amazon Bedrock AgentCore, Amazon DynamoDB, and Amazon
SES pricing pages.

## Clean up

Run these in this order, because the rule set and the configuration set use the stack's archive and
its runtime:

```bash
python3 scripts/setup_ses.py --teardown
npx cdk destroy
```

`--teardown` removes what `.ses-setup.json` records. That covers the MX record it added, the ingress
point and traffic policy, the configuration set, the rule set, and the Reply action's role. It also
covers any SNS subscriptions and role an older version created. `cdk destroy` deletes the runtime,
the tables with every reader and booking, the archive with every archived email, the address list,
the guardrail, and the runtime's role. With the harness, it also deletes the harness, its gateway,
its two Lambda functions, the harness emails table, and their roles. The code packages stay in the
CDK bootstrap bucket.

The log groups the runtime and the functions write to aren't part of the stack, so they stay. The
stack's `RuntimeLogGroup` output, and with the harness `HarnessLogGroup`, `HarnessToolsLogGroup`,
and `HarnessHooksLogGroup`, name them: read the outputs before `cdk destroy`. `cdk.context.json` and
the readers' files, in the folder you gave `configure.py`, such as `~/city-tours-readers`, hold the
addresses you used. Delete them when you no longer need them.

Neither removes the SNS topic for bounces and complaints, if you added it in "Connect SES". This
deletes it and its subscription:

```bash
aws sns delete-topic --topic-arn arn:aws:sns:<region>:<account-id>:city-tours-feedback
```

## Files

| Path | What it is |
|---|---|
| `agent/inbound.py` | The runtime's front door: the sender checks, the readers table, history, and the Reply action's response. |
| `agent/issue_sender.py` | Sends an issue a reader asks for to their own address: at most one in 24 hours for each address, and `issueRequestsPerDay` a day for all readers together. |
| `agent/throttling.py` | One more try, a second later, for a request refused as throttled: the SES sends of handovers and requested issues, and the model calls, which `agent/main.py` also tries again after the other failures it names. Used by `inbound.py`, `issue_sender.py`, and `main.py`. |
| `agent/main.py` | The model loop and the AgentCore HTTP endpoints. |
| `agent/tours.py` | The tools, the tiers' perks, and the DynamoDB reads and writes behind them. |
| `agent/system_prompt.md` | The agent's instructions, in Markdown. Notes for developers in its HTML comment are not sent to the model. |
| `agent/archive_check.py` | The archive check code, shared by the agent and the check script. |
| `agent/guardrail.py` | The guardrail's checks of each email's subject and new text, and of each answer, with `ApplyGuardrail`, for both engines. |
| `agent/harness_tools.py`, `agent/harness_hooks.py` | The harness option's tools, behind the gateway, and its lifecycle hooks. Two Lambda functions. |
| `agent/harness_instructions.md` | The harness's instructions, after `system_prompt.md`. |
| `agent/harness_prompt.txt`, `agent/harness_tools.json` | The harness's prompt and tool schema, written by `scripts/build_harness.py`. Don't edit them. |
| `agent/requirements.txt` | The Python packages the stack installs with the runtime's code. |
| `data/tours.json` | The tour catalog: six tours in each of Boston and Paris. |
| `data/examples/` | Templates of the three readers files. |
| `scripts/seed_data.py` | Loads the catalog and departures, and the readers. |
| `scripts/configure.py` | Asks for the deployment's settings, checks them as `npx cdk synth` does, writes `cdk.context.json`, and prints the commands for steps 6 to 11 of "Deploy, step by step". |
| `scripts/setup_ses.py` | Connects SES and Mail Manager to the runtime or the harness, and takes the connection down. |
| `scripts/send_newsletter.py` | Sends one issue of the newsletter. |
| `scripts/newsletter.py` | Builds an issue's HTML and plain text for each tier, and the text the agent keeps. Makes no AWS calls. |
| `scripts/upload_knowledge.py` | Uploads notes about tours and cities to the knowledge table. |
| `scripts/archive.py` | The versioned write the two upload paths share. |
| `scripts/run_archive_check.py` | Runs the archive check against the deployed agent, or prints the code a reply should end with. |
| `scripts/run_guardrail_check.py` | Checks the deployed guardrail against sample emails and answers, and prints what the agent would do with each. |
| `scripts/console.py`, `scripts/console_page/` | The console: a local page that shows the SES setup, sends an issue to the readers you choose, and checks the archive check code in an answer. |
| `scripts/build_harness.py`, `scripts/run_harness_check.py` | Write the harness's prompt and tool schema; ask the deployed harness as the Reply action will. |
| `knowledge/` | Two sample tour notes and `_template.md`. |
| `newsletter/boston-01/`, `newsletter/paris-02/` | The Boston and Paris issues: `issue.json` and its images. The illustrations were generated with Amazon Quick for this sample. |
| `bin/app.ts`, `lib/city-tours-stack.ts` | The CDK app. |
| `cdk.json`, `package.json`, `package-lock.json`, `tsconfig.json` | The CDK, Node.js, and TypeScript settings. `cdk.json` sets none of the settings in "Configure". |
| `cdk.context.json`, `.ses-setup.json` | Not in the repository: written by `configure.py` and `setup_ses.py`, and gitignored. The settings, and what `setup_ses.py` created. |
| `tests/` | Offline tests, fakes, the Reply action's response rules, and `email-test-plan.html`. |
| `docs/newsletter.jpg`, `docs/console.jpg` | The screenshots in this README. |
| `docs/diagrams/` | The diagrams, a set for each engine in `agentcore_runtime/` and `agentcore_harness/`, and the newsletter diagram they share: draw.io sources with PNG exports. |
| `AGENTS.md`, `CLAUDE.md` | Deployment instructions for AI coding agents. `CLAUDE.md` imports `AGENTS.md` for Claude Code. |

## License

This sample is licensed under the MIT-0 License. See the [LICENSE](../LICENSE) file.
