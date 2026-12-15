# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests of scripts/setup_ses.py: what it would create, and the preflight that stops it first."""
import argparse
import importlib.util
import logging
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location("setup_ses", ROOT / "scripts" / "setup_ses.py")
setup_ses = importlib.util.module_from_spec(_spec)
sys.modules["setup_ses"] = setup_ses
_spec.loader.exec_module(setup_ses)

# The example account number from the AWS documentation.
EXAMPLE_OWNER = "111122223333"
OUTPUTS = {"RuntimeArn": "arn:aws:bedrock-agentcore:eu-west-3:111122223333:runtime/SpeedyDelivery-abc",
           "ArchiveId": "a-1", "ArchiveArn": "arn:aws:ses:eu-west-3:111122223333:mailmanager-archive/a-1",
           "SupportAddress": "help@help.example.com", "SesIdentity": "example.com",
           "CompanyName": "AnyCompany Speedy Delivery", "CallCentreAddress": "team@example.org",
           "AlertTopicArn": "arn:aws:sns:eu-west-3:111122223333:alerts", "AlertKeyArn": "arn:aws:kms:eu-west-3:111122223333:key/k-1",
           "AlertAddress": "support-team@example.com"}
# An IAM Identity Center role: its ARN has a path, and its sessions' ARNs don't.
ADMIN_ROLE = f"arn:aws:iam::{EXAMPLE_OWNER}:role/aws-reserved/sso.amazonaws.com/eu-west-3/AWSReservedSSO_Admin_0123"
ADMIN_SESSION = f"arn:aws:sts::{EXAMPLE_OWNER}:assumed-role/AWSReservedSSO_Admin_0123/someone"
REPLY_ROLE = f"arn:aws:iam::{EXAMPLE_OWNER}:role/support-reply-action"
TESTER_ROLE = f"arn:aws:iam::{EXAMPLE_OWNER}:role/testers/SpeedyTester"
# The runtime's own log group, named after the last part of its ARN.
LOG_GROUP = "/aws/bedrock-agentcore/runtimes/SpeedyDelivery-abc-DEFAULT"


def args(**overrides):
    values = {"stack_name": "SpeedyDelivery", "name": "support", "from_name": None, "reply_prefix": "support",
              "reply_name": None, "hosted_zone_id": None, "dry_run": True, "admin_role_arn": None}
    return argparse.Namespace(**{**values, **overrides})


# -- What it creates ------------------------------------------------------------------------

def test_the_role_is_for_this_rule_set_only():
    policy = setup_ses.trust_policy("111122223333", "arn:aws:ses:eu-west-3:111122223333:mailmanager-rule-set/rs-1")
    [statement] = policy["Statement"]
    assert statement["Principal"] == {"Service": "ses.amazonaws.com"}
    assert statement["Condition"] == {"StringEquals": {"aws:SourceAccount": "111122223333"},
                                      "ArnLike": {"aws:SourceArn": "arn:aws:ses:eu-west-3:111122223333:mailmanager-rule-set/rs-1"}}


def test_the_role_may_invoke_the_runtime_and_send_from_the_support_address_only():
    identities = setup_ses.identity_arns("eu-west-3", EXAMPLE_OWNER, "example.com", "Help@help.example.com")
    assert identities == [f"arn:aws:ses:eu-west-3:{EXAMPLE_OWNER}:identity/{name}"
                          for name in ("example.com", "help.example.com", "help@help.example.com")]
    policy = setup_ses.reply_policy(OUTPUTS["RuntimeArn"], identities, "arn:configuration-set", "help@help.example.com")
    invoke, send = policy["Statement"]
    assert invoke["Action"] == "bedrock-agentcore:InvokeAgentRuntime"
    assert invoke["Resource"] == [OUTPUTS["RuntimeArn"], f"{OUTPUTS['RuntimeArn']}/runtime-endpoint/DEFAULT"]
    assert send["Action"] == ["ses:SendEmail", "ses:SendRawEmail"]
    assert send["Resource"] == [*identities, "arn:configuration-set"]
    assert send["Condition"] == {"StringEquals": {"ses:FromAddress": "help@help.example.com"}}


def test_only_the_reply_role_and_the_administrators_may_invoke_the_runtime():
    runtime = OUTPUTS["RuntimeArn"]
    allow, deny = setup_ses.runtime_policy(runtime, [REPLY_ROLE, ADMIN_ROLE])["Statement"]
    assert allow["Effect"] == "Allow" and allow["Principal"] == {"AWS": [REPLY_ROLE, ADMIN_ROLE]}
    assert allow["Action"] == "bedrock-agentcore:InvokeAgentRuntime" and allow["Resource"] == runtime
    # Everyone else is denied every way of invoking it, whatever their own policies allow.
    assert deny["Effect"] == "Deny" and deny["Principal"] == "*" and deny["Resource"] == runtime
    assert "bedrock-agentcore:InvokeAgentRuntime" in deny["Action"]
    assert "bedrock-agentcore:InvokeAgentRuntimeCommand" in deny["Action"] and len(deny["Action"]) == 6
    assert deny["Condition"] == {"ArnNotLike": {"aws:PrincipalArn": [REPLY_ROLE, ADMIN_ROLE]}}


