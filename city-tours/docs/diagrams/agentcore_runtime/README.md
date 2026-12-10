# City Tours diagrams: the AgentCore runtime

The default engine: the Reply action calls the AgentCore runtime, which runs `agent/main.py` with
its checks in code. The numbered lists below match the numbered badges on the diagrams.

| Diagram | Source | Export |
|---|---|---|
| Overview: how email flows, for a first read | [mail-flow-overview.drawio](mail-flow-overview.drawio) | [PNG](mail-flow-overview.png) |
| Architecture: every part, and the flows A to E | [architecture.drawio](architecture.drawio) | [PNG](architecture.png) |
| A: sending the newsletter, the same for both engines | [../newsletter-send.drawio](../newsletter-send.drawio) | [PNG](../newsletter-send.png) |
| B and D: a reply, and a handover to a person | [reply-flow.drawio](reply-flow.drawio) | [PNG](reply-flow.png) |
| C: a new email, through the ingress point | [new-email.drawio](new-email.drawio) | [PNG](new-email.png) |
| What `npx cdk deploy` and `setup_ses.py` create | [deploy-and-connect.drawio](deploy-and-connect.drawio) | [PNG](deploy-and-connect.png) |
| E: loading the knowledge, and checking it without email | [knowledge-and-checks.drawio](knowledge-and-checks.drawio) | [PNG](knowledge-and-checks.png) |

The harness option has its own set, in [../agentcore_harness/](../agentcore_harness/README.md).

## How email flows, in brief

![How email flows: your application sends an email through Amazon SES, which gives it a reply address for its conversation; a reply comes back to SES, which passes it to the Mail Manager rule set, whose Reply action asks the AI agent on AgentCore Runtime and sends its answer in the same thread; a new email to the receiving domain reaches the same rule set and agent through the Mail Manager ingress point, and its answer starts a new thread, whose replies go to SES like any other reply; the agent hands over to your team when a person is needed](mail-flow-overview.png)

The flows A to D for a reader new to Autonomous Replies: one colour for each flow, and no
resource names. The agent runs on AgentCore Runtime. The other diagrams here show the same flows
step by step.

