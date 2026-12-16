# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests of scripts/configure.py: the questions, the checks it shares with the deploy, the file it
writes, and the read-only account checks, against fake clients."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location("configure", ROOT / "scripts" / "configure.py")
configure = importlib.util.module_from_spec(_spec)
sys.modules["configure"] = configure
_spec.loader.exec_module(configure)

# The example account numbers from the AWS documentation.
ACCOUNT, REGION = "111122223333", "eu-west-3"
EXAMPLES = {question.key: question.example for question in configure.QUESTIONS}
REQUIRED = {key: EXAMPLES[key] for key in ("companyName", "sesIdentity", "supportAddress", "callCentreAddress",
                                           "alertAddress", "customerAliases")}


@pytest.fixture
def context_file(tmp_path, monkeypatch):
    path = tmp_path / "cdk.context.json"
    monkeypatch.setattr(configure, "CONTEXT_FILE", path)
    monkeypatch.setattr(configure, "CDK_FILE", tmp_path / "cdk.json")
    monkeypatch.setattr(configure, "relative", lambda path: path.name)
    return path


def run(*args):
    return configure.main(["--offline", "--account", ACCOUNT, "--region", REGION, "--no-input", *args])


def sets(values: dict) -> list[str]:
    return [arg for key, value in values.items()
            for arg in ("--set", f"{key}={value if isinstance(value, str) else json.dumps(value)}")]


# -- The questions -------------------------------------------------------------------------------

def test_every_setting_the_deploy_reads_has_a_question():
    read = []
    found, problems = configure.settings.read(lambda key: read.append(key) or EXAMPLES.get(key),
                                              region=REGION, account=ACCOUNT)
    assert problems == [] and sorted(set(read)) == sorted(configure.BY_KEY)
    assert all(hasattr(found, question.attribute) for question in configure.QUESTIONS)


def test_the_examples_together_pass_the_deploys_checks():
    found, problems = configure.check(dict(EXAMPLES), REGION, ACCOUNT)
    assert problems == []
    assert found.connect_role_arn == EXAMPLES["connectRoleArn"]
    assert found.customer_aliases == {"you@example.org": configure.TEST_PLAN_CUSTOMERS}


def test_the_test_plan_customers_are_sample_customers():
    assert set(configure.TEST_PLAN_CUSTOMERS) <= configure.sample_customers()


def test_an_agent_gets_each_question_with_what_it_is_for_and_an_example(context_file, capsys):
    assert configure.main(["--questions", "--region", REGION]) == 0
    document = json.loads(capsys.readouterr().out)
    questions = document["questions"]
    assert [q["key"] for q in questions] == list(configure.BY_KEY)
    assert all(q["question"].endswith("?") and q["why"] and q["rules"] and q["example"] not in (None, "")
               for q in questions)
    assert {q["key"] for q in questions if q["required"]} == {
        "companyName", "sesIdentity", "supportAddress", "callCentreAddress", "alertAddress"}
    assert next(q for q in questions if q["key"] == "smallModelId")["default"] == "eu.anthropic.claude-haiku-5-5"
    assert "--no-input --dry-run --set" in document["howToAnswer"]


def test_without_a_known_profile_prefix_the_models_must_be_named(context_file, capsys):
    configure.main(["--questions", "--region", "me-south-1"])
    questions = json.loads(capsys.readouterr().out)["questions"]
    assert {q["key"] for q in questions if q["required"]} >= {"smallModelId", "largeModelId"}


# -- The answers ---------------------------------------------------------------------------------

def test_without_the_required_answers_it_writes_nothing_and_says_what_to_ask(context_file, capsys):
    assert run("--set", "companyName=AnyCompany") == 1
    out = capsys.readouterr().out
    assert "supportAddress is missing" in out and configure.BY_KEY["supportAddress"].ask in out
    assert not context_file.exists()