def test_the_answers_bounces_and_complaints_go_to_the_alert_topic():
    assert setup_ses.event_destination(OUTPUTS["AlertTopicArn"]) == {
        "Enabled": True, "MatchingEventTypes": ["BOUNCE", "COMPLAINT"],
        "SnsDestination": {"TopicArn": OUTPUTS["AlertTopicArn"]}}


def the_rules():
    return setup_ses.rules(reply_role="arn:reply-role", alert_role="arn:alert-role", topic_arn=OUTPUTS["AlertTopicArn"],
                           runtime_arn=OUTPUTS["RuntimeArn"], from_header="AnyCompany <help@help.example.com>",
                           configuration_set="support-threading", archive_id="a-1",
                           answered_domains=["bounce.example.com", "help.example.com"])


def test_the_rules_answer_then_archive_and_carry_on_after_a_failure():
    _large, answer, archive = the_rules()
    reply = answer["Actions"][0]["Reply"]
    assert (answer["Name"], archive["Name"]) == ("answer-the-email", "archive-every-email")
    assert reply["Engine"] == {"AgentCoreRuntime": {"AgentRuntimeArn": OUTPUTS["RuntimeArn"], "RuntimeQualifier": "DEFAULT"}}
    assert reply["ActionFailurePolicy"] == "CONTINUE" and archive["Actions"][0]["Archive"]["ActionFailurePolicy"] == "CONTINUE"
    assert reply["ConfigurationSetName"] == "support-threading"
    assert "Conditions" not in archive


def test_the_reply_action_gives_up_after_an_hour():
    assert the_rules()[1]["Actions"][0]["Reply"]["RetryTimeMinutes"] == 60


def test_an_email_too_large_for_the_reply_action_goes_to_the_team_and_no_email_goes_to_both():
    large, answer, _archive = the_rules()
    assert large["Name"] == "large-email-to-the-team"
    assert large["Actions"] == [{"PublishToSns": {"ActionFailurePolicy": "CONTINUE", "RoleArn": "arn:alert-role",
                                                  "TopicArn": OUTPUTS["AlertTopicArn"], "PayloadType": "HEADERS"}}]
    [over] = large["Conditions"]
    at_most, _recipients = answer["Conditions"]
    assert over["NumberExpression"] == {"Evaluate": {"Attribute": "MESSAGE_SIZE"}, "Operator": "GREATER_THAN",
                                        "Value": 4_000_000}
    assert at_most["NumberExpression"] == {**over["NumberExpression"], "Operator": "LESS_THAN_OR_EQUAL"}


def test_the_reply_rule_answers_the_threading_addresses_and_the_receiving_subdomain_only():
    _large, answer, _archive = the_rules()
    assert answer["Conditions"][1]["StringExpression"] == {
        "Evaluate": {"Attribute": "RECIPIENT"}, "Operator": "ENDS_WITH",
        "Values": ["@bounce.example.com", "@help.example.com"]}


def test_the_alert_role_may_publish_to_the_alert_topic_with_its_key_only():
    publish, key = setup_ses.alert_policy(OUTPUTS["AlertTopicArn"], OUTPUTS["AlertKeyArn"])["Statement"]
    assert (publish["Action"], publish["Resource"]) == ("sns:Publish", OUTPUTS["AlertTopicArn"])
    assert (key["Action"], key["Resource"]) == (["kms:GenerateDataKey*", "kms:Decrypt"], OUTPUTS["AlertKeyArn"])


