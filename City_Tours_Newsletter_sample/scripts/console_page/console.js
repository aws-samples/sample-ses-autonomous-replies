// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0

// The City Tours console page. Everything it shows is set with textContent, never as HTML, because
// addresses, names and AWS responses all come from outside this page.
"use strict";

const byId = (id) => document.getElementById(id);
// The last check: the inputs it was made from, and how many readers would get the issue.
let checked = null;
// The readers table, and the addresses picked from it.
let readers = [];
const selected = new Set();

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function table(headers, rows) {
  const result = element("table");
  const head = result.createTHead().insertRow();
  headers.forEach((title) => head.appendChild(element("th", title)));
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

function show(container, ...nodes) {
  container.replaceChildren(...nodes);
}

// This run's token, from the address the console printed: http://127.0.0.1:8790/#token=...
// The server refuses a request to /api/ without it.
const TOKEN = new URLSearchParams(location.hash.slice(1)).get("token") || "";

async function api(path, body) {
  const headers = {"X-Console-Token": TOKEN};
  const options = body === undefined ? {headers} : {
    method: "POST", headers: {...headers, "Content-Type": "application/json"}, body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}

async function loadSetup() {
  show(byId("sections"), element("p", "Reading the setup...", "muted"));
  try {
    const {sections} = await api("/api/config");
    show(byId("sections"), ...sections.map((section) => {
      const card = element("div", undefined, "card");
      card.appendChild(element("h3", section.title));
      card.appendChild(section.error ? element("p", section.error, "error") : table(["", ""], section.rows));
      return card;
    }));
  } catch (error) {
    show(byId("sections"), element("p", error.message, "error"));
  }
}

function readerStatus(reader) {
  if (reader.optedOut) return "opted out";
  if (reader.tier === "guest") return "guest: no newsletter";
  return reader.newsletter ? "gets the newsletter" : "newsletter off";
}

function countSelected() {
  byId("selectedCount").textContent = `${selected.size} selected`;
}

function renderReaders() {
  const filter = byId("readerFilter").value.trim().toLowerCase();
  const shown = readers.filter((reader) =>
    !filter || reader.email.includes(filter) || (reader.firstName || "").toLowerCase().includes(filter));
  if (!readers.length) {
    show(byId("readers"), element("p", "The readers table is empty. Load readers with scripts/seed_data.py.", "muted"));
  } else {
    show(byId("readers"), table(["", "Address", "First name", "Tier", "Newsletter"], shown.map((reader) => {
      const box = element("input");
      box.type = "checkbox";
      box.checked = selected.has(reader.email);
      box.setAttribute("aria-label", `Send to ${reader.email}`);
      box.addEventListener("change", () => {
        if (box.checked) selected.add(reader.email); else selected.delete(reader.email);
        countSelected();
        forget();
      });
      return [box, reader.email, reader.firstName || "", reader.tier, readerStatus(reader)];
    })));
  }
  countSelected();
}

async function loadReaders() {
  try {
    readers = (await api("/api/readers")).readers;
    // A reader removed from the table can't stay selected.
    const present = new Set(readers.map((reader) => reader.email));
    [...selected].forEach((email) => { if (!present.has(email)) selected.delete(email); });
    renderReaders();
  } catch (error) {
    show(byId("readers"), element("p", error.message, "error"));
  }
}

function selectNewsletter() {
  readers.filter((reader) => readerStatus(reader) === "gets the newsletter")
    .forEach((reader) => selected.add(reader.email));
  renderReaders();
  forget();
}

function selectNone() {
  selected.clear();
  renderReaders();
  forget();
}

async function loadIssues() {
  try {
    const {issues, problems} = await api("/api/issues");
    show(byId("issue"), ...issues.map((issue) => {
      const option = element("option", `${issue.id}: ${issue.title}`);
      option.value = issue.id;
      return option;
    }));
    // A folder that doesn't load is left out of the list, with why, and the others can still be sent.
    const nodes = [];
    if (problems.length) {
      const list = element("ul", undefined, "error");
      problems.forEach((problem) => list.appendChild(element("li", problem)));
      nodes.push(element("p", "Not in the list, because these issue folders don't load:", "error"), list);
    }
    show(byId("issueProblems"), ...nodes);
    updatePreview();
  } catch (error) {
    show(byId("issueProblems"), element("p", error.message, "error"));
  }
}

function tier() {
  return document.querySelector("input[name=tier]:checked").value;
}

function updatePreview() {
  const issue = byId("issue").value;
  if (issue) byId("preview").src = `/preview?issue=${encodeURIComponent(issue)}&tier=${encodeURIComponent(tier())}`;
}

// file.text() would put U+FFFD in place of each byte that isn't UTF-8, and a first name read that
// way would be stored and greeted that way. seed_data.py refuses such a file too.
async function csvText(file) {
  const bytes = await file.arrayBuffer();
  try {
    return new TextDecoder("utf-8", {fatal: true}).decode(bytes);
  } catch {
    throw new Error(`${file.name} isn't UTF-8. Save it as CSV UTF-8 and choose it again.`);
  }
}

async function inputs() {
  const file = byId("csv").files[0];
  if (file && file.size > 900 * 1024) throw new Error("The CSV file is over 900 KB.");
  return {issue: byId("issue").value, csv: file ? await csvText(file) : "", typed: byId("typed").value,
          selected: [...selected].sort(), addNew: byId("addNew").checked};
}

function forget() {
  checked = null;
  byId("sendButton").disabled = true;
  byId("sendButton").textContent = "Send";
}

function outcome(step) {
  if (step.action === "send") return `gets the ${step.version} version`;
  if (step.action === "add") return `${step.reason}; gets the subscriber version`;
  return `not sent: ${step.reason}`;
}

function sendResult(result) {
  if (result.messageId) return `sent, message ID ${result.messageId}`;
  // No answer from SES after the request may have reached it, such as after a read timeout.
  if (result.notConfirmed) {
    return element("span", "not confirmed: SES gave no answer, so it may have gone out. Send it to this reader " +
                   `again only if it didn't arrive. ${result.error}`, "error");
  }
  return element("span", `failed: ${result.error}`, "error");
}

async function check() {
  forget();
  show(byId("results"));
  show(byId("plan"), element("p", "Checking...", "muted"));
  try {
    const body = await inputs();
    const data = await api("/api/check", body);
    const nodes = [];
    if (data.problems.length) {
      const list = element("ul", undefined, "error");
      data.problems.forEach((problem) => list.appendChild(element("li", problem)));
      nodes.push(element("p", "Fix these addresses, then check again:", "error"), list);
    }
    if (data.steps.length) {
      nodes.push(table(["Address", "First name", "In the readers table", "What happens"],
        data.steps.map((step) => [step.email, step.firstName || "", step.tier || "no", outcome(step)])));
    }
    nodes.push(element("p", `${data.sending} of ${data.steps.length} readers would get ${body.issue}.`, "summary"));
    show(byId("plan"), ...nodes);
    if (data.sending > 0 && !data.problems.length) {
      checked = {body, sending: data.sending};
      byId("sendButton").disabled = false;
      byId("sendButton").textContent = `Send ${body.issue} to ${data.sending} ${data.sending === 1 ? "reader" : "readers"}`;
    }
  } catch (error) {
    show(byId("plan"), element("p", error.message, "error"));
  }
}

async function send() {
  if (!checked) return;
  const current = await inputs().catch(() => null);
  if (JSON.stringify(current) !== JSON.stringify(checked.body)) {
    forget();
    show(byId("results"), element("p", "The issue or the readers changed. Check the readers again.", "error"));
    return;
  }
  const {body, sending} = checked;
  if (!window.confirm(`Send ${body.issue} to ${sending} ${sending === 1 ? "reader" : "readers"}? Each gets one email now.`)) return;
  forget();
  show(byId("results"), element("p", "Sending...", "muted"));
  try {
    const data = await api("/api/send", {...body, expected: sending});
    const sent = data.results.filter((result) => result.messageId).length;
    const notConfirmed = data.results.filter((result) => result.notConfirmed).length;
    show(byId("results"),
      element("p", `Sent ${sent} of ${data.results.length}${notConfirmed ? `, and ${notConfirmed} not confirmed` : ""}. ` +
                   `The agent's copy of the issue: ${data.published}.`, "summary"),
      table(["Address", "Version", "Result"], data.results.map((result) => [result.email, result.version, sendResult(result)])));
    // A send can add subscribers, so the table and the counts change.
    loadReaders();
    loadSetup();
  } catch (error) {
    show(byId("results"), element("p", error.message, "error"));
  }
}

const ARCHIVE_STATES = {passed: "Passed", stale: "Stale", missing: "Missing"};

function codes(rows) {
  const result = table(["", ""], rows);
  result.className = "codes";
  return result;
}

async function checkReply() {
  show(byId("archiveResult"), element("p", "Working out the code...", "muted"));
  try {
    const data = await api("/api/archive-check", {reply: byId("reply").value});
    const rows = [["Expected now", `Archive check: ${data.expected}`]];
    if (!data.state) {
      show(byId("archiveResult"), codes(rows), element("p", "Paste an answer to compare its code with this one.", "muted"));
      return;
    }
    rows.push(["In the answer", data.found ? `Archive check: ${data.found}` : "no archive check line"]);
    const nodes = [codes(rows), element("p", `${ARCHIVE_STATES[data.state]}. ${data.meaning}`,
                                        data.state === "passed" ? "summary ok" : "summary error")];
    if (data.note) nodes.push(element("p", data.note, "muted"));
    show(byId("archiveResult"), ...nodes);
  } catch (error) {
    show(byId("archiveResult"), element("p", error.message, "error"));
  }
}

document.addEventListener("DOMContentLoaded", () => {
  byId("refresh").addEventListener("click", loadSetup);
  byId("issue").addEventListener("change", () => { updatePreview(); forget(); });
  document.querySelectorAll("input[name=tier]").forEach((radio) => radio.addEventListener("change", updatePreview));
  ["csv", "typed", "addNew"].forEach((id) => byId(id).addEventListener(id === "typed" ? "input" : "change", forget));
  byId("readerFilter").addEventListener("input", renderReaders);
  byId("selectNewsletter").addEventListener("click", selectNewsletter);
  byId("selectNone").addEventListener("click", selectNone);
  byId("checkButton").addEventListener("click", check);
  byId("sendButton").addEventListener("click", send);
  byId("archiveButton").addEventListener("click", checkReply);
  loadSetup();
  loadIssues();
  loadReaders();
});