- **A1.** Your application sends a newsletter or a transactional email through Amazon SES, with
  a configuration set that has [message threading](https://docs.aws.amazon.com/ses/latest/dg/message-threading.html).
- **A2.** SES gives the email a reply address for this conversation, and delivers it.
- **B1.** The recipient replies from their own email app.
- **B2.** SES finds the conversation from the reply address, and passes the reply to a Mail Manager
  rule set.
- **B3.** The rule set's Reply action asks your AI agent, which uses a model, your data and your
  tools. A guardrail checks the email's subject and new text first, and the answer before it's sent.
- **B4.** SES sends the answer in the same thread, with a new reply address for the next reply.
- **C1.** Someone writes to an address at your receiving domain, not in reply to anything.
- **C2.** A Mail Manager ingress point receives it, and passes it to the same rule set.
- **C3.** The same agent answers it, with the same checks.
- **C4.** SES sends the answer, which starts a new thread.
- **C5.** A reply to the answer goes to SES at its reply address, and continues from B2.
- **D1.** When the recipient needs a person, the agent emails your team, with a Reply-To of the
  recipient, so they can answer directly.

## Architecture

![City Tours architecture: the operator's scripts, readers, senders of new email and the concierge or team outside AWS; Amazon SES, the MAIL FROM domain and the receiving subdomain, Mail Manager with the rule set, ingress point, archive and members address list, the AgentCore runtime, the Amazon Bedrock guardrail, Amazon DynamoDB, Amazon Bedrock and CloudWatch Logs in one Region](architecture.png)

Everything runs in one AWS Region. Each badge names its flow, its step and, for the steps inside the
rule set, its sub-step: B3a is the first part of step 3 of flow B. The flow diagrams below use the
same labels, and add the steps this one leaves out. The panel under the diagram says the same in
short.

**A: the newsletter.** [A: sending the newsletter](../README.md#a-sending-the-newsletter) has every
step.

- **A1.** `scripts/send_newsletter.py` sends each member and subscriber their copy through SES, with
  the configuration set `city-tours-threading`.
- **A2.** Each copy reaches the reader with a Reply-To of `city-tours-<token>@` the MAIL FROM domain,
  and the configuration set archives it.

**B: a reply, answered in the same thread.**

- **B1.** The reader replies to that Reply-To address.
- **B2.** SES receives the reply through the MAIL FROM domain's own MX record, finds the conversation
  by the token, and passes the reply to the rule set the configuration set names. A reply to the
  Reply-To address uses neither the ingress point nor the traffic policy: those are for email that
  starts a conversation, in C, including email to the From address when it is at the receiving
  subdomain.
- **B3.** The rule set `city-tours-rules` runs its rules in order.
  - **B3a.** The rule `answer-every-email` has no conditions. Its Reply action sends the SES event to
    the AgentCore runtime, where `inbound.py` checks who wrote and finds the reader and their tier.
  - **B3b.** The Amazon Bedrock guardrail checks the email's subject and new text. A prompt attack
    gets no reply, and an email with harmful content gets a fixed reply.
  - **B3c.** `main.py` runs the model loop with Claude Haiku 5.5, on Amazon Bedrock.
  - **B3d.** The tools read and write the tables, at the reader's tier.
  - **B3e.** When a reader joins the club, `join_club` adds them to the members address list.
  - **B3f.** The guardrail checks the answer. An answer it stops is replaced by an apology, and the
    email goes to a person.
  - **B3g.** The runtime writes one log line per answer.
  - **B3h.** The Reply action sends the answer through SES, in the reader's thread.
- **B4.** The rule `archive-every-email` keeps the reply in the archive.

**C: a new email, through the ingress point.** Only with the `outbound-and-inbound` scope.

- **C1.** Someone writes to an address at the receiving subdomain.
- **C2.** The subdomain's MX record points at the ingress point `city-tours-ingress`.
- **C3.** Its traffic policy, `city-tours-inbound`, accepts recipients at the receiving subdomain and
  refuses the rest.
- **C4.** The ingress point passes the email to the same rule set, which answers it as in B3 and B4.
  The answer starts a new thread, with a Reply-To on the MAIL FROM domain.

**D: a handover to a person.**

- **D1.** When the answer needs a person, the runtime sends a handover email through SES.
- **D2.** It goes to the concierge for a member and to the team for everyone else, with a Reply-To of
  the reader.

**E: the knowledge.**

- **E1.** The scripts load the tours, departures, readers, knowledge and newsletter issues into
  DynamoDB. The checks without email are in E's diagram, below.

## B and D: a reply, and a handover to a person

![A reply: the reader replies to the Reply-To on the MAIL FROM domain; SES hands it to the rule set; the Reply action asks the AgentCore runtime, which checks the email and the answer with the Amazon Bedrock guardrail, and uses Amazon Bedrock and DynamoDB; the Reply action sends the answer through SES in the same thread; a handover email goes to the concierge or team; the archive keeps every email](reply-flow.png)

- **B1.** The reader replies to the newsletter, or to the agent's latest answer. The email goes to
  the Reply-To, `city-tours-<token>@` the MAIL FROM domain.
- **B2.** SES receives it through the MAIL FROM domain's own MX record. It uses the token to find the
  conversation, and passes the email to the rule set the configuration set names,
  `city-tours-rules`.
- **B3.** The rule set runs its rules in order.
  - **B3a.** The rule `answer-every-email` has no conditions. Its Reply action, using the role
    `city-tours-reply-action`, sends the email to the AgentCore runtime as an SES event:
    `Records[0].ses`, with the mail, the receipt (including its DMARC verdict) and the raw message.
    Mail Manager doesn't call the runtime for automatic, list or bulk mail, or when it can't validate
    the reply's destination with a passing DKIM signature or SPF check
    ([Reply action](https://docs.aws.amazon.com/ses/latest/dg/eb-rules-actions.html#eb-rules-actions-reply)). In the runtime, `inbound.py` checks again,
    and checks who wrote: an email whose Reply-To names an address other than the From gets
    NO_REPLY, because the agent acts for the From address. It finds the reader and their
    tier in the readers table. A sender whose domain didn't pass DMARC gets a fixed reply, unless `requireSenderAuth` is
    `false`. Then the model answers them, but `book_tour`, `cancel_booking`, `join_club`,
    `subscribe`, `unsubscribe` and `send_issue` refuse, and their email isn't added to the reader's
    conversation. The Reply action gets back a REPLY with the answer and its context (route, request,
    tier and booking references), or NO_REPLY.
  - **B3b.** `agent/guardrail.py` asks the Amazon Bedrock guardrail, with `ApplyGuardrail`, to check
    the email's subject and new text. A prompt attack gets NO_REPLY, and an email with harmful
    content gets a fixed reply. Neither goes to a person.
  - **B3c.** `main.py` runs the model loop through the Converse API. The model calls tools until it
    calls `send_reply`: at most eight model calls, and none starts with less than 15 seconds left of
    the 50-second deadline.
  - **B3d.** The tools read and write DynamoDB: the reader's tier and history, the tours, departures
    and bookings, the issues and knowledge, and the day's count of requested issues. The tier sets
    the price, the booking window and the departures a reader may book. When the reader asks for an
    issue, `send_issue` emails it to the address that passed DMARC, through SES with the
    configuration set `city-tours-threading`. The runtime sends that email, not the Reply action.
  - **B3e.** When a reader joins the club, `join_club` makes them a member, and adds them to the
    members address list.
  - **B3f.** The guardrail checks the answer. An answer it stops is replaced by the apology, and the
    email goes to a person, with the name of the filter that stopped it.
  - **B3g.** The runtime writes one log line per answer, with what it read.
  - **B3h.** The Reply action sends the answer, which ends with the AI notice, through SES with the
    configuration set `city-tours-threading`.
  - **B3i.** The answer arrives in the reader's thread, with a new Reply-To for their next reply.
- **B4.** The rule `archive-every-email` keeps the email in the archive.
- **D1.** When the answer needs a person, the runtime sends a handover email through SES. That covers
  a private quote, a request the agent can't handle, and an email it failed to answer. With
  `requireSenderAuth` set to `false`, an unsubscribe from a sender whose domain didn't pass DMARC is
  handed over too, because nothing opts them out. Once the `unsubscribe` tool refused it, that holds
  whatever label the model gives the answer. Every handover of an email whose domain didn't pass
  DMARC says so. The handover comes from `handoverFrom`, which defaults to `fromAddress`. The handover
  statement in the runtime's role allows only that From address, and only `conciergeEmail` and
  `teamEmail` as recipients. That limits the recipients only when `handoverFrom` differs from
  `fromAddress`: the role's statement for requested issues lets it send from `fromAddress` to anyone,
  so with the default only the code keeps a handover to those two.
- **D2.** The handover goes to the concierge for a member, and to the team for everyone else. It holds
  what the reader wrote and what the agent answered, and its Reply-To is the reader.

The notes on the diagram list the emails that get no answer from the model, and how the tier
changes the answer.

## C: a new email, through the ingress point

![A new email: a sender emails an address at the receiving subdomain; its MX record points at the Mail Manager ingress point, whose traffic policy accepts only that subdomain; the same rule set and runtime answer, as a guest, with the guardrail's checks; SES sends the answer in a new thread](new-email.png)

Only with `setup_ses.py --scope outbound-and-inbound`.

- **C1.** Someone sends a new email, not a reply, to an address at the receiving subdomain. That
  includes email to the From address when it is there.
- **C2.** The subdomain's MX record points at the ingress point `city-tours-ingress`.
- **C3.** Its traffic policy, `city-tours-inbound`, accepts recipients at the receiving subdomain and
  refuses the rest.
- **C4.** The ingress point passes the email to the same rule set as a reply.
  - **C4a.** The rule `answer-every-email` asks the runtime, as in B3a. The event from the ingress
    point carries the email's DMARC verdict, as for a reply. Without a `PASS`, the runtime sends its
    fixed reply instead of an answer, unless `requireSenderAuth` is `false`: then it answers, and the
    six tools B3a names refuse.
  - **C4b.** The guardrail checks the email, then the answer, as in B3b and B3f.
  - **C4c.** The model writes the answer, as in B3c.
  - **C4d.** A sender the readers table doesn't have is added as a guest, with a guest's prices and
    dates. A reader it has keeps their tier and history.
  - **C4e.** The Reply action sends the answer through SES with the threading configuration set.
  - **C4f.** The answer arrives in a new thread. Its Reply-To is on the MAIL FROM domain, so the
    sender's next reply arrives like any reply, as in B.
- **C5.** The rule `archive-every-email` keeps the email in the archive.

## What `npx cdk deploy` and `setup_ses.py` create

![Deploy and connect: npx cdk deploy creates the stack with the runtime, the guardrail, tables, members address list, archive and log group; setup_ses.py reads the stack's outputs and creates the threading configuration set, the rule set and the Reply action's role, and with the inbound scope the traffic policy, ingress point and MX record](deploy-and-connect.png)

- **S1.** `npx cdk deploy` creates the stack `CityTours`: the AgentCore runtime and its role,
  the Amazon Bedrock guardrail and its version, the DynamoDB tables (one of them counts the issues
  readers ask for in each UTC day), the members address list, the archive and the runtime's log
  group. The handover addresses, and `handoverFrom` when it is set, come from `cdk.context.json`.
- **S2.** `scripts/setup_ses.py` reads the stack's outputs, and takes the From address from
  `FromAddress`, which is `fromAddress`. Its preflight checks the account, the stack, the sending
  identity and the names before it creates anything.
- **S3.** Then it creates the SES and Mail Manager parts, recording each in `.ses-setup.json`, so
  `--teardown` removes exactly those:
  - **S3a.** the rule set `city-tours-rules`, empty, so the configuration set and the role can name
    it;
  - **S3b.** the Reply action's role `city-tours-reply-action`, which SES can assume for this rule set
    only;
  - **S3c.** the configuration set `city-tours-threading`, with message threading to the rule set and
    archiving to the archive;
  - **S3d.** the rules: `answer-every-email`, with the runtime as the Reply action's engine, and
    `archive-every-email`;
  - **S3e.** with `--scope outbound-and-inbound`, the traffic policy `city-tours-inbound`;
  - **S3f.** the ingress point `city-tours-ingress`;
  - **S3g.** and the receiving subdomain's MX record, in Route 53 with `--hosted-zone-id`, or printed
    for you to add.

## E: loading the knowledge, and checking it without email

![Knowledge and checks: seed_data.py, upload_knowledge.py and send_newsletter.py write the tours, readers, knowledge and issues to DynamoDB, and the members to the address list; run_archive_check.py asks the runtime with a synthetic SES event, reads its log line, and deletes its test guest; run_guardrail_check.py checks the guardrail against sample emails and answers](knowledge-and-checks.png)

- **E1.** The scripts load what the agent knows.
  - **E1a.** `scripts/seed_data.py` writes the tours from `data/tours.json`, their departures, and
    the readers from `members.csv`, `newsletter_subscribers.csv` and `guests.csv`.
  - **E1b.** It adds the members to the members address list.
  - **E1c.** `scripts/upload_knowledge.py` writes the notes about tours and cities in `knowledge/` to
    the knowledge table, once per version.
  - **E1d.** `scripts/send_newsletter.py` writes each issue's text to the issues table, on its first
    send or with `--publish-only`.
- **E2.** `scripts/run_archive_check.py` checks the agent without email.
  - **E2a.** It sends the runtime a synthetic SES event, so no email goes out.
  - **E2b.** The runtime answers it with the model, like any other email.
  - **E2c.** It reads the tours, issues and knowledge, as it does for a real email.
  - **E2d.** It logs what the answer read.
  - **E2e.** The script reads that log line.
  - **E2f.** It computes the archive check code the reply should give from this checkout and the
    tables, then deletes the synthetic guest it caused.
- **E3.** `scripts/run_guardrail_check.py` checks the deployed guardrail against twelve sample emails
  and answers, with `ApplyGuardrail` as the agent calls it, and prints what the agent would do with
  each. It sends no email and calls no model.