def test_the_alarms_count_skips_failures_and_three_lines_in_the_runtimes_log_for_the_team():
    skipped, failed, handover, not_handled, limit = setup_ses.alarms(
        setup_ses.names("support"), rule_set_id="rs-1", topic_arn=OUTPUTS["AlertTopicArn"],
        support_address="help@help.example.com", archive_id="a-1", runtime_arn=OUTPUTS["RuntimeArn"],
        namespace="SpeedyDelivery")
    assert (skipped["AlarmName"], failed["AlarmName"]) == ("support-reply-skipped-unauthenticated", "support-reply-failed")
    assert (skipped["MetricName"], failed["MetricName"]) == ("ReplySkipped", "ReplyFailed")
    assert skipped["Dimensions"] == [{"Name": "RuleSetId", "Value": "rs-1"}, {"Name": "Reason", "Value": "UnauthenticatedSender"}]
    assert failed["Dimensions"] == [{"Name": "RuleSetId", "Value": "rs-1"}]
    for alarm in (skipped, failed):
        assert alarm["Namespace"] == "AWS/SES/MailManager"
        assert "help@help.example.com" in alarm["AlarmDescription"]
    assert (handover["AlarmName"], handover["Namespace"], handover["MetricName"], handover["Dimensions"]) == (
        "support-handover-failed", "SpeedyDelivery", "HandoverFailed", [])
    assert (not_handled["AlarmName"], not_handled["MetricName"]) == ("support-email-not-handled", "EmailNotHandled")
    assert (limit["AlarmName"], limit["MetricName"]) == ("support-answer-limit", "AnswerLimitReached")
    for alarm in (handover, not_handled, limit):
        assert alarm["Namespace"] == "SpeedyDelivery" and alarm["Dimensions"] == []
        assert LOG_GROUP in alarm["AlarmDescription"]
    for alarm in (skipped, failed, handover, not_handled, limit):
        assert alarm["AlarmActions"] == [OUTPUTS["AlertTopicArn"]] and "a-1" in alarm["AlarmDescription"]
        assert (alarm["Statistic"], alarm["Threshold"], alarm["TreatMissingData"]) == ("Sum", 1, "notBreaching")
        # PutMetricAlarm's limit.
        assert len(alarm["AlarmDescription"]) <= 1024


def test_the_metric_filters_count_three_lines_on_the_runtimes_log():
    requests = setup_ses.metric_filters(setup_ses.names("support"), runtime_arn=OUTPUTS["RuntimeArn"],
                                        namespace="SpeedyDelivery")
    assert [(r["logGroupName"], r["filterName"], r["filterPattern"]) for r in requests] == [
        (LOG_GROUP, "support-handover-failed", setup_ses.HANDOVER_FAILED),
        (LOG_GROUP, "support-email-not-handled", setup_ses.NOT_HANDLED),
        (LOG_GROUP, "support-answer-limit", setup_ses.ANSWER_LIMIT)]
    assert requests[0]["metricTransformations"] == [
        {"metricName": "HandoverFailed", "metricNamespace": "SpeedyDelivery", "metricValue": "1"}]


def test_each_filter_pattern_matches_its_own_line_in_the_runtimes_log_only():
    import inbound

    lines = []
    catcher = logging.Handler()
    catcher.emit = lambda record: lines.append(inbound._handler.format(record))
    inbound.logger.addHandler(catcher)
    try:
        # The messages hand_over, handle_safely and answer log (test_inbound.py checks them).
        for what in ("Could not hand ses-1 to a person", "Could not handle the event", "Could not answer ses-1"):
            try:
                raise RuntimeError("x")
            except RuntimeError as error:
                inbound.log_failure(what, error)
        inbound.logger.warning("Daily answer limit: NO_REPLY to %s, the AI has worked on %d emails today",
                               "ses-1", 1000)
    finally:
        inbound.logger.removeHandler(catcher)
    # A CloudWatch Logs regular expression is written between percent signs.
    found = {name: [bool(re.compile(pattern.strip("%")).search(line)) for line in lines]
             for name, pattern in (("handover", setup_ses.HANDOVER_FAILED), ("not handled", setup_ses.NOT_HANDLED),
                                   ("limit", setup_ses.ANSWER_LIMIT))}
    assert found == {"handover": [True, False, False, False], "not handled": [False, True, False, False],
                     "limit": [False, False, False, True]}


def test_the_configuration_set_threads_replies_to_the_rule_set_and_archives():
    request = setup_ses.configuration_set_request("support-threading", "arn:rule-set", "support", "AnyCompany", "arn:archive")
    assert request["TrackingOptions"]["MessageThreading"] == {
        "Status": "ENABLED", "ReplyRuleSetArn": "arn:rule-set", "ReplyToLocalPartPrefix": "support",
        "ReplyToDisplayName": "AnyCompany"}
    assert request["ArchivingOptions"] == {"ArchiveArn": "arn:archive"}


def test_the_traffic_policy_accepts_only_the_receiving_subdomain():
    [statement] = setup_ses.traffic_policy_statements("help.example.com")
    assert statement["Conditions"][0]["StringExpression"] == {
        "Evaluate": {"Attribute": "RECIPIENT"}, "Operator": "ENDS_WITH", "Values": ["@help.example.com"]}


# -- The settings ---------------------------------------------------------------------------

def problems(support="help@help.example.com", mail_from="bounce.example.com", **overrides):
    a = args(**{"from_name": "AnyCompany", "reply_name": "AnyCompany", **overrides})
    return setup_ses.check_settings(a, support_address=support, identity="example.com", mail_from_domain=mail_from)


def test_good_settings_have_no_problems():
    assert problems() == []


