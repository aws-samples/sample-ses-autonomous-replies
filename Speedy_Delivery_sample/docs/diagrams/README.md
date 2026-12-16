# Speedy Delivery sample diagrams

Eight draw.io diagrams of the sample. Each `.drawio` file is the editable source, and the `.png` beside it is
its export, which this file, the README, and the console show. Every name in them, such as `help.example.com`
or `support-rules`, is an example.

Each badge names a flow, a step and, where a step has parts, a sub-step: A4a is the first part of step 4 of
flow A. The flows are the README's: A, an order-status email; B, a missing or damaged item and its credit; C,
handing an email to a person; and D, a late reply after that. F is a follow-up reply in the same thread, P the
steps inside the runtime, R the jobs the original guidance did differently, and S the deployment steps. The
overview numbers its steps on its own, in fewer steps; the flow diagrams number every step.

| Diagram | What it shows |
|---|---|
| [mail-flow-overview](#how-email-flows) | How email flows: an order-status email and its reply, a credit, a handover to a person and a late reply |
| [before-and-after](#where-this-came-from) | The original guidance's parts beside this sample's |
| [pipeline](#inside-the-runtime) | The checks, the order lookup, the stages, and the credit inside the runtime |
| [new-email](#a-new-email) | Flow A, step by step |
| [bounded-action](#a-missing-item-credited) | Flow B, step by step |
| [follow-up](#a-reply) | A follow-up reply, step by step |
| [handover](#handing-an-email-to-a-person) | Flows C and D, step by step |
| [deployment](#what-deployment-creates) | What deployment creates, in order |

## How email flows

![How email flows: a customer writes to the support address at the receiving subdomain; a Mail Manager ingress point passes the email to the rule set, whose Reply action asks the AI agent on AgentCore Runtime, which looks the order up; SES sends the answer with a reply address; the customer's reply comes back through SES to the same rule set; a missing item gets a credit within limits; an email the AI shouldn't answer becomes an Amazon Connect email contact from the customer, and an agent's reply reaches the customer](mail-flow-overview.png)

Source: [mail-flow-overview.drawio](mail-flow-overview.drawio). Export: [PNG](mail-flow-overview.png).

- **A1.** The customer writes to help@ at the receiving subdomain.
- **A2.** A Mail Manager ingress point receives the email and passes it to the rule set.
- **A3.** The rule set's Reply action asks the AI agent, which looks the order up and answers, or hands the email
  to a person in the call centre.
- **A4.** The Reply action sends the answer through SES.
- **A5.** SES delivers it with a reply address for the conversation.
- **A6.** "Still not here." The customer replies from their own email app.
- **A7.** SES finds the conversation from the reply address and passes the reply to the same rule set.
- **A8.** The AI agent answers with the conversation so far, in the same thread.
- **B1.** For a missing or damaged item, code checks the order and gives a credit within its limits, and the
  answer, sent as in A4 and A5, reports it.
- **C1.** For an email the AI shouldn't answer, the AI agent starts an Amazon Connect email contact from the
  customer, with a summary for the agent, and the customer gets an acknowledgement.
- **C2.** An agent in Amazon Connect replies, and the reply reaches the customer. The customer's answer comes back
  to Connect.
- **D1.** A reply to an earlier AI answer reaches the AI agent as in A6 to A8. It becomes a contact linked to the
  first, and the AI sends the customer nothing.

## Where this came from

![Where this came from: on the left, the original guidance receives email with an SES receipt rule set and an S3 bucket, invokes the runtime from a Lambda function, returns results through an SQS queue to a second Lambda function that sends a new email and forwards a summary to a call-center mailbox; on the right, a Mail Manager ingress point and rule set pass the email to the runtime, SES sends the answer in the customer's thread, and the runtime starts an Amazon Connect email contact for what the AI shouldn't answer](before-and-after.png)

Source: [before-and-after.drawio](before-and-after.drawio). Export: [PNG](before-and-after.png). Each R badge
appears on both sides: one job, and the part that does it before and after.

- **R1.** Receiving the email: an SES receipt rule set and an S3 bucket, then a Mail Manager ingress point and
  rule set.
- **R2.** Invoking the agents: a Lambda function that doesn't wait, then the Reply action, which waits for the
  answer.
- **R3.** Sending the answer: an SQS queue and a Lambda function, then SES, from the Reply action.
- **R4.** The customer's thread: none, each answer a new email, then message threading.
- **R5.** Escalation: a summary forwarded to a mailbox by a Lambda function, then an Amazon Connect email
  contact that the runtime starts itself.

## Inside the runtime

![Inside the runtime: inbound.py's checks and orders.py's order lookup in code; stage 1, the main category; stage 2, the subcategory and the summary; escalation.py's rules; stage 3, PII redaction and the text check, with the answer for an order-status email or the remedy step for a missing or damaged item; then code calls issue_credit, and stage 4 writes the answer with the sentence issue_credit wrote; a reason from escalation.py, or a denied credit, sends the email to a person; no order found gets one question](pipeline.png)

Source: [pipeline.drawio](pipeline.drawio). Export: [PNG](pipeline.png).

- **P1.** inbound.py's checks pass, and code finds the order (orders.py).
- **P2.** Stage 1, the main category. One not on the list makes the email out of scope.
- **P3.** Stage 2, at the same time: the subcategory and its confidence, and the summary for the call centre.
- **P4.** escalation.py decides from the classification. Stage 3 runs PII redaction and the text check, with the
  answer for an order-status email or the remedy step for a missing or damaged item.
- **P5.** An order-status answer goes back to the Reply action as REPLY, with the AI notice added in code.
- **P6.** For a missing or damaged item, code calls issue_credit with the items the remedy step named, only after
  the text check has passed.
- **P7.** A granted credit: stage 4 writes the answer, with the sentence issue_credit wrote, and it goes back as
  REPLY.
- **P8.** A reason from escalation.py: an Amazon Connect email contact for a person, and the customer gets an
  acknowledgement.
- **P9.** A credit denied for a reason that needs a person: the same.
- **P10.** No order found: one question in words code wrote, listing the sender's recent orders. Asked again,
  the email goes to a person.

## A new email

![A new email: the customer writes to the receiving subdomain, whose MX record points at the Mail Manager ingress point; the traffic policy accepts only that subdomain; the rule set's Reply action sends the email to the AgentCore runtime, which runs its checks, finds the order, calls the models in Amazon Bedrock and writes to DynamoDB; the answer goes back through SES with a reply address; the Archive action keeps the email; an email the AI shouldn't answer becomes an Amazon Connect email contact; an email over 4 MB skips the Reply action, and its headers go to the team through an Amazon SNS topic](new-email.png)

Source: [new-email.drawio](new-email.drawio). Export: [PNG](new-email.png).

- **A1.** The customer writes to help@help.example.com.
- **A2.** The receiving subdomain's MX record points at the ingress point.
- **A3.** The traffic policy accepts the receiving subdomain's addresses and denies the rest.
- **A4.** The rule set support-rules runs its rules in order.
  - **A4a.** answer-the-email: its Reply action sends the SES event to the runtime, which runs its checks. The
    rule runs for an email of 4 MB or less.
  - **A4b.** The pipeline calls the models, the small one or the large one for each step.
  - **A4c.** The runtime reads and writes the messages table.
  - **A4d.** The runtime logs message IDs and decisions, never the email's text.
  - **A4e.** The Reply action sends the answer through SES, with a quote of the customer's email below the AI
    notice.
  - **A4f.** It arrives with a reply address for the conversation.
- **A5.** archive-every-email keeps the email in the archive.
- **A6.** For an email the AI shouldn't answer, the runtime starts an Amazon Connect email contact instead, and
  the customer gets an acknowledgement: see flow C.
- **A7.** For an email over 4 MB, large-email-to-the-team publishes its headers to the alert topic, which emails
  the team, and the Reply action doesn't run: it would fail on an email that size. The alert topic also gets the
  alarms for a sender SES didn't authenticate, for a Reply action that failed, and for a handover to a person that
  failed.

## A missing item, credited

![A missing item, credited: the customer writes that the oat milk wasn't in the bag; the Reply action passes the email to the runtime; code finds the sender's delivered order; stage 3 runs the text check and the remedy step, which names the item; code calls issue_credit, which checks every rule and writes the credit to the credits table with a conditional write; stage 4 writes the answer with the sentence issue_credit wrote, and it reaches the customer in the same thread; a credit denied for a reason that needs a person goes to a person in Amazon Connect](bounded-action.png)

Source: [bounded-action.drawio](bounded-action.drawio). Export: [PNG](bounded-action.png).

- **B1.** The customer writes, with the order number, or the engine finds their only recent order.
- **B2.** The Reply action passes the email to the runtime. Its checks pass, and code finds order SD-104514, the
  sender's, delivered.
- **B3.** Stages 1 and 2 classify it as Missing or Wrong Item, Missing item. Stage 3 runs the text check and the
  remedy step at the same time.
- **B4.** The text check flags nothing, so code calls issue_credit with the item the remedy step named.
- **B5.** issue_credit checks every rule, and writes the credit to the credits table only if the order has none.
- **B6.** Stage 4 writes the answer, given the sentence "We have added a credit of $3.49 to your account for Oat
  milk, 1 litre from order SD-104514."
- **B7.** The answer goes back to the Reply action, which sends it through SES.
- **B8.** The customer gets it in the same thread: the answer, the AI notice, then a quote of their email.
- **B9.** A credit denied for a reason that needs a person (credited before, an item not on the order, over the
  limit, or no item named) goes to a person in Amazon Connect instead: see flow C.

## A reply

![A reply: the customer replies "Still not here" to the reply address on the MAIL FROM domain; SES's own MX record there receives it and passes it to the same rule set; the runtime finds the conversation from the reply's headers, reads it from DynamoDB with its order, runs the text check and the answer with the order's latest status, and the answer goes back in the same thread; a reply in a conversation a person has becomes an Amazon Connect contact linked to the first](follow-up.png)

Source: [follow-up.drawio](follow-up.drawio). Export: [PNG](follow-up.png).

- **F1.** "Still not here." The customer replies to an answer, at support-&lt;token&gt;@ the MAIL FROM domain.
- **F2.** SES's own MX record there receives it. SES finds the conversation by the token and passes the reply to
  the rule set.
- **F3.** The rule set support-rules runs its rules in order.
  - **F3a.** answer-the-email: its Reply action sends the SES event to the runtime.
  - **F3b.** The runtime reads the conversation so far, and looks up its order again.
  - **F3c.** The text check and the answer, with the order's latest status.
  - **F3d.** The Reply action sends the answer through SES.
  - **F3e.** It arrives in the customer's thread, with a new reply address.
- **F4.** archive-every-email keeps the reply in the archive.
- **F5.** When a person already has the conversation, the runtime starts a contact linked to the conversation's
  earlier one, and sends the customer nothing: see flow D.

## Handing an email to a person

![Handing an email to a person: escalation.py sends an allergen email to a person; the runtime assumes a role in the Amazon Connect account, stores the email as escalated, and returns an acknowledgement that begins with where to get help now; it starts an Amazon Connect email contact from the customer, with a note for the agent and the conversation so far in its attributes; the handover flow opens a step-by-step guide that shows them, the address's flow routes the contact to a queue, an agent replies, and the reply reaches the customer, whose answer goes back to Connect; a late reply to the AI starts a contact linked to the first and gets NO_REPLY](handover.png)

Source: [handover.drawio](handover.drawio). Export: [PNG](handover.png).

- **C1.** The Reply action passes an email or a reply, and escalation.py decides that a person should have it.
- **C2.** When the Amazon Connect instance is in another account, the runtime assumes a role there that may only
  start email contacts.
- **C3.** It stores the email, marked as escalated, with its reasons and the contact's ID.
- **C4.** It returns the acknowledgement, which the Reply action sends to the customer in the thread. For an
  allergen, it begins with where to get help now.
- **C5.** It starts the email contact with StartEmailContact. The contact is from the customer, and its email is
  the customer's subject, their own text, and their email's Message-ID, so an agent's Reply joins the customer's
  thread. The reasons, the category, the order, any credit decision, the redacted summary, the conversation so far
  and what the customer was sent are its attributes, which the customer never sees. The SES message ID is its
  client token, so a repeated delivery starts no second contact.
- **C6.** The contact starts in the handover flow, `connectFlowId`, which opens the step-by-step guide that shows
  the agent the attributes. Then the flow associated with the email address routes the contact to a queue, and an
  agent accepts it. Without `connectFlowId`, the contact starts in the address's flow, and the agent sees no note.
- **C7.** The agent replies, and the reply reaches the customer from the queue's outbound address.
- **C8.** The customer's answer to the agent goes to Connect, not to the AI.
- **D1.** A reply to an earlier AI answer, or to the acknowledgement, reaches the engine as a follow-up.
- **D2.** The runtime starts a contact linked to the conversation's earlier one, with RelatedContactId, and
  returns NO_REPLY.

The engine never answers mail from the call-centre address or the support address, so the engine and the call
centre can't answer each other. Use the call-centre address as the queue's outbound address. Without
`connectInstanceArn`, the runtime sends a handover email to the call-centre address instead, with the customer as
Reply-To: see the README's [Handing an email to a person](../../README.md#handing-an-email-to-a-person).

## What deployment creates

![What deployment creates: on the operator's computer, scripts/configure.py asks for each setting, checks the answers and the account, and writes deployment/cdk.context.json, and npx cdk deploy creates the CloudFormation stack with ECR, CodeBuild, the AgentCore runtime, the messages and credits tables, the archive and the alert topic; scripts/setup_ses.py creates the threading configuration set with its bounce and complaint event destination, the rule set and its two roles, the runtime's resource-based policy, five CloudWatch alarms and three metric filters on the runtime's log, the traffic policy and ingress point, and the Route 53 MX record; for an Amazon Connect instance, scripts/setup_connect.py creates two flows there, the step-by-step guide that shows agents the note and the flow that opens it, and, for an instance in another account, the role there that the runtime assumes to start email contacts](deployment.png)

Source: [deployment.drawio](deployment.drawio). Export: [PNG](deployment.png).

- **S1.** scripts/configure.py asks for each setting, with what it's for and an example, and checks each answer
  with the rules the deploy applies. It checks the account, read only, and writes deployment/cdk.context.json,
  which git ignores. You answer its questions, or an AI coding assistant, following AGENTS.md, asks you and passes
  your answers on.
- **S2.** npx cdk deploy creates the stack.
  - **S2a.** CodeBuild builds the agent's image into ECR.
  - **S2b.** The runtime starts from it.
- **S3.** scripts/setup_ses.py reads the stack's outputs.
- **S4.** It creates the configuration set support-threading, and checks that threading is on. Then it adds the
  event destination bounces-and-complaints, which publishes the answers' bounces and complaints to the alert topic.
- **S5.** It creates the rule set support-rules with its three rules, and two roles: the Reply action's, and the
  large-email rule's, which may publish to the stack's alert topic. It puts a resource-based policy on the runtime,
  so that only the Reply action's role and your administrators may invoke it. Then it creates three metric filters on
  the runtime's log group, which count the handovers that failed, the emails it couldn't handle and the days the
  account's answer limit was reached, and five CloudWatch alarms that publish to that topic.
- **S6.** It creates the traffic policy and the ingress point.
- **S7.** It adds the MX record on the receiving subdomain, with Route 53 CREATE, so it never replaces a record.
- **S8.** For an Amazon Connect instance, scripts/setup_connect.py checks the instance, its email address, its flow
  and its queue. For an instance in another account, it reads the runtime's role from the stack.
- **S9.** For an instance in another account, it creates the role in the instance's account. Only the runtime's
  role may assume it, and it may only start email contacts on the instance. An instance in the stack's own account
  needs no role.
- **S10.** It creates two flows in the instance: SpeedyDelivery-handover-guide, the step-by-step guide that shows
  agents the note, and SpeedyDelivery-handover, which opens the guide and then passes the contact to the address's
  flow. It prints the handover flow's ID. Set `connectFlowId` to it, and deploy again.

## Changing a diagram

Open the diagram's `.drawio` file in draw.io, the desktop app or [app.diagrams.net](https://app.diagrams.net),
and change it there. Then export it over the `.png` beside it: choose File, Export as, PNG, with a zoom of 200%
and a border width of 10, as the current exports have.

When you add, remove, or renumber a step, change the diagram's section in this file too, so that every badge is
explained here. If the change alters what the diagram shows, update its alt text as well, in this file and in
the [README](../../README.md).