def test_it_writes_the_answers_and_keeps_the_cdks_own_context(context_file):
    lookup = f"availability-zones:account={ACCOUNT}:region={REGION}"  # a CDK context lookup's key
    context_file.write_text(json.dumps({lookup: ["eu-west-3a"], "stackName": "SpeedyTest"}))
    assert run(*sets(REQUIRED)) == 0
    written = json.loads(context_file.read_text())
    assert written[lookup] == ["eu-west-3a"] and written["stackName"] == "SpeedyTest"
    assert written["supportAddress"] == "help@help.example.com"
    assert written["customerAliases"] == {"you@example.org": configure.TEST_PLAN_CUSTOMERS}
    assert list(written)[-1] == lookup  # the settings first, in the questions' order

    assert run("--set", "stackName=") == 0
    assert "stackName" not in json.loads(context_file.read_text())


def test_a_new_file_is_readable_by_its_owner_only(context_file):
    assert run(*sets(REQUIRED)) == 0
    assert context_file.stat().st_mode & 0o777 == 0o600


def test_a_dry_run_writes_nothing(context_file, capsys):
    assert run("--dry-run", *sets(REQUIRED)) == 0
    assert not context_file.exists()
    assert '"supportAddress": "help@help.example.com"' in capsys.readouterr().out


@pytest.mark.parametrize("aliases, message", [
    ({"you@example.org": ["nobody@example.com"]}, "isn't one of the sample customers"),
    ({"team@example.com": "*"}, "is the call-centre address"),
    ({"help@help.example.com": ["ana@example.com"]}, "is the support address"),
    ("not json", "customerAliases must map"),
])
def test_a_test_address_that_would_get_no_answer_or_no_orders_is_refused(context_file, capsys, aliases, message):
    assert run(*sets({**REQUIRED, "customerAliases": aliases})) == 1
    assert message in capsys.readouterr().out and not context_file.exists()


@pytest.mark.parametrize("item", ["noSuchSetting=x", "companyName", "requireDmarc=maybe"])
def test_a_set_it_cant_use_is_refused(context_file, item):
    with pytest.raises(SystemExit):
        run("--set", item)


def test_another_accounts_instance_needs_a_role_there(context_file, capsys):
    instance = {"connectInstanceArn": EXAMPLES["connectInstanceArn"]}
    assert run(*sets({**REQUIRED, **instance})) == 1
    assert "connectRoleArn is missing" in capsys.readouterr().out
    assert run(*sets({**REQUIRED, **instance, "connectRoleArn": EXAMPLES["connectRoleArn"]})) == 0


def test_a_person_is_asked_again_until_the_answer_passes(context_file, monkeypatch, capsys):
    typed = iter(["", "AnyCompany", "example.com",
                  "help@example.com",   # refused: on the identity itself, not a subdomain
                  "",                   # accepts the offered help@help.example.com
                  "", "team@example.com", "support-team@example.com",
                  "you@example.org", "",  # a test address, standing for the test plan's customers
                  "", ""])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(typed))
    answers = configure.interview({}, REGION, ACCOUNT)
    assert "must be on a subdomain" in capsys.readouterr().out
    assert answers["supportAddress"] == "help@help.example.com"
    assert answers["customerAliases"] == {"you@example.org": configure.TEST_PLAN_CUSTOMERS}
    assert "stackName" not in answers and "connectRoleArn" not in answers
    assert configure.check(answers, REGION, ACCOUNT)[1] == []


# -- The account checks, read only ---------------------------------------------------------------

