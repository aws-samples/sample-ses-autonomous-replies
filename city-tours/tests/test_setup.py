# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests of scripts/setup_ses.py: the rules, policies and checks it builds. No AWS calls.

Usage, from the city-tours folder:
    python3 -I -m unittest discover -s tests

The preflight tests need botocore, for the errors their stand-in AWS clients raise, and are
skipped without it.
"""

import argparse
import json
import os
import pathlib
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fakes  # noqa: E402

setup = fakes.load("setup_ses", fakes.ROOT / "scripts" / "setup_ses.py")

try:
    from botocore.exceptions import ClientError
except ImportError:
    ClientError = None

# Suppressed for the scanners: 111122223333 is the placeholder account ID of the AWS documentation.
ACCOUNT = "111122223333"  # nosemgrep: generic.secrets.security.detected-aws-account-id
RULE_SET = f"arn:aws:ses:eu-west-3:{ACCOUNT}:mailmanager-rule-set/rs-example"
RUNTIME = f"arn:aws:bedrock-agentcore:eu-west-3:{ACCOUNT}:runtime/city_tours_agent-abc"


def built_rules():
    return setup.rules(reply_role="arn:reply", runtime_arn=RUNTIME,
                       from_header="AnyCompany City Tours <city-tours@example.com>", configuration_set="city-tours-threading",
                       archive_id="a-example")


def settings(**changes):
    values = {"name": "city-tours", "reply_prefix": "city-tours", "from_name": "AnyCompany City Tours",
              "reply_name": "AnyCompany City Tours", "scope": "outbound", "from_address": "city-tours@example.com",
              "receiving_domain": None, "hosted_zone_id": None}
    return argparse.Namespace(**{**values, **changes})


class RulesTest(unittest.TestCase):
    def test_the_rules_answer_then_archive(self):
        self.assertEqual([rule["Name"] for rule in built_rules()], ["answer-every-email", "archive-every-email"])
        self.assertTrue(all("Conditions" not in rule for rule in built_rules()))

    def test_the_reply_action_uses_the_agentcore_runtime(self):
        reply = built_rules()[0]["Actions"][0]["Reply"]
        self.assertEqual(reply["Engine"], {"AgentCoreRuntime": {"AgentRuntimeArn": RUNTIME, "RuntimeQualifier": "DEFAULT"}})
        self.assertEqual((reply["ConfigurationSetName"], reply["ActionFailurePolicy"]), ("city-tours-threading", "CONTINUE"))
        self.assertNotIn("Conditions", built_rules()[0])

    def test_a_failed_engine_is_retried_for_an_hour(self):
        self.assertEqual(built_rules()[0]["Actions"][0]["Reply"]["RetryTimeMinutes"], 60)

    def test_rule_names_fit_mail_manager(self):
        for rule in built_rules():
            self.assertRegex(rule["Name"], r"^[a-zA-Z0-9_.-]{1,32}$")


HARNESS = f"arn:aws:bedrock-agentcore:eu-west-3:{ACCOUNT}:harness/city_tours_harness-abc"
OUTPUTS = {"RuntimeArn": RUNTIME, "HarnessArn": HARNESS}


class FakeMailManager:
    """Answers UpdateRuleSet as Mail Manager does in a Region with or without the harness engine."""

    region = "eu-west-3"

    def __init__(self, knows_harness):
        self.knows_harness = knows_harness

    def mail_manager(self, operation, body):
        engine = body["Rules"][0]["Actions"][0]["Reply"]["Engine"]
        if "AgentCoreHarness" in engine and not self.knows_harness:
            raise setup.SetupError('POST failed with HTTP 400: {"Message":"Invalid Reply engine: exactly one reply '
                                   'engine must be specified but were: 0"}')
        raise setup.SetupError('POST failed with HTTP 400: {"Message":"Rule set does not exist: rs-0"}')


class EngineTest(unittest.TestCase):
    def test_the_runtime_is_the_default_engine(self):
        self.assertEqual(setup.engine_config("runtime", OUTPUTS),
                         {"AgentCoreRuntime": {"AgentRuntimeArn": RUNTIME, "RuntimeQualifier": "DEFAULT"}})

    def test_the_harness_engine_has_the_shape_of_the_coming_api(self):
        engine = setup.engine_config("harness", OUTPUTS)
        self.assertEqual(engine, {"AgentCoreHarness": {"AgentHarnessArn": HARNESS}})
        rules = setup.rules(reply_role="arn:reply", runtime_arn=RUNTIME, from_header="City Tours <t@example.com>",
                            configuration_set="city-tours-threading", archive_id="a-example", engine=engine)
        self.assertEqual(rules[0]["Actions"][0]["Reply"]["Engine"], engine)

    def test_the_harness_role_can_invoke_only_the_harness(self):
        policy = setup.reply_policy(RUNTIME, f"arn:aws:ses:eu-west-3:{ACCOUNT}:identity/example.com",
                                    f"arn:aws:ses:eu-west-3:{ACCOUNT}:configuration-set/city-tours-threading",
                                    harness_arn=HARNESS)
        invoke = policy["Statement"][0]
        self.assertEqual(invoke["Action"], ["bedrock-agentcore:InvokeHarness", "bedrock-agentcore:InvokeAgentRuntime"])
        self.assertEqual(invoke["Resource"], [HARNESS])
        self.assertNotIn(RUNTIME, json.dumps(policy))

    def test_the_check_tells_whether_the_region_takes_a_harness(self):
        self.assertFalse(setup.harness_engine_accepted(FakeMailManager(knows_harness=False), ACCOUNT))
        self.assertTrue(setup.harness_engine_accepted(FakeMailManager(knows_harness=True), ACCOUNT))

    def test_the_harness_engine_needs_a_stack_with_a_harness_and_a_region_that_takes_it(self):
        with self.assertRaisesRegex(setup.SetupError, "-c harness=true"):
            setup.require_engine("harness", {"RuntimeArn": RUNTIME}, "Stack", FakeMailManager(True), ACCOUNT)
        with self.assertRaisesRegex(setup.SetupError, "doesn't accept a harness engine yet"):
            setup.require_engine("harness", OUTPUTS, "Stack", FakeMailManager(False), ACCOUNT)
        setup.require_engine("runtime", {"RuntimeArn": RUNTIME}, "Stack", FakeMailManager(False), ACCOUNT)


class PolicyTest(unittest.TestCase):
    def test_only_ses_for_this_rule_set_can_take_the_roles(self):
        statement = setup.trust_policy(ACCOUNT, RULE_SET)["Statement"][0]
        self.assertEqual(statement["Principal"], {"Service": "ses.amazonaws.com"})
        self.assertEqual(statement["Condition"], {"StringEquals": {"aws:SourceAccount": ACCOUNT},
                                                  "ArnLike": {"aws:SourceArn": RULE_SET}})

    def test_the_policies_name_their_resources_and_no_wildcards(self):
        reply = setup.reply_policy(RUNTIME, f"arn:aws:ses:eu-west-3:{ACCOUNT}:identity/example.com",
                                   f"arn:aws:ses:eu-west-3:{ACCOUNT}:configuration-set/city-tours-threading")
        self.assertNotIn("*", json.dumps([statement["Resource"] for statement in reply["Statement"]]))

    def test_the_reply_role_sends_with_send_email_only(self):
        reply = setup.reply_policy(RUNTIME, f"arn:aws:ses:eu-west-3:{ACCOUNT}:identity/example.com",
                                   f"arn:aws:ses:eu-west-3:{ACCOUNT}:configuration-set/city-tours-threading")
        self.assertEqual([s["Action"] for s in reply["Statement"] if s["Sid"] == "SendTheAnswer"], [["ses:SendEmail", "ses:SendRawEmail"]])

    def test_the_traffic_policy_accepts_the_receiving_domain_only(self):
        statement = setup.traffic_policy_statements("tours.example.com")[0]
        self.assertEqual(statement["Action"], "ALLOW")
        self.assertEqual(statement["Conditions"][0]["StringExpression"]["Values"], ["@tours.example.com"])

    def test_the_configuration_set_turns_on_threading_and_archiving(self):
        request = setup.configuration_set_request("city-tours-threading", RULE_SET, "city-tours", "City Tours", "arn:archive")
        self.assertEqual(request["TrackingOptions"]["MessageThreading"]["Status"], "ENABLED")
        self.assertEqual(request["TrackingOptions"]["MessageThreading"]["ReplyRuleSetArn"], RULE_SET)
        self.assertEqual(request["ArchivingOptions"], {"ArchiveArn": "arn:archive"})


class SettingsTest(unittest.TestCase):
    def test_the_defaults_pass(self):
        self.assertEqual(setup.check_settings(settings(), "mail.example.com"), [])

    def test_bad_names_and_prefixes_are_refused(self):
        for changes in ({"name": "City Tours"}, {"name": "ct"}, {"reply_prefix": "-tours"}, {"reply_prefix": "x" * 17},
                        {"from_name": 'Tours "Inc"'}, {"reply_name": "x" * 65}):
            with self.subTest(changes=changes):
                self.assertTrue(setup.check_settings(settings(**changes), "mail.example.com"))

    def test_inbound_needs_its_own_receiving_subdomain(self):
        inbound_settings = {"scope": "outbound-and-inbound"}
        self.assertEqual(setup.check_settings(settings(**inbound_settings, receiving_domain="tours.example.com"),
                                              "mail.example.com"), [])
        for domain in (None, "not a domain", "mail.example.com", "example.com"):
            with self.subTest(domain=domain):
                self.assertTrue(setup.check_settings(settings(**inbound_settings, receiving_domain=domain), "mail.example.com"))

    def test_inbound_options_without_the_inbound_scope_are_refused(self):
        self.assertTrue(setup.check_settings(settings(receiving_domain="tours.example.com"), "mail.example.com"))

    def test_the_from_address_can_be_on_the_receiving_subdomain_when_a_parent_domain_is_verified(self):
        inbound = settings(scope="outbound-and-inbound", from_address="city-tours@tours.example.com",
                           receiving_domain="tours.example.com")
        self.assertEqual(setup.check_settings(inbound, "mail.example.com", "example.com"), [])
        # Verified itself, the subdomain may take other email, so it is refused as before.
        for identity in ("tours.example.com", "city-tours@tours.example.com", ""):
            with self.subTest(identity=identity):
                self.assertTrue(setup.check_settings(inbound, "mail.example.com", identity))

    def test_the_verified_domain_and_its_parents_are_refused_as_the_receiving_domain(self):
        # example.com is the verified domain or a parent of the identity: usually the main domain.
        for identity in ("example.com", "tours.example.com", "city-tours@tours.example.com"):
            with self.subTest(identity=identity):
                inbound = settings(scope="outbound-and-inbound", from_address="city-tours@tours.example.com",
                                   receiving_domain="example.com")
                self.assertTrue(setup.check_settings(inbound, "mail.example.com", identity))

    def test_a_refused_receiving_domain_comes_with_what_to_use_instead(self):
        cases = (  # identity, From address, receiving domain, what the refusal says
            ("example.com", "city-tours@tours.example.com", "example.com",
             "Use the From address's domain, tours.example.com, if it receives no other email: it inherits the "
             "verification of example.com."),
            ("example.com", "city-tours@example.com", "example.com", "such as city-tours@tours.example.com"),
            # Not tours.tours.example.com: the parent domain, or another subdomain.
            ("tours.example.com", "city-tours@tours.example.com", "tours.example.com", "Verify its parent domain"),
            ("city-tours@tours.example.com", "city-tours@tours.example.com", "tours.example.com",
             "SES verified the address city-tours@tours.example.com,"),
            ("city-tours@example.com", "city-tours@example.com", "example.com", "Verify the domain example.com in SES"),
            # A parent of what SES verified: why it is refused.
            ("tours.example.com", "city-tours@tours.example.com", "example.com",
             "it is a parent of tours.example.com, which SES verified itself,"),
            ("city-tours@tours.example.com", "city-tours@tours.example.com", "example.com",
             "it is a parent of tours.example.com, where SES verified the address city-tours@tours.example.com,"),
        )
        for identity, from_address, receiving, expected in cases:
            with self.subTest(identity=identity, from_address=from_address, receiving=receiving):
                inbound = settings(scope="outbound-and-inbound", from_address=from_address, receiving_domain=receiving)
                refusal = " ".join(setup.check_settings(inbound, "mail.example.com", identity))
                self.assertIn(expected, refusal)
                self.assertNotIn("tours.tours.", refusal)
                self.assertNotIn("a domain you send from", refusal)

    def test_every_domain_a_refusal_suggests_must_receive_no_other_email(self):
        # The MX record for the ingress point would take a mailbox's email there, such as one at
        # news.example.com.
        cases = (  # identity, From address, receiving domain
            ("example.com", "city-tours@news.example.com", "example.com"),
            ("example.com", "city-tours@example.com", "example.com"),
            ("city-tours@example.com", "city-tours@example.com", "example.com"),
            ("tours.example.com", "city-tours@tours.example.com", "tours.example.com"),
            ("tours.example.com", "city-tours@tours.example.com", "example.com"),
            ("example.com", "city-tours@example.com", None),
        )
        for identity, from_address, receiving in cases:
            with self.subTest(identity=identity, from_address=from_address, receiving=receiving):
                inbound = settings(scope="outbound-and-inbound", from_address=from_address, receiving_domain=receiving)
                refusal = " ".join(setup.check_settings(inbound, "mail.example.com", identity))
                self.assertIn(f"--receiving-domain must not be {receiving}:" if receiving
                              else "outbound-and-inbound needs --receiving-domain:", refusal)
                self.assertIn("receives no other email", refusal)

    def test_the_subdomain_a_refusal_suggests_is_not_the_mail_from_domain(self):
        # The next run would refuse it as the MAIL FROM domain.
        for from_address in ("city-tours@example.com", "city-tours@tours.example.com"):
            with self.subTest(from_address=from_address):
                inbound = settings(scope="outbound-and-inbound", from_address=from_address,
                                   receiving_domain="example.com")
                refusal = " ".join(setup.check_settings(inbound, "tours.example.com", "example.com"))
                self.assertIn("--receiving-domain must not be example.com:", refusal)
                self.assertNotIn("tours.example.com", refusal)

    def test_the_identities_that_can_cover_a_from_address_go_from_the_address_up(self):
        self.assertEqual(setup.identity_candidates("City-Tours@Tours.Example.com"),
                         ["city-tours@tours.example.com", "tours.example.com", "example.com"])
        self.assertEqual(setup.identity_candidates("city-tours@example.com"), ["city-tours@example.com", "example.com"])
        self.assertEqual(setup.identity_candidates("not an address"), [])


class FakeAws:
    """The sts, cloudformation, sesv2, mailmanager and iam calls of preflight: the stack is deployed,
    SES is out of the sandbox, nothing setup creates exists yet, and identities are the only SES
    identities."""

    def __init__(self, identities, outputs=None):
        self.identities = identities
        self.outputs = outputs or {key: key for key in ("RuntimeArn", "ArchiveId", "ArchiveArn")}

    @staticmethod
    def missing(code):
        return ClientError({"Error": {"Code": code, "Message": "not found"}}, "Get")

    def get_caller_identity(self):
        return {"Account": ACCOUNT}

    def describe_stacks(self, StackName):
        return {"Stacks": [{"Outputs": [{"OutputKey": key, "OutputValue": value} for key, value in self.outputs.items()]}]}

    def get_account(self):
        return {"ProductionAccessEnabled": True, "SendingEnabled": True}

    def get_email_identity(self, EmailIdentity):
        if EmailIdentity not in self.identities:
            raise self.missing("NotFoundException")
        return self.identities[EmailIdentity]

    def get_configuration_set(self, ConfigurationSetName):
        raise self.missing("NotFoundException")

    def list_rule_sets(self, **_):
        return {"RuleSets": []}

    def list_traffic_policies(self, **_):
        return {"TrafficPolicies": []}

    def list_ingress_points(self, **_):
        return {"IngressPoints": []}

    def get_role(self, RoleName):
        raise self.missing("NoSuchEntity")


@unittest.skipIf(ClientError is None, "botocore is not installed")
class PreflightTest(unittest.TestCase):
    """preflight with example.com verified, and its custom MAIL FROM domain tours.example.com in
    each state SES reports for it."""

    STATES = ("SUCCESS", "PENDING", "FAILED", "TEMPORARY_FAILURE")

    def preflight(self, mail_from_status, behavior="USE_DEFAULT_VALUE", mail_from_domain="tours.example.com",
                  stack_from=None, **changes):
        """With mail_from_status None, example.com has no custom MAIL FROM domain. stack_from is the
        stack's FromAddress output, which a stack deployed before it was added doesn't have."""
        mail_from = {} if mail_from_status is None else {
            "MailFromDomain": mail_from_domain, "MailFromDomainStatus": mail_from_status,
            "BehaviorOnMxFailure": behavior}
        outputs = {key: key for key in ("RuntimeArn", "ArchiveId", "ArchiveArn")}
        if stack_from is not None:
            outputs["FromAddress"] = stack_from
        aws = FakeAws({"example.com": {"VerifiedForSendingStatus": True, "MailFromAttributes": mail_from}}, outputs)
        clients = dict.fromkeys(("sts", "cloudformation", "sesv2", "mailmanager", "iam"), aws)
        return setup.preflight(settings(stack_name="CityTours", **changes), clients, "eu-west-3")

    def test_the_mail_from_domain_is_refused_as_the_receiving_domain_in_every_state(self):
        # Before SES has verified it too: SES's own MX record goes there.
        for status in self.STATES:
            with self.subTest(status=status), self.assertRaisesRegex(
                    setup.SetupError, "--receiving-domain must not be the MAIL FROM domain tours.example.com:"):
                self.preflight(status, scope="outbound-and-inbound", from_address="city-tours@tours.example.com",
                               receiving_domain="tours.example.com")

    def test_the_mail_from_domain_is_compared_without_its_case_or_a_trailing_dot(self):
        # Unverified: whether SES ever returns it with capitals or a trailing dot.
        with self.assertRaisesRegex(setup.SetupError,
                                    "--receiving-domain must not be the MAIL FROM domain tours.example.com:"):
            self.preflight("PENDING", mail_from_domain="Tours.Example.com.", scope="outbound-and-inbound",
                           from_address="city-tours@tours.example.com", receiving_domain="tours.example.com")

    def test_setup_stops_while_ses_refuses_every_send_until_the_mail_from_domain_is_verified(self):
        # BehaviorOnMxFailure REJECT_MESSAGE: nothing setup creates could send until then.
        for status in ("PENDING", "FAILED", "TEMPORARY_FAILURE"):
            with self.subTest(status=status):
                with self.assertRaises(setup.SetupError) as stopped:
                    self.preflight(status, behavior="REJECT_MESSAGE")
                self.assertIn("SES refuses to send from city-tours@example.com until the MAIL FROM domain of "
                              f"example.com, tours.example.com, is verified: its status is {status}, and "
                              "BehaviorOnMxFailure is REJECT_MESSAGE.", str(stopped.exception))
        found = self.preflight("SUCCESS", behavior="REJECT_MESSAGE")
        self.assertEqual((found["mailFromDomain"], found["notes"]), ("tours.example.com", []))

    def test_no_refusal_suggests_the_mail_from_domain_in_any_state(self):
        for status in self.STATES:
            for from_address in ("city-tours@example.com", "city-tours@tours.example.com"):
                with self.subTest(status=status, from_address=from_address):
                    with self.assertRaises(setup.SetupError) as stopped:
                        self.preflight(status, scope="outbound-and-inbound", from_address=from_address,
                                       receiving_domain="example.com")
                    self.assertIn("--receiving-domain must not be example.com:", str(stopped.exception))
                    self.assertNotIn("tours.example.com", str(stopped.exception))

    def test_the_note_says_whether_there_is_a_mail_from_domain_and_whether_it_is_verified(self):
        found = self.preflight("SUCCESS")
        self.assertEqual((found["mailFromDomain"], found["notes"]), ("tours.example.com", []))
        found = self.preflight(None)
        self.assertEqual((found["mailFromDomain"], found["notes"]), ("eu-west-3.amazonses.com", [
            "example.com has no custom MAIL FROM domain, so Reply-To addresses are on eu-west-3.amazonses.com."]))
        for status in ("PENDING", "FAILED", "TEMPORARY_FAILURE"):
            with self.subTest(status=status):
                found = self.preflight(status)
                self.assertEqual((found["mailFromDomain"], found["notes"]), ("eu-west-3.amazonses.com", [
                    f"The MAIL FROM domain of example.com, tours.example.com, is not verified yet ({status}), so "
                    "SES uses amazonses.com as the MAIL FROM domain. Unverified: that the Reply-To addresses are "
                    "then on eu-west-3.amazonses.com."]))


    def test_a_from_address_that_isnt_the_stacks_stops_setup(self):
        # The issues readers ask for and the handover emails would come from another address.
        with self.assertRaises(setup.SetupError) as stopped:
            self.preflight("SUCCESS", stack_from="city-tours@tours.example.com", from_address="city-tours@example.com")
        self.assertIn("Nothing was created:\n  - --from city-tours@example.com isn't the stack's fromAddress, "
                      "city-tours@tours.example.com.", str(stopped.exception))
        self.assertIn("Leave out --from to use city-tours@tours.example.com", str(stopped.exception))

    def test_the_stacks_from_address_in_another_case_is_the_same_address(self):
        found = self.preflight("SUCCESS", stack_from="City-Tours@Example.com", from_address="city-tours@example.com")
        self.assertEqual(found["notes"], [])

    def test_a_stack_without_the_output_isnt_compared(self):
        self.assertEqual(setup.from_address_problem("city-tours@example.com", {"RuntimeArn": RUNTIME}), "")
        self.assertEqual(self.preflight("SUCCESS", from_address="city-tours@example.com")["notes"], [])


@unittest.skipIf(ClientError is None, "botocore is not installed")
class StackFromAddressTest(unittest.TestCase):
    """The --from that setup_ses.py takes when none is given."""

    def test_it_is_the_stacks_from_address_output(self):
        aws = FakeAws({}, {"RuntimeArn": RUNTIME, "FromAddress": "city-tours@tours.example.com"})
        self.assertEqual(setup.stack_from_address(aws, "CityTours"), "city-tours@tours.example.com")

    def test_it_is_empty_without_the_output_or_the_stack(self):
        self.assertEqual(setup.stack_from_address(FakeAws({}), "CityTours"), "")

        class NoStack:
            def describe_stacks(self, StackName):
                raise ClientError({"Error": {"Code": "ValidationError", "Message": "does not exist"}}, "DescribeStacks")

        self.assertEqual(setup.stack_from_address(NoStack(), "CityTours"), "")


class RecordedFromAddressTest(unittest.TestCase):
    """--update-rules and the From address .ses-setup.json records."""

    STACK = {"RuntimeArn": RUNTIME, "ArchiveId": "a-example", "FromAddress": "city-tours@tours.example.com"}

    def test_an_address_other_than_the_stacks_is_a_problem(self):
        problem = setup.recorded_from_problem("city-tours@example.com", self.STACK)
        self.assertIn(".ses-setup.json records city-tours@example.com", problem)
        self.assertIn("run --teardown, then the setup again", problem)

    def test_the_same_address_in_another_case_or_a_stack_without_the_output_is_not(self):
        self.assertEqual(setup.recorded_from_problem("City-Tours@Tours.Example.com", self.STACK), "")
        self.assertEqual(setup.recorded_from_problem("city-tours@example.com", {"RuntimeArn": RUNTIME}), "")

    @unittest.skipIf(ClientError is None, "botocore is not installed")
    def test_update_rules_stops_before_it_changes_anything(self):
        # The clients hold only CloudFormation: any later call would fail with another error.
        recorded = {"region": "eu-west-3", "stackName": "CityTours", "fromAddress": "city-tours@example.com",
                    "replyRole": "city-tours-reply", "ruleSetId": "rs-example"}
        with tempfile.TemporaryDirectory() as folder:
            state_file = pathlib.Path(folder) / ".ses-setup.json"
            state_file.write_text(json.dumps(recorded), encoding="utf-8")
            with mock.patch.object(setup, "STATE_FILE", state_file), self.assertRaises(setup.SetupError) as stopped:
                setup.update_rules(None, {"cloudformation": FakeAws({}, self.STACK)}, "eu-west-3")
            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8")), recorded)
        self.assertTrue(str(stopped.exception).startswith(
            "Nothing was changed: .ses-setup.json records city-tours@example.com"), stopped.exception)


@unittest.skipIf(ClientError is None, "botocore is not installed")
class SignedApiTest(unittest.TestCase):
    def test_only_https_urls_are_opened(self):
        for url in ("file:///etc/hosts", "http://example.com/", "ftp://example.com/x", "data:,x"):
            with self.subTest(url=url), self.assertRaisesRegex(urllib.error.URLError, "unknown url type"):
                setup.https_opener().open(urllib.request.Request(url), timeout=1)

    def test_a_signed_request_to_an_http_url_is_not_sent(self):
        api = setup.SignedApi(fakes.offline_session(), "eu-west-3")
        with self.assertRaisesRegex(urllib.error.URLError, "unknown url type: http"):
            api._send("GET", "http://email.eu-west-3.amazonaws.com/v2/email/account", None, {})

    def test_https_goes_through_the_proxy_the_environment_names(self):
        # As with urlopen, a ProxyHandler is kept only when a proxy is set.
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy.example.com:3128"}):
            handlers = setup.https_opener().handlers
        self.assertTrue(any(isinstance(handler, urllib.request.HTTPSHandler) for handler in handlers))
        proxies = [handler for handler in handlers if isinstance(handler, urllib.request.ProxyHandler)]
        self.assertEqual(proxies[0].proxies.get("https"), "http://proxy.example.com:3128")


class DocstringTest(unittest.TestCase):
    def test_the_handover_addresses_are_said_to_be_in_cdk_context_json(self):
        # AGENTS.md keeps personal addresses out of the tracked cdk.json.
        self.assertIn("set in cdk.context.json", setup.__doc__)
        self.assertNotIn("set in cdk.json", setup.__doc__)


if __name__ == "__main__":
    unittest.main()
