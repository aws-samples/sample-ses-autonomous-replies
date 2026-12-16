// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0

// The Speedy Delivery console page. Everything it shows is set with textContent, never as HTML, because
// email text, model output, addresses and AWS responses all come from outside this page.
"use strict";

const byId = (id) => document.getElementById(id);
let state = null;
// The conversation the next email belongs to: {id, engine, customer, turns, firstSubject}.
let conversation = null;
// The test run the Tests tab is showing: {id, offset}.
let job = null;
let setupLoaded = false;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function table(headers, rows) {
  const result = element("table");
  if (headers) {
    const head = result.createTHead().insertRow();
    headers.forEach((title) => head.appendChild(element("th", title)));
  }
  const body = result.createTBody();
  rows.forEach((cells) => {
    const row = body.insertRow();
    cells.forEach((cell) => {
      const td = row.insertCell();
      if (cell instanceof Node) td.appendChild(cell); else td.textContent = cell;
    });
  });
  return result;
}

function badge(text, kind) {
  return element("span", text, `badge${kind ? ` ${kind}` : ""}`);
}

function details(summary, open, ...children) {
  const node = element("details");
  node.open = Boolean(open);
  node.appendChild(element("summary", summary));
  node.append(...children);
  return node;
}

function show(container, ...nodes) {
  container.replaceChildren(...nodes);
}

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}

// -- Tabs -------------------------------------------------------------------------------------------

function selectTab(name) {
  document.querySelectorAll('[role="tab"]').forEach((tab) => {
    const selected = tab.id === `tab-${name}`;
    tab.setAttribute("aria-selected", String(selected));
    byId(tab.getAttribute("aria-controls")).hidden = !selected;
  });
  if (name === "setup" && !setupLoaded) loadSetup();
}

// -- Start-up ---------------------------------------------------------------------------------------

async function loadState() {
  state = await api("/api/state");
  const {local, deployed} = state.engines;
  byId("localInfo").textContent = local.ready ? `Models: ${local.models.small} and ${local.models.large}, from ${local.source}.` : "";
  byId("localProblem").textContent = local.ready ? "" : local.problem;
  byId("deployedInfo").textContent = deployed.ready ? `Runtime ${deployed.runtime}, table ${deployed.table}.` : "";
  byId("deployedProblem").textContent = deployed.ready ? "" : deployed.problem;
  const choices = [...document.querySelectorAll('input[name="engine"]')];
  choices.forEach((input) => { input.disabled = !state.engines[input.value].ready; });
  if (choices.find((input) => input.checked)?.disabled) {
    const ready = choices.find((input) => !input.disabled);
    if (ready) ready.checked = true;
  }
  byId("callCentre").textContent = state.callCentre || "(not set)";
  state.cases.forEach((item) => {
    const option = element("option", `${item.flow ? `${item.flow}, ` : ""}${item.name}: ${ROUTES[item.route] || item.route}`);
    option.value = item.name;
    byId("case").appendChild(option);
  });
  renderTests();
  renderDiagrams();
  renderDemo();
  updateControls();
}

// -- The conversation -------------------------------------------------------------------------------

function engineChosen() {
  return document.querySelector('input[name="engine"]:checked')?.value || "";
}

function updateControls() {
  const engine = engineChosen();
  byId("consent").hidden = engine !== "deployed";
  const same = Boolean(conversation && conversation.engine === engine);
  const started = same && conversation.turns > 0;
  byId("asReply").disabled = !started;
  if (!started) byId("asReply").checked = false;
  byId("redeliver").disabled = !started;
  byId("send").disabled = !engine;
  if (!conversation) {
    byId("conversationInfo").textContent = "No conversation yet: the first email starts one.";
  } else if (same) {
    byId("conversationInfo").textContent = `With ${conversation.customer} on the ${engine} engine: ${conversation.turns} emails.`;
  } else {
    byId("conversationInfo").textContent = `The next email starts a new conversation on the ${engine} engine.`;
  }
}

const ROUTES = {automatic: "the AI answers", person: "goes to a person", ask: "asks which order", none: "gets no reply"};
// The reply the chosen test email suggests next, once its first email is answered.
let suggestedReply = "";

