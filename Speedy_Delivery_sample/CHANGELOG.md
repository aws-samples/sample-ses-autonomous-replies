# Changelog

All notable changes to the Speedy Delivery sample are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/), and this sample adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

_No changes yet._

## [1.0.0] - 2026-12-15

Initial public release of AnyCompany Speedy Delivery, a fictional courier whose support address is answered in
the customer's thread by an AI agent on Amazon Bedrock AgentCore Runtime, through Amazon SES Autonomous Replies.
It adapts the
[Guidance for Agentic Complaint Management System on AWS](https://github.com/aws-solutions-library-samples/guidance-for-agentic-complaint-management-on-aws):
the README's [Where this came from](README.md#where-this-came-from) says what changed.

### Added

- An AWS CDK stack in `deployment/`: the AgentCore runtime, built with AWS CodeBuild into an Amazon ECR image, the
  messages and credits tables in Amazon DynamoDB, a Mail Manager archive, and an alert topic encrypted with its
  own AWS KMS key.
- The engine in `source/agent-code/`. Before any model call, code returns `NO_REPLY` for mail no person wrote,
  answers only one From address whose domain passed DMARC, and sends an email whose Reply-To names another
  address to a person. A fixed pipeline of model steps classifies and answers each email, and code, not the
  model, calls the order tools with the sender's address.
- Four flows: order status from fictional order data; a credit for a missing, wrong or damaged item, at most $10
  and one per order; an email that needs a person, which becomes an Amazon Connect email contact from the
  customer, or a handover email to a call-centre mailbox, with an acknowledgement to the customer; and a later
  reply, which becomes a contact linked to the first.
- Daily limits in `source/agent-code/limits.py`: the AI works on at most 20 emails from one sender and 1,000
  across the account, and a sender gets at most five handovers to a person.
- An AI notice that code adds to the end of every answer.
- `scripts/configure.py`, which asks for each setting, checks the answers and the account, and writes
  `deployment/cdk.context.json`.
- `scripts/setup_ses.py`, which creates the email parts after a read-only preflight: the configuration set with
  message threading and an event destination for bounces and complaints, the Mail Manager rule set with its Reply
  action, the runtime's resource-based policy, the traffic policy, the ingress point and its MX record, and the
  CloudWatch alarms. `--teardown` removes them.
- `scripts/setup_connect.py`, which creates the two Amazon Connect flows that show agents the note and the
  conversation so far, and, for an instance in another account, the role the runtime assumes. `--teardown`
  removes them.
- A local console with a Demo tab, `source/test/test_complaints.py` and its test emails, a by-email test plan,
  `scripts/reset_tests.py`, and offline unit and stack tests, the stack tests with cdk-nag.
- Architecture and flow diagrams in `docs/diagrams/`, each with its draw.io source.
