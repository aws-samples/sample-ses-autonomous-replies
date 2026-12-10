# Deploying City Tours: instructions for AI coding agents

You are helping someone deploy this sample to their AWS account. The steps are in the README's
[Deploy, step by step](README.md#deploy-step-by-step), for people and agents alike. This file adds
what an agent does around them:
- a read-only preflight;
- the questions to ask, with an explanation of each;
- the rules for when to stop and when to ask.

Read [README.md](README.md) for how the sample works before you start, and
[docs/diagrams/README.md](docs/diagrams/README.md) for each flow, step by step: `agentcore_runtime/`
for the default engine, `agentcore_harness/` for the harness option. When you explain to the person
what a step creates or what happens to an email, point them at the diagram for the engine they
deploy.

## Ground rules

- **Ask before anything that sends email, costs money or changes DNS.** That covers:
  - SES verification emails, the newsletter, test sends;
  - the ingress point, which has a monthly fee;
  - Route 53 records.

  Say what will happen and wait for a yes.
- **Keep personal details out of tracked files.** Addresses, account IDs and names go in
  `cdk.context.json` and `.ses-setup.json`, which are gitignored, or in files outside the
  repository, such as the readers' CSV files. Never in `cdk.json` or any committed file.
- **Run every check in the checklist, and stop at the first one that fails.** Report the
  command, its output, and what you think it means. Don't work around a failure silently.
- **Prefer read-only calls until the person says go.** The preflight below creates nothing.

## Preflight, read only

Run all of these before you change anything, then show the person one table: each check, its
result, and what you'll do about any that fail.

| Check | How | What to do if it fails |
|---|---|---|
| Tools | `node --version` (20 or later), `npm --version`, `aws --version` (v2), `python3 --version` | Ask the person to install what's missing |
| boto3 | `python3 -c "import boto3; s = boto3.session.Session(); m = lambda name, shape: s.client(name, region_name='us-east-1').meta.service_model.shape_for(shape).members; print(boto3.__version__, 'Attachments' in m('sesv2', 'Message'), 'MessageThreading' in m('sesv2', 'TrackingOptions'), 'Reply' in m('mailmanager', 'RuleAction'), 'bedrock-agentcore' in s.get_available_services())"` must end with `True True True True` | Offer a virtual environment with `pip install -U boto3`, which gives 1.44.22 or later. Older releases lack SES v2 attachments (the newsletter), message threading and the Reply action (`setup_ses.py` and the console), or the `bedrock-agentcore` client (the archive check) |
| Account and Region | `aws sts get-caller-identity`. Ask which Region to use | Confirm both with the person before going on |
| The shell's Region | `export AWS_REGION=<region> AWS_DEFAULT_REGION=<region>`, then `python3 -c "import boto3; print(boto3.Session().region_name)"` | CDK and the AWS CLI read `AWS_REGION`, boto3 reads `AWS_DEFAULT_REGION`. With only one set, the scripts and CDK use different Regions |
| CDK bootstrap | `aws cloudformation describe-stacks --stack-name CDKToolkit` | Plan `npx cdk bootstrap` in step 6 |
| Autonomous Replies and AgentCore in the Region | Autonomous Replies is available in every Region where SES is ([prerequisites and considerations](https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies-prerequisites.html)). The agent needs AgentCore Runtime with microVMs V2 (ARM64) in the Region, and the harness option needs the AgentCore harness ([Supported AWS Regions](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/agentcore-regions.html) in the AgentCore guide). `aws mailmanager list-rule-sets` answers in a Region with Mail Manager | Stop if the Region lacks any of them, and suggest another Region. `setup_ses.py` stops if the configuration set it creates has no message threading: then run `--teardown` and choose another Region |
| The model | See "Choosing the model" | Agree a model with the person |
| The guardrail in the Region | The Amazon Bedrock guide's "Supported Regions for cross-Region guardrail inference" lists the Region as a source Region for the profile of its geography, such as `eu.guardrail.v1:0` | The guardrail's Standard tier needs that profile. Stop, and suggest a Region that has it |
| SES account | `aws sesv2 get-account` | See "SES in the target Region" |
| SES identity for the From address | `aws sesv2 get-email-identity --email-identity <domain>`, for the verified domain: a parent domain, such as `example.com` for `city-tours@tours.example.com`, or the From address's own when that isn't the receiving subdomain | See "SES in the target Region" |
| Receiving subdomain (inbound only) | `aws route53 list-hosted-zones`, and that the subdomain has no DNS records yet | See "The settings" |
| `cdk.json` | It sets none of the settings `bin/app.ts` reads: `stackName`, `agentName`, `modelId`, `contactEmail`, `requireSenderAuth`, `fromAddress`, `handoverFrom`, `conciergeEmail`, `teamEmail`, `configurationSet`, `requestAddress`, `issueRequestsPerDay` and `harness`. A clean checkout passes: its `cdk.json` has no `"context"` block. `tests/test_stack.py` reads the settings from `bin/app.ts` and fails if `cdk.json` sets one: `python3 -I -m unittest discover -s tests -k CdkJsonTest` | A key in `cdk.json`, even an empty one, wins over the same key in `cdk.context.json`. Tell the person which ones it sets. With their yes, remove them from `cdk.json`, and put any value they want to keep in `cdk.context.json` |

## Choosing the model

The sample defaults to Claude Haiku 5.5 through the Region's geographic inference profile
(`us.`, `eu.` or `apac.anthropic.claude-haiku-5-5`). It was chosen because of model limits in an
EU Region, and what a Region offers differs, so check it in the target Region:

1. List what the Region offers:
   `aws bedrock list-inference-profiles --query "inferenceProfileSummaries[?contains(inferenceProfileId, 'anthropic')].[inferenceProfileId,status]" --output table`.
2. Ask the model for one word, which also shows the account has access:
   `aws bedrock-runtime converse --model-id <id> --messages '[{"role":"user","content":[{"text":"Reply with OK"}]}]' --query 'output.message.content[0].text'`.
   An access error usually means the account hasn't used Anthropic models before: someone has
   to submit the use-case form in the Amazon Bedrock console. You can't do that for them.
3. If the default doesn't answer, propose an alternative. It must be a Claude model that
   supports tool use through the Converse API, because the agent calls tools. Prefer the
   smallest one that's available, and say why.
4. Give the ID as the answer to question 10 of "The settings", which sets `modelId` in
   `cdk.context.json`. The stack grants the runtime access to that inference profile and to the
   foundation model it routes to. It finds the foundation model by removing a `us.`, `eu.`,
   `apac.`, `global.`, `jp.` or `au.` prefix. Tell the person if the ID has any other prefix,
   because the grant won't match.
5. After deploying, step 10's archive check is the real test: the agent must call its tools and
   answer.

## SES in the target Region

Read `aws sesv2 get-account` and tell the person what it shows.

**Sending.** If `SendingEnabled` is false, or `EnforcementStatus` isn't `HEALTHY`, stop and explain.

**The sandbox.** When `ProductionAccessEnabled` is false, explain what that means:
- SES sends only to verified addresses and domains. That covers every email the sample sends:
  the agent's answers, the newsletter, the issues readers ask for and the handover emails. After a
  `send_newsletter.py` run that lists readers it didn't send to, fix the cause of each error code
  it printed, such as an address that isn't verified, then run the command it printed. That command
  keeps the run's `--issue` and other sending options and sends to those readers alone, so the
  others don't get the issue twice. When the run stopped at a reader with
  `SES gave no answer, so that email may have gone out`, that reader isn't in the command, because
  SES may have sent them the issue. Ask the person to check that reader's inbox. Only if it didn't
  arrive, send it with the run's `--issue` and other sending options and `--to` for that reader
  alone.
- The sending quota is small. Read `SendQuota` and quote its numbers, for example 200 emails per
  24 hours and 1 per second. `send_newsletter.py` sends nothing when the 24-hour quota has no room
  for every reader it would send to.

Then:
1. List the addresses this deployment will send to: each reader you'll test with, the
   concierge address and the team address.
2. Offer to verify each one with `aws sesv2 create-email-identity --email-identity <address>`.
   That sends a verification email, so ask first.
3. Once verified, they all work for testing. Suggest requesting production access when the
   person wants real readers to reply. It's a request AWS reviews, made in the SES console or
   with `aws sesv2 put-account-details`.

**The From address's identity.** It must be verified, with DKIM `SUCCESS`. A custom MAIL FROM
domain with `SUCCESS` is strongly recommended, as [message threading](https://docs.aws.amazon.com/ses/latest/dg/message-threading.html) says: the
agent's Reply-To addresses are on the MAIL FROM domain, and replies come back through it. Tell the person the identity's `MailFromDomainStatus`
and `BehaviorOnMxFailure`: `aws sesv2 get-email-identity --email-identity <domain> --query MailFromAttributes`.
- **When something is missing:** explain what, then offer to build it.
  1. Create the domain identity with Easy DKIM: `aws sesv2 create-email-identity --email-identity <domain>`.
     For `outbound-and-inbound`, with the From address at the receiving subdomain, `<domain>` is the
     parent domain, such as `example.com`, not the receiving subdomain. Give neither the subdomain
     nor the From address an identity of its own: `setup_ses.py` would then refuse the subdomain as
     the receiving domain (see "The settings").
  2. Set a MAIL FROM subdomain: `aws sesv2 put-email-identity-mail-from-attributes`.
  3. Publish a DMARC record.
  4. Add the DNS records. Use Route 53 when the domain's hosted zone is in this account, after the
     person says yes. Otherwise print the records for them to add.
  5. Wait for verification, and check again.
- **When the MAIL FROM domain isn't verified** (`PENDING`, `TEMPORARY_FAILURE` or `FAILED`), SES
  follows `BehaviorOnMxFailure`. With `REJECT_MESSAGE`, it refuses every send from the identity
  with `MailFromDomainNotVerifiedException`, and `setup_ses.py`, `--dry-run` included, stops
  before it creates anything, with
  `SES refuses to send from <From address> until the MAIL FROM domain of <identity>, <MAIL FROM domain>, is verified: ...`.
  SES needs exactly one MX record on the MAIL FROM domain,
  `10 feedback-smtp.<region>.amazonses.com`: show the person what
  `dig MX <MAIL FROM domain> +short` returns, and fix the records as in step 4 above. With
  `FAILED`, SES no longer looks for the record: once it is the only MX record there, run
  `aws sesv2 put-email-identity-mail-from-attributes --email-identity <domain> --mail-from-domain <MAIL FROM domain> --behavior-on-mx-failure <current BehaviorOnMxFailure>`
  (SES Developer Guide, "Using a custom MAIL FROM domain"). The same command with
  `USE_DEFAULT_VALUE` lets SES send in the meantime, with a subdomain of `amazonses.com` as the
  MAIL FROM domain. SPF then doesn't align with the From domain, so DMARC can pass on DKIM only:
  ask the person before you change it.
- **Never put an MX record other than SES's own on the MAIL FROM domain**, such as the ingress
  point's.

## The settings

Ask the person these questions, in this order, each with its explanation and example. Skip 2, 3
and 9 when the answer to 1 is `outbound`. Check each answer against "The rules for each answer"
below before you pass it on. `scripts/configure.py` asks a person deploying without an agent the
same questions, and `tests/test_configure.py` fails when this list and the script differ.

1. **Should the agent also answer new email, not only replies?** `outbound` answers replies to the
   newsletter and to the agent's answers. `outbound-and-inbound` also answers new email sent to any
   address at a receiving subdomain, through a Mail Manager ingress point, which has a monthly fee
   while it exists.
   - Example: `outbound-and-inbound`
   - Key `scope`. Goes to `setup_ses.py --scope`.
2. **Which subdomain receives the new email?** A subdomain that receives no other email, because the
   ingress point's MX record takes all of its mail. It must not be the MAIL FROM domain, or a domain
   verified in SES itself.
   - Example: `tours.example.com`
   - Key `receivingDomain`. Goes to `setup_ses.py --receiving-domain`.
3. **Which Route 53 hosted zone holds that subdomain?** `setup_ses.py` adds the subdomain's MX
   record there, after checking that the subdomain has no DNS records yet. Leave it unset to get the
   record printed, to add it yourself.
   - Example: `Z0123456789ABCDEFGHIJ`
   - Key `hostedZoneId`. Goes to `setup_ses.py --hosted-zone-id`.
4. **Which address does the agent send from?** The From of every answer, the newsletter and the
   issues readers ask for, and of the handover emails unless `handoverFrom` is set. It must be on a
   domain verified in SES, or a subdomain of one. With new email, use an address at the receiving
   subdomain: some mail apps reply to the From address, and those replies reach the agent only at
   that subdomain.
   - Example: `city-tours@tours.example.com`
   - Key `fromAddress`. Goes to `fromAddress` in `cdk.context.json`, which `setup_ses.py` takes as
     `--from`.
5. **Who reads the emails the agent hands to a person?** Where a reader who isn't a club member is
   handed over: for a private quote, a question no source answers, or an email the agent failed to
   answer. The handover's Reply-To is the reader. Without it, those readers are only logged.
   - Example: `team@example.com`
   - Key `teamEmail`. Goes to `teamEmail` in `cdk.context.json`.
6. **Who looks after club members who need a person?** Where a club member is handed over. Leave it
   unset to send members to the team address.
   - Example: `concierge@example.com`
   - Key `conciergeEmail`. Goes to `conciergeEmail` in `cdk.context.json`.
7. **Which address do the handover emails come from?** Some mail apps reply to a handover's From
   address instead of its Reply-To, the reader. Use an address a person reads, on the verified
   domain or a subdomain of it, outside the receiving subdomain. Leave it unset to use the From
   address.
   - Example: `agents@example.com`
   - Key `handoverFrom`. Goes to `handoverFrom` in `cdk.context.json`.
8. **Which address should readers write to when the agent can't answer itself?** The fixed replies
   give it: when DMARC didn't pass, when the guardrail stopped the email, and when an answer failed.
   Use an address a person reads, outside the receiving subdomain. Without it, those replies give
   `hello@example.com`, which no one reads.
   - Example: `help@example.com`
   - Key `contactEmail`. Goes to `contactEmail` in `cdk.context.json`.
9. **Which address can anyone email to ask for a newsletter issue?** An address at the receiving
   subdomain. The agent gives it to a reader who wants an issue sent to someone else, and sends an
   issue only to the address that asked. Leave it unset if no one should ask that way.
   - Example: `newsletter@tours.example.com`
   - Key `requestAddress`. Goes to `requestAddress` in `cdk.context.json`.
10. **Which Amazon Bedrock model should the agent use?** The inference profile ID of a Claude model
    that supports tool use through the Converse API. Leave it unset for Claude Haiku 5.5 in your
    Region's geography.
    - Example: `eu.anthropic.claude-haiku-5-5`
    - Key `modelId`. Goes to `modelId` in `cdk.context.json`.
11. **Which engine should answer the email: runtime or harness?** `runtime`, the default, runs the
    agent's code on AgentCore Runtime. `harness` runs the same agent as AgentCore harness
    configuration, and suits short conversations only: from the 4th email of a conversation, the
    SES event is too big for its hooks, and every answer is a fixed reply. With the harness, the
    model also copies the AI notice into its answer, so the notice isn't guaranteed. The README's
    "The harness option" says what else differs.
    - Example: `runtime`
    - Key `engine`. Goes to `harness` in `cdk.context.json`, `true` for the harness, and
      `setup_ses.py --engine`.
12. **Should the agent answer only senders whose domain passed DMARC?** `true`, the default: an
    email whose DMARC verdict isn't `PASS` gets a fixed reply. `false`: the agent answers those
    senders too, and its tools still act only for a `PASS`.
    - Example: `true`
    - Key `requireSenderAuth`. Goes to `requireSenderAuth` in `cdk.context.json`.
13. **How many issues may readers ask for in a day, all of them together?** The most issues the
    agent sends on request in a UTC day. Leave it unset for 50.
    - Example: `50`
    - Key `issueRequestsPerDay`. Goes to `issueRequestsPerDay` in `cdk.context.json`.
14. **Which folder holds the readers' CSV files?** Who gets the newsletter and the perks:
    `members.csv`, `newsletter_subscribers.csv` and `guests.csv`, with a template of each in
    `data/examples/`. The files hold real addresses, so the folder must be outside the repository.
    Leave it unset to load the tours alone.
    - Example: `~/city-tours-readers`
    - Key `readersFolder`. Goes to the `seed_data.py` command of step 7.
15. **Which address will you test with?** Step 11 sends it the newsletter, and the email tests start
    from it. It must be in `newsletter_subscribers.csv`, not `members.csv`: the tests start as a
    subscriber and join the club by email. In the SES sandbox, verify it first.
    - Example: `you@example.com`
    - Key `testAddress`. Goes to the `send_newsletter.py --to` command of step 11.

### Write them to cdk.context.json

Pass the answers to `scripts/configure.py` as one JSON object, keyed as above, first with
`--dry-run`:

```bash
python3 scripts/configure.py --answers '{"scope": "outbound-and-inbound", "receivingDomain": "tours.example.com", "hostedZoneId": "Z0123456789ABCDEFGHIJ", "fromAddress": "city-tours@tours.example.com", "teamEmail": "team@example.com", "conciergeEmail": "concierge@example.com", "handoverFrom": "agents@example.com", "contactEmail": "help@example.com", "requestAddress": "newsletter@tours.example.com", "readersFolder": "~/city-tours-readers", "testAddress": "you@example.com"}' --dry-run
```

A key left out keeps the value `cdk.context.json` already has, or else takes the script's
suggestion: `city-tours@` and `newsletter@` at the receiving subdomain for `fromAddress` and
`requestAddress`, and the team address for `contactEmail`. `null` leaves a setting unset, and
removes it from `cdk.context.json`. `readersFolder` and `testAddress` aren't saved anywhere, so give
them on every run. A key that isn't one of the keys above stops the script.

The script checks each address as `npx cdk synth` does. Each address goes alone, such as
`team@example.com`: a display name, angle brackets, double quotes, a value without an @, or a
trailing dot, `;` or `,` stops it with
`<key> "<value>" must be an email address alone, such as <example>.` It also stops when
`requestAddress` isn't at the receiving subdomain, and at a readers' file or a test address that
"The rules for each answer" refuses. It prints the settings, a note for each answer that works
against another, such as a handover address at the receiving subdomain, and the problems that stop
it. Show the person the output, then run the same command without `--dry-run`. That writes
`cdk.context.json`, keeps the keys the script doesn't ask about, and prints the commands for the
README's steps 6 to 11 with the answers in them: the readers' files for `seed_data.py`, the options
for `setup_ses.py` and the test address for `send_newsletter.py`. Step 11 sends email, so ask before
you run it.

The script doesn't ask about `configurationSet`, `agentName` or `stackName`. Add one to
`cdk.context.json` only to change the default the README's "Configure" gives. Never put a setting
in `cdk.json` (see the preflight).

### The rules for each answer

| Setting | Rules |
|---|---|
| Scope and receiving subdomain (`scope`, `receivingDomain`) | Recommend `outbound-and-inbound`, with the From address on the receiving subdomain. The subdomain must receive no other mail, and must not be the MAIL FROM domain. It must also not be a domain SES verified itself, the domain of an email address SES verified, or a parent of either, such as your main domain. It needs an MX record, which `setup_ses.py` adds in Route 53 with `--hosted-zone-id`, or prints. `setup_ses.py` refuses the MAIL FROM domain, verified or not. It also refuses the domain of the identity that covers the From address, and every parent of it, and then says what to use instead, never the MAIL FROM domain. It doesn't check the account's other identities: list them with `aws sesv2 list-email-identities` |
| From address (`fromAddress`) | On the verified domain from the SES checks, or a subdomain of it, which needs no verification of its own. Recommend an address at the receiving subdomain, such as `city-tours@tours.example.com`: some mail apps, such as iCloud Mail on the web, reply to the From address and ignore the Reply-To, and such a reply follows the From domain's own mail routing. SES's bounce and complaint notices go to the From address too, so there they reach the agent, and only the archive keeps them: see "Then deploy". With `outbound` only, use an address a person reads. `setup_ses.py` takes it from the stack, and stops if `--from` gives another |
| Team address (`teamEmail`) | Without a team address, club members are handed over only when the concierge address is set, and for anyone else the runtime only logs it. Can be the same as the concierge address. Verified, if in the sandbox |
| Concierge address (`conciergeEmail`) | The handover email has what the reader wrote and what the agent answered. Verified, if in the sandbox |
| Handover From address (`handoverFrom`) | With `outbound-and-inbound`, recommend one, such as `agents@example.com`: a reply to a handover's From address then reaches a person, not the agent. With `outbound`, leave it unset: the From address is then one a person reads. Check its domain as the preflight checks the From address's: `setup_ses.py` checks only the From address's identity, and a handover SES refuses is only logged |
| Contact address (`contactEmail`) | The model gives it too when a tool refused a request because DMARC didn't pass. Can be the team address, which the script suggests |
| Issue request address (`requestAddress`) | Only with `outbound-and-inbound`. Without it, readers can still ask for an issue in a reply, so either way, tell the person that the runtime's role, and with the harness the tools function's role, can send from the From address to any recipient. Only the code limits who gets an issue. `send_issue` runs only for a sender whose domain passed DMARC, whatever `requireSenderAuth` says. In the runtime it takes no address, and with the harness the `before_tool_call` hook refuses any address but the sender's. `agent/issue_sender.py` sends each address at most one issue in 24 hours, and all readers together at most `issueRequestsPerDay` (default 50) in each UTC day |
| The model (`modelId`) | See "Choosing the model" |
| Readers' folder (`readersFolder`) | `members.csv` has the columns `email,first_name,home_city,interests`, with interests separated by `;`. The other two have `email,first_name`, and a guest's `first_name` may be empty. Use addresses the person owns. The script reads the files as `seed_data.py` does, and stops at the first line it would refuse. An address in more than one file keeps the highest tier. In the sandbox, each reader must be verified before the newsletter can reach them: see "SES in the target Region" |
| Test address (`testAddress`) | Verified, if in the sandbox. The script stops when it is in `members.csv`, or isn't in `newsletter_subscribers.csv`: `seed_data.py` never moves a reader to a lower tier, and `send_newsletter.py --to` sends only to members and subscribers |

## Then deploy

Follow [Deploy, step by step](README.md#deploy-step-by-step) in order. Run each step's check and
show its result before the next step.

- In step 9, run the `setup_ses.py` command that `configure.py` printed, with `--dry-run` first.
  Leave out `--from`: the script takes the address from the stack's `FromAddress` output, which is
  `fromAddress`, and stops if `--from` gives another. Its own preflight checks the stack outputs,
  the identity and MAIL FROM domain, the names it would create, and the receiving subdomain's DNS.
- If the real run stops partway, `python3 scripts/setup_ses.py --teardown` removes exactly what
  it created. Tell the person before you run it.
- After the real run, offer to send SES's bounce and complaint notices to a person, with the
  commands under "Bounces and complaints" in the README's "Connect SES". Ask first:
  `aws sns subscribe` emails a confirmation link, and the check sends one email to the SES
  mailbox simulator.
- Step 11 sends email, and step 12 is the person's own test by email: hand
  `tests/email-test-plan.html` over to them.

## The engine

Deploy the runtime, the default, unless the person asks for the harness. Explain the difference
from the README's [The harness option](README.md#the-harness-option). The harness suits short
conversations only: its hooks get at most 64 KiB of the SES event, and from the 4th email of a
conversation the event is too big, so every answer is the fixed reply "We couldn't confirm it came
from the address it shows". With the harness, the model also copies the reply and its AI notice
into its final message, so the notice isn't guaranteed.

For the harness, answer `harness` to question 11 of "The settings", which sets `"harness": true`
in `cdk.context.json` for `npx cdk deploy`. Then run `scripts/run_harness_check.py` and its
`--impersonate` and `--dmarc-fail` cases. `--dmarc-fail` expects the fixed reply, which needs
`requireSenderAuth` true, the default. Connect it with `setup_ses.py --engine harness`, or with
`setup_ses.py --update-rules --engine harness` after a setup with the runtime.

## When it's done

Tell the person:
- what was created;
- what costs money while it exists: the runtime, the tables, the archive, and the ingress point
  if inbound; and what costs money per email: the model calls and the guardrail's two checks;
- where the settings are: `cdk.context.json` and `.ses-setup.json`;
- how to remove everything, from the README's "Clean up".

Mention the README's "Things to know before you rely on it", so nothing there comes as a
surprise.
