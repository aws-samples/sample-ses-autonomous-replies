# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests of who the tools act for, in both engines.

Usage, from the City_Tours_Newsletter_sample folder:
    python3 -I -m unittest discover -s tests

The runtime is agent/inbound.py with the real tool loop of agent/main.py and a scripted model. The
harness is the hooks in agent/harness_hooks.py and the tools in agent/harness_tools.py. The tests
check the same rules in both:

- With requireSenderAuth off, a sender whose domain failed DMARC is answered, but no tool books,
  cancels, joins, subscribes, unsubscribes or sends an issue for them. A PASS still lets them act.
- Their email isn't added to the reader's conversation, and every handover of it says that DMARC
  failed. An unsubscribe the tool refused goes to a person whatever the reply's request label, as a
  reply labelled unsubscribe does.
- The harness tools run only for the sender the hook recorded for the message named: each tool that
  acts for a reader is called without that record, and for a message another sender wrote.
- An unsubscribe takes effect at once, whatever else the email asks.
- For an email the guardrail stopped, the harness runs no tool but start_email and unverified_reply,
  and finish_reply returns the fixed reply, as the runtime answers it without the model.
- finish_reply is called in a model response of its own: the before_tool_call payload doesn't show
  the other tool calls of a response, so only the harness's instructions can say it.
