# Deploying Speedy Delivery: instructions for AI coding agents

You are helping someone deploy this sample to their AWS account. The steps are in the README's
[Deploy](README.md#deploy), for people and agents alike. This file adds what an agent does around them:
- a read-only preflight;
- the questions to ask, which [scripts/configure.py](scripts/configure.py) holds, with an explanation of each;
- the rules for when to stop and when to ask.

Read [README.md](README.md) for how the sample works before you start, and
[docs/diagrams/README.md](docs/diagrams/README.md) for each flow, step by step. When you explain what a
step creates or what happens to an email, point the person at the diagram.

## Ground rules

- **Ask before anything that sends email, costs money or changes DNS.** That covers:
  - SES verification emails and test sends;
  - the deploy, which emails the alert address a subscription link and creates an AWS KMS key, which has a
    monthly fee;
  - the ingress point, which has a monthly fee while it exists;
  - Route 53 records.

  Say what will happen and wait for a yes.
- **Keep personal details out of tracked files.** Addresses, account IDs and names go in
  `deployment/cdk.context.json` and `deployment/.setup-state.json`, which git ignores. Never in
  `deployment/cdk.json` or any committed file.
- **Run every check in the preflight, and stop at the first one that fails.** Report the command, its
  output, and what you think it means. Don't work around a failure silently.
- **Prefer read-only calls until the person says go.** The preflight creates nothing, and so does
  `scripts/setup_ses.py --dry-run`.

## Preflight, read only

Run all of these before you change anything, then show the person one table: each check, its result,
and what you'll do about any that fail.

| Check | How | What to do if it fails |
|---|---|---|
| Tools | `node --version` (20 or later), `npx cdk --version`, `python3.12 --version` | Ask the person to install what's missing |
| Account and Region | `aws sts get-caller-identity`. Ask which Region to use | Confirm both with the person before going on |
| The shell's Region | `export AWS_REGION=<region> AWS_DEFAULT_REGION=<region>`, then `python3 -c "import boto3; print(boto3.Session().region_name)"` | The CDK reads `AWS_REGION` and boto3 reads `AWS_DEFAULT_REGION`. With only one set, the scripts and the CDK use different Regions |
| CDK bootstrap | `aws cloudformation describe-stacks --stack-name CDKToolkit` | Plan `npx cdk bootstrap` before the deploy |
| Autonomous Replies in the Region | Autonomous Replies is in every Region SES is in ([Before you begin: prerequisites and considerations](https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies-prerequisites.html), read 2026-12-10). Check that Mail Manager and Amazon Bedrock AgentCore Runtime are in the Region too | Stop if either isn't, and suggest a Region that has both |
| The models | See "Choosing the models" | Agree the models with the person |
| SES account | `aws sesv2 get-account` | See "SES in the target Region" |
| SES identity | `aws sesv2 get-email-identity --email-identity <domain>` | See "SES in the target Region" |
| Receiving subdomain | `aws route53 list-hosted-zones`, and that the subdomain has no DNS records yet | See "The settings" |
| Amazon Connect, if used | With the instance account's credentials: `aws connect describe-instance`, `aws connect search-email-addresses`, `aws connect list-flow-associations --resource-type INBOUND_EMAIL`, and `aws sesv2 get-account` in the instance's Region | See "Amazon Connect" |
| `deployment/cdk.json` | It has none of the keys in [Settings](README.md#settings). `scripts/configure.py` checks it | A key in `cdk.json` wins over `cdk.context.json`. Leave `cdk.json` alone and put values in `cdk.context.json` |

## Choosing the models

The sample uses two models through the Region's geographic inference profile: Claude Haiku 5.5 with
thinking off for the small steps (classifying, the text check, redaction, naming items), and Claude Opus
4.5 for the summary and the answer. Check both in the target Region:

1. List what the Region offers:
   `aws bedrock list-inference-profiles --query "inferenceProfileSummaries[?contains(inferenceProfileId, 'anthropic')].[inferenceProfileId,status]" --output table`.
2. Ask each model for one word, which also shows the account has access:
   `aws bedrock-runtime converse --model-id <id> --messages '[{"role":"user","content":[{"text":"Reply with OK"}]}]' --query 'output.message.content[0].text'`.
   An access error usually means the account hasn't used Anthropic models before: someone has to submit
   the use-case form in the Amazon Bedrock console. You can't do that for them.
3. If a default doesn't answer, propose an alternative and say why. Set `smallModelId` or `largeModelId`
   with `scripts/configure.py --set`. The stack grants the runtime the inference profile and the foundation model it
   routes to, found by removing a `us.`, `eu.`, `apac.`, `global.`, `jp.` or `au.` prefix.
4. After deploying, `source/test/test_complaints.py` is the real test.

## SES in the target Region

Read `aws sesv2 get-account` and tell the person what it shows.

**Sending.** If `SendingEnabled` is false, or `EnforcementStatus` isn't `HEALTHY`, stop and explain.

**The sandbox.** When `ProductionAccessEnabled` is false, explain what that means:
- SES sends only to verified addresses and domains. That covers every email the sample sends: the
  answers to customers, and, without Amazon Connect, the handover emails to the call centre.
- The sending quota is small. Read `SendQuota` and quote its numbers.

Then list the addresses this deployment will send to: each test address and the call-centre address.
Offer to verify each one with `aws sesv2 create-email-identity --email-identity <address>`. That sends a
verification email, so ask first.

**The identity.** It must be verified, with DKIM `SUCCESS`. A custom MAIL FROM domain with `SUCCESS` is
strongly recommended: the Reply-To addresses of the answers are on the MAIL FROM domain, and replies come
back through it. When something is missing, explain what, then offer to build it: the domain identity
with Easy DKIM, a MAIL FROM subdomain, a DMARC record, and the DNS records, in Route 53 after the person
says yes, or printed for them to add. **Never add or change an MX record on the MAIL FROM domain.** SES
needs its own there.

## Amazon Connect

Ask whether the person has an Amazon Connect instance with email, and in which account and Region. Then check,
read only, and report:

- the call-centre address is one of the instance's email addresses, and a flow is associated with it;
- a queue sends from it (its outbound email address), so agents answer from it;
- SES in the instance's account and Region: agents' replies go through it. In the sandbox, they reach verified
  addresses only. Offer to verify the test addresses there, which sends verification emails, so ask first;
- the active receipt rule set in the instance's Region (`aws ses describe-active-receipt-rule-set`). Amazon
  Connect adds a rule to it. A rule with no recipients runs on every email too, and one that fails, such as an
  S3 action whose bucket is gone, sends the customer a bounce although Connect got the email. Show the person any
  such rule and let them decide. Don't change it yourself;
- the agents' security profiles: to see the note, agents need **Agent Applications - Custom views**. Ask the
  person to check it in the Amazon Connect admin website. Each contact's step-by-step guide runs as a chat
  contact, so it counts against the instance's quota of concurrent active chats too.

## The settings

[scripts/configure.py](scripts/configure.py) holds the questions. Each one says what the setting is for, with an
example and the rules, and the script checks each answer with the rules the deploy applies.

1. `python scripts/configure.py --questions` prints them as JSON, with any value already in
   `deployment/cdk.context.json` as `current`.
2. Ask the person, in one set, every question whose `required` is true, and the others whose `askWhen` applies,
   each with its `why` and `example`. Skip the `advanced` ones unless the person asks. `connectFlowId` comes
   later, from `scripts/setup_connect.py` ("Then deploy", step 6). For `customerAliases`,
   offer the example with the person's own address. Explain more where the person needs it:
   - `callCentreAddress`: the README's [Handing an email to a person](README.md#handing-an-email-to-a-person),
     including why a handover email to an Amazon Connect address doesn't work;
   - `alertAddress`: the README's [The emails nobody answers](README.md#the-emails-nobody-answers), including that
     each email is in the archive, and that someone has to follow the link in the subscription email the deploy
     sends.
3. `python scripts/configure.py --no-input --dry-run --set key=value ...`, one `--set` for each answer, with
   `customerAliases` as JSON. It lists every problem with the answers, or the settings and its read-only checks of
   the account. Show the output, and go through each `to do` with the person.
4. Then the same without `--dry-run`. It writes the file, and prints the next commands with the person's values.

## Then deploy

Follow [Deploy](README.md#deploy) in order. Run each step's check and show its result before the next.

1. `npx cdk deploy` in `deployment/`. It shows the IAM changes first: summarize them for the person. Then ask
   them to follow the link in the subscription email sent to `alertAddress`, and check that the subscription
   isn't `PendingConfirmation` any more:
   `aws sns list-subscriptions-by-topic --topic-arn <AlertTopicArn> --query 'Subscriptions[].SubscriptionArn'`.
2. Test without email before connecting SES: `python source/test/test_complaints.py --stack <stackName>`
   runs the test emails that need no person against the deployed runtime, and sends no email. Show the
   summary line. `--with-handover` emails the call centre, so ask first. The runtime creates its log group the
   first time it runs, and `scripts/setup_ses.py` stops without it: its three metric filters count lines in that
   log.
3. Ask which roles, besides the Reply action's, may invoke the runtime: those that will run the test scripts
   and the console against it. Explain that the runtime's resource-based policy denies every other role, and
   that the default is the role running the script. For each other role, get its exact ARN, with its path, from
   `aws iam get-role --role-name <name> --query Role.Arn`, and pass it with `--admin-role-arn`, once per role.
   Then `python scripts/setup_ses.py --dry-run`, with `--hosted-zone-id <zone>` if the receiving subdomain's
   zone is in this account. It checks the stack, the identity, the MAIL FROM domain, the names it would
   create and the subdomain's DNS, and prints the rules, the runtime's policy, the alarms and the metric filters.
   Show its output.
4. Ask before the real run: it creates an ingress point, which has a monthly fee, and, with
   `--hosted-zone-id`, an MX record. Then run it without `--dry-run`.
5. If the run stops partway, `python scripts/setup_ses.py --teardown` removes exactly what it created.
   Tell the person before you run it.
6. With an Amazon Connect instance: `python scripts/setup_connect.py --connect-profile <profile> --dry-run`, with
   the instance account's profile, then without `--dry-run` after the person says yes. It creates two flows in
   the instance, the step-by-step guide that shows agents the note and the flow that opens it, and, for an
   instance in another account, one IAM role there. Show the notes its preflight prints. Then set the flow ID it
   prints with `python scripts/configure.py --no-input --set connectFlowId=<id>`, and, after the person says yes,
   run `npx cdk deploy` again. Until then, contacts start without the guide, and agents see no note.
7. The person's own test by email: hand them
   [source/test/email-test-plan.html](source/test/email-test-plan.html). It sends email from their mail
   client, not from you. To run it again, `python scripts/reset_tests.py --dry-run` lists what the last run left:
   the test address's credits, daily handover and answer counts, and stored emails. Show the person, and run it
   with `--yes` only after they say yes: it deletes them.

## When it's done

Tell the person:
- what was created: the stack (the runtime, two tables, the archive, the alert topic and its key), the email
  parts (the configuration set and its event destination, the rule set and its two roles, the runtime's
  resource-based policy, the five alarms, the three metric filters on the runtime's log group, the traffic policy, the
  ingress point, the MX record) and, for Amazon
  Connect, the two flows in the instance and, in another account, the role there;
- what costs money while it exists: the tables, the archive, the ingress point, the key, the alarms and the
  agent's image in Amazon ECR; and per email: Mail Manager's processing of the email, the answer SES sends, the
  runtime's session, and the model calls, from two to seven;
- where the settings are: `deployment/cdk.context.json` and `deployment/.setup-state.json`;
- how to remove everything, from the README's [Clean up](README.md#clean-up): `setup_ses.py --teardown`,
  `setup_connect.py --teardown` if it ran, then `npx cdk destroy`.

Mention the README's [Status](README.md#status), so nothing there comes as a surprise.