@pytest.mark.parametrize("kwargs, words", [
    ({"support": "help@example.com"}, "on a subdomain"),
    ({"support": "help@bounce.example.com"}, "MAIL FROM"),
    ({"support": "help@help.example.org"}, "isn't on the identity"),
    ({"name": "No Caps"}, "--name"),
    ({"reply_prefix": "-bad"}, "--reply-prefix"),
    ({"from_name": 'Any "Company"'}, "--from-name"),
    ({"from_name": "AnyCompany, Inc."}, "--from-name"),
    ({"reply_name": "Support (AnyCompany)"}, "--reply-name"),
])
def test_each_bad_setting_is_named(kwargs, words):
    assert any(words in problem for problem in problems(**kwargs))


# -- The preflight --------------------------------------------------------------------------

class Missing(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


class Clients(dict):
    """The calls the preflight makes, with what an account with nothing created yet returns."""

    def __init__(self, *, outputs=None, sandbox=False, dkim="SUCCESS", taken=(), log_group=True, default_set=None):
        from botocore.exceptions import ClientError

        def client_error(code):
            return ClientError({"Error": {"Code": code}}, "Call")

        class Stub:
            def __init__(self, **calls):
                self.__dict__.update(calls)

        outputs = OUTPUTS if outputs is None else outputs

        def get_email_identity(EmailIdentity):
            found = {"VerifiedForSendingStatus": True, "DkimAttributes": {"Status": dkim},
                     "MailFromAttributes": {"MailFromDomain": "bounce.example.com", "MailFromDomainStatus": "SUCCESS"}}
            if default_set and EmailIdentity == default_set[0]:
                return {**found, "ConfigurationSetName": default_set[1]}
            if EmailIdentity == "example.com":
                return found
            raise client_error("NotFoundException")

        def get_configuration_set(ConfigurationSetName):
            if default_set and ConfigurationSetName == default_set[1]:
                return {"TrackingOptions": {"MessageThreading": {"Status": default_set[2]}}}
            if "configurationSet" in taken:
                return {}
            raise client_error("NotFoundException")

        def get_role(RoleName):
            if any(names[key] == RoleName for key in ("replyRole", "alertRole") if key in taken):
                return {}
            if RoleName == ADMIN_ROLE.rsplit("/", 1)[1]:
                return {"Role": {"Arn": ADMIN_ROLE}}
            raise client_error("NoSuchEntity")

        def get_resource_policy(resourceArn):
            if "runtimePolicy" in taken:
                return {"policy": "{}"}
            raise client_error("ResourceNotFoundException")

        names = setup_ses.names("support")
        alarms = [{"AlarmName": names[key]} for key in ("unauthenticatedAlarm", "failedAlarm", "handoverAlarm",
                                                        "notHandledAlarm", "answerLimitAlarm") if key in taken]
        groups = [{"logGroupName": LOG_GROUP}] if log_group else []
        filters = [{"filterName": names["handoverAlarm"]}] if "handoverFilter" in taken else []
        filters += [{"filterName": names["answerLimitAlarm"]}] if "answerLimitFilter" in taken else []

        super().__init__(
            sts=Stub(get_caller_identity=lambda: {"Account": EXAMPLE_OWNER, "Arn": ADMIN_SESSION}),
            cloudformation=Stub(describe_stacks=lambda StackName: {"Stacks": [{"Outputs": [
                {"OutputKey": k, "OutputValue": v} for k, v in outputs.items()]}]}),
            sesv2=Stub(get_account=lambda: {"SendingEnabled": True, "ProductionAccessEnabled": not sandbox,
                                            "SendQuota": {"Max24HourSend": 200}},
                       get_email_identity=get_email_identity, get_configuration_set=get_configuration_set),
            mailmanager=Stub(list_rule_sets=lambda **_: {"RuleSets": [{"RuleSetName": "support-rules"}] if "ruleSet" in taken else []},
                             list_traffic_policies=lambda **_: {"TrafficPolicies": []},
                             list_ingress_points=lambda **_: {"IngressPoints": []}),
            iam=Stub(get_role=get_role),
            cloudwatch=Stub(describe_alarms=lambda AlarmNames: {"MetricAlarms": alarms}),
            logs=Stub(describe_log_groups=lambda logGroupNamePrefix: {"logGroups": groups},
                      describe_metric_filters=lambda **_: {"metricFilters": filters}),
            route53=Stub(get_hosted_zone=lambda Id: {"HostedZone": {"Name": "example.com."}},
                         list_resource_record_sets=lambda **_: {"ResourceRecordSets": []}),
            **{"bedrock-agentcore-control": Stub(get_resource_policy=get_resource_policy)},
        )


def test_the_preflight_reads_everything_from_the_stack_and_creates_nothing():
    a = args()
    found = setup_ses.preflight(a, Clients(), "eu-west-3")
    assert found["receivingDomain"] == "help.example.com" and found["mailFromDomain"] == "bounce.example.com"
    assert a.from_name == a.reply_name == "AnyCompany Speedy Delivery"
    assert found["notes"] == []
    # The role running the script, by its ARN with its path.
    assert found["administrators"] == [ADMIN_ROLE]


@pytest.mark.parametrize("given, words", [
    ([f"arn:aws:iam::{EXAMPLE_OWNER}:role/AWSReservedSSO_Admin_0123"], "with its path"),
    (["arn:aws:iam::444455556666:role/Admin"], "in account 111122223333"),
    ([ADMIN_SESSION], "isn't the ARN of a role or user"),
    ([f"arn:aws:iam::{EXAMPLE_OWNER}:role/admins/"], "isn't the ARN of a role or user"),
    ([f"arn:aws:iam::{EXAMPLE_OWNER}:role/{'a' * 65}"], "isn't the ARN of a role or user"),
])
def test_an_administrator_arn_that_wouldnt_match_the_role_is_refused(given, words):
    with pytest.raises(setup_ses.SetupError, match=words):
        setup_ses.preflight(args(admin_role_arn=given), Clients(), "eu-west-3")


@pytest.mark.parametrize("domain, valid", [
    ("help.example.com", True), ("a.bc", True), ("x-1.example.com", True),
    ("example", False), ("example..com", False), ("example.com.", False), ("-x.example.com", False),
    ("example.c0m", False), (f"{'a' * 64}.com", False), ("a.b", False),
])
def test_a_domain_is_checked_label_by_label(domain, valid):
    assert setup_ses.is_domain(domain) is valid


def sdk_clients():
    """The installed SDK's service models, in the shape check_sdk reads: no session, no credentials."""
    import botocore.session

    model = botocore.session.get_session().get_service_model
    return {name: SimpleNamespace(meta=SimpleNamespace(service_model=model(name))) for name in ("sesv2", "mailmanager")}


def test_the_pinned_sdk_knows_message_threading_and_the_reply_action():
    setup_ses.check_sdk(sdk_clients())


def test_an_older_sdk_is_refused_before_anything_is_created():
    class Model:
        def shape_for(self, _name):
            return type("Shape", (), {"members": {}})()

    old = type("Client", (), {"meta": type("Meta", (), {"service_model": Model()})})()
    with pytest.raises(setup_ses.SetupError, match="pip install -r source/requirements.txt"):
        setup_ses.check_sdk({"sesv2": old, "mailmanager": old})


def test_the_sdk_accepts_the_configuration_set_and_the_rules():
    from botocore.validate import ParamValidator

    clients = sdk_clients()
    rule_set_arn = f"arn:aws:ses:eu-west-3:{EXAMPLE_OWNER}:mailmanager-rule-set/rs-0123456789abcdefghijklmn"
    requests = [
        (clients["sesv2"], "CreateConfigurationSet", setup_ses.configuration_set_request(
            "support-threading", rule_set_arn, "support", OUTPUTS["CompanyName"], OUTPUTS["ArchiveArn"])),
        (clients["mailmanager"], "UpdateRuleSet", {"RuleSetId": "rs-0123456789abcdefghijklmn", "Rules": setup_ses.rules(
            reply_role=REPLY_ROLE, alert_role=f"arn:aws:iam::{EXAMPLE_OWNER}:role/support-alert-action",
            topic_arn=OUTPUTS["AlertTopicArn"], runtime_arn=OUTPUTS["RuntimeArn"],
            from_header=f"AnyCompany <{OUTPUTS['SupportAddress']}>", configuration_set="support-threading",
            archive_id=OUTPUTS["ArchiveId"], answered_domains=["bounce.example.com", "help.example.com"])}),
    ]
    for client, operation, request in requests:
        report = ParamValidator().validate(request, client.meta.service_model.operation_model(operation).input_shape)
        assert not report.has_errors(), report.generate_report()


def test_a_role_iam_hasnt_propagated_yet_is_retried(monkeypatch):
    from botocore.exceptions import ClientError

    monkeypatch.setattr(setup_ses.time, "sleep", lambda _seconds: None)
    attempts = []

    def update_rule_set(**kw):
        attempts.append(kw)
        if len(attempts) == 1:
            raise ClientError({"Error": {"Code": "ValidationException", "Message": "Unable to assume the role"}},
                              "UpdateRuleSet")

    mailmanager = Recorder([], "mailmanager", update_rule_set=update_rule_set,
                           get_rule_set=lambda RuleSetId: {"Rules": [{"Name": "answer-the-email"}]})
    setup_ses.write_rules(mailmanager, "rs-1", [{"Name": "answer-the-email"}])
    assert len(attempts) == 2


def test_a_dry_run_prints_the_runtimes_policy_and_the_metric_filters_and_creates_nothing(capsys):
    setup_ses.setup(args(), Clients(), "eu-west-3")
    printed = capsys.readouterr().out
    policy = setup_ses.json.loads(printed[printed.index("{", printed.index("resource-based policy")):
                                          printed.index("And these alarms")])
    assert policy["Statement"][0]["Principal"] == {"AWS": ["<reply role>", ADMIN_ROLE]}
    start = printed.index("[", printed.index("these metric filters"))
    shown, _ = setup_ses.json.JSONDecoder().raw_decode(printed, start)
    assert [(f["logGroupName"], f["filterPattern"]) for f in shown] == [
        (LOG_GROUP, setup_ses.HANDOVER_FAILED), (LOG_GROUP, setup_ses.NOT_HANDLED), (LOG_GROUP, setup_ses.ANSWER_LIMIT)]


def test_an_administrator_given_by_its_exact_arn_is_used():
    assert setup_ses.preflight(args(admin_role_arn=[ADMIN_ROLE]), Clients(), "eu-west-3")["administrators"] == [ADMIN_ROLE]


def test_the_preflight_notes_the_sandbox_and_an_unverified_call_centre():
    notes = setup_ses.preflight(args(), Clients(sandbox=True), "eu-west-3")["notes"]
    assert any("sandbox" in note for note in notes) and any("team@example.org" in note for note in notes)


@pytest.mark.parametrize("clients, words", [
    (Clients(outputs={k: v for k, v in OUTPUTS.items() if k != "SupportAddress"}), "SupportAddress"),
    (Clients(dkim="PENDING"), "DKIM"),
    (Clients(outputs={k: v for k, v in OUTPUTS.items() if k != "AlertTopicArn"}), "AlertTopicArn"),
    (Clients(taken=("ruleSet", "replyRole", "configurationSet")), "already exists"),
    (Clients(taken=("alertRole",)), "support-alert-action already exists"),
    (Clients(taken=("failedAlarm",)), "support-reply-failed already exists"),
    (Clients(taken=("handoverAlarm",)), "support-handover-failed already exists"),
    (Clients(taken=("handoverFilter",)), "Metric filter support-handover-failed already exists"),
    (Clients(taken=("answerLimitAlarm",)), "support-answer-limit already exists"),
    (Clients(taken=("answerLimitFilter",)), "Metric filter support-answer-limit already exists"),
    (Clients(default_set=("example.com", "everything", "ENABLED")),
     "example.com's default configuration set everything"),
    (Clients(default_set=("help@help.example.com", "everything", "ENABLED")), "Remove the default configuration set"),
    (Clients(log_group=False), "test_complaints.py --stack SpeedyDelivery first"),
    (Clients(taken=("runtimePolicy",)), "already has a resource-based policy"),
])
def test_the_preflight_stops_before_anything_is_created(clients, words):
    with pytest.raises(setup_ses.SetupError, match=words):
        setup_ses.preflight(args(), clients, "eu-west-3")


def test_a_default_configuration_set_matters_only_with_threading_and_handover_emails():
    assert setup_ses.preflight(args(), Clients(default_set=("example.com", "everything", "DISABLED")), "eu-west-3")
    connect = {**OUTPUTS, "ConnectInstanceArn": "arn:aws:connect:us-east-1:111122223333:instance/i-1"}
    assert setup_ses.preflight(args(), Clients(outputs=connect, default_set=("example.com", "everything", "ENABLED")),
                               "eu-west-3")


# -- Bringing a setup up to date, and taking it down ---------------------------------------------

class Recorder:
    """Records every call made to it, and returns what `answers` gives for a call's name."""

    def __init__(self, calls, service, **answers):
        self._calls, self._service, self._answers = calls, service, answers

    def __getattr__(self, name):
        def call(*args, **kwargs):
            self._calls.append((self._service, name, kwargs))
            answer = self._answers.get(name)
            return answer(*args, **kwargs) if callable(answer) else (answer or {})
        return call


@pytest.fixture
def recorded(tmp_path, monkeypatch):
    """A state file from a setup made before the alert role, and clients that record their calls."""
    from botocore.exceptions import ClientError

    state = {"stackName": "SpeedyDelivery", "region": "eu-west-3", "account": EXAMPLE_OWNER, "identity": "example.com",
             "supportAddress": "help@help.example.com", "fromHeader": "AnyCompany <help@help.example.com>",
             "ruleSetId": "rs-1", "ruleSetArn": "arn:aws:ses:eu-west-3:111122223333:mailmanager-rule-set/rs-1",
             "replyRole": "support-reply-action", "configurationSet": "support-threading"}
    state_file = tmp_path / ".setup-state.json"
    state_file.write_text(setup_ses.json.dumps(state))
    monkeypatch.setattr(setup_ses, "STATE_FILE", state_file)
    monkeypatch.setattr(setup_ses.time, "sleep", lambda _seconds: None)
    calls, written = [], []

    def update_rule_set(RuleSetId, Rules):
        written[:] = Rules

    roles = {arn.rsplit("/", 1)[1]: arn for arn in (REPLY_ROLE, ADMIN_ROLE, TESTER_ROLE)}

    def get_role(RoleName):
        if RoleName in roles:
            return {"Role": {"Arn": roles[RoleName]}}
        raise ClientError({"Error": {"Code": "NoSuchEntity"}}, "GetRole")

    def create_role(**kw):
        roles[kw["RoleName"]] = f"arn:aws:iam::{EXAMPLE_OWNER}:role/{kw['RoleName']}"
        return {"Role": {"Arn": roles[kw["RoleName"]]}}

    policies = {}

    def get_resource_policy(resourceArn):
        if resourceArn in policies:
            return {"policy": policies[resourceArn]}
        raise ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "GetResourcePolicy")

    def put_resource_policy(resourceArn, policy):
        policies[resourceArn] = policy

    clients = {
        "sts": type("Sts", (), {"meta": type("Meta", (), {"region_name": "eu-west-3"}),
                                "get_caller_identity": lambda self: {"Arn": ADMIN_SESSION}})(),
        "cloudformation": Recorder(calls, "cloudformation", describe_stacks=lambda StackName: {"Stacks": [{"Outputs": [
            {"OutputKey": k, "OutputValue": v} for k, v in OUTPUTS.items()]}]}),
        "iam": Recorder(calls, "iam", get_role=get_role, get_waiter=lambda waiter_name: Recorder(calls, "waiter"),
                        create_role=create_role),
        "cloudwatch": Recorder(calls, "cloudwatch"),
        "logs": Recorder(calls, "logs", describe_log_groups=lambda logGroupNamePrefix: {
            "logGroups": [{"logGroupName": LOG_GROUP}]}),
        "mailmanager": Recorder(calls, "mailmanager", update_rule_set=update_rule_set,
                                get_rule_set=lambda RuleSetId: {"Rules": written}),
        "sesv2": Recorder(calls, "sesv2"),
        "route53": Recorder(calls, "route53"),
        "bedrock-agentcore-control": Recorder(calls, "agentcore", get_resource_policy=get_resource_policy,
                                              put_resource_policy=put_resource_policy),
    }
    return clients, calls, state_file, policies


