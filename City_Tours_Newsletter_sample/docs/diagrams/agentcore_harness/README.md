# City Tours diagrams: the AgentCore harness option

The option: the Reply action calls an Amazon Bedrock AgentCore harness, which runs the model loop
from its configuration. The City Tours tools run in a Lambda function behind an AgentCore Gateway,
and two lifecycle hooks, in a second function, check the sender before the model and before each
tool. The README's [The harness option](../../../README.md#the-harness-option) compares it with the
runtime.

| Diagram | Source | Export |
|---|---|---|
| Overview: how email flows, for a first read | [mail-flow-overview.drawio](mail-flow-overview.drawio) | [PNG](mail-flow-overview.png) |
| Architecture: every part, and the flows A to E | [architecture.drawio](architecture.drawio) | [PNG](architecture.png) |
| A: sending the newsletter, the same for both engines | [../newsletter-send.drawio](../newsletter-send.drawio) | [PNG](../newsletter-send.png) |
| B and D: a reply, and a handover to a person | [reply-flow.drawio](reply-flow.drawio) | [PNG](reply-flow.png) |
| C: a new email, through the ingress point | [new-email.drawio](new-email.drawio) | [PNG](new-email.png) |
| What `npx cdk deploy -c harness=true` and `setup_ses.py --engine harness` create | [deploy-and-connect.drawio](deploy-and-connect.drawio) | [PNG](deploy-and-connect.png) |
| E: loading the knowledge, and checking it without email | [knowledge-and-checks.drawio](knowledge-and-checks.drawio) | [PNG](knowledge-and-checks.png) |

## How email flows, in brief

![How email flows: your application sends an email through Amazon SES, which gives it a reply address for its conversation; a reply comes back to SES, which passes it to the Mail Manager rule set, whose Reply action asks the AI agent on an AgentCore harness and sends its answer in the same thread; a new email to the receiving domain reaches the same rule set and agent through the Mail Manager ingress point, and its answer starts a new thread, whose replies go to SES like any other reply; the agent hands over to your team when a person is needed](mail-flow-overview.png)

The flows A to D for a reader new to Autonomous Replies: one colour for each flow, and no
resource names. The agent runs on an AgentCore harness. The other diagrams here show the same flows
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