function chooseCase() {
  const item = state.cases.find((c) => c.name === byId("case").value);
  if (!item) {
    byId("caseExpected").textContent = "";
    return;
  }
  byId("subject").value = item.subject;
  byId("text").value = item.text;
  byId("asReply").checked = false;
  byId("automated").checked = item.automated;
  // The orders belong to the case's customer, so the case starts its own conversation.
  if (item.sender) {
    byId("customer").value = item.sender;
    if (conversation && conversation.customer !== item.sender) conversation = null;
  }
  suggestedReply = item.then || "";
  const parts = [item.category ? [item.category, item.subcategory].filter(Boolean).join(" / ") : "",
    ROUTES[item.route] || item.route, item.credit ? `credit ${item.credit}` : ""].filter(Boolean);
  byId("caseExpected").textContent = `From ${item.sender}. Expected: ${parts.join(", ")}.` +
    (item.then ? ` Then reply: "${item.then}"` : "");
  updateControls();
}

function runScenario(name) {
  byId("case").value = name;
  chooseCase();
  conversation = null;
  send(false);
}

async function newConversation() {
  const engine = engineChosen();
  const created = await api("/api/conversation/new", {engine, customer: byId("customer").value.trim()});
  byId("customer").value = created.customer;
  conversation = {...created, turns: 0, firstSubject: ""};
  show(byId("transcript"), element("p", `A new conversation with ${created.customer} on the ${engine} engine.`, "muted"));
  updateControls();
}

function replySubject(subject) {
  return /^re:/i.test(subject) ? subject : `Re: ${subject}`;
}

let waiting = null;

function setBusy(busy, engine) {
  ["send", "redeliver", "newConversation", "cleanup"].forEach((id) => { byId(id).disabled = busy; });
  clearInterval(waiting);
  const status = byId("sending");
  status.className = "muted";
  if (!busy) {
    status.textContent = "";
    return;
  }
  const started = Date.now();
  const name = engine === "local" ? "the local engine" : "the deployed runtime";
  status.textContent = `Waiting for ${name}...`;
  waiting = setInterval(() => {
    status.textContent = `Waiting for ${name}: ${Math.round((Date.now() - started) / 1000)} s`;
  }, 1000);
}

async function send(redeliver) {
  const engine = engineChosen();
  if (engine === "deployed" && !byId("allowHandover").checked) {
    byId("sending").className = "error";
    byId("sending").textContent = "Tick \"Allow handover emails\" to send to the deployed runtime.";
    return;
  }
  setBusy(true, engine);
  let failure = "";
  try {
    const customer = byId("customer").value.trim().toLowerCase();
    if (!redeliver && (!conversation || conversation.engine !== engine || (customer && customer !== conversation.customer))) {
      await newConversation();
    }
    const body = {id: conversation.id, allowHandover: byId("allowHandover").checked};
    const result = redeliver
      ? await api("/api/conversation/redeliver", body)
      : await api("/api/conversation/send", {
        ...body, subject: byId("subject").value, text: byId("text").value, dmarc: byId("dmarc").value,
        automated: byId("automated").checked, reply: byId("asReply").checked, case: byId("case").value || null,
      });
    renderTurn(result);
    if (!redeliver) {
      conversation.turns += 1;
      if (!conversation.firstSubject) conversation.firstSubject = result.subject || "";
      // The next email is a reply in the thread, unless you change it.
      byId("subject").value = replySubject(conversation.firstSubject);
      byId("text").value = suggestedReply;
      suggestedReply = "";
      byId("case").value = "";
      byId("caseExpected").textContent = "";
      byId("automated").checked = false;
      byId("dmarc").value = "PASS";
      updateControls();
      byId("asReply").checked = true;
    }
  } catch (error) {
    failure = error.message;
  } finally {
    setBusy(false);
    updateControls();
    if (failure) {
      byId("sending").className = "error";
      byId("sending").textContent = failure;
    }
  }
}

function value(cell) {
  return typeof cell === "object" && cell !== null ? JSON.stringify(cell) : String(cell);
}