def test_an_update_adds_the_alert_role_the_large_email_rule_and_the_alarms_to_an_older_setup(recorded):
    clients, calls, state_file, _ = recorded
    setup_ses.update_rules(clients, "eu-west-3")
    [created] = [kw for service, name, kw in calls if name == "create_role"]
    assert created["RoleName"] == "support-alert-action"
    assert "mailmanager-rule-set/rs-1" in created["AssumeRolePolicyDocument"]
    [rule_set] = [kw for service, name, kw in calls if name == "update_rule_set"]
    assert [rule["Name"] for rule in rule_set["Rules"]] == ["large-email-to-the-team", "answer-the-email", "archive-every-email"]
    alarms = [kw["AlarmName"] for service, name, kw in calls if name == "put_metric_alarm"]
    assert alarms == ["support-reply-skipped-unauthenticated", "support-reply-failed", "support-handover-failed",
                      "support-email-not-handled", "support-answer-limit"]
    [handover] = [kw for service, name, kw in calls if name == "put_metric_alarm" and kw["MetricName"] == "HandoverFailed"]
    assert handover["Namespace"] == "SpeedyDelivery"
    filters = [kw for service, name, kw in calls if name == "put_metric_filter"]
    assert [(f["logGroupName"], f["filterPattern"]) for f in filters] == [
        (LOG_GROUP, setup_ses.HANDOVER_FAILED), (LOG_GROUP, setup_ses.NOT_HANDLED), (LOG_GROUP, setup_ses.ANSWER_LIMIT)]
    assert {f["metricTransformations"][0]["metricNamespace"] for f in filters} == {"SpeedyDelivery"}
    state = setup_ses.json.loads(state_file.read_text())
    assert state["alertRole"] == "support-alert-action" and state["alarms"] == sorted(alarms)
    assert state["metricFilters"] == [{"logGroupName": LOG_GROUP, "filterName": name} for name in (
        "support-handover-failed", "support-email-not-handled", "support-answer-limit")]
    assert "metricFilter" not in state


