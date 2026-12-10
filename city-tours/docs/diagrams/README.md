# City Tours diagrams

Two sets of draw.io diagrams, one for each engine the Reply action can call, and the newsletter
diagram, which is the same for both. Each `.drawio` file is the editable source, and the `.png`
beside it is its export.

Each badge names a flow, a step and, where a step has parts, a sub-step: B3a is the first part of
step 3 of flow B. The flows are A, the newsletter; B, a reply; C, a new email; D, a handover to a
person; E, the knowledge and the checks; and S, deploying and connecting. An architecture diagram
shows a flow's main steps, and the flow's own diagram all of them, under the same labels. Each
diagram has a panel of its steps, and each folder's README explains them in full.

| Set | What it shows |
|---|---|
| [agentcore_runtime/](agentcore_runtime/README.md) | The default. The Reply action calls the AgentCore runtime, which runs `agent/main.py` with its checks in code |
| [agentcore_harness/](agentcore_harness/README.md) | The option. The Reply action calls an AgentCore harness, whose tools run behind an AgentCore Gateway, with two lifecycle hooks that check the sender |

Each set has an overview of how email flows, for a first read; the architecture; a reply and a
handover (B and D); a new email through the ingress point (C); what deployment creates; and
loading the knowledge with its checks (E). The overview shows the flows A to D in a few steps
each, in one colour per flow, without resource names. The README's
[The harness option](../../README.md#the-harness-option) compares the two engines.

## A: sending the newsletter

![The newsletter: send_newsletter.py reads the readers and tours from DynamoDB, writes the issue's text for the agent, and sends one email per member or subscriber through SES with the threading configuration set; SES archives each copy; guests get none](newsletter-send.png)

Source: [newsletter-send.drawio](newsletter-send.drawio). Export: [PNG](newsletter-send.png).
Sending doesn't involve the engine, so it is the same for both sets.

- **A1.** `scripts/send_newsletter.py` sends the issue.
  - **A1a.** It reads the readers who get the newsletter: members and subscribers whose newsletter
    flag is set and who haven't opted out. It also reads the tours of the issue's city.
  - **A1b.** Before the first email, it writes the issue's own text to the issues table, once per
    version, so the agent can talk about it.
  - **A1c.** It sends one email per reader with SES `SendEmail`, through the configuration set
    `city-tours-threading`, with the images as inline attachments.
- **A2.** Each copy arrives with a Reply-To on the MAIL FROM domain, so a reply comes back to the
  agent: see B in either set.
  - **A2a.** The configuration set archives a copy of each email in the Mail Manager archive.
  - **A2b.** Each member gets the member version of the Member Perks callout, with a members-only
    booking to reply with.
  - **A2c.** Each subscriber gets the version that asks them to join.

Guests get no newsletter. The agent still answers them when they write.

## Changing a diagram

Open the `.drawio` file in draw.io, change it, and export it as PNG over the `.png` beside it. The
PNGs are exported at a scale of 2 with a border of 10 pixels. With the draw.io desktop app's command
line, from the diagram's folder (on macOS, the command is
`/Applications/draw.io.app/Contents/MacOS/draw.io`):

```bash
drawio -x -f png -s 2 -b 10 -o reply-flow.png reply-flow.drawio
```

When you renumber a diagram's steps, change its folder's README too.
