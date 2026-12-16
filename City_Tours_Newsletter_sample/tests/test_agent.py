# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests of agent/main.py: the tool loop and the HTTP endpoints, with a scripted model.

Usage, from the City_Tours_Newsletter_sample folder:
    python3 -I -m unittest discover -s tests

The fake model returns scripted Converse responses, so these tests check what the agent does
with the model's tool calls, not what the real model writes. The tests of the real Bedrock client
need boto3, are skipped without it, and stop each request before it is sent.
"""

import contextlib
import http.client
import io
import ipaddress
import json
import os
import pathlib
import sys
import threading
import unittest
from http.server import HTTPServer
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fakes  # noqa: E402

try:
    import boto3
    from botocore.awsrequest import AWSResponse
    from botocore.exceptions import EndpointConnectionError, ReadTimeoutError, SSLError
except ImportError:  # the other tests need only Python
    boto3 = None

agent = fakes.load("agent_main", fakes.ROOT / "agent" / "main.py")
tool = fakes.tool


def request(text="Can we book the food walk for two on Saturday at 3?", history=None, tier="subscriber"):
    return {
        "reader": {"id": "rd-ann", "firstName": "Ann", "tier": tier},
        "message": {"id": "<m1@example.com>", "subject": "Re: This month at AnyCompany City Tours", "text": text},
        "history": history or [],
        "now": fakes.NOW.isoformat(),
    }


def reply(text, kind):
    return [{"reasoningContent": {"reasoningText": {"text": ""}}}, tool("send_reply", {"reply": text, "request": kind})]


class ToolLoopTest(unittest.TestCase):
    def test_books_through_the_tools_for_the_requests_reader(self):
        store = fakes.MemoryStore()
        model = fakes.FakeBedrock([
            [tool("check_availability", {"tourId": "market-food-walk-boston", "date": "2026-11-21", "partySize": 2})],
            [tool("book_tour", {"tourId": "market-food-walk-boston", "startsAt": "2026-11-21T15:00", "partySize": 2})],
            reply("Hello Ann, you are booked.", "booking"),
        ])
        result = agent.answer(request(), bedrock=model, store=store, sender_authenticated=True)

        self.assertEqual(result["request"], "booking")
        self.assertEqual(len(result["bookingIds"]), 1)
        self.assertEqual(store.get_booking(result["bookingIds"][0])["readerId"], "rd-ann")
        self.assertEqual(len(model.calls), 3)
        # The second call carries the result of the first tool call.
        tool_result = model.calls[1]["messages"][-1]["content"][0]["toolResult"]
        self.assertEqual(tool_result["toolUseId"], "t-check_availability")
        self.assertEqual(len(tool_result["content"][0]["json"]["departures"]), 4)

    def test_a_reply_written_beside_other_tool_calls_is_not_sent(self):
        store = fakes.MemoryStore()
        store._departures[("market-food-walk-boston", "2026-11-21T15:00")]["seatsLeft"] = 0
        model = fakes.FakeBedrock([
            [tool("book_tour", {"tourId": "market-food-walk-boston", "startsAt": "2026-11-21T15:00", "partySize": 2}),
             tool("send_reply", {"reply": "You are booked!", "request": "booking"})],
            reply("Sorry, the 15:00 walk is full. The 10:00 one has room.", "booking"),
        ])
        result = agent.answer(request(), bedrock=model, store=store, sender_authenticated=True)

        self.assertEqual(result["reply"], "Sorry, the 15:00 walk is full. The 10:00 one has room.")
        self.assertEqual(result["bookingIds"], [])
        statuses = [block["toolResult"].get("status") for block in model.calls[1]["messages"][-1]["content"]]
        self.assertEqual(statuses, [None, "error"])

    def test_a_text_answer_goes_to_a_person(self):
        model = fakes.FakeBedrock([[{"text": "The food walk takes three hours."}]])
        result = agent.answer(request("How long is the food walk?"), bedrock=model, store=fakes.MemoryStore())
        self.assertEqual(result, {"reply": "The food walk takes three hours.", "request": "other", "tier": "subscriber",
                                  "bookingIds": [], "consulted": []})

    def test_a_blank_reply_becomes_the_fallback(self):
        model = fakes.FakeBedrock([reply("   ", "question")])
        result = agent.answer(request(), bedrock=model, store=fakes.MemoryStore())
        self.assertEqual((result["reply"], result["request"]), (agent.FALLBACK_REPLY, "other"))

    def test_stops_after_the_call_budget(self):
        model = fakes.FakeBedrock([[tool("list_tours", {})]] * (agent.MAX_MODEL_CALLS + 2))
        result = agent.answer(request(), bedrock=model, store=fakes.MemoryStore())
        self.assertEqual(len(model.calls), agent.MAX_MODEL_CALLS)
        self.assertEqual(result["reply"], agent.FALLBACK_REPLY)

    def test_prompt_carries_the_date_name_and_history(self):
        model = fakes.FakeBedrock([reply("Hello Ann.", "question")])
        history = [{"role": "reader", "text": "Is the food walk vegetarian?"},
                   {"role": "agent", "text": "Yes, every stop has a vegetarian tasting."}]
        agent.answer(request("Great, book it for two.", history), bedrock=model, store=fakes.MemoryStore())

        system = model.calls[0]["system"][0]["text"]
        self.assertIn("Friday 2026-11-20, 09:00 in Boston (America/New_York)", system)
        self.assertIn("Friday 2026-11-20, 15:00 in Paris (Europe/Paris)", system)
        self.assertIn("first name is Ann", system)
        self.assertIn("their tier is subscriber", system)
        user = model.calls[0]["messages"][0]["content"][0]["text"]
        self.assertIn("--- Reader:\nIs the food walk vegetarian?", user)
        self.assertTrue(user.endswith("Great, book it for two."))
        self.assertEqual(len(model.calls[0]["messages"]), 1)

    def test_the_prompt_sends_a_question_no_source_answers_to_a_person(self):
        model = fakes.FakeBedrock([reply("I don't know. A member of the team can help.", "other")])
        agent.answer(request("Is there parking near the Boston food walk?"), bedrock=model, store=fakes.MemoryStore())

        system = model.calls[0]["system"][0]["text"]
        self.assertIn("write that you do not know and that a member of the team can help, and set request to other", system)
        self.assertIn("- question: questions about tours that your sources answer,", system)
        self.assertIn("- other: anything else, including a question your sources don't answer.", system)


class TierLoopTest(unittest.TestCase):
    def test_a_reader_who_joins_mid_answer_books_at_the_member_price(self):
        store = fakes.MemoryStore()
        joined = []
        model = fakes.FakeBedrock([
            [tool("join_club", {"firstName": "Ann", "homeCity": "Seattle", "interests": ["food"], "consent": True})],
            [tool("book_tour", {"tourId": "market-food-walk-boston", "startsAt": "2026-11-21T18:30", "partySize": 2})],
            reply("Welcome to the club, Ann. You are booked on the 18:30 walk.", "join"),
        ])
        result = agent.answer(request("Join the club and book the 18:30 walk for two.", tier="guest"),
                              bedrock=model, store=store, membership=joined.append, sender_authenticated=True)

        self.assertEqual((result["tier"], result["request"]), ("member", "join"))
        self.assertEqual(joined, [{"firstName": "Ann", "homeCity": "Seattle", "interests": ["food"]}])
        self.assertEqual(store.get_booking(result["bookingIds"][0])["totalUsd"], "142.20")

    def test_a_requested_issue_goes_through_the_callback_and_the_request_is_newsletter(self):
        store = fakes.MemoryStore()
        store.issues = [fakes.BOSTON_ISSUE]
        sent = []
        model = fakes.FakeBedrock([
            [tool("send_issue", {"issueId": "boston-01"})],
            reply("Hello, the Boston issue is on its way to you.", "newsletter"),
        ])
        result = agent.answer(request("Please send me the Boston issue.", tier="guest"), bedrock=model, store=store,
                              send_issue=lambda issue_id, tier, tour_items: sent.append((issue_id, tier)) or {"sent": True},
                              sender_authenticated=True)

        self.assertEqual(sent, [("boston-01", "guest")])
        self.assertEqual(result["request"], "newsletter")
        self.assertIn("send_issue:boston-01", result["consulted"])

    def test_the_prompt_gives_the_issue_request_address_or_says_there_is_none(self):
        for address, expected in (("", "There is no issue request address."),
                                  ("newsletter@tours.example.com", "The issue request address is newsletter@tours.example.com.")):
            with self.subTest(address=address):
                saved, agent.REQUEST_ADDRESS = agent.REQUEST_ADDRESS, address
                try:
                    model = fakes.FakeBedrock([reply("Hello Ann.", "newsletter")])
                    agent.answer(request("Send this to my friend bruce@example.net."), bedrock=model,
                                 store=fakes.MemoryStore())
                finally:
                    agent.REQUEST_ADDRESS = saved
                self.assertIn(expected, model.calls[0]["system"][0]["text"])

    def test_the_deadline_stops_the_loop_before_a_model_call_that_would_overrun(self):
        model = fakes.FakeBedrock([[tool("list_tours", {})]] * 5)
        now = [0.0]

        def clock():
            now[0] += 10.0  # each check of the clock is ten seconds later
            return now[0]

        # The checks at 10 and 20 seconds leave 30 and 20 seconds, enough for a call. The check at
        # 30 seconds leaves 10, less than a model call may take.
        result = agent.answer(request(), bedrock=model, store=fakes.MemoryStore(), deadline=40.0, clock=clock)
        self.assertEqual(result["reply"], agent.FALLBACK_REPLY)
        self.assertEqual(result["consulted"][-1], "deadline")
        self.assertEqual(len(model.calls), 2)

    def test_issue_seconds_is_the_ses_timeouts_and_one_model_call(self):
        # The time left is checked last just before SES gets the email, or before the second try of a
        # throttled send, so what follows is one SendEmail attempt and one model call. The timeouts
        # limit each part of the attempt, so the attempt can take longer than their sum.
        ses = fakes.issue_sender.SES_CLIENT_CONFIG
        self.assertEqual(ses["retries"], {"total_max_attempts": 1})
        self.assertEqual(agent.inbound.ISSUE_SECONDS,
                         ses["connect_timeout"] + ses["read_timeout"] + agent.MODEL_CALL_SECONDS)


class BedrockError(Exception):
    """A Bedrock error response, as botocore's ClientError carries it."""

    def __init__(self, code, message="The request failed."):
        super().__init__(f"An error occurred ({code}) when calling the Converse operation: {message}")
        self.response = {"Error": {"Code": code, "Message": message}}