def test_an_update_limits_the_reply_role_to_the_support_address_and_the_rule_to_the_answered_domains(recorded):
    clients, calls, _, _ = recorded
    clients["sesv2"]._answers["get_email_identity"] = lambda EmailIdentity: {
        "MailFromAttributes": {"MailFromDomain": "bounce.example.com", "MailFromDomainStatus": "SUCCESS"}}
    setup_ses.update_rules(clients, "eu-west-3")
    [policy] = [kw for service, name, kw in calls if name == "put_role_policy" and kw["PolicyName"] == "reply-action"]
    _invoke, send = setup_ses.json.loads(policy["PolicyDocument"])["Statement"]
    assert send["Condition"] == {"StringEquals": {"ses:FromAddress": "help@help.example.com"}}
    assert f"arn:aws:ses:eu-west-3:{EXAMPLE_OWNER}:identity/help.example.com" in send["Resource"]
    [rule_set] = [kw for service, name, kw in calls if name == "update_rule_set"]
    assert rule_set["Rules"][1]["Conditions"][1]["StringExpression"]["Values"] == [
        "@bounce.example.com", "@help.example.com"]


def test_an_update_moves_an_older_setups_one_metric_filter_to_the_list(recorded):
    clients, calls, state_file, _ = recorded
    older = setup_ses.json.loads(state_file.read_text())
    older["metricFilter"] = {"logGroupName": LOG_GROUP, "filterName": "support-handover-failed"}
    state_file.write_text(setup_ses.json.dumps(older))
    setup_ses.update_rules(clients, "eu-west-3")
    state = setup_ses.json.loads(state_file.read_text())
    assert "metricFilter" not in state and len(state["metricFilters"]) == 3


