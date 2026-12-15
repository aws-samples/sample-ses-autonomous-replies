# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests of lib/city-tours-stack.ts and bin/app.ts: the template the settings give, and cdk.json.

Usage, from the City_Tours_Newsletter_sample folder:
    python3 -I -m unittest discover -s tests

The template tests run bin/app.ts with ts-node from node_modules (npm ci), with bundling off
and no AWS credentials, so they need no pip, Docker or AWS account. They are skipped when
node_modules isn't installed or node isn't on PATH. The cdk.json test needs only Python.
"""

import ipaddress
import json
import os
import pathlib
import re
import shutil
# Suppressed for the scanners: subprocess runs the repository's ts-node on bin/app.ts, with a list and no shell.
import subprocess  # nosec B404
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fakes  # noqa: E402

ROOT = fakes.ROOT
# Every setting bin/app.ts reads, which the README and AGENTS.md have people put in
# cdk.context.json. The CDK CLI looks a key up on the command line, then in cdk.json, then in
# cdk.context.json, and uses the first value it finds (aws-cdk 2.1144.0, lib/index.js). Any of these
# in cdk.json, even empty, would hide the value in cdk.context.json.
SETTINGS = set(re.findall(r"\b(?:context|numberFrom|addressFrom)\('(\w+)'\)",
                          (ROOT / "bin" / "app.ts").read_text("utf-8")))
ADDRESSES = {"fromAddress": "city-tours@tours.example.com", "conciergeEmail": "concierge@example.com",
             "teamEmail": "team@example.com", "requestAddress": "newsletter@tours.example.com"}


def find_node_modules():
    """The node_modules folder Node uses for bin/app.ts: the nearest one in this folder or above it."""
    for folder in (ROOT, *ROOT.parents):
        modules = folder / "node_modules"
        if (modules / ".bin" / "ts-node").exists() and (modules / "aws-cdk-lib").is_dir():
            return modules
    return None


NODE_MODULES = find_node_modules()
NODE = shutil.which("node")


def cdk_json_context():
    return json.loads((ROOT / "cdk.json").read_text(encoding="utf-8")).get("context", {})


class CdkJsonTest(unittest.TestCase):
    def test_cdk_json_has_none_of_the_settings_bin_app_ts_reads(self):
        # The settings are found, so a change to how bin/app.ts reads them can't empty the check.
        self.assertEqual(sorted({"fromAddress", "handoverFrom", "modelId", "contactEmail", "issueRequestsPerDay",
                                 "harness", "requireSenderAuth", "agentName", "stackName"}
                                - SETTINGS), [])
        self.assertEqual(sorted(SETTINGS & set(cdk_json_context())), [])


@unittest.skipIf(NODE_MODULES is None, "node_modules is not installed: run npm ci")
@unittest.skipIf(NODE is None, "node is not on PATH, and ts-node in node_modules needs it to run bin/app.ts")
class StackTest(unittest.TestCase):
    templates = {}

    def synth(self, context_json, command_line=()):
        """Runs bin/app.ts with the context the CDK CLI would give it, and returns the finished process."""
        context = {**context_json, **cdk_json_context(), **dict(command_line), "aws:cdk:bundling-stacks": []}
        out = tempfile.mkdtemp(prefix="city-tours-synth-")
        self.addCleanup(shutil.rmtree, out, ignore_errors=True)
        env = {"PATH": os.environ.get("PATH", ""), "CDK_CONTEXT_JSON": json.dumps(context), "CDK_OUTDIR": out,
               "CDK_DEFAULT_REGION": "eu-west-3", "TS_NODE_TRANSPILE_ONLY": "true"}
        # Suppressed for the scanners: a list with no shell, running the repository's ts-node on bin/app.ts.
        run = subprocess.run(  # nosec B603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [str(NODE_MODULES / ".bin" / "ts-node"), "--prefer-ts-exts", "bin/app.ts"], cwd=ROOT, env=env,
            capture_output=True, text=True, timeout=180)
        if run.returncode == 0:
            run.template = json.loads((pathlib.Path(out) / "CityTours.template.json").read_text())
        return run

    def template(self, name, context_json, command_line=()):
        """The template for these settings, made once for the whole class."""
        if name not in self.templates:
            run = self.synth(context_json, command_line)
            self.assertEqual(run.returncode, 0, run.stderr[-3000:])
            self.templates[name] = run.template
        return self.templates[name]

    def default(self):
        # cdk.context.json as step 5 has it, without handoverFrom, which separate_handover() sets,
        # and with another model and the harness.
        return self.template("default", {**ADDRESSES, "modelId": "eu.anthropic.claude-sonnet-4-5-20250929-v1:0",
                                         "harness": True})

    def separate_handover(self):
        # handoverFrom and the limit as -c gives them: text.
        return self.template("separate", {**ADDRESSES, "harness": True},
                             [("handoverFrom", "agents@example.com"), ("issueRequestsPerDay", "7")])

    @staticmethod
    def resources(template, kind):
        return {name: resource for name, resource in template["Resources"].items() if resource["Type"] == kind}

    def environments(self, template):
        """The runtime's environment and the harness tools function's."""
        [runtime] = self.resources(template, "AWS::BedrockAgentCore::Runtime").values()
        [tools] = [function for function in self.resources(template, "AWS::Lambda::Function").values()
                   if function["Properties"].get("Handler") == "harness_tools.handler"]
        return runtime["Properties"]["EnvironmentVariables"], tools["Properties"]["Environment"]["Variables"]

    def statements(self, template, role_prefix):
        """Every statement in the policies attached to the role whose logical id starts with role_prefix."""
        found = []
        for policy in self.resources(template, "AWS::IAM::Policy").values():
            roles = [role.get("Ref", "") for role in policy["Properties"].get("Roles", [])]
            if any(role.startswith(role_prefix) for role in roles):
                found += policy["Properties"]["PolicyDocument"]["Statement"]
        return found

    def statement(self, template, role_prefix, sid):
        [found] = [item for item in self.statements(template, role_prefix) if item.get("Sid") == sid]
        return found

    @staticmethod
    def identities(statement):
        """The identity names in a statement's resources, such as example.com."""
        return [json.dumps(resource).rpartition(":identity/")[2].split('"')[0]
                for resource in statement["Resource"] if ":identity/" in json.dumps(resource)]

    def test_the_runtime_has_the_agent_listen_on_every_interface(self):
        # agent/main.py listens on 127.0.0.1 unless AGENT_HOST says otherwise.
        runtime, _tools = self.environments(self.default())
        self.assertTrue(ipaddress.ip_address(runtime["AGENT_HOST"]).is_unspecified)

    def test_the_runtime_is_on_platform_version_v2_with_or_without_the_harness(self):
        for template in (self.default(), self.template("no-addresses", {})):
            [runtime] = self.resources(template, "AWS::BedrockAgentCore::Runtime").values()
            self.assertEqual(runtime["Properties"]["PlatformVersion"], "V2")

    def test_a_model_set_in_cdk_context_json_reaches_the_runtime_and_its_grant(self):
        template = self.default()
        model = "eu.anthropic.claude-sonnet-4-5-20250929-v1:0"
        self.assertEqual(template["Outputs"]["ModelId"]["Value"], model)
        runtime, _tools = self.environments(template)
        self.assertEqual(runtime["CONVERSE_MODEL_ID"], model)
        [harness] = self.resources(template, "AWS::BedrockAgentCore::Harness").values()
        self.assertEqual(harness["Properties"]["Model"]["BedrockModelConfig"]["ModelId"], model)
        for role in ("RuntimeRole", "HarnessRole"):
            with self.subTest(role=role):
                resources = json.dumps(self.statement(template, role, "InvokeModel")["Resource"])
                # The profile, and the foundation model it routes to in any Region of its geography.
                self.assertIn(f':inference-profile/{model}"', resources)
                self.assertIn(':foundation-model/anthropic.claude-sonnet-4-5-20250929-v1:0"', resources)
                self.assertNotIn("haiku", resources)

    def test_without_those_settings_the_app_uses_its_defaults(self):
        template = self.separate_handover()
        self.assertEqual(template["Outputs"]["ModelId"]["Value"], "eu.anthropic.claude-haiku-5-5")
        for environment in self.environments(template):
            self.assertEqual(environment["CONTACT_EMAIL"], "hello@example.com")
            self.assertEqual(environment["REQUIRE_SENDER_AUTH"], "true")
        [runtime] = self.resources(template, "AWS::BedrockAgentCore::Runtime").values()
        self.assertEqual(runtime["Properties"]["AgentRuntimeName"], "city_tours_agent")
        self.assertNotIn("CLOSE_AFTER_BOOKING", runtime["Properties"]["EnvironmentVariables"])

    def test_the_from_address_is_an_output_for_setup_ses(self):
        # scripts/setup_ses.py takes its --from from it, and stops on another address.
        self.assertEqual(self.default()["Outputs"]["FromAddress"]["Value"], "city-tours@tours.example.com")
        self.assertNotIn("FromAddress", self.template("no-addresses", {})["Outputs"])

    def test_handovers_come_from_the_from_address_unless_handover_from_is_set(self):
        template = self.default()
        for environment in self.environments(template):
            self.assertEqual(environment["HANDOVER_FROM"], "city-tours@tours.example.com")
        handover = self.statement(template, "RuntimeRole", "HandOverToAPerson")
        self.assertEqual(handover["Condition"]["StringEquals"], {"ses:FromAddress": "city-tours@tours.example.com"})

    def test_handover_from_sets_the_from_address_and_the_iam_statement_of_handovers(self):
        template = self.separate_handover()
        for environment in self.environments(template):
            self.assertEqual(environment["HANDOVER_FROM"], "agents@example.com")
            self.assertEqual(environment["FROM_ADDRESS"], "city-tours@tours.example.com")
        for role in ("RuntimeRole", "HarnessToolsFunctionServiceRole"):
            with self.subTest(role=role):
                handover = self.statement(template, role, "HandOverToAPerson")
                self.assertEqual(handover["Condition"], {
                    "StringEquals": {"ses:FromAddress": "agents@example.com"},
                    "ForAllValues:StringEquals": {"ses:Recipients": ["concierge@example.com", "team@example.com"]},
                    "Null": {"ses:Recipients": "false"}})
                self.assertEqual(self.identities(handover), ["agents@example.com", "example.com"])
                issues = self.statement(template, role, "SendRequestedIssues")
                self.assertEqual(issues["Condition"], {"StringEquals": {"ses:FromAddress": "city-tours@tours.example.com"}})

    def test_the_day_limit_has_a_table_of_its_own_and_is_passed_to_both_senders(self):
        template = self.default()
        [(name, table)] = [(name, table) for name, table in self.resources(template, "AWS::DynamoDB::Table").items()
                           if name.startswith("IssueRequestsTable")]
        self.assertEqual(table["Properties"]["KeySchema"], [{"AttributeName": "day", "KeyType": "HASH"}])
        self.assertEqual(table["Properties"]["BillingMode"], "PAY_PER_REQUEST")
        self.assertEqual(table["Properties"]["TimeToLiveSpecification"], {"AttributeName": "expiresAt", "Enabled": True})
        self.assertEqual(table["DeletionPolicy"], "Delete")
        for environment in self.environments(template):
            self.assertEqual(environment["ISSUE_REQUESTS_TABLE"], {"Ref": name})
            self.assertEqual(environment["ISSUE_REQUESTS_PER_DAY"], "50")
        for environment in self.environments(self.separate_handover()):
            self.assertEqual(environment["ISSUE_REQUESTS_PER_DAY"], "7")

    def test_the_senders_can_only_update_the_count(self):
        template = self.default()
        [name] = [name for name in self.resources(template, "AWS::DynamoDB::Table") if name.startswith("IssueRequestsTable")]
        for role in ("RuntimeRole", "HarnessToolsFunctionServiceRole"):
            with self.subTest(role=role):
                grants = [item for item in self.statements(template, role) if name in json.dumps(item.get("Resource"))]
                self.assertEqual([(item["Action"], item["Resource"]) for item in grants],
                                 [("dynamodb:UpdateItem", [{"Fn::GetAtt": [name, "Arn"]}])])

    def test_a_limit_or_handover_address_that_cant_work_stops_the_synth(self):
        for setting, value, message in (("issueRequestsPerDay", "0", "must be a whole number of at least 1"),
                                        ("issueRequestsPerDay", "2.5", "must be a whole number of at least 1"),
                                        ("handoverFrom", "agents", "must be an email address")):
            with self.subTest(setting=setting, value=value):
                run = self.synth(ADDRESSES, [(setting, value)])
                self.assertNotEqual(run.returncode, 0)
                self.assertIn(message, run.stderr)

    def test_an_address_setting_that_isnt_an_address_alone_stops_the_synth(self):
        # Each would reach the identity ARNs, an IAM condition or what the agent tells readers as it is.
        display_name = "AnyCompany City Tours <city-tours@tours.example.com>"
        for setting, value in (("fromAddress", display_name), ("fromAddress", "<city-tours@tours.example.com>"),
                               ("fromAddress", "city-tours"), ("fromAddress", "city-tours@tours.example.com."),
                               ("handoverFrom", "<agents@example.com>"), ("conciergeEmail", display_name),
                               ("teamEmail", display_name), ("teamEmail", '"team"@example.com'),
                               ("teamEmail", "team@example.com;"), ("requestAddress", display_name),
                               ("contactEmail", display_name)):
            with self.subTest(setting=setting, value=value):
                run = self.synth(ADDRESSES, [(setting, value)])
                self.assertNotEqual(run.returncode, 0)
                self.assertIn(f'{setting} "{value}" must be an email address', run.stderr)

    def test_spaces_around_an_address_setting_are_trimmed(self):
        # As -c fromAddress="city-tours@tours.example.com " gives them.
        addresses = {**ADDRESSES, "handoverFrom": "agents@example.com", "contactEmail": "contact@example.com"}
        template = self.template("padded", {**{key: f" {value} " for key, value in addresses.items()}, "harness": True})
        variables = {"fromAddress": "FROM_ADDRESS", "handoverFrom": "HANDOVER_FROM", "conciergeEmail": "CONCIERGE_EMAIL",
                     "teamEmail": "TEAM_EMAIL", "requestAddress": "REQUEST_ADDRESS", "contactEmail": "CONTACT_EMAIL"}
        for environment in self.environments(template):
            self.assertEqual({variable: environment[variable] for variable in variables.values()},
                             {variable: addresses[setting] for setting, variable in variables.items()})
        handover = self.statement(template, "RuntimeRole", "HandOverToAPerson")
        self.assertEqual(handover["Condition"]["StringEquals"], {"ses:FromAddress": "agents@example.com"})
        self.assertEqual(handover["Condition"]["ForAllValues:StringEquals"],
                         {"ses:Recipients": ["concierge@example.com", "team@example.com"]})
        self.assertEqual(self.identities(handover), ["agents@example.com", "example.com"])
        issues = self.statement(template, "RuntimeRole", "SendRequestedIssues")
        self.assertEqual(issues["Condition"], {"StringEquals": {"ses:FromAddress": "city-tours@tours.example.com"}})
        self.assertEqual(self.identities(issues), ["city-tours@tours.example.com", "tours.example.com", "example.com"])


if __name__ == "__main__":
    unittest.main()