function timeline(trace, total) {
  const end = Math.max(total || 0, ...trace.map((call) => call.start + call.seconds), 0.1);
  const box = element("div", undefined, "timeline");
  trace.forEach((call) => {
    const lane = element("div", undefined, "lane");
    lane.appendChild(element("span", `${call.step} (${call.size})`, "lane-name"));
    const track = element("div", undefined, "track");
    const bar = element("div", undefined, `bar ${call.size}${call.error ? " failed" : ""}`);
    bar.style.marginLeft = `${(call.start / end) * 100}%`;
    bar.style.width = `${Math.max((call.seconds / end) * 100, 0.5)}%`;
    bar.title = `${call.start.toFixed(2)} s to ${(call.start + call.seconds).toFixed(2)} s`;
    track.appendChild(bar);
    lane.append(track, element("span", `${call.seconds.toFixed(1)} s`, "lane-time"));
    box.appendChild(lane);
  });
  return box;
}

function renderTurn(r) {
  const transcript = byId("transcript");
  if (transcript.querySelector(":scope > p.muted")) transcript.replaceChildren();
  const turn = element("article", undefined, "turn");

  const email = element("div", undefined, "email customer");
  const head = element("div", undefined, "email-head");
  head.appendChild(element("strong", r.redelivered ? "The same email, delivered again" : `From ${r.customer}`));
  if (!r.redelivered) head.appendChild(element("span", `Subject: ${r.subject || "(no subject)"}`, "muted"));
  const flags = element("div", undefined, "badges");
  if (r.references && r.references.length) flags.appendChild(badge("a reply in the thread"));
  if (r.dmarc && r.dmarc !== "PASS") flags.appendChild(badge(`DMARC ${r.dmarc}`, "bad"));
  if (r.automated) flags.appendChild(badge("automated mail", "bad"));
  if (r.redelivered) flags.appendChild(badge("a duplicate delivery"));
  email.append(head, flags);
  if (!r.redelivered) email.appendChild(element("pre", r.text, "body"));
  turn.appendChild(email);

  const answer = element("div", undefined, `email engine${r.disposition === "REPLY" ? "" : " quiet"}`);
  const answerHead = element("div", undefined, "email-head");
  answerHead.appendChild(element("strong", `${r.engine === "local" ? "Local engine" : "Deployed runtime"}: ${r.disposition || "no disposition"}`));
  answerHead.appendChild(element("span", `${r.seconds} s`, "muted"));
  answer.appendChild(answerHead);
  const context = element("div", undefined, "badges");
  const route = (r.context || {}).route;
  if (route) context.appendChild(badge(route === "person" ? "to a person" : "answered by the AI", route === "person" ? "warn" : "good"));
  if ((r.context || {}).kind) context.appendChild(badge(r.context.kind));
  if ((r.context || {}).category) context.appendChild(badge(r.context.category));
  const credit = (r.item || {}).Credit;
  if (credit) context.appendChild(badge(`credit ${credit.result}${credit.result === "granted" ? `: ${(credit.amount_cents / 100).toFixed(2)}` : ` (${credit.reason_code})`}`, credit.result === "granted" ? "good" : "warn"));
  if ((r.item || {}).AskedForOrder) context.appendChild(badge("asked which order", "warn"));
  answer.appendChild(context);
  answer.appendChild(r.reply ? element("pre", r.reply, "body") : element("p", "Nothing is sent to the customer.", "muted"));
  if (r.note) answer.appendChild(element("p", r.note, "note"));
  turn.appendChild(answer);

  if (r.expected) {
    const allOk = r.expected.every((row) => row.ok);
    turn.appendChild(details(`Against test_complaints.json: ${allOk ? "as expected" : "different"}`, !allOk,
      table(["", "Expected", "Stored"], r.expected.map((row) => [
        row.check, row.expected, element("span", `${row.actual || "(none)"} ${row.ok ? "✓" : "✗"}`, row.ok ? "ok" : "error"),
      ]))));
  }

  (r.handovers || []).forEach((handover) => {
    turn.appendChild(details("The handover email to the call centre, shown here instead of sent", true,
      table(null, [["From", handover.from], ["To", handover.to.join(", ")],
        ["Reply-To", handover.replyTo.join(", ") || "(none)"], ["Subject", handover.subject]]),
      element("pre", handover.body, "body")));
  });

  if (r.item) {
    turn.appendChild(details("The record in the messages table", false,
      table(null, Object.entries(r.item).sort(([a], [b]) => a.localeCompare(b)).map(([key, cell]) => [key, value(cell)]))));
  } else {
    turn.appendChild(element("p", "No record was stored for this email.", "muted small"));
  }

  if (r.trace && r.trace.length) {
    const calls = r.trace.map((call) => details(
      `${call.step}: ${call.model}, ${call.seconds.toFixed(1)} s${call.error ? ", failed" : ""}`, false,
      element("h4", "Input"), element("pre", call.input, "body"),
      element("h4", call.error ? "Error" : "Output"), element("pre", call.error || call.output, "body")));
    turn.appendChild(details(`Model calls: ${r.trace.length}, with when each started and how long it took`, true,
      timeline(r.trace, r.seconds), ...calls));
  }

  turn.appendChild(details("The response to the Reply action", false, element("pre", JSON.stringify(r.response, null, 2), "body")));
  if (r.event) turn.appendChild(details("The SES event the engine received", false, element("pre", JSON.stringify(r.event, null, 2), "body")));
  transcript.appendChild(turn);
  turn.scrollIntoView({behavior: "smooth", block: "start"});
}