def test_an_update_stops_before_changing_anything_until_the_runtime_has_a_log_group(recorded):
    clients, calls, _, _ = recorded
    clients["logs"]._answers["describe_log_groups"] = lambda logGroupNamePrefix: {"logGroups": []}
    with pytest.raises(setup_ses.SetupError, match="doesn't exist yet"):
        setup_ses.update_rules(clients, "eu-west-3")
    assert [name for service, name, kw in calls] == ["describe_stacks", "describe_log_groups"]


def test_an_update_limits_who_may_invoke_the_runtime_and_sends_bounces_to_the_team(recorded):
    clients, calls, state_file, policies = recorded
    setup_ses.update_rules(clients, "eu-west-3")
    allow, _ = setup_ses.json.loads(policies[OUTPUTS["RuntimeArn"]])["Statement"]
    assert allow["Principal"] == {"AWS": [REPLY_ROLE, ADMIN_ROLE]}
    [destination] = [kw for service, name, kw in calls if name == "create_configuration_set_event_destination"]
    assert destination["ConfigurationSetName"] == "support-threading"
    assert destination["EventDestination"]["SnsDestination"]["TopicArn"] == OUTPUTS["AlertTopicArn"]
    state = setup_ses.json.loads(state_file.read_text())
    assert state["runtimePolicy"] == {"runtimeArn": OUTPUTS["RuntimeArn"], "principals": [REPLY_ROLE, ADMIN_ROLE]}
    assert state["eventDestination"] == "bounces-and-complaints"