class Throttled(BedrockError):
    """Bedrock's refusal of a call over the account's quota."""

    def __init__(self):
        super().__init__("ThrottlingException", "Too many requests, please wait before trying again.")


class RefusingBedrock(fakes.FakeBedrock):
    """FakeBedrock that raises the errors it is given, one for each of the first calls."""

    def __init__(self, turns, errors):
        super().__init__(turns)
        self.errors = list(errors)
        self.attempts = 0

    def converse(self, **kwargs):
        self.attempts += 1
        if self.errors:
            raise self.errors.pop(0)
        return super().converse(**kwargs)


class ModelRetryTest(unittest.TestCase):
    def test_a_throttled_model_call_is_made_once_more_after_a_wait(self):
        model = RefusingBedrock([reply("Hello Ann.", "question")], [Throttled()])
        with mock.patch.object(fakes.throttling.time, "sleep") as sleep:
            result = agent.answer(request(), bedrock=model, store=fakes.MemoryStore(), deadline=100.0,
                                  clock=lambda: 50.0)
        self.assertEqual((result["reply"], model.attempts), ("Hello Ann.", 2))
        sleep.assert_called_once_with(fakes.throttling.WAIT_SECONDS)

    def test_a_throttled_model_call_isnt_made_again_without_time_for_it_after_the_wait(self):
        model = RefusingBedrock([reply("Hello Ann.", "question")], [Throttled()])
        # 15.5 seconds left before the first call, enough for it. The wait moves the clock on by its
        # length, so 14.5 are left after it: only a check made after the wait refuses.
        now = [84.5]

        def wait(seconds):
            now[0] += seconds

        with mock.patch.object(fakes.throttling.time, "sleep", side_effect=wait) as sleep, \
                self.assertRaises(Throttled):
            agent.answer(request(), bedrock=model, store=fakes.MemoryStore(), deadline=100.0,
                         clock=lambda: now[0])
        self.assertEqual(model.attempts, 1)
        sleep.assert_called_once_with(fakes.throttling.WAIT_SECONDS)

    def test_a_model_call_bedrock_failed_with_a_retryable_error_is_made_once_more(self):
        for code in ("InternalServerException", "ServiceUnavailableException", "ModelNotReadyException"):
            with self.subTest(code=code):
                model = RefusingBedrock([reply("Hello Ann.", "question")], [BedrockError(code)])
                with mock.patch.object(fakes.throttling.time, "sleep") as sleep:
                    result = agent.answer(request(), bedrock=model, store=fakes.MemoryStore(), deadline=100.0,
                                          clock=lambda: 50.0)
                self.assertEqual((result["reply"], model.attempts), ("Hello Ann.", 2))
                sleep.assert_called_once_with(fakes.throttling.WAIT_SECONDS)

    def test_a_model_call_that_got_another_error_isnt_made_again(self):
        for error in (TimeoutError("Read timed out."), BedrockError("ModelTimeoutException"),
                      BedrockError("ModelErrorException"), BedrockError("ValidationException")):
            with self.subTest(error=error):
                model = RefusingBedrock([reply("Hello Ann.", "question")], [error])
                with mock.patch.object(fakes.throttling.time, "sleep") as sleep, self.assertRaises(type(error)):
                    agent.answer(request(), bedrock=model, store=fakes.MemoryStore())
                self.assertEqual(model.attempts, 1)
                sleep.assert_not_called()


