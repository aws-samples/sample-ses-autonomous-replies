# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests of scripts/console.py: the SES events it builds, both engines with stand-ins, the
consent and clean-up rules, the test runner, and the checks on every request to the local server."""
import http.client
import importlib.util
import io
import json
import sys
import threading
import time
from pathlib import Path

import pytest

import inbound
import pipeline
from contract import response_errors
from fakes import FakeModel
from inbound import ACKNOWLEDGEMENT, parse_message  # noqa: F401

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location("console", ROOT / "scripts" / "console.py")
console = importlib.util.module_from_spec(_spec)
sys.modules["console"] = console  # dataclasses look the module up while the file runs
_spec.loader.exec_module(console)

SETTINGS = {"SMALL_MODEL_ID": "eu.small", "LARGE_MODEL_ID": "eu.large", "HANDOVER_FROM": "help@help.example.com",
            "CALL_CENTRE_ADDRESS": "callcentre@example.com"}
CASES = json.loads((ROOT / "source" / "test" / "test_complaints.json").read_text())
ALLERGEN = {"main": json.dumps({"categories": ["Safety or Health"]}),
            "sub": json.dumps({"category": "Safety or Health", "subcategory": "Allergen exposure",
                               "classification_confidence": 0.9})}


class FakeTable:
    name = "complaints-table"

    def __init__(self):
        self.items, self.deleted = {}, []

    def get_item(self, Key, ConsistentRead=False):
        item = self.items.get((Key["Sender"], Key["MessageId"]))
        return {"Item": item} if item else {}

    def delete_item(self, Key, ReturnValues="NONE"):
        self.deleted.append((Key["Sender"], Key["MessageId"]))
        old = self.items.pop((Key["Sender"], Key["MessageId"]), None)
        return {"Attributes": old} if old and ReturnValues == "ALL_OLD" else {}


class FakeAgentCore:
    """Answers each invocation as the runtime would for an escalated complaint, storing its record."""

    def __init__(self, table):
        self.table, self.calls = table, []

    def invoke_agent_runtime(self, **request):
        self.calls.append(request)
        event = json.loads(request["payload"])
        mail = event["Records"][0]["ses"]["mail"]
        self.table.items[(mail["source"], mail["messageId"])] = {
            "Sender": mail["source"], "MessageId": mail["messageId"], "Escalated": True, "Kind": "complaint",
            "Response": "{}", "Confidence": console.Decimal("0.9")}
        body = {"disposition": "REPLY", "body": {"text": ACKNOWLEDGEMENT}, "context": {"route": "person", "kind": "complaint"}}
        return {"response": io.BytesIO(json.dumps(body).encode())}


def make_console(*, model=None, deployed=None, tests=None):
    engines = {"local": console.LocalEngine(SETTINGS, source="the tests", call=model or FakeModel(),
                                            modules=(inbound, pipeline))}
    if deployed:
        engines["deployed"] = deployed
    jobs = console.Jobs(tests or console.test_commands("ComplaintManagement", CASES))
    return console.Console(cases=CASES, engines=engines, problems={}, complaints_address="help@help.example.com",
                           call_centre="callcentre@example.com", jobs=jobs, diagrams=console.diagram_list())


def start(c, engine="local", customer=""):
    return c.new_conversation({"engine": engine, "customer": customer})["id"]


# -- The SES event ----------------------------------------------------------------------------------

def test_a_reply_names_the_earlier_emails_and_the_engine_reads_it_back():
    event = console.build_event(customer="ann@example.com", to="complaints@complaints.example.com", subject="Re: Slow",
                                text="Still slow. Prices in €.", message_id="m2", header_id="<b@example.com>",
                                references=["<a@example.com>", "<b0@example.com>"], dmarc="FAIL", automated=True)
    ses = event["Records"][0]["ses"]
    message = parse_message(ses["content"])
    assert message["In-Reply-To"] == "<b0@example.com>"
    assert message["References"] == "<a@example.com> <b0@example.com>"
    assert message["Auto-Submitted"] == "auto-replied"
    assert ses["receipt"]["dmarcVerdict"] == {"status": "FAIL"}
    assert inbound.sender_address(ses["mail"], message) == "ann@example.com"
    assert inbound.latest_text(message) == "Still slow. Prices in €."
    assert inbound.referenced_ids(message) == ["<b0@example.com>", "<a@example.com>", "<b0@example.com>"]


def test_a_new_email_has_no_thread_headers():
    message = parse_message(console.build_event(customer="ann@example.com", to="c@example.com", subject="Hi", text="Hello",
                                                message_id="m1", header_id="<a@example.com>")["Records"][0]["ses"]["content"])
    assert message["In-Reply-To"] is None and message["References"] is None and message["Auto-Submitted"] is None


# -- The local engine -------------------------------------------------------------------------------

def test_the_local_engine_answers_and_shows_every_model_call():
    c = make_console()
    result = c.send({"id": start(c, customer="ana@example.com"), "subject": "Late", "text": "Where is SD-104512?",
                     "case": "Late order"})
    assert result["disposition"] == "REPLY" and result["context"]["route"] == "automatic"
    assert response_errors(result["response"], len(json.dumps(result["response"]).encode())) == []
    assert sorted(call["step"] for call in result["trace"]) == ["answer", "check", "main", "pii", "sub", "summary"]
    assert {call["model"] for call in result["trace"] if call["size"] == "small"} == {"eu.small"}
    assert result["item"]["Category"] == "Order Status" and "Response" not in result["item"]
    assert result["handovers"] == [] and all(row["ok"] for row in result["expected"])


def test_the_local_engine_shows_the_handover_email_instead_of_sending_it():
    c = make_console(model=FakeModel(ALLERGEN))
    result = c.send({"id": start(c, customer="hana@example.com"), "subject": "Peanuts",
                     "text": "SD-104520 had peanuts in it.", "case": "Allergen"})
    assert result["reply"].startswith("Hello,") and "emergency services" in result["reply"]
    [email] = result["handovers"]
    assert email["to"] == ["callcentre@example.com"] and email["replyTo"] == ["hana@example.com"]
    assert email["subject"] == "Needs a person: Peanuts" and "Order: SD-104520 from Lotus Noodle House" in email["body"]
    assert "Customer [NAME] asks where order SD-104512 is." in email["body"] and "<summary>" not in email["body"]
    assert all(row["ok"] for row in result["expected"])


def test_a_reply_is_a_follow_up_and_a_duplicate_gets_the_stored_response():
    model = FakeModel()
    c = make_console(model=model)
    conversation = start(c, customer="ana@example.com")
    first = c.send({"id": conversation, "subject": "Late", "text": "Where is SD-104512?"})
    second = c.send({"id": conversation, "subject": "Re: Late", "text": "Still not here.", "reply": True,
                     "case": "Late order"})
    assert second["references"] == [first["headerId"]] and second["item"]["Kind"] == "follow-up"
    assert "expected" not in second  # only a new complaint is checked against the test file
    calls = len(model.calls)
    again = c.redeliver({"id": conversation})
    assert again["redelivered"] and again["response"] == second["response"] and len(model.calls) == calls


def test_automated_mail_calls_no_model():
    model = FakeModel()
    c = make_console(model=model)
    result = c.send({"id": start(c), "subject": "Out of office", "text": "I'm away.", "automated": True})
    assert result["disposition"] == "NO_REPLY" and result["item"] is None and model.calls == []


@pytest.mark.parametrize("body, problem", [
    ({"text": ""}, "Write the email's text"),
    ({"text": "x", "dmarc": "MAYBE"}, "DMARC verdict"),
    ({"text": "x", "case": "No such case"}, "No test email"),
])
def test_the_console_refuses_a_bad_email(body, problem):
    c = make_console()
    with pytest.raises(console.ConsoleError, match=problem):
        c.send({"id": start(c), "subject": "Hi", **body})


@pytest.mark.parametrize("customer", ["not an address", "a@b@example.com", "help@help.example.com",
                                      "CallCentre@example.com"])
def test_a_conversation_needs_a_customer_address_of_its_own(customer):
    with pytest.raises(console.ConsoleError):
        start(make_console(), customer=customer)


def test_a_new_conversation_gets_a_new_customer():
    c = make_console()
    first, second = (c.new_conversation({"engine": "local"})["customer"] for _ in range(2))
    assert first != second and first.endswith("@example.com")


def test_the_counts_cleaned_up_are_todays_and_yesterdays_handovers_and_answers():
    now = console.datetime(2026, 12, 8, 0, 30, tzinfo=console.timezone.utc)
    assert [key["MessageId"] for key in console.counter_keys("ann@example.com", now)] == [
        "#handovers#2026-12-08", "#handovers-unauthenticated#2026-12-08",
        "#handovers#2026-12-07", "#handovers-unauthenticated#2026-12-07",
        "#answers#2026-12-08", "#answers#2026-12-07"]


# -- The deployed engine ----------------------------------------------------------------------------

def deployed_console():
    table = FakeTable()
    engine = console.DeployedEngine(agentcore=FakeAgentCore(table), table=table, runtime_arn="arn:aws:x:runtime/r-1")
    return make_console(deployed=engine), engine, table


def test_the_deployed_runtime_needs_the_handover_emails_allowed():
    c, engine, _ = deployed_console()
    conversation = start(c, "deployed")
    with pytest.raises(console.ConsoleError, match="Allow handover emails"):
        c.send({"id": conversation, "subject": "Hi", "text": "x"})
    with pytest.raises(console.ConsoleError, match="Allow handover emails"):
        c.redeliver({"id": conversation, "allowHandover": "yes"})
    assert engine.agentcore.calls == []


def test_the_deployed_runtime_gets_a_session_per_email_and_the_page_says_what_it_sent():
    c, engine, _ = deployed_console()
    conversation = start(c, "deployed", "ann@example.com")
    result = c.send({"id": conversation, "subject": "Hi", "text": "x", "allowHandover": True})
    again = c.redeliver({"id": conversation, "allowHandover": True})
    first, second = engine.agentcore.calls
    assert first["runtimeSessionId"] != second["runtimeSessionId"] and len(first["runtimeSessionId"]) >= 33
    assert first["qualifier"] == "DEFAULT" and first["agentRuntimeArn"] == "arn:aws:x:runtime/r-1"
    assert result["item"]["Confidence"] == 0.9 and "callcentre@example.com" in result["note"]
    assert "duplicate" in again["note"]


def test_clean_up_deletes_only_the_records_this_console_created():
    c, _, table = deployed_console()
    table.items[("ann@example.com", "a-real-complaint")] = {"Sender": "ann@example.com", "MessageId": "a-real-complaint"}
    conversation = start(c, "deployed", "ann@example.com")
    sent = [c.send({"id": conversation, "subject": "Hi", "text": "x", "allowHandover": True})["messageId"] for _ in range(2)]
    c.created.append(("ann@example.com", "never-stored"))
    c.send({"id": start(c), "subject": "Hi", "text": "local"})
    result = c.cleanup()
    emails = [("ann@example.com", message_id) for message_id in sent] + [("ann@example.com", "never-stored")]
    counts = [(key["Sender"], key["MessageId"]) for key in console.counter_keys("ann@example.com")]
    assert table.deleted == emails + counts
    assert ("ann@example.com", "a-real-complaint") in table.items
    assert result == {"deleted": 2, "failed": 0, "local": 1} and c.created == [] and c.conversations == {}


# -- The tests tab ----------------------------------------------------------------------------------

def test_every_test_command_is_fixed_and_the_one_that_emails_says_so():
    tests = console.test_commands("MyStack", CASES)
    assert all(test["argv"][:3] == [sys.executable, "-I", "-u"] for test in tests.values())
    assert tests["deployed"]["argv"][-2:] == ["--stack", "MyStack"]
    assert tests["deployed-all"]["emails"] >= sum(case["expected_route"] == "person" for case in CASES) > 0
    assert all(test["emails"] == 0 for key, test in tests.items() if key != "deployed-all")


def wait_for(jobs, job_id):
    for _ in range(100):
        result = jobs.read(job_id, 0)
        if result["status"] != "running":
            return result
        time.sleep(0.05)
    raise AssertionError("the job didn't finish")


def test_a_test_run_streams_its_output_and_its_exit_code():
    jobs = console.Jobs({"ok": {"title": "ok", "detail": "", "emails": 0, "argv": [sys.executable, "-c", "print('hello')"]},
                         "bad": {"title": "bad", "detail": "", "emails": 0, "argv": [sys.executable, "-c", "raise SystemExit(3)"]}})
    job = jobs.start({"test": "ok"})["job"]
    ok = wait_for(jobs, job)
    assert ok["status"] == "passed" and ok["output"] == "hello\n" and ok["next"] == 6
    assert jobs.read(job, 6)["output"] == ""
    bad = wait_for(jobs, jobs.start({"test": "bad"})["job"])
    assert bad["status"] == "failed" and bad["exit"] == 3


def test_one_run_at_a_time_and_a_run_that_emails_needs_confirming():
    jobs = console.Jobs({"slow": {"title": "slow", "detail": "", "emails": 0,
                                  "argv": [sys.executable, "-c", "import time; time.sleep(30)"]},
                         "emails": {"title": "emails", "detail": "", "emails": 6, "argv": [sys.executable, "-c", "pass"]}})
    with pytest.raises(console.ConsoleError, match="No test"):
        jobs.start({"test": "rm -rf"})
    with pytest.raises(console.ConsoleError, match="Confirm"):
        jobs.start({"test": "emails", "confirmed": "true"})
    job = jobs.start({"test": "slow"})["job"]
    with pytest.raises(console.ConsoleError, match="running"):
        jobs.start({"test": "emails", "confirmed": True})
    jobs.stop(job)
    assert wait_for(jobs, job)["status"] == "stopped"


# -- The web server ---------------------------------------------------------------------------------

@pytest.fixture()
def server():
    c = make_console()
    httpd = console.ThreadingHTTPServer((console.HOST, 0), console.BaseHTTPRequestHandler)
    port = httpd.server_address[1]
    httpd.RequestHandlerClass = console.make_handler(c, port)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield port
    httpd.shutdown()
    httpd.server_close()


def request(port, method, path, *, host=None, origin=None, body=None, content_type="application/json"):
    connection = http.client.HTTPConnection(console.HOST, port, timeout=10)
    headers = {"Host": host or f"{console.HOST}:{port}"}
    if origin is not None:
        headers["Origin"] = origin
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = content_type
    connection.request(method, path, body=data, headers=headers)
    response = connection.getresponse()
    return response.status, response.getheader("Content-Type"), response.read()


def test_the_page_and_its_state_are_served_with_a_content_security_policy(server):
    connection = http.client.HTTPConnection(console.HOST, server, timeout=10)
    connection.request("GET", "/")
    response = connection.getresponse()
    assert response.status == 200 and "default-src 'none'" in response.getheader("Content-Security-Policy")
    status, _, body = request(server, "GET", "/api/state")
    assert status == 200 and json.loads(body)["engines"]["local"]["ready"] is True


def test_another_host_name_is_refused(server):
    # A DNS rebinding page reaches 127.0.0.1 with its own name in the Host header.
    assert request(server, "GET", "/api/state", host=f"attacker.example:{server}")[0] == 421


def test_a_post_needs_the_pages_own_origin_and_json(server):
    path = "/api/conversation/new"
    assert request(server, "POST", path, body={"engine": "local"})[0] == 403
    assert request(server, "POST", path, origin="https://attacker.example", body={"engine": "local"})[0] == 403
    origin = f"http://{console.HOST}:{server}"
    assert request(server, "POST", path, origin=origin, body={"engine": "local"}, content_type="text/plain")[0] == 415
    status, _, body = request(server, "POST", path, origin=origin, body={"engine": "local"})
    assert status == 200 and json.loads(body)["engine"] == "local"


def test_only_the_listed_files_are_served(server):
    for path in ("/scripts/console.py", "/diagrams/../README.md", "/diagrams/README.md", "/console_page/index.html"):
        assert request(server, "GET", path)[0] == 404
    diagrams = console.diagram_list()
    assert len(diagrams) == 8
    status, content_type, body = request(server, "GET", f"/diagrams/{diagrams[0]['name']}.png")
    assert status == 200 and content_type == "image/png" and body.startswith(b"\x89PNG")


# -- The Demo tab ------------------------------------------------------------------------------------

def engine_texts() -> list[str]:
    """What the engine writes word for word, from its own code, for the quotes in the demos."""
    import escalation
    import handover
    import tools
    from ledger import MemoryLedger
    from orders import Orders
    from tools import Tools

    orders, ledger = Orders(aliases={}), MemoryLedger()
    credit = tools.issue_credit(orders, ledger, "carla@example.com", "SD-104514", ["I1"], "missing", "m1")
    denied = tools.issue_credit(orders, ledger, "carla@example.com", "SD-104514", ["I2"], "missing", "m2")
    allergen = escalation.reasons_for_a_person(category="Safety or Health", subcategory="Allergen exposure",
                                               confidence=0.9, out_of_scope=False, content_flagged=False)
    second_credit = handover.note(customer="carla@example.com", subject="s", reasons=[], received_at="", follow_up=True,
                                  category="", subcategory="", summary="", order="",
                                  credit=inbound._credit_line(denied))
    follow_up = handover.note(customer="hana@example.com", subject="s", reasons=[], received_at="", follow_up=True,
                              category="", subcategory="", summary="", order="", credit="", person_has_it=True)
    allergen_order = handover.note(customer="hana@example.com", subject="s", reasons=[], received_at="", follow_up=False,
                                   category="", subcategory="", summary="", credit="",
                                   order=inbound._order_line(Tools(orders), "hana@example.com", "SD-104520"))
    return [inbound.AI_NOTICE, *[inbound.acknowledgement(c) for c in ("", *inbound.URGENT_CATEGORIES)],
            credit["customer_message"], *allergen, *escalation.CREDIT_DENIALS_FOR_A_PERSON.values(), *second_credit,
            *follow_up, *allergen_order]


def test_each_demo_is_a_test_email_with_a_reply_and_quotes_what_the_engine_writes():
    cases = {case["name"]: case for case in CASES}
    texts = engine_texts()
    demos = make_console().state()["demo"]["scripts"]
    assert demos == console.DEMOS and len(demos) == 3
    for demo in demos:
        case = cases[demo["case"]]
        # The second turn is the case's "then" reply, which the tab shows as the reply to send.
        assert len(demo["turns"]) == 2 and case["then"]["emailBody"]
        for turn in demo["turns"]:
            for quote in [*turn.get("answer", []), *turn.get("handover", [])]:
                quote = quote.replace("{company}", inbound.COMPANY_NAME)
                assert any(quote in text for text in texts), quote
    assert sum(bool(turn.get("handover")) for demo in demos for turn in demo["turns"]) == 3


def test_the_demo_tab_knows_where_handovers_go_and_who_sees_which_orders():
    outputs = {"ConnectInstanceArn": "arn:aws:connect:us-east-1:444455556666:instance/11111111-2222-3333-4444-555555555555",
               "ConnectRoleArn": "arn:aws:iam::444455556666:role/handover"}
    env = {"CUSTOMER_ALIASES": json.dumps({"you@example.org": ["ana@example.com"], "team@example.org": "*"})}
    found = console.demo_settings(outputs, env, "111122223333", {"ingressPointId": "inp-1"})
    assert found["connect"] == {"region": "us-east-1", "account": "444455556666",
                                "instance": "11111111-2222-3333-4444-555555555555", "otherAccount": True,
                                "role": "arn:aws:iam::444455556666:role/handover"}
    assert found["aliases"]["team@example.org"] == "*" and found["emailReady"] is True
    assert (found["handoverLimit"], found["creditLimitCents"]) == (5, 1000)

    none = console.demo_settings({"ConnectInstanceArn": "none", "ConnectRoleArn": "none"},
                                 {"CUSTOMER_ALIASES": "not json"}, "111122223333", {})
    assert none["connect"] is None and none["aliases"] == {} and none["emailReady"] is False