def test_a_second_update_keeps_the_recorded_administrators_unless_given_others(recorded):
    clients, calls, state_file, policies = recorded
    setup_ses.update_rules(clients, "eu-west-3", [TESTER_ROLE])
    clients["sts"].get_caller_identity = lambda: pytest.fail("the recorded administrators are enough")
    setup_ses.update_rules(clients, "eu-west-3")
    allow, _ = setup_ses.json.loads(policies[OUTPUTS["RuntimeArn"]])["Statement"]
    assert allow["Principal"] == {"AWS": [REPLY_ROLE, TESTER_ROLE]}


def test_an_update_wont_replace_a_runtime_policy_it_didnt_put(recorded):
    clients, calls, _, policies = recorded
    policies[OUTPUTS["RuntimeArn"]] = "{}"
    with pytest.raises(setup_ses.SetupError, match="doesn't record"):
        setup_ses.update_rules(clients, "eu-west-3")
    assert not [call for call in calls if call[1] in ("put_resource_policy", "update_rule_set")]


def test_the_teardown_removes_the_alarms_the_metric_filters_and_both_roles(recorded):
    clients, calls, state_file, _ = recorded
    setup_ses.update_rules(clients, "eu-west-3")
    calls.clear()
    setup_ses.teardown(clients)
    assert [kw["AlarmNames"] for service, name, kw in calls if name == "delete_alarms"] == [
        ["support-answer-limit", "support-email-not-handled", "support-handover-failed", "support-reply-failed",
         "support-reply-skipped-unauthenticated"]]
    assert [kw for service, name, kw in calls if name == "delete_metric_filter"] == [
        {"logGroupName": LOG_GROUP, "filterName": name}
        for name in ("support-handover-failed", "support-email-not-handled", "support-answer-limit")]
    assert [kw["RoleName"] for service, name, kw in calls if name == "delete_role"] == [
        "support-alert-action", "support-reply-action"]
    assert [kw for service, name, kw in calls if name == "delete_resource_policy"] == [
        {"resourceArn": OUTPUTS["RuntimeArn"]}]
    assert not state_file.exists()


@pytest.mark.parametrize("mode", ["--update-rules", "--teardown"])
def test_a_dry_run_cant_be_combined_with_a_mode_that_changes_resources(mode, capsys):
    with pytest.raises(SystemExit):
        setup_ses.argument_parser().parse_args([mode, "--dry-run"])
    assert "not allowed with argument" in capsys.readouterr().err