async function cleanup() {
  if (!window.confirm("Delete the records and credits this console created on the deployed runtime, and empty the local engine's tables?")) return;
  byId("cleanupResult").className = "muted";
  try {
    const result = await api("/api/cleanup", {});
    byId("cleanupResult").textContent = `Deleted ${result.deleted} records, and their credits, from the deployed runtime's tables` +
      (result.failed ? `; ${result.failed} could not be deleted` : "") + `, and ${result.local} from the local engine's tables.`;
    conversation = null;
    show(byId("transcript"), element("p", "Each email you send, and what the engine did with it, appears here.", "muted"));
  } catch (error) {
    byId("cleanupResult").className = "error";
    byId("cleanupResult").textContent = error.message;
  }
  updateControls();
}

// -- Tests ------------------------------------------------------------------------------------------

function setRunButtons(running) {
  document.querySelectorAll("#tests button").forEach((button) => { button.disabled = running; });
}

function renderTests() {
  show(byId("tests"), ...state.tests.map((test) => {
    const card = element("div", undefined, "card");
    card.append(element("h3", test.title), element("p", test.detail), element("code", test.command, "command"));
    if (test.emails) card.appendChild(element("p", `Sends the call centre at ${state.callCentre} ${test.emails} handover emails.`, "warn"));
    const button = element("button", "Run");
    button.type = "button";
    button.addEventListener("click", () => runTest(test));
    card.appendChild(button);
    return card;
  }));
}

async function runTest(test) {
  if (test.emails && !window.confirm(`This run sends the call centre at ${state.callCentre} ${test.emails} handover emails. Run it?`)) return;
  try {
    const started = await api("/api/tests/start", {test: test.key, confirmed: test.emails ? true : undefined});
    job = {id: started.job, offset: 0};
    byId("jobTitle").textContent = started.title;
    byId("jobOutput").textContent = "";
    byId("stopJob").hidden = false;
    setRunButtons(true);
    poll();
  } catch (error) {
    byId("jobTitle").textContent = error.message;
  }
}

async function poll() {
  if (!job) return;
  try {
    const result = await api(`/api/tests/job?id=${encodeURIComponent(job.id)}&from=${job.offset}`);
    job.offset = result.next;
    const output = byId("jobOutput");
    if (result.output) {
      output.textContent += result.output;
      output.scrollTop = output.scrollHeight;
    }
    byId("jobStatus").textContent = `${result.status}, ${result.seconds} s${result.exit !== null ? `, exit ${result.exit}` : ""}`;
    byId("jobStatus").className = `badge ${result.status === "passed" ? "good" : result.status === "running" ? "" : "bad"}`;
    if (result.status === "running") {
      setTimeout(poll, 1000);
    } else {
      byId("stopJob").hidden = true;
      setRunButtons(false);
    }
  } catch (error) {
    byId("jobStatus").textContent = error.message;
    byId("jobStatus").className = "badge bad";
    setRunButtons(false);
  }
}

async function stopJob() {
  if (job) await api("/api/tests/stop", {job: job.id}).catch(() => {});
}