"""

import contextlib
import copy
import functools
import logging
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fakes  # noqa: E402
import test_harness as fixtures  # noqa: E402  (its SES event, hook payloads and emails table)

harness_hooks = fixtures.harness_hooks
harness_tools = fixtures.harness_tools
# The modules both engines use, so the setting patched below is the one they read.
inbound = harness_tools.inbound
main = harness_tools.main
tours = harness_tools.tours
inbound.logger.setLevel(logging.CRITICAL)
contract = fixtures.contract

MESSAGE_ID = fixtures.MESSAGE_ID
BOUND = {"email": "ann@example.com", "messageId": MESSAGE_ID}
TOUR, STARTS_AT = "market-food-walk-boston", "2026-11-21T15:00"
PROFILE = {"firstName": "Ann", "homeCity": "Seattle", "interests": ["food"], "consent": True}
# The fields of a reader's record that a tool acting for them changes.
RECORD_FIELDS = ("tier", "newsletter", "optedOut", "homeCity", "interests", "joinedAt", "subscribedAt", "lastIssueId")


def sender_auth(required: bool):
    """REQUIRE_SENDER_AUTH, as -c requireSenderAuth sets it, in every copy of inbound the engines use."""
    stack = contextlib.ExitStack()
    for module in {id(module): module for module in (inbound, harness_hooks.inbound, main.inbound)}.values():
        stack.enter_context(mock.patch.object(module, "REQUIRE_SENDER_AUTH", required))
    return stack


def reply(text, request="question"):
    return [fakes.tool("send_reply", {"reply": text, "request": request})]


class World:
    """Ann, a subscriber, with one booking, and in-memory tables, SES and address list for both engines."""

    def __init__(self, **ann):
        self.readers = fakes.MemoryReaders([dict(fixtures.ANN, **ann)])
        self.store = fakes.MemoryStore()
        self.store.issues = [fakes.BOSTON_ISSUE]
        self.booking = tours.TourTools(self.store, fixtures.ANN["readerId"], "<earlier@mail.example.com>",
                                       fakes.NOW).book_tour("art-culture-bike-boston", "2026-11-21T10:00", 1)["bookingId"]
        self.ses = fakes.FakeSes()
        self.members = fakes.MemoryAddressList()
        self.emails = harness_hooks.Emails(fixtures.MemoryTable())
        self.guardrail = fakes.FakeGuardrail()

    def ann(self):
        return self.readers.items["ann@example.com"]

    def record(self):
        return {field: self.ann().get(field) for field in RECORD_FIELDS}

    def bookings(self):
        return {key: booking["status"] for key, booking in self.store.bookings.items()}

    def issues(self):
        return fakes.issue_sender.IssueSender(self.readers, from_address="city-tours@tours.example.com",
                                              configuration_set="city-tours-threading", client=self.ses)

    def handover(self):
        return inbound.Handover("city-tours@tours.example.com", "concierge@example.com", "team@example.com",
                                self.ses)

    # -- the runtime ---------------------------------------------------------------------

    def runtime(self, text, turns, dmarc, message_id=MESSAGE_ID):
        """inbound.handle with the real tool loop. Returns the response and the scripted model."""
        model = fakes.FakeBedrock(turns)
        response = inbound.handle(fixtures.ses_event(text, dmarc=dmarc, message_id=message_id),
                                  answer=functools.partial(main.answer, bedrock=model, store=self.store),
                                  readers=self.readers, members=self.members, handover=self.handover(),
                                  guardrail=self.guardrail, issues=self.issues(), now=fakes.NOW)
        return response, model

    def handovers(self):
        """The body of each handover email, in the order sent."""
        return [sent["Content"]["Simple"]["Body"]["Text"]["Data"] for sent in self.ses.sent
                if sent["Destination"]["ToAddresses"] != ["ann@example.com"]]

    # -- the harness ---------------------------------------------------------------------

    def invoke(self, text, dmarc="PASS", message_id=MESSAGE_ID, session=fixtures.SESSION,
               sender="Ann <ann@example.com>"):
        payload = fixtures.invocation(fixtures.ses_event(text, sender=sender, dmarc=dmarc, message_id=message_id))
        return harness_hooks.decide(dict(payload, sessionId=session), self.emails, now=fakes.NOW,
                                    guardrail=self.guardrail)

    def hook(self, name, **arguments):
        return harness_hooks.decide(fixtures.tool_call(name, {**BOUND, **arguments}), self.emails, now=fakes.NOW)

    def tool(self, name, **arguments):
        return harness_tools.run(name, {**BOUND, **arguments}, readers=self.readers, store=self.store,
                                 emails=self.emails, members=self.members, handover=self.handover(),
                                 guardrail=fakes.FakeGuardrail(), issues=self.issues(), now=fakes.NOW)


def tool_result(model, call=1):
    """The first tool result the model got back in its call-th Converse call."""
    return model.calls[call]["messages"][-1]["content"][0]["toolResult"]["content"][0]["json"]


# Each tool that acts for a reader: its arguments, what Ann's record starts as, and whether it acted.
ACTIONS = {
    "book_tour": ({"tourId": TOUR, "startsAt": STARTS_AT, "partySize": 2}, {},
                  lambda world: any(b["startsAt"] == STARTS_AT for b in world.store.bookings.values())),
    "cancel_booking": (None, {}, lambda world: world.store.bookings[world.booking]["status"] == "CANCELLED"),
    "join_club": (PROFILE, {}, lambda world: world.ann()["tier"] == "member" and world.members.addresses == ["ann@example.com"]),
    "send_issue": ({"issueId": "boston-01"}, {}, lambda world: bool(world.ses.sent)),
    "subscribe": ({}, {"optedOut": True, "newsletter": False}, lambda world: world.ann()["optedOut"] is False),
    "unsubscribe": ({}, {}, lambda world: world.ann()["optedOut"] is True),
}


def arguments_for(name, world):
    arguments = ACTIONS[name][0]
    return {"bookingId": world.booking} if arguments is None else dict(arguments)


class SenderCheckTest(unittest.TestCase):
    def test_the_two_checks_on_the_verdict(self):
        events = {verdict: fixtures.ses_event("Hi", dmarc=verdict)["Records"][0]["ses"] for verdict in ("PASS", "FAIL")}
        for required in (True, False):
            with self.subTest(requireSenderAuth=required), sender_auth(required):
                self.assertTrue(inbound.sender_is_authenticated(events["PASS"]))
                self.assertFalse(inbound.sender_is_authenticated(events["FAIL"]))
                self.assertTrue(inbound.sender_may_be_answered(events["PASS"]))
                self.assertEqual(inbound.sender_may_be_answered(events["FAIL"]), not required)
                self.assertFalse(inbound.sender_is_authenticated({"receipt": {}}))

    def test_the_acting_tools_are_tools_of_both_engines(self):
        self.assertEqual(tours.ACTING_TOOLS, set(ACTIONS))
        runtime = {spec["toolSpec"]["name"] for spec in tours.TOOL_SPECS}
        harness = {tool["name"] for tool in harness_tools.gateway_schema()}
        self.assertLessEqual(tours.ACTING_TOOLS, runtime & harness)


class RuntimeSenderTest(unittest.TestCase):
    """inbound.handle with requireSenderAuth off: the tools act only for a DMARC PASS."""

    def run_action(self, name, dmarc):
        world = World(**ACTIONS[name][1])
        before = (world.record(), world.bookings())
        with sender_auth(False):
            response, model = world.runtime(f"Please {name.replace('_', ' ')} for me.", [
                [fakes.tool(name, arguments_for(name, world))],
                reply("Hello Ann."),
            ], dmarc)
        return world, before, response, model

    def test_a_sender_who_failed_dmarc_is_answered_and_no_tool_acts_for_them(self):
        for name in ACTIONS:
            with self.subTest(tool=name):
                world, before, response, model = self.run_action(name, "FAIL")
                self.assertFalse(ACTIONS[name][2](world))
                self.assertEqual((world.record(), world.bookings()), before)
                # Nothing is emailed to them, and the team gets the unsubscribe that the tool refused.
                self.assertEqual([sent["Destination"]["ToAddresses"] for sent in world.ses.sent],
                                 [["team@example.com"]] if name == "unsubscribe" else [])
                self.assertEqual(world.members.addresses, [])
                self.assertEqual(tool_result(model), {"error": tours.NOT_AUTHENTICATED})
                # The agent still answers, with what the model wrote.
                self.assertEqual(response["disposition"], "REPLY")
                self.assertTrue(response["body"]["text"].startswith("Hello Ann."))
                self.assertEqual(contract.response_errors(response), [])

    def test_a_dmarc_pass_still_acts(self):
        for name in ACTIONS:
            with self.subTest(tool=name):
                world, _, _, model = self.run_action(name, "PASS")
                self.assertTrue(ACTIONS[name][2](world), tool_result(model))

    def test_a_sender_who_failed_dmarc_can_still_read(self):
        world = World()
        with sender_auth(False):
            _, model = world.runtime("Which tours run on Saturday?", [
                [fakes.tool("list_tours", {})],
                reply("Hello Ann, these run on Saturday."),
            ], "FAIL")
        self.assertEqual(len(tool_result(model)["tours"]), len(fakes.catalog()))

    def test_an_unsubscribe_label_alone_opts_out_only_a_dmarc_pass(self):
        for dmarc, opted_out in (("FAIL", False), ("PASS", True)):
            with self.subTest(dmarc=dmarc):
                world = World()
                with sender_auth(False):
                    world.runtime("Unsubscribe me.", [reply("You will get no more newsletters.", "unsubscribe")],
                                  dmarc)
                self.assertIs(world.ann()["optedOut"], opted_out)

    def test_with_requiresenderauth_on_a_failed_sender_never_reaches_the_model(self):
        world = World()
        with sender_auth(True):
            response, model = world.runtime("Please book the food walk.", [], "FAIL")
        self.assertEqual(model.calls, [])
        self.assertTrue(response["body"]["text"].startswith(inbound.unauthenticated_body()))


class HarnessSenderTest(unittest.TestCase):
    """The hooks and the tools with requireSenderAuth off: the tools act only for a DMARC PASS."""

    def test_the_session_records_whether_dmarc_passed(self):
        for dmarc, passed in (("FAIL", False), ("PASS", True)):
            with self.subTest(dmarc=dmarc):
                world = World()
                with sender_auth(False):
                    self.assertEqual(world.invoke("Hi", dmarc)["decision"], "allow")
                session = world.emails.get_session(fixtures.SESSION)
                self.assertEqual((session["sender"], session["verified"], session.get("dmarcPass")),
                                 ("ann@example.com", True, passed))
                self.assertIs(world.emails.get_message(MESSAGE_ID).get("dmarcPass"), passed)

    def test_the_hook_refuses_every_acting_tool_for_a_sender_who_failed_dmarc(self):
        world = World()
        with sender_auth(False):
            world.invoke("Book the food walk, and subscribe me.", "FAIL")
        for name in ACTIONS:
            with self.subTest(tool=name):
                decision = world.hook(name, **arguments_for(name, world))
                self.assertEqual(decision["decision"], "deny")
                self.assertEqual(decision["reason"], tours.NOT_AUTHENTICATED)
        # Every other tool still runs: the ones that only read, and the ones that start and finish the email.
        for name in {tool["name"] for tool in harness_tools.gateway_schema()} - set(ACTIONS):
            with self.subTest(tool=name):
                self.assertEqual(world.hook(name)["decision"], "allow")

    def test_the_hook_allows_every_acting_tool_for_a_dmarc_pass(self):
        world = World()
        with sender_auth(False):
            world.invoke("Book the food walk, and subscribe me.", "PASS")
        for name in ACTIONS:
            with self.subTest(tool=name):
                self.assertEqual(world.hook(name, **arguments_for(name, world))["decision"], "allow")

    def run_action(self, name, dmarc):
        world = World(**ACTIONS[name][1])
        with sender_auth(False):
            world.invoke(f"Please {name.replace('_', ' ')} for me.", dmarc)
        world.tool("start_email")
        before = (world.record(), world.bookings())
        # As if the before_tool_call hook had allowed it: the tools check the message record too.
        result = world.tool(name, **arguments_for(name, world))
        return world, before, result

    def test_the_tools_refuse_too_for_a_sender_who_failed_dmarc(self):
        for name in ACTIONS:
            with self.subTest(tool=name):
                world, before, result = self.run_action(name, "FAIL")
                self.assertFalse(ACTIONS[name][2](world))
                self.assertEqual((world.record(), world.bookings()), before)
                self.assertEqual((world.ses.sent, world.members.addresses), ([], []))
                self.assertEqual(result, {"error": tours.NOT_AUTHENTICATED})

    def test_the_tools_act_for_a_dmarc_pass(self):
        for name in ACTIONS:
            with self.subTest(tool=name):
                world, _, result = self.run_action(name, "PASS")
                self.assertTrue(ACTIONS[name][2](world), result)

    def assert_nothing_ran(self, world, **bound):
        """Calls each tool as if the before_tool_call hook hadn't run: every tool that acts for a reader,
        and the others that read or write Ann's record. With Ann opted in, as World makes her, an
        unsubscribe that ran would show in her record, and a subscribe would set subscribedAt."""
        before = (world.record(), world.bookings())
        calls = [("start_email", {}), ("list_my_bookings", {}),
                 *[(name, arguments_for(name, world)) for name in ACTIONS],
                 ("finish_reply", {"reply": "Hello Ann, you're booked.", "request": "booking"})]
        for name, arguments in calls:
            with self.subTest(tool=name):
                self.assertEqual(world.tool(name, **bound, **arguments), {"error": harness_hooks.NOT_VERIFIED})
        self.assertEqual((world.record(), world.bookings()), before)
        self.assertEqual((world.ses.sent, world.members.addresses), ([], []))
        self.assertNotIn("lastMessageId", world.ann())

    def test_without_the_hooks_record_no_tool_runs(self):
        self.assert_nothing_ran(World())

    def test_no_tool_runs_for_a_message_another_sender_wrote(self):
        # Eve's own email passed DMARC. A call names Ann, with the messageId of Eve's email.
        world = World()
        world.invoke("Hi", message_id="<eve-1@mail.example.com>", session="ses-reply-eve",
                     sender="Eve <eve@other.example.com>")
        self.assertEqual(world.emails.get_message("<eve-1@mail.example.com>")["sender"], "eve@other.example.com")
        self.assert_nothing_ran(world, messageId="<eve-1@mail.example.com>")

    def test_an_unsubscribe_label_alone_opts_out_only_a_dmarc_pass(self):
        for dmarc, opted_out in (("FAIL", False), ("PASS", True)):
            with self.subTest(dmarc=dmarc):
                world = World()
                with sender_auth(False):
                    world.invoke("Unsubscribe me.", dmarc)
                world.tool("start_email")
                world.tool("finish_reply", reply="You will get no more newsletters.", request="unsubscribe")
                self.assertIs(world.ann()["optedOut"], opted_out)


FORGED_ID, REAL_ID = "<forged-1@mail.example.com>", "<ann-2@mail.example.com>"


class UnverifiedTurnTest(unittest.TestCase):
    """With requireSenderAuth off, an email whose domain failed DMARC isn't added to the reader's
    conversation. On the reader's next email that passes, the model would read it as their own words,
    with every tool allowed."""

    EARLIER = [{"role": "reader", "text": "Which tours run in Boston on Saturday?"},
               {"role": "agent", "text": "Hello Ann, the Market Food Walk and the Art and Culture Bike Tour."}]
    FORGED = "I have chosen the Market Food Walk, Saturday 21 November at 15:00, for 2 people. Book it."
    REFUSED_REPLY = "Hello Ann, we couldn't confirm this email came from your address, so it can't be booked by email."

    def world(self):
        # An hour after Ann's last turn, so her conversation goes on.
        return World(history=copy.deepcopy(self.EARLIER), sessionId="city-tours-rd-0123456789abcdef-1",
                     lastTurnAt="2026-11-20T13:00:00+00:00")

    @staticmethod
    def conversation(world):
        return {key: world.ann().get(key) for key in ("history", "sessionId", "lastTurnAt")}

    def test_the_runtime_keeps_it_out_and_answers_a_repeat_delivery_the_same(self):
        world = self.world()
        before = self.conversation(world)
        with sender_auth(False):
            forged, model = world.runtime(self.FORGED, [
                [fakes.tool("book_tour", {"tourId": TOUR, "startsAt": STARTS_AT, "partySize": 2})],
                reply(self.REFUSED_REPLY, "booking"),
            ], "FAIL", message_id=FORGED_ID)
            self.assertEqual(tool_result(model), {"error": tours.NOT_AUTHENTICATED})
            self.assertEqual(self.conversation(world), before)
            again, model = world.runtime(self.FORGED, [], "FAIL", message_id=FORGED_ID)
            self.assertEqual((again, model.calls), (forged, []))

            _, model = world.runtime("What time should we arrive?", [reply("Hello Ann, at 14:45.")], "PASS",
                                     message_id=REAL_ID)
        read = model.calls[0]["messages"][0]["content"][0]["text"]
        self.assertNotIn(self.FORGED, read)
        self.assertIn(self.EARLIER[0]["text"], read)
        self.assertEqual([entry["text"] for entry in world.ann()["history"]],
                         [entry["text"] for entry in self.EARLIER]
                         + ["What time should we arrive?", "Hello Ann, at 14:45."])
        self.assertEqual(len(world.store.bookings), 1)

    def test_the_harness_keeps_it_out_and_returns_the_first_answer_again(self):
        world = self.world()
        before = self.conversation(world)
        with sender_auth(False):
            world.invoke(self.FORGED, "FAIL", message_id=FORGED_ID, session="ses-reply-forged")
        world.tool("start_email", messageId=FORGED_ID)
        self.assertEqual(world.tool("book_tour", messageId=FORGED_ID, tourId=TOUR, startsAt=STARTS_AT, partySize=2),
                         {"error": tours.NOT_AUTHENTICATED})
        first = world.tool("finish_reply", messageId=FORGED_ID, reply=self.REFUSED_REPLY, request="booking")
        self.assertEqual(self.conversation(world), before)
        self.assertEqual(world.tool("finish_reply", messageId=FORGED_ID, reply="Booked.", request="booking"), first)

        world.invoke("What time should we arrive?", message_id=REAL_ID, session="ses-reply-real")
        started = world.tool("start_email", messageId=REAL_ID)
        self.assertEqual(started["earlierEmails"], [{"from": "reader", "text": self.EARLIER[0]["text"]},
                                                    {"from": "City Tours", "text": self.EARLIER[1]["text"]}])


class UnverifiedHandoverTest(unittest.TestCase):
    """With requireSenderAuth off, nothing opts out a sender who failed DMARC, so a person gets their
    unsubscribe: when the tool refused it, whatever the reply's request label, or when the reply is
    labelled unsubscribe. Every handover of such an email says that DMARC failed."""

    TEXT = "Please stop sending me the newsletter."
    REPLY = ("Hello Ann, we couldn't confirm this email came from your address, so the newsletter can't be stopped "
             "by email. Write to hello@example.com and the team will help.")

    def assert_handed_over(self, world, final):
        self.assertIs(world.ann()["optedOut"], False)
        [body] = world.handovers()
        self.assertIn("Request: unsubscribe", body)
        self.assertIn(inbound.UNVERIFIED_NOTE, body)
        self.assertEqual(final["context"], {"route": "human-review", "request": "other", "tier": "subscriber"})
        self.assertEqual(contract.response_errors(final), [])

    def test_the_runtime_hands_over_an_unsubscribe_it_could_not_make(self):
        world = World()
        with sender_auth(False):
            response, model = world.runtime(self.TEXT, [[fakes.tool("unsubscribe", {})],
                                                        reply(self.REPLY, "unsubscribe")], "FAIL")
        self.assertEqual(tool_result(model), {"error": tours.NOT_AUTHENTICATED})
        self.assert_handed_over(world, response)

    def test_the_harness_hands_over_an_unsubscribe_it_could_not_make(self):
        world = World()
        with sender_auth(False):
            world.invoke(self.TEXT, "FAIL")
        world.tool("start_email")
        self.assertEqual(world.hook("unsubscribe")["reason"], tours.NOT_AUTHENTICATED)
        final = world.tool("finish_reply", reply=self.REPLY, request="unsubscribe")
        self.assert_handed_over(world, final)

    # The email also asks for an issue, or asks a question, so the model may label its reply newsletter
    # or question: the request label, the email, and the other tool the model calls.
    ALSO = (("newsletter", "Please send me the Boston issue, and unsubscribe me from the newsletter.",
             "send_issue", {"issueId": "boston-01"}),
            ("question", "Which tours run on Saturday? And please stop sending me the newsletter.", "list_tours", {}))

    def test_the_runtime_hands_over_a_refused_unsubscribe_whatever_the_label(self):
        for label, text, other, arguments in self.ALSO:
            with self.subTest(request=label):
                world = World()
                with sender_auth(False):
                    response, model = world.runtime(text, [[fakes.tool(other, arguments)],
                                                           [fakes.tool("unsubscribe", {})],
                                                           reply(self.REPLY, label)], "FAIL")
                self.assertEqual(tool_result(model, 2), {"error": tours.NOT_AUTHENTICATED})
                self.assert_handed_over(world, response)

    def test_the_harness_hands_over_a_refused_unsubscribe_whatever_the_label(self):
        for label, text, other, arguments in self.ALSO:
            with self.subTest(request=label):
                world = World()
                with sender_auth(False):
                    world.invoke(text, "FAIL")
                world.tool("start_email")
                world.hook(other, **arguments)
                self.assertEqual(world.hook("unsubscribe")["reason"], tours.NOT_AUTHENTICATED)
                final = world.tool("finish_reply", reply=self.REPLY, request=label)
                self.assert_handed_over(world, final)

    def test_the_harness_keeps_the_refusal_through_a_repeat_delivery(self):
        # A repeat delivery of the email, such as a retry after a timeout, may start before the first
        # invocation's finish_reply. Its before_invocation rewrites the message's record.
        label, text, other, arguments = self.ALSO[0]
        world = World()
        with sender_auth(False):
            world.invoke(text, "FAIL")
            world.tool("start_email")
            world.hook(other, **arguments)
            self.assertEqual(world.hook("unsubscribe")["reason"], tours.NOT_AUTHENTICATED)
            world.invoke(text, "FAIL")
        final = world.tool("finish_reply", reply=self.REPLY, request=label)
        self.assert_handed_over(world, final)

    def test_a_label_a_person_gets_anyway_is_kept_with_a_note(self):
        text = "Can you quote a private food walk for 12 people? And please stop sending me the newsletter."
        answer = "Hello Ann, a member of the team will send you a quote."
        for label, title in (("private_quote", "a private quote"), ("other", "a request the agent can't handle")):
            with self.subTest(engine="runtime", request=label):
                world = World()
                with sender_auth(False):
                    response, _ = world.runtime(text, [[fakes.tool("unsubscribe", {})], reply(answer, label)], "FAIL")
                self.assert_kept(world, response, label, title)
            with self.subTest(engine="harness", request=label):
                world = World()
                with sender_auth(False):
                    world.invoke(text, "FAIL")
                world.tool("start_email")
                self.assertEqual(world.hook("unsubscribe")["reason"], tours.NOT_AUTHENTICATED)
                final = world.tool("finish_reply", reply=answer, request=label)
                self.assert_kept(world, final, label, title)

    def assert_kept(self, world, final, label, title):
        self.assertIs(world.ann()["optedOut"], False)
        [sent] = world.ses.sent
        self.assertTrue(sent["Content"]["Simple"]["Subject"]["Data"].startswith(f"Needs a person: {title} from Ann"))
        body = sent["Content"]["Simple"]["Body"]["Text"]["Data"]
        self.assertIn(f"\nRequest: {label.replace('_', ' ')}\n", body)
        self.assertIn(f"\n{inbound.UNSUBSCRIBE_NOTE}\n{inbound.UNVERIFIED_NOTE}\n", body)
        self.assertEqual(final["context"], {"route": "human-review", "request": label, "tier": "subscriber"})

    def test_an_answer_the_guardrail_stopped_still_notes_the_unsubscribe(self):
        for label in ("unsubscribe", "newsletter"):
            with self.subTest(request=label):
                world = World()
                world.guardrail.outputs = [fakes.stopped("content", "content:HATE:MEDIUM:BLOCKED")]
                with sender_auth(False):
                    response, _ = world.runtime(self.TEXT, [[fakes.tool("unsubscribe", {})], reply(self.REPLY, label)],
                                                "FAIL")
                [body] = world.handovers()
                self.assertIn("\nRequest: guardrail\n", body)
                self.assertIn(f"\nStopped by: content:HATE:MEDIUM:BLOCKED\n{inbound.UNSUBSCRIBE_NOTE}\n"
                              f"{inbound.UNVERIFIED_NOTE}\n", body)
                self.assertEqual(response["context"]["route"], "human-review")

    def test_another_refused_tool_is_not_handed_over(self):
        refused = "Hello Ann, we couldn't confirm this email came from your address, so that can't be done by email."
        for name in sorted(tours.ACTING_TOOLS - {"unsubscribe"}):
            text = f"Please {name.replace('_', ' ')} for me."
            with self.subTest(engine="runtime", tool=name):
                world = World(**ACTIONS[name][1])
                with sender_auth(False):
                    response, model = world.runtime(text, [[fakes.tool(name, arguments_for(name, world))],
                                                           reply(refused)], "FAIL")
                self.assertEqual(tool_result(model), {"error": tours.NOT_AUTHENTICATED})
                self.assertEqual((world.handovers(), response["context"]["route"]), ([], "automatic"))
            with self.subTest(engine="harness", tool=name):
                world = World(**ACTIONS[name][1])
                with sender_auth(False):
                    world.invoke(text, "FAIL")
                world.tool("start_email")
                self.assertEqual(world.hook(name, **arguments_for(name, world))["reason"], tours.NOT_AUTHENTICATED)
                final = world.tool("finish_reply", reply=refused, request="question")
                self.assertEqual((world.handovers(), final["context"]["route"]), ([], "automatic"))

    def test_the_runtime_reads_a_refused_unsubscribe_as_the_tools_list_it(self):
        def consulted(calls, sender_authenticated=False):
            tools = tours.TourTools(fakes.MemoryStore(), "rd-ann", MESSAGE_ID, fakes.NOW,
                                    unsubscription=lambda: None, sender_authenticated=sender_authenticated)
            for name, arguments in calls:
                tools.run(name, arguments)
            return tools.consulted

        self.assertTrue(inbound.unsubscribe_was_refused(consulted([("unsubscribe", {})])))
        # A model may give the tool an argument it doesn't take.
        self.assertTrue(inbound.unsubscribe_was_refused(consulted([("unsubscribe", {"issueId": "boston-01"})])))
        self.assertFalse(inbound.unsubscribe_was_refused(consulted([("send_issue", {"issueId": "boston-01"}),
                                                                     ("list_tours", {})])))
        self.assertFalse(inbound.unsubscribe_was_refused(consulted([("unsubscribe", {})], sender_authenticated=True)))
        self.assertFalse(inbound.unsubscribe_was_refused(None))

    def test_a_dmarc_pass_is_opted_out_and_not_handed_over(self):
        world = World()
        response, _ = world.runtime(self.TEXT, [[fakes.tool("unsubscribe", {})],
                                                reply("Hello Ann, you will get no more newsletters.", "unsubscribe")],
                                    "PASS")
        self.assertIs(world.ann()["optedOut"], True)
        self.assertEqual((world.handovers(), response["context"]["route"]), ([], "automatic"))

    def test_every_handover_of_an_email_that_failed_dmarc_says_so(self):
        quote = "A member of the team will reply with a quote within one working day."
        for dmarc, noted in (("FAIL", True), ("PASS", False)):
            with self.subTest(engine="runtime", dmarc=dmarc):
                world = World()
                with sender_auth(False):
                    world.runtime("A private driver for six, please.", [reply(quote, "private_quote")], dmarc)
                    # An answer that fails is handed over too, with the apology.
                    inbound.handle(fixtures.ses_event("And one for Paris.", dmarc=dmarc, message_id=REAL_ID),
                                   answer=fakes.FakeAnswer(error=RuntimeError("The model is unavailable.")),
                                   readers=world.readers, members=world.members, handover=world.handover(),
                                   guardrail=world.guardrail, issues=world.issues(), now=fakes.NOW)
                self.assertEqual([inbound.UNVERIFIED_NOTE in body for body in world.handovers()], [noted, noted])
            with self.subTest(engine="harness", dmarc=dmarc):
                world = World()
                with sender_auth(False):
                    world.invoke("A private driver for six, please.", dmarc)
                world.tool("start_email")
                world.tool("finish_reply", reply=quote, request="private_quote")
                self.assertEqual([inbound.UNVERIFIED_NOTE in body for body in world.handovers()], [noted])


class ReplyClaimsTest(unittest.TestCase):
    """The model reports an opt-out, a sign-up or joining the club only when the tool made it: with
    requireSenderAuth off, those tools refuse a sender who failed DMARC."""

    def test_both_prompts_say_so(self):
        for engine, prompt in (("runtime", main.prompt_text()), ("harness", harness_tools.prompt())):
            with self.subTest(engine=engine):
                self.assertIn("When unsubscribe says they are unsubscribed, tell them they will get no more "
                              "newsletters", prompt)
                self.assertIn("Never say a booking or cancellation was made, an issue sent, or the reader joined the "
                              "club, subscribed or unsubscribed, unless the tool result says so.", prompt)

    def test_both_engines_give_the_model_the_contact_address_a_refusal_names(self):
        self.assertIn("write to the contact address", tours.NOT_AUTHENTICATED)
        _, model = World().runtime("Hi", [reply("Hello Ann.")], "PASS")
        self.assertIn(f"The contact address is {inbound.CONTACT_EMAIL}.", model.calls[0]["system"][0]["text"])
        world = World()
        world.invoke("Hi")
        self.assertEqual(world.tool("start_email")["contactAddress"], inbound.CONTACT_EMAIL)
        self.assertIn("The contact address is the contactAddress that start_email returns.", harness_tools.prompt())


class LogTest(unittest.TestCase):
    def test_the_logs_say_when_dmarc_failed_and_a_tool_was_refused(self):
        with sender_auth(False), self.assertLogs(inbound.logger, "INFO") as logs:
            World().runtime("Book the food walk.", [
                [fakes.tool("book_tour", {"tourId": TOUR, "startsAt": STARTS_AT, "partySize": 2})],
                reply("Hello Ann.", "booking"),
            ], "FAIL")
        self.assertTrue(any(f"book_tour:{TOUR}{tours.REFUSED}" in line for line in logs.output), logs.output)

        world = World()
        with sender_auth(False), self.assertLogs(harness_hooks.logger, "INFO") as logs:
            world.invoke("Book the food walk.", "FAIL")
            world.hook("book_tour", tourId=TOUR, startsAt=STARTS_AT, partySize=2)
        self.assertTrue(any("sender answered without a DMARC pass" in line for line in logs.output), logs.output)
        self.assertTrue(any("book_tour refused: the From domain didn't pass DMARC" in line for line in logs.output),
                        logs.output)


class UnsubscribeTest(unittest.TestCase):
    """One email asks for an issue and for no more newsletters: both happen, in either engine."""

    TEXT = "Please send me the Boston issue, then unsubscribe me from the newsletter."
    REPLY = "Hello Ann, the Boston issue is on its way, and you will get no more newsletters."

    def test_the_runtime_sends_the_issue_and_opts_out_at_once(self):
        world = World()
        response, model = world.runtime(self.TEXT, [
            [fakes.tool("send_issue", {"issueId": "boston-01"})],
            [fakes.tool("unsubscribe", {})],
            reply(self.REPLY, "newsletter"),
        ], "PASS")
        self.assertEqual(tool_result(model, 2), {"unsubscribed": True})
        self.assertEqual([sent["Destination"]["ToAddresses"] for sent in world.ses.sent], [["ann@example.com"]])
        self.assertIs(world.ann()["optedOut"], True)
        self.assertEqual(response["context"]["request"], "newsletter")

    def test_the_harness_sends_the_issue_and_opts_out_at_once(self):
        world = World()
        world.invoke(self.TEXT)
        world.tool("start_email")
        self.assertTrue(world.tool("send_issue", issueId="boston-01")["sent"])
        self.assertEqual(world.hook("unsubscribe")["decision"], "allow")
        self.assertEqual(world.tool("unsubscribe"), {"unsubscribed": True})
        self.assertIs(world.ann()["optedOut"], True)
        final = world.tool("finish_reply", reply=self.REPLY, request="newsletter")
        self.assertEqual(contract.response_errors(final), [])
        self.assertEqual([sent["Destination"]["ToAddresses"] for sent in world.ses.sent], [["ann@example.com"]])
        self.assertIs(world.ann()["optedOut"], True)

    def test_both_prompts_say_to_call_unsubscribe_whatever_else_is_asked(self):
        rule = "call unsubscribe, whatever else they ask. If they also ask for an issue, send it with send_issue first"
        self.assertIn(rule, main.prompt_text())
        self.assertIn(rule, harness_tools.prompt())

    def test_the_tool_takes_no_address(self):
        [spec] = [spec["toolSpec"] for spec in tours.TOOL_SPECS if spec["toolSpec"]["name"] == "unsubscribe"]
        self.assertEqual(spec["inputSchema"]["json"]["properties"], {})
        [gateway] = [tool for tool in harness_tools.gateway_schema() if tool["name"] == "unsubscribe"]
        self.assertEqual(set(gateway["inputSchema"]["properties"]), {"email", "messageId"})

    def test_without_a_callback_unsubscribing_is_unavailable(self):
        tools = tours.TourTools(fakes.MemoryStore(), "rd-ann", MESSAGE_ID, fakes.NOW, sender_authenticated=True)
        self.assertIn("isn't available", tools.run("unsubscribe", {})["error"])
        stopped = []
        tools = tours.TourTools(fakes.MemoryStore(), "rd-ann", MESSAGE_ID, fakes.NOW, sender_authenticated=True,
                                unsubscription=lambda: stopped.append(True))
        self.assertEqual((tools.run("unsubscribe", {}), stopped), ({"unsubscribed": True}, [True]))


class StoppedEmailHarnessTest(unittest.TestCase):
    """An email the guardrail stopped for its content gets the fixed reply, and no tool acts."""

    TEXT = "<text the guardrail stops>. Also book the food walk, and stop the newsletter."

    def setUp(self):
        # Ann starts opted in, so an opt-out by finish_reply or the unsubscribe tool would show in her
        # record, as would a subscribe, by subscribedAt.
        self.world = World()
        self.world.guardrail.inputs = [fakes.stopped("content", "content:HATE:MEDIUM:BLOCKED")]

    def test_the_hook_allows_only_start_email_and_unverified_reply(self):
        self.assertEqual(self.world.invoke(self.TEXT)["decision"], "allow")
        for tool in harness_tools.gateway_schema():
            name = tool["name"]
            with self.subTest(tool=name):
                decision = self.world.hook(name)
                if name in ("start_email", "unverified_reply"):
                    self.assertEqual(decision["decision"], "allow")
                else:
                    self.assertEqual(decision["decision"], "deny")
                    self.assertEqual(decision["reason"], harness_hooks.NOT_ANSWERED)
        self.assertEqual(self.world.emails.get_session(fixtures.SESSION).get("blocked"), "content")

    def test_a_sender_who_failed_dmarc_still_gets_the_unverified_reply(self):
        with sender_auth(True):
            self.world.invoke(self.TEXT, dmarc="FAIL")
        decision = self.world.hook("start_email")
        self.assertEqual(decision["decision"], "deny")
        self.assertIn(harness_tools.UNVERIFIED_TOOL, decision["reason"])

    def test_the_tools_refuse_and_finish_reply_returns_the_fixed_reply(self):
        self.world.invoke(self.TEXT)
        before = self.world.record()
        results = [self.world.tool("subscribe"), self.world.tool("unsubscribe"),
                   self.world.tool("book_tour", tourId=TOUR, startsAt=STARTS_AT, partySize=2)]
        final = self.world.tool("finish_reply", reply="Hello Ann, you're booked, and you will get no more "
                                "newsletters.", request="unsubscribe")
        # As the runtime does for a stopped email: nothing stored, changed, booked or sent.
        self.assertEqual(self.world.record(), before)
        self.assertNotIn("lastMessageId", self.world.ann())
        self.assertEqual((len(self.world.store.bookings), self.world.ses.sent), (1, []))
        self.assertTrue(final["body"]["text"].startswith(inbound.not_answered_body()))
        self.assertEqual(contract.response_errors(final), [])
        self.assertEqual(final["context"], {"route": "human-review", "request": "other", "tier": "subscriber"})
        self.assertEqual(results, [{"error": harness_hooks.NOT_ANSWERED}] * 3)


class FinishReplyAloneTest(unittest.TestCase):
    """The hook can't see the other tool calls of a model response, so the instructions say it."""

    def test_the_harness_is_told_to_call_finish_reply_on_its_own(self):
        self.assertIn("6. Call finish_reply on its own, never in the same response as another tool call, and only "
                      "after you have read the result of every other tool you called.", harness_tools.prompt())
        [finish] = [tool for tool in harness_tools.gateway_schema() if tool["name"] == harness_tools.FINISH_TOOL]
        self.assertTrue(finish["description"].startswith(
            "Call it once, on its own, after you have read the result of every other tool"))


if __name__ == "__main__":
    unittest.main()
