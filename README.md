# Amazon SES Autonomous Replies samples

This repository is the home for samples of
[Amazon SES Autonomous Replies](https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies.html), which
answers an email in the sender's thread with a reply engine that you build and run. SES
[message threading](https://docs.aws.amazon.com/ses/latest/dg/message-threading.html) brings each reply to an
email you sent to a Mail Manager rule set, and so can an ingress point for new email. The rule set's
[Reply action](https://docs.aws.amazon.com/ses/latest/dg/eb-rules-actions.html#eb-rules-actions-reply)
calls the engine and sends its answer.

> Important: These are samples for demonstration purposes, not for production use. Deploy them
> into a sandbox or development account that you own, test them with email addresses you own, and
> don't use them with real customer data. An AI model writes the answers, and they're sent without
> anyone reviewing them. Each sample's README says what it deploys, what it costs, its security
> trade-offs, and how to remove everything. See the [LICENSE](LICENSE) (MIT-0).

## Samples

| Sample | Tags | Description |
|---|---|---|
| [City Tours newsletter](City_Tours_Newsletter_sample) | `newsletter` `agentcore-runtime` `agentcore-harness` `bedrock-guardrails` `dynamodb` `cdk-typescript` | The newsletter of AnyCompany City Tours, a fictional tour company. An agent answers readers' replies from the tour catalog and its knowledge files, books and cancels tours, and sends an issue a reader asks for. An Amazon Bedrock guardrail checks each email and each answer. The agent can also run as an AgentCore harness. |
| [Speedy Delivery support](Speedy_Delivery_sample) | `support` `mail-manager-ingress` `agentcore-runtime` `amazon-connect` `dynamodb` `cdk-python` | The support address of AnyCompany Speedy Delivery, a fictional courier. An agent looks up the order and answers in the customer's thread, and code gives a credit for a missing, wrong or damaged item, within a limit. An email the AI shouldn't answer becomes an Amazon Connect email contact. |

Each folder holds one sample, with its own README, deployment steps, tests and `CHANGELOG.md`, and an
`AGENTS.md` for AI coding assistants. Each sample has its own version. Run a sample's commands from its folder.

## Blog posts

- [Introducing Amazon SES Autonomous Replies: Bring AI agents into your email conversations](https://aws.amazon.com/blogs/messaging-and-targeting/introducing-amazon-ses-autonomous-replies-bring-ai-agents-into-your-email-conversations/)
- [Turn your newsletter into a conversation with Amazon SES and Amazon Bedrock AgentCore](https://aws.amazon.com/blogs/messaging-and-targeting/turn-your-newsletter-into-a-conversation-with-amazon-ses-and-amazon-bedrock-agentcore/),
  which walks through the [City Tours sample](City_Tours_Newsletter_sample)
- [Answer customer email with Amazon SES and Amazon Bedrock AgentCore](https://aws.amazon.com/blogs/messaging-and-targeting/answer-customer-email-with-amazon-ses-and-amazon-bedrock-agentcore/),
  which walks through the [Speedy Delivery sample](Speedy_Delivery_sample)

## Amazon SES documentation

- [Answering email automatically with Autonomous Replies](https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies.html)
- [How Autonomous Replies works](https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies-how-it-works.html)
- [Before you begin: prerequisites and considerations](https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies-prerequisites.html)
- [The reply engine contract](https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies-reply-engine.html)
- [Using message threading for automatic replies](https://docs.aws.amazon.com/ses/latest/dg/message-threading.html)
- [The Reply action](https://docs.aws.amazon.com/ses/latest/dg/eb-rules-actions.html#eb-rules-actions-reply),
  in Mail Manager's rule actions

## Security

If you find a potential security issue in this project, notify AWS/Amazon Security through the
[vulnerability reporting page](https://aws.amazon.com/security/vulnerability-reporting/) and do not
open a public issue. See [CONTRIBUTING.md](CONTRIBUTING.md#security-issue-notifications).

## Contributing and license

See [CONTRIBUTING.md](CONTRIBUTING.md) and the [Code of Conduct](CODE_OF_CONDUCT.md). This
repository is licensed under the MIT-0 License. See the [LICENSE](LICENSE) file.