// -- Demo -------------------------------------------------------------------------------------------

// A paragraph of strings and nodes. append() adds each string as text, never as HTML.
function para(className, ...parts) {
  const node = element("p", undefined, className);
  node.append(...parts);
  return node;
}

function steps(items) {
  const node = element("ol");
  items.forEach((parts) => {
    const item = element("li");
    item.append(...parts);
    node.appendChild(item);
  });
  return node;
}

function card(title, ...children) {
  const node = element("div", undefined, "card");
  node.appendChild(element("h3", title));
  node.append(...children);
  return node;
}

function tryCase(name) {
  byId("case").value = name;
  chooseCase();
  selectTab("conversation");
  byId("send").focus();
}

function tryButton(name, label) {
  const button = element("button", label);
  button.type = "button";
  button.addEventListener("click", () => tryCase(name));
  return button;
}

// The sample customers an address in customerAliases sees the orders of: one address, a list, or "*".
function customersOf(value) {
  return (Array.isArray(value) ? value : [value]).map(String);
}

function addressesFor(aliases, customer) {
  return Object.entries(aliases)
    .filter(([, value]) => customersOf(value).some((c) => c === "*" || c.toLowerCase() === customer))
    .map(([address]) => address);
}

function startCard(demo, handovers) {
  const aliases = Object.entries(demo.aliases || {});
  const children = [
    element("h4", "By email"),
    para("", "Send each demo's first email to ", element("strong", state.supportAddress),
      ", as a new email, not a reply. To go on, reply to the answer: its Reply-To brings your reply back to the " +
      "engine, which answers with the conversation so far."),
  ];
  if (aliases.length) {
    children.push(para("", "Send from an address that customerAliases maps to the sample's customers, so the engine finds their orders:"),
      table(["Your address", "Sees the orders of"], aliases.map(([address, value]) => [
        address, customersOf(value).map((c) => (c === "*" ? "every sample customer" : c)).join(", ")])));
  } else {
    children.push(para("warn", "customerAliases is empty, so an email from your own address finds no order, and the " +
      "engine asks which order you mean. Map your address to the sample's customers in deployment/cdk.context.json, " +
      "and deploy again: the README's Settings section shows how."));
  }
  children.push(para("muted", `Not from ${state.callCentre || "the call-centre address"}: the engine never answers the call centre.`));
  if (!demo.emailReady) {
    children.push(para("warn", "Email can't reach the runtime yet: deployment/.setup-state.json has no ingress point. " +
      "Run scripts/setup_ses.py, or use the Conversation tab, which needs no email."));
  }
  children.push(element("h4", "In this console, with no email"),
    para("", "Each demo's Try it button loads its first email into the Conversation tab, from the sample customer " +
      "its test case names. The local engine shows every model call, and shows a handover instead of sending it. " +
      "The deployed runtime runs the whole path, and makes the handover once you tick Allow handover emails."));
  if (demo.handoverLimit) {
    children.push(element("h4", "Limits a demo meets"), steps([
      [`A sender gets at most ${demo.handoverLimit} handovers to a person per UTC day. Past that, an email that ` +
       `needs a person is stored and gets no answer, and nobody is told. The demos below use ${handovers}. Clean up, ` +
       "on the Conversation tab, resets the count for the sample customers the console sent as, not for your own address."],
      [`A credit is at most $${(demo.creditLimitCents / 100).toFixed(2)}, for a delivered order, once per order, and ` +
       "it stays. After demo 2 by email, the next first email about that order goes to a person."],
      ["To run the demos by email again, run python scripts/reset_tests.py. It deletes your test address's " +
       "credits, daily handover and answer counts, and stored emails, after asking."],
    ]));
  }
  return card("Before you start", ...children);
}