![City Tours with the harness: the operator's scripts, readers, senders of new email and the concierge or team outside AWS; Amazon SES, the MAIL FROM domain and the receiving subdomain, Mail Manager with the rule set, ingress point, archive and members address list; the AgentCore harness, the AgentCore Gateway, the Lambda functions harness_tools and harness_hooks, the Amazon Bedrock guardrail, Amazon DynamoDB, Amazon Bedrock and CloudWatch Logs in one Region](architecture.png)

Everything runs in one AWS Region. The runtime stays deployed and is the default; the harness is
added beside it. Each badge names its flow, its step and, for the steps inside the rule set, its
sub-step: B3a is the first part of step 3 of flow B. The flow diagrams below use the same labels,
and add the steps this one leaves out. The panel under the diagram says the same in short.

**A: the newsletter.** [A: sending the newsletter](../README.md#a-sending-the-newsletter) has every
step.

- **A1.** `scripts/send_newsletter.py` sends each member and subscriber their copy through SES, with
  the configuration set `city-tours-threading`.
- **A2.** Each copy reaches the reader with a Reply-To of `city-tours-<token>@` the MAIL FROM domain,
  and the configuration set archives it.

**B: a reply, answered in the same thread.** The reply diagram, below, has every step.

- **B1.** The reader replies to that Reply-To address.
- **B2.** SES receives the reply through the MAIL FROM domain's own MX record, finds the conversation
  by the token, and passes the reply to the rule set the configuration set names. A reply to the
  Reply-To address uses neither the ingress point nor the traffic policy: those are for email that
  starts a conversation, in C, including email to the From address when it is at the receiving
  subdomain.
- **B3.** The rule set `city-tours-rules` runs its rules in order.
  - **B3a.** The rule `answer-every-email` has no conditions. Its Reply action calls
    `InvokeHarness`, with the SES event as the only user message.
  - **B3b.** Before the model runs, the harness asks the Lambda function `harness_hooks`, which stops
    mail no person wrote.
  - **B3c.** `harness_hooks` asks the Amazon Bedrock guardrail to check the email's subject and new
    text. A prompt attack stops the invocation, so the email gets no reply. The model reads the whole
    SES event, so the rest of the email reaches it unchecked: B3c under the reply diagram, below,
    lists what.
  - **B3d.** When the email has one From address whose domain passed DMARC, or any one From address
    with `requireSenderAuth` set to `false`, `harness_hooks` records that sender and the message for
    the session, in the harness emails table.
  - **B3e.** The harness runs the model loop with Claude Haiku 5.5, on Amazon Bedrock.
  - **B3f.** Before each tool call, the harness asks `harness_hooks` again, which allows the call only
    for the verified sender, and a tool that acts for a reader only after a DMARC `PASS`. It records
    a refused `unsubscribe` in the harness emails table, so that `finish_reply` hands the email to a
    person.
  - **B3g.** The harness sends each tool call through the AgentCore Gateway, whose IAM authorizer
    admits any principal allowed `bedrock-agentcore:InvokeGateway` on it. The stack grants that only
    to the harness's role.
  - **B3h.** The gateway invokes the Lambda function `harness_tools`: `start_email` first, then the
    tools of `agent/tours.py`, then `finish_reply`, which builds the response in code, with the AI
    notice.
  - **B3i.** The tools read and write the tables. The tier comes from the readers table, by the
    verified sender, and sets the price, the booking window and the departures.
  - **B3j.** When a reader joins the club, `join_club` adds them to the members address list.
  - **B3k.** `finish_reply` asks the guardrail to check the answer. An answer it stops is replaced by
    the apology, and the email goes to a person.
  - **B3l.** The model copies `finish_reply`'s response as its final message. The Reply action
    sends it through SES, in the reader's thread.
- **B4.** The rule `archive-every-email` keeps the reply in the archive.

**C: a new email, through the ingress point.** Only with the `outbound-and-inbound` scope.

- **C1.** Someone writes to an address at the receiving subdomain.
- **C2.** The subdomain's MX record points at the ingress point `city-tours-ingress`.
- **C3.** Its traffic policy, `city-tours-inbound`, accepts recipients at the receiving subdomain and
  refuses the rest.
- **C4.** The ingress point passes the email to the same rule set, which answers it as in B3 and B4.
  The answer starts a new thread, with a Reply-To on the MAIL FROM domain.

**D: a handover to a person.**

- **D1.** When the answer needs a person, `finish_reply` sends a handover email through SES. D1 under
  the reply diagram, below, says which address it comes from and what the tools function's role
  allows.
- **D2.** It goes to the concierge for a member and to the team for everyone else, with what the
  reader wrote, what the agent answered, and a Reply-To of the reader.

**E: the knowledge.** E's diagram, below, has the checks.

- **E1.** The scripts load the tours, departures, readers, knowledge and newsletter issues into
  DynamoDB, where the tools read them.

## B and D: a reply, and a handover to a person

![A reply with the harness: the reader replies to the Reply-To on the MAIL FROM domain; the Reply action calls the harness with the SES event; the hooks function stops automated mail, a Reply-To that names another address and prompt attacks, with the guardrail, and records the verified sender; the harness calls the model and, through the gateway, the tools function, which reads and writes DynamoDB, has the guardrail check the answer, and builds the response; the model copies it as its final message, which SES sends in the same thread; a handover email goes to the concierge or team; the archive keeps every email](reply-flow.png)

- **B1.** The reader replies to the newsletter, or to the agent's latest answer, at its Reply-To,
  `city-tours-<token>@` the MAIL FROM domain.
- **B2.** SES receives it through the MAIL FROM domain's own MX record, and passes it to the rule set
  `city-tours-rules`.
- **B3.** The rule set runs its rules in order.
  - **B3a.** The rule `answer-every-email` has no conditions. Its Reply action, with the harness as
    its engine, calls `InvokeHarness` with one user message, the SES event as JSON. The Reply action
    reuses one engine session for the turns and retries of each recipient's thread in a conversation
    ([reply engine contract](https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies-reply-engine.html)), and `harness_hooks` rewrites the
    session's record for each email.
  - **B3b.** Before the model runs, the `before_invocation` hook sends the request to the Lambda
    function `harness_hooks`. It denies mail no person wrote, and an email whose Reply-To names an
    address other than the From, because the tools act for the From address, so the invocation
    stops and nothing is sent. A hook gets at most 64 KiB of the request ([reply engine contract](https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies-reply-engine.html)), and `harness_hooks` reads nothing from an SES
    event that doesn't fit: neither this check nor the guardrail's (B3c) runs, and no sender is
    recorded. Only `unverified_reply` then runs (B3f), and the model copies its fixed reply. That
    holds for mail no person wrote too, and for a sender whose domain passed DMARC.
  - **B3c.** It asks the Amazon Bedrock guardrail, with `ApplyGuardrail`, to check only the email's
    subject and new text. The model reads the whole SES event, so the rest reaches it unchecked: the
    other headers, the other MIME parts, the HTML the check leaves out (style sheets, scripts, the
    title, templates, comments, attributes such as alt text, and markup past the first 100,000
    characters), text past the first 250 characters of the subject or 4,000 of the new text, and
    everything from the first line or HTML element that looks like a quote, such as a line starting
    with `>`, including what the sender wrote below it. For a body the code can't read, in a charset
    Python doesn't know or of a type other than `text/plain` and `text/html`, only the subject is
    checked. For a prompt attack the hook denies the invocation, because the model would read the
    attack whatever the tools allow. For an email with harmful content, it records that, and
    `start_email` returns the fixed reply, which the model copies. B3f says which tools the hook
    then allows. The tools function checks the same record: for that email its `finish_reply`
    returns the fixed reply, storing and handing over nothing, as the runtime does, and the tools of
    `agent/tours.py` refuse.
  - **B3d.** For one From address whose domain passed DMARC, or any one From address with
    `requireSenderAuth` set to `false`, it records the sender and the message for the session, in
    the harness emails table. The session's record and the message's record also say whether DMARC
    passed, and whether the guardrail stopped the email.
  - **B3e.** The harness runs the model loop with Claude Haiku 5.5, for at most 12 iterations and 55
    seconds.
  - **B3f.** Before each tool call, the `before_tool_call` hook asks `harness_hooks` again. It allows
    the call only when its `email` and `messageId` are the sender and message it recorded. With no
    verified sender, only `unverified_reply` runs, and the model copies the fixed reply it returns.
    It refuses `book_tour`, `cancel_booking`, `join_club`, `subscribe`, `unsubscribe` and
    `send_issue` unless DMARC passed, whatever `requireSenderAuth` says, and records a refused
    `unsubscribe` in the harness emails table, in an item of its own (D1). For an email the
    guardrail stopped, it allows only `start_email` and `unverified_reply`.
  - **B3g.** The harness calls the tool through the AgentCore Gateway, whose IAM authorizer admits
    any principal allowed `bedrock-agentcore:InvokeGateway` on it. The stack grants that only to the
    harness's role.
  - **B3h.** The gateway invokes the Lambda function `harness_tools`: `start_email` first, for the
    reader, their tier, the date in each city, the history, the new text, the issue request address
    and the contact address; then the tools of `agent/tours.py`, `unsubscribe` among them; then
    `finish_reply`, which builds the response in code, with the AI notice, and stores the turn. For a
    sender without a DMARC `PASS`, `finish_reply` stores the answer, for a repeat delivery, but not
    the conversation. `harness_tools` runs any tool but `unverified_reply` only when the record
    `before_invocation` wrote for the `messageId` names, as its sender, the `email` it is given. The
    model is told to call `finish_reply` on its own, after it has read every other tool's result,
    because its first answer is final. The hook can't check this: it sees one tool call at a time.
  - **B3i.** The tools read and write DynamoDB. The tier comes from the readers table, by the verified
    address, and sets the price, the booking window and the departures a reader may book. When the
    reader asks for an issue, `send_issue` emails it to the verified address, through SES with the
    configuration set `city-tours-threading`. The tools function sends that email, not the Reply
    action.
  - **B3j.** When a reader joins the club, `join_club` adds them to the members address list.
  - **B3k.** `finish_reply` asks the guardrail to check the answer. An answer it stops is replaced by
    the apology, and the email goes to a person, with the name of the filter that stopped it.
  - **B3l.** The model copies `finish_reply`'s response as its final message, and the Reply action
    reads it. The last assistant message of a completed turn must contain the response JSON, or the
    Reply action fails ([Reply action](https://docs.aws.amazon.com/ses/latest/dg/eb-rules-actions.html#eb-rules-actions-reply)), and the instructions ask
    for the JSON alone. The Reply action sends the answer through `city-tours-threading`.
  - **B3m.** The answer arrives in the reader's thread, with a new Reply-To for their next reply.
- **B4.** The rule `archive-every-email` keeps the email in the archive.
- **D1.** When the answer needs a person, `finish_reply` sends a handover email through SES. With
  `requireSenderAuth` set to `false`, an unsubscribe from a sender whose domain didn't pass DMARC is
  handed over too, because nothing opts them out. Once the hook refused the `unsubscribe` call, that
  holds whatever label the model gives the answer: `finish_reply` reads the hook's record of the
  refusal (B3f). If that write fails, or a `finish_reply` in the same model response runs before it,
  only the label hands the email over, so with a label such as `newsletter` no person gets it. Every
  handover of an email whose domain didn't pass DMARC says so. The handover comes from
  `handoverFrom`, which defaults to `fromAddress`. The handover statement in the tools function's
  role allows only that From address, and only `conciergeEmail` and `teamEmail` as recipients. That
  limits the recipients only when `handoverFrom` differs from `fromAddress`: the role's statement
  for requested issues lets it send from `fromAddress` to anyone, so with the default only the code
  keeps a handover to those two.
- **D2.** The handover goes to the concierge for a member, and to the team for everyone else. It holds
  what the reader wrote and what the agent answered, and its Reply-To is the reader.

The notes on the diagram list the emails that get no answer from the model, and what code decides
and what the model copies. Nothing checks the model's copy, so the AI notice isn't guaranteed: use
the runtime where it must be.

## C: a new email, through the ingress point

![A new email with the harness: a sender emails an address at the receiving subdomain; its MX record points at the Mail Manager ingress point, whose traffic policy accepts only that subdomain; the same rule set and the harness answer, as a guest, with the guardrail's checks; SES sends the answer in a new thread](new-email.png)

Only with `setup_ses.py --scope outbound-and-inbound --engine harness`.

- **C1.** Someone sends a new email, not a reply, to an address at the receiving subdomain. That
  includes email to the From address when it is there.
- **C2.** The subdomain's MX record points at the ingress point `city-tours-ingress`.
- **C3.** Its traffic policy, `city-tours-inbound`, accepts recipients at the receiving subdomain and
  refuses the rest.
- **C4.** The ingress point passes the email to the same rule set as a reply.
  - **C4a.** The rule `answer-every-email` calls the harness, as in B3a. The event from the ingress
    point carries the email's DMARC verdict, as for a reply. Without a `PASS`, while
    `requireSenderAuth` is `true` (the default), only `unverified_reply` runs, as in B3f, and the
    model copies its fixed reply. With `false`, the email is answered, and the hooks still refuse
    the six tools of B3f that act for a reader.
  - **C4b.** The guardrail checks the email, then the answer, as in B3c and B3k.
  - **C4c.** The model writes the answer, as in B3e.
  - **C4d.** A sender the readers table doesn't have is added as a guest by `start_email`, with a
    guest's prices and dates. A reader it has keeps their tier and history.
  - **C4e.** The Reply action sends the answer through SES with the threading configuration set.
  - **C4f.** The answer arrives in a new thread. Its Reply-To is on the MAIL FROM domain, so the
    sender's next reply arrives like any reply, as in B.
- **C5.** The rule `archive-every-email` keeps the email in the archive.

## What `npx cdk deploy -c harness=true` and `setup_ses.py --engine harness` create

![Deploy and connect with the harness: npx cdk deploy -c harness=true creates the stack with the runtime, the harness, the gateway, the two Lambda functions, the guardrail, the tables, the members address list, the archive and the log groups; setup_ses.py --engine harness reads the stack's outputs, then creates the threading configuration set, the rule set with the harness engine and the Reply action's role, and with the inbound scope the traffic policy, ingress point and MX record](deploy-and-connect.png)

- **S1.** `scripts/build_harness.py` writes `agent/harness_prompt.txt` and `agent/harness_tools.json`,
  from `agent/system_prompt.md`, `agent/harness_instructions.md` and the tools.
- **S2.** `npx cdk deploy -c harness=true`, or `"harness": true` in `cdk.context.json`, creates the
  stack `CityTours` with the runtime, still the default engine, and adds:
  - the AgentCore harness `city_tours_harness`, which runs on a runtime AgentCore manages;
  - the AgentCore Gateway, with IAM authorization, and its Lambda target `tours`;
  - the Lambda functions `harness_tools` and `harness_hooks`;
  - the harness emails table, with a two-day time to live;
  - the Amazon Bedrock guardrail and its version, which the runtime has too;
  - their IAM roles.

  It deploys the prompt and tool schema from S1.
- **S3.** `scripts/setup_ses.py --engine harness` reads the stack's outputs, and takes the From
  address from `FromAddress`, which is `fromAddress`. Its preflight checks the account, the stack,
  the sending identity and the names.
- **S4.** It creates each part, recording it in `.ses-setup.json`:
  - **S4a.** the rule set `city-tours-rules`, empty;
  - **S4b.** the Reply action's role `city-tours-reply-action`, allowed `InvokeHarness` and
    `InvokeAgentRuntime` on the harness;
  - **S4c.** the configuration set `city-tours-threading`, with message threading to the rule set and
    archiving to the archive;
  - **S4d.** the rules: `answer-every-email`, with the engine `AgentCoreHarness`, and
    `archive-every-email`;
  - **S4e.** with `--scope outbound-and-inbound`, the traffic policy `city-tours-inbound`;
  - **S4f.** the ingress point `city-tours-ingress`;
  - **S4g.** and the receiving subdomain's MX record, in Route 53, or printed for you to add.

`--update-rules --engine harness` switches an existing setup to the harness, and `--engine runtime`
switches it back. Both rewrite the role's permission first.

## E: loading the knowledge, and checking it without email

![Knowledge and checks with the harness: seed_data.py, upload_knowledge.py and send_newsletter.py write the tables, and the members to the address list; build_harness.py writes the harness's prompt and tool schema; run_harness_check.py asks the harness as the Reply action does, with a synthetic SES event, reads its last message as the Reply action does, and deletes its test guest; run_guardrail_check.py checks the guardrail against sample emails and answers](knowledge-and-checks.png)

- **E1.** The scripts load what the agent knows.
  - **E1a.** `scripts/seed_data.py` writes the tours from `data/tours.json`, their departures, and
    the readers from `members.csv`, `newsletter_subscribers.csv` and `guests.csv`.
  - **E1b.** It adds the members to the members address list.
  - **E1c.** `scripts/upload_knowledge.py` writes the notes about tours and cities in `knowledge/` to
    the knowledge table, once per version.
  - **E1d.** `scripts/send_newsletter.py` writes each issue's text to the issues table, on its first
    send or with `--publish-only`.
  - **E1e.** `scripts/build_harness.py` writes the harness's prompt and tool schema, from
    `agent/system_prompt.md`, `agent/harness_instructions.md` and the tools. `npx cdk deploy` puts
    them in the harness and the gateway.
- **E2.** `scripts/run_harness_check.py` checks the harness without email.
  - **E2a.** It calls `InvokeHarness` as the Reply action does, with a synthetic SES event, and reads
    the last message as the Reply action does: the JSON alone, `end_turn`, the AI notice and the
    archive check code. `--impersonate` and `--dmarc-fail` try a guest who claims another reader's
    membership, and a sender who failed DMARC.
  - **E2b.** The harness calls the model, as for an email.
  - **E2c.** Its hooks check the sender, as for an email.
  - **E2d.** Its tools run behind the gateway.
  - **E2e.** They read the tours, issues and knowledge, as for an email.
  - **E2f.** The script computes the archive check code the reply should give from this checkout and
    the tables, then deletes the synthetic guest it caused.
- **E3.** `scripts/run_guardrail_check.py` checks the deployed guardrail against twelve sample emails
  and answers, with `ApplyGuardrail` as the hooks and `finish_reply` call it, and prints what the
  agent would do with each. It sends no email and calls no model.