class Refused(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeSession:
    def __init__(self, identities, production=False, bootstrapped=True, profiles=None, zones=None):
        self.identities, self.production, self.bootstrapped = identities, production, bootstrapped
        self.profiles = profiles if profiles is not None else {
            "eu.anthropic.claude-haiku-5-5": "ACTIVE", "eu.anthropic.claude-opus-4-5-20251101-v1:0": "ACTIVE"}
        self.zones = zones or []
        self.calls = []

    def client(self, name):
        return self

    def describe_stacks(self, StackName):
        if not self.bootstrapped:
            raise Refused("ValidationError")
        return {"Stacks": [{}]}

    def get_account(self):
        return {"SendingEnabled": True, "EnforcementStatus": "HEALTHY", "ProductionAccessEnabled": self.production,
                "SendQuota": {"Max24HourSend": 200.0}}

    def get_email_identity(self, EmailIdentity):
        self.calls.append(EmailIdentity)
        if EmailIdentity not in self.identities:
            raise Refused("NotFoundException")
        return self.identities[EmailIdentity]

    def list_inference_profiles(self, **kwargs):
        return {"inferenceProfileSummaries": [{"inferenceProfileId": i, "status": s} for i, s in self.profiles.items()]}

    def list_hosted_zones_by_name(self, DNSName, MaxItems):
        return {"HostedZones": self.zones}


COMPLETE = {"VerifiedForSendingStatus": True, "DkimAttributes": {"Status": "SUCCESS"},
            "MailFromAttributes": {"MailFromDomain": "mail.example.com", "MailFromDomainStatus": "SUCCESS"}}


def checks(session, **answers):
    found, problems = configure.check({**REQUIRED, **answers}, REGION, ACCOUNT)
    assert problems == []
    results, facts = configure.account_checks(session, found, REGION)
    return {text: status for status, text in results}, facts


def test_in_the_sandbox_each_address_the_deployment_sends_to_must_be_verified_or_on_a_verified_domain():
    session = FakeSession({"example.com": COMPLETE})
    results, _ = checks(session)
    sandbox = next(text for text in results if text.startswith("SES is in the sandbox"))
    assert "(1) an address verified as its own identity, (2) the SES mailbox simulator, or (3) any address" in sandbox
    assert results["In the sandbox, SES may send to team@example.com: it or its domain is verified."] == "ok"
    assert any(status == "to do" and "won't send to you@example.org" in text for text, status in results.items())


def test_with_production_access_no_recipient_is_looked_up():
    session = FakeSession({"example.com": COMPLETE}, production=True)
    results, _ = checks(session)
    assert results["SES has production access in eu-west-3."] == "ok"
    assert session.calls == ["example.com"]


def test_an_identity_without_dkim_or_a_mail_from_domain_is_a_to_do():
    session = FakeSession({"example.com": {"VerifiedForSendingStatus": True, "DkimAttributes": {"Status": "PENDING"},
                                           "MailFromAttributes": {}}}, production=True)
    [text] = [text for text, status in checks(session)[0].items() if text.startswith("example.com:")]
    assert "DKIM is PENDING" in text and "no custom MAIL FROM domain" in text


def test_a_support_address_on_the_mail_from_domain_is_a_to_do():
    session = FakeSession({"example.com": COMPLETE}, production=True)
    results, _ = checks(session, supportAddress="help@mail.example.com", alertAddress="team@example.org")
    assert any(status == "to do" and "on the MAIL FROM domain" in text for text, status in results.items())


def test_the_bootstrap_models_and_hosted_zone_are_reported():
    session = FakeSession({"example.com": COMPLETE}, production=True, bootstrapped=False,
                          profiles={"eu.anthropic.claude-haiku-5-5": "ACTIVE"},
                          zones=[{"Id": "/hostedzone/Z0123456789", "Name": "example.com.", "Config": {"PrivateZone": False}}])
    results, facts = checks(session)
    assert any(status == "to do" and "isn't bootstrapped" in text for text, status in results.items())
    assert any(status == "to do" and text.startswith("largeModelId") for text, status in results.items())
    assert facts == {"zone": "Z0123456789"}


def test_a_check_that_cant_read_is_a_note_and_the_others_still_run():
    class NoSes(FakeSession):
        def get_account(self):
            raise Refused("AccessDeniedException")

    results, _ = checks(NoSes({"example.com": COMPLETE}))
    assert results["Couldn't read the SES account: AccessDeniedException."] == "note"
    assert any(text.startswith("smallModelId") for text in results)