class Body:
    """A canned response body, read the way botocore reads one from the connection."""

    def __init__(self, data):
        self.data = data

    def stream(self, **_kwargs):
        yield self.data


@unittest.skipIf(boto3 is None, "boto3 is not installed")
class ModelClientTest(unittest.TestCase):
    """The Bedrock client main.answer makes when it is given none, stopped before each request leaves."""

    def test_a_model_call_with_no_response_is_made_once(self):
        session = fakes.offline_session()
        attempts, clients = [], []

        def time_out(request, **_kwargs):
            # As if the model took longer than the read timeout to answer.
            attempts.append(request.url)
            raise ReadTimeoutError(endpoint_url=request.url)

        def client(service_name, **kwargs):
            made = session.client(service_name, **kwargs)
            made.meta.events.register("before-send.bedrock-runtime.Converse", time_out)
            clients.append(made)
            return made

        with mock.patch.object(boto3, "client", client), self.assertRaises(ReadTimeoutError):
            agent.answer(request(), store=fakes.MemoryStore(), deadline=100.0, clock=lambda: 50.0)

        self.assertEqual(len(attempts), 1)
        [made] = clients
        self.assertEqual((made.meta.config.read_timeout, made.meta.config.connect_timeout),
                         (agent.MODEL_CALL_SECONDS, 5))

    def test_a_model_call_after_a_503_no_connection_or_a_tls_error_is_made_once_more(self):
        session = fakes.offline_session()
        content = [tool("send_reply", {"reply": "Hello Ann.", "request": "question"})]
        answered = {"output": {"message": {"role": "assistant", "content": content}}, "stopReason": "tool_use",
                    "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2}, "metrics": {"latencyMs": 1}}

        def unavailable(request):
            return AWSResponse(request.url, 503, {"Content-Type": "application/json",
                                                  "x-amzn-ErrorType": "ServiceUnavailableException"},
                               Body(json.dumps({"message": "Bedrock is unable to process your request."}).encode()))

        def not_connected(request):
            raise EndpointConnectionError(endpoint_url=request.url)

        def tls_error(request):
            # A botocore SSLError is a ConnectionError, which main._retry_model_error accepts.
            raise SSLError(endpoint_url=request.url, error="[SSL] record layer failure (_ssl.c:2580)")

        for first in (unavailable, not_connected, tls_error):
            with self.subTest(first=first.__name__):
                attempts = []

                def respond(request, **_kwargs):
                    # Stopped before it leaves: the first fails, the second gets the model's answer.
                    attempts.append(request.url)
                    if len(attempts) == 1:
                        return first(request)
                    return AWSResponse(request.url, 200, {"Content-Type": "application/json"},
                                       Body(json.dumps(answered).encode()))

                def client(service_name, **kwargs):
                    made = session.client(service_name, **kwargs)
                    made.meta.events.register("before-send.bedrock-runtime.Converse", respond)
                    return made

                with mock.patch.object(boto3, "client", client), \
                        mock.patch.object(fakes.throttling.time, "sleep") as sleep:
                    result = agent.answer(request(), store=fakes.MemoryStore(), deadline=100.0, clock=lambda: 50.0)

                self.assertEqual((result["reply"], len(attempts)), ("Hello Ann.", 2))
                sleep.assert_called_once_with(fakes.throttling.WAIT_SECONDS)


class NewsletterContextTest(unittest.TestCase):
    """The issue a reader replies to reaches the prompt, so the agent can talk about it."""

    def store(self):
        store = fakes.MemoryStore()
        store.issues = [fakes.BOSTON_ISSUE]
        return store

    def test_the_issue_named_by_the_subject_is_in_the_prompt(self):
        model = fakes.FakeBedrock([reply("Hello Ann.", "question")])
        payload = {**request("Can you tell me more about the brick rowhouses?"),
                   "message": {"id": "<m1@example.com>", "text": "Can you tell me more about the brick rowhouses?",
                               "subject": "RE: Re: Boston by Feet, Bike, Bus, and Mostly by Tummy"}}
        agent.answer(payload, bedrock=model, store=self.store())
        system = model.calls[0]["system"][0]["text"]
        self.assertIn("replying to our newsletter issue 1 for Boston", system)
        self.assertIn("a slow walk past the brick rowhouses", system)

    def test_another_subject_adds_no_issue(self):
        model = fakes.FakeBedrock([reply("Hello Ann.", "question")])
        agent.answer(request(), bedrock=model, store=self.store())
        self.assertNotIn("replying to our newsletter issue", model.calls[0]["system"][0]["text"])

    def test_subject_prefixes_are_removed_in_several_languages(self):
        issues = [fakes.BOSTON_ISSUE]
        for subject in ("Re: Boston by Feet, Bike, Bus, and Mostly by Tummy",
                        "Fwd: RE: boston by feet, bike, bus, and mostly by tummy",
                        "AW: Boston by Feet, Bike, Bus, and Mostly by Tummy",
                        "Re[2]: Boston by Feet, Bike, Bus, and Mostly by Tummy"):
            with self.subTest(subject=subject):
                self.assertEqual(agent.issue_for_subject(issues, subject)["issueId"], "boston-01")
        self.assertIsNone(agent.issue_for_subject(issues, "Re: Boston"))


class RequestCheckTest(unittest.TestCase):
    def test_refuses_a_reply_action_event(self):
        # The SES event goes to inbound.handle, which builds the request.
        with self.assertRaises(agent.BadRequest):
            agent.read_request({"Records": [{"ses": {}}]})

    def test_refuses_a_request_without_reader_tier_message_or_time(self):
        for broken in ({**request(), "reader": {}}, {**request(), "reader": {"id": "rd-ann", "tier": "vip"}},
                       {**request(), "message": {}}, {**request(), "now": "soon"}):
            with self.assertRaises(agent.BadRequest):
                agent.read_request(broken)

    def test_refuses_a_time_without_an_offset(self):
        # Tours run in more than one time zone, so a time with no offset is ambiguous.
        with self.assertRaises(agent.BadRequest):
            agent.read_request({**request(), "now": "2026-11-20T09:00:00"})

    def test_keeps_only_well_formed_recent_history(self):
        history = [{"role": "reader", "text": str(i)} for i in range(20)] + [{"role": "system", "text": "x"}, "junk"]
        checked = agent.read_request(request(history=history))
        self.assertEqual(len(checked["history"]), agent.MAX_HISTORY_ENTRIES - 2)
        self.assertTrue(all(entry["role"] == "reader" for entry in checked["history"]))


class EndpointTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), agent.AgentHandler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def request(self, method, path, body=None, headers=None):
        """The status and JSON body of the agent's answer."""
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=30)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def post(self, body):
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        return self.request("POST", "/invocations", data, {"Content-Type": "application/json"})

    def test_ping(self):
        self.assertEqual(self.request("GET", "/ping"), (200, {"status": "Healthy"}))

    def test_the_agent_listens_only_on_this_computer_unless_agent_host_says_otherwise(self):
        for environ, listens in (({}, lambda host: ipaddress.ip_address(host).is_loopback),
                                 ({"AGENT_HOST": "192.0.2.10"}, lambda host: host == "192.0.2.10")):
            others = {key: value for key, value in os.environ.items() if key != "AGENT_HOST"}
            with self.subTest(environ=environ), mock.patch.dict(os.environ, {**others, **environ}, clear=True), \
                    mock.patch.dict(sys.modules), mock.patch.object(sys, "path", list(sys.path)):
                self.assertTrue(listens(fakes.load("agent_main_again", fakes.ROOT / "agent" / "main.py").HOST))

    def test_a_ping_is_not_logged(self):
        logged = io.StringIO()
        with contextlib.redirect_stderr(logged):
            self.request("GET", "/ping")
            self.post(b"not json")
        self.assertNotIn("/ping", logged.getvalue())
        self.assertIn("POST /invocations", logged.getvalue())

    def test_a_body_that_is_not_an_ses_event_gets_400(self):
        status, body = self.post(request())
        self.assertEqual(status, 400)
        self.assertIn("SES events", body["error"])

    def test_an_ses_event_without_a_message_id_gets_400(self):
        status, body = self.post({"Records": [{"eventSource": "aws:ses", "ses": {}}]})
        self.assertEqual(status, 400)
        self.assertIn("message ID", body["error"])

    def test_body_that_is_not_json_gets_400(self):
        self.assertEqual(self.post(b"not json")[0], 400)


if __name__ == "__main__":
    unittest.main()