function handoverCard(demo) {
  const connect = demo.connect;
  const support = element("strong", state.supportAddress);
  const centre = state.callCentre || "(not set)";
  const children = [para("", "The customer gets an acknowledgement from ", support, ", in the same thread. Then:")];
  if (connect) {
    children.push(steps([
      ["The runtime starts an Amazon Connect email contact with StartEmailContact, on instance ",
       element("strong", connect.instance), `, in account ${connect.account}, ${connect.region}.` +
       (connect.otherAccount ? ` It assumes ${connect.role || "the role scripts/setup_connect.py creates"} in that account to do so.` : "")],
      ["The contact is from the customer and to ", element("strong", centre), ", the instance's email address, with " +
       "the customer's subject, their own text and their email's Message-ID, so the agent's reply can join the " +
       "customer's thread. Why it needs a person, the category, the order, any credit decision, a summary without " +
       "personal details and the conversation so far are in the contact's attributes, which the customer never sees. " +
       "With connectFlowId set, a step-by-step guide shows them to the agent who accepts the contact."],
      [`The flow associated with ${centre} routes the contact to a queue. An agent accepts it in the agent workspace ` +
       "and replies, from the queue's outbound address."],
      ["The customer's answer to the agent goes to Amazon Connect, not to the AI."],
      ["A reply to the AI's acknowledgement starts a contact linked to the first (RelatedContactId), and the AI sends nothing."],
    ]), para("", `To see a handover, open instance ${connect.instance} in the Amazon Connect admin website for account ` +
      `${connect.account}, and find the contact under Contact search, or accept it in the agent workspace. On the ` +
      "Conversation tab, the deployed runtime's record of the email holds the contact's ID, as ContactId."),
    para("", "To show the person's side, accept the allergen demo's contact in the agent workspace and reply. The " +
      `reply comes from ${centre}, and your answer to it becomes a new contact linked to the agent's, with no answer from the AI.`));
  } else {
    children.push(steps([
      ["The runtime sends a handover email through SES, from ", element("strong", state.supportAddress), " to ",
       element("strong", centre), ", with the customer's address as Reply-To."],
      ["It holds why the email needs a person, the category, the order, any credit decision, a summary without " +
       "personal details, and the customer's text."],
      ["A person replies from that mailbox, and the reply goes to the customer, outside the AI's conversation."],
      ["A reply to the AI's acknowledgement sends a second handover email, and the AI sends nothing."],
    ]), para("", `To see a handover, open the ${centre} mailbox. To hand over to Amazon Connect instead, set ` +
      "connectInstanceArn: the README's section on handing an email to a person says how."));
  }
  children.push(para("muted", "On the Conversation tab, the local engine shows the handover instead of making it."));
  const diagram = connect && (state.diagrams || []).find((d) => d.name === "handover");
  if (diagram) {
    const image = element("img");
    image.src = `/diagrams/${diagram.name}.png`;
    image.alt = diagram.title;
    image.loading = "lazy";
    const figure = element("figure", undefined, "diagram");
    figure.append(element("figcaption", diagram.title), image);
    children.push(details("The handover, as a diagram", false, figure));
  }
  return card(connect ? "Where handovers go: Amazon Connect" : "Where handovers go: the call-centre mailbox", ...children);
}

function demoCard(script, number, item, aliases, company) {
  const children = [para("muted", script.shows)];
  const from = addressesFor(aliases, item.sender);
  children.push(from.length
    ? para("", `By email, from ${from.join(" or ")}. In the console, as ${item.sender}.`)
    : para("warn", `No address in customerAliases sees ${item.sender}'s orders, so by email this demo gets asked which ` +
      `order you mean. In the console, it runs as ${item.sender}.`));
  const turns = element("ol", undefined, "demo-turns");
  script.turns.forEach((turn, n) => {
    const first = n === 0;
    const text = first ? item.text : item.then;
    const li = element("li");
    li.appendChild(para("", element("strong", first ? "Send a new email to " : "Reply to the answer"),
      first ? state.supportAddress : ""));
    const email = element("div", undefined, "email customer");
    email.append(element("span", `Subject: ${first ? item.subject : replySubject(item.subject)}`, "muted"), element("pre", text, "body"));
    li.appendChild(email);
    const expected = para("", element("strong", "Expect: "), turn.expect);
    if (turn.handover) expected.append(" ", badge("goes to a person", "warn"));
    li.appendChild(expected);
    [["In the answer, word for word:", turn.answer], ["In the handover:", turn.handover]].forEach(([label, quotes]) => {
      if (!quotes || !quotes.length) return;
      li.appendChild(element("p", label, "muted small"));
      quotes.forEach((quote) => li.appendChild(element("blockquote", quote.replace("{company}", company))));
    });
    turns.appendChild(li);
  });
  children.push(turns, tryButton(script.case, "Try it in the Conversation tab"));
  return card(`Demo ${number}. ${script.title}`, ...children);
}

