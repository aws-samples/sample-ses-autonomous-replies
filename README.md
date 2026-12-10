# Turn your newsletter into a conversation with Amazon SES Autonomous Replies and Amazon Bedrock AgentCore

A sample for [Amazon SES Autonomous Replies](https://docs.aws.amazon.com/ses/latest/dg/autonomous-replies.html): a newsletter that readers reply to, answered in the
same thread by an agent on Amazon Bedrock AgentCore Runtime. SES
[message threading](https://docs.aws.amazon.com/ses/latest/dg/message-threading.html) brings each reply to a
Mail Manager rule set, whose
[Reply action](https://docs.aws.amazon.com/ses/latest/dg/eb-rules-actions.html#eb-rules-actions-reply)
calls the agent. It deploys with the AWS Cloud
Development Kit (AWS CDK), a script that asks for the settings, and a setup script. You can run its
tests before you connect it to real mail.

> Important: This is sample code for demonstration purposes, not for production use. Deploy it
> into a sandbox or development account that you own, test it with email addresses you own, and
> don't use it with real customer data. An AI model writes the replies, and they're sent without
> anyone reviewing them. When you're done, remove everything with the steps in
> [Clean up](city-tours/README.md#clean-up). See the [LICENSE](LICENSE) (MIT-0), the
> [deployment checklist](city-tours/README.md#deploy-step-by-step), the security trade-offs in
> [Things to know before you rely on it](city-tours/README.md#things-to-know-before-you-rely-on-it),
> and [Cost](city-tours/README.md#cost).

## The sample

[city-tours](city-tours) is the newsletter of AnyCompany City Tours, a fictional tour company, with
a club of members, subscribers, and guests. The agent is the Reply action's engine. It checks who
is writing, answers from the tour catalog and its knowledge files, books and cancels tours in
Amazon DynamoDB, and sends a newsletter issue a reader asks for. An Amazon Bedrock guardrail checks
each email before the model reads it, and each answer before it is sent. When a reader needs a
person, or asks something no source answers, the agent emails the concierge or the team. The same
agent can also run as an Amazon Bedrock AgentCore harness.

The folder includes:
- a script that asks for each setting, says what it is for, and gives an example, and the same
  questions in [AGENTS.md](city-tours/AGENTS.md) for AI coding assistants;
- an SES setup script;
- a newsletter sender, and a console that sends the newsletter from your browser;
- architecture and flow diagrams for both engines;
- an email test plan, and offline tests.

The CDK app is in TypeScript, and the scripts are in Python.

## Security

If you find a potential security issue in this project, notify AWS/Amazon Security through the
[vulnerability reporting page](https://aws.amazon.com/security/vulnerability-reporting/) and do not
open a public issue. See [CONTRIBUTING.md](CONTRIBUTING.md#security-issue-notifications).

## Contributing and license

See [CONTRIBUTING.md](CONTRIBUTING.md) and the [Code of Conduct](CODE_OF_CONDUCT.md). This
repository is licensed under the MIT-0 License. See the [LICENSE](LICENSE) file.