function moreCard() {
  const summary = steps([
    ["The AI answers where an order is, and a missing, wrong or damaged item, which code credits within the limit."],
    ["A person gets safety and health, a courier incident, billing, an order marked delivered but not received, a " +
     "second credit or one over the limit, an instruction to refund, and anything else."],
    ["Nobody answers automated mail, such as an out-of-office reply."],
  ]);
  const rows = state.cases.map((item) => [
    `${item.flow ? `${item.flow}: ` : ""}${item.name}`, item.sender || "",
    [ROUTES[item.route] || item.route, item.credit ? `credit ${item.credit}` : ""].filter(Boolean).join(", "),
    tryButton(item.name, "Try it"),
  ]);
  return card("What else to ask", summary,
    para("muted", "Every test email in source/test/test_complaints.json, and where it goes. By email, send each from " +
      "an address that sees its sample customer's orders."),
    table(["Email", "Sample customer", "Expected", ""], rows));
}

function renderDemo() {
  const demo = state.demo || {};
  const aliases = demo.aliases || {};
  const cases = Object.fromEntries(state.cases.map((item) => [item.name, item]));
  const scripts = (demo.scripts || []).filter((script) => cases[script.case]);
  const handovers = scripts.reduce((count, script) => count + script.turns.filter((turn) => turn.handover).length, 0);
  show(byId("demo"), startCard(demo, handovers), handoverCard(demo),
    ...scripts.map((script, n) => demoCard(script, n + 1, cases[script.case], aliases, demo.companyName || "your company")),
    moreCard());
}

// -- Setup and diagrams -----------------------------------------------------------------------------

async function loadSetup() {
  setupLoaded = true;
  show(byId("sections"), element("p", "Reading the setup...", "muted"));
  try {
    const {sections} = await api("/api/overview");
    show(byId("sections"), ...sections.map((section) => {
      const card = element("div", undefined, "card");
      card.appendChild(element("h3", section.title));
      card.appendChild(section.error ? element("p", section.error, "error") : table(null, section.rows));
      return card;
    }));
  } catch (error) {
    show(byId("sections"), element("p", error.message, "error"));
  }
}

function renderDiagrams() {
  if (!state.diagrams.length) {
    show(byId("diagrams"), element("p", "No diagrams found in docs/diagrams.", "muted"));
    return;
  }
  show(byId("diagrams"), ...state.diagrams.map((diagram) => {
    const figure = element("figure", undefined, "diagram");
    const link = element("a");
    link.href = `/diagrams/${diagram.name}.png`;
    link.target = "_blank";
    link.rel = "noopener";
    const image = element("img");
    image.src = link.href;
    image.alt = diagram.title;
    image.loading = "lazy";
    link.appendChild(image);
    figure.append(element("figcaption", `${diagram.name}: ${diagram.title}`), link);
    return figure;
  }));
}

// -- Wiring -----------------------------------------------------------------------------------------

document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll('[role="tab"]').forEach((tab) => {
    tab.addEventListener("click", () => selectTab(tab.id.replace("tab-", "")));
  });
  document.querySelectorAll('input[name="engine"]').forEach((input) => input.addEventListener("change", updateControls));
  byId("case").addEventListener("change", chooseCase);
  document.querySelectorAll("button.scenario").forEach((button) => {
    button.addEventListener("click", () => runScenario(button.dataset.case));
  });
  byId("newConversation").addEventListener("click", () => newConversation().catch((error) => {
    byId("conversationInfo").textContent = error.message;
  }));
  byId("send").addEventListener("click", () => send(false));
  byId("redeliver").addEventListener("click", () => send(true));
  byId("cleanup").addEventListener("click", cleanup);
  byId("stopJob").addEventListener("click", stopJob);
  byId("refresh").addEventListener("click", loadSetup);
  loadState().catch((error) => {
    show(byId("transcript"), element("p", `The console couldn't start: ${error.message}`, "error"));
  });
});
