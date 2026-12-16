# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

import json

import aws_cdk as cdk
import cdk_nag
import pytest
from aws_cdk.assertions import Annotations, Match, Template

from infra import ComplaintsStack, settings

CONTEXT = {"supportAddress": "help@help.example.com", "callCentreAddress": "callcentre@example.com",
           "alertAddress": "support-team@example.com",
           "sesIdentity": "example.com", "companyName": "AnyCompany"}


@pytest.fixture(autouse=True)
def account(monkeypatch):
    monkeypatch.setenv("CDK_DEFAULT_ACCOUNT", "111122223333")
    monkeypatch.setenv("CDK_DEFAULT_REGION", "eu-west-3")


def load(**context):
    return settings.load(cdk.App(context={**CONTEXT, **context}).node)


def synth(**context):
    app = cdk.App(context={**CONTEXT, **context})
    config = settings.load(app.node)
    stack = ComplaintsStack(app, config.stack_name, settings=config,
                            env=cdk.Environment(account=config.account, region=config.region))
    cdk.Aspects.of(app).add(cdk_nag.AwsSolutionsChecks())
    return stack, Template.from_stack(stack)


# -- Settings --------------------------------------------------------------------------------

def test_every_missing_setting_is_reported_at_once():
    with pytest.raises(ValueError) as error:
        settings.load(cdk.App().node)
    for key in ("supportAddress", "callCentreAddress", "sesIdentity", "companyName", "alertAddress"):
        assert key in str(error.value)


def test_the_models_default_to_the_regions_geographic_profiles():
    config = load()
    assert (config.small_model_id, config.large_model_id) == (
        "eu.anthropic.claude-haiku-5-5", "eu.anthropic.claude-opus-4-5-20251101-v1:0")


def test_a_region_without_a_known_prefix_needs_the_models_named(monkeypatch):
    monkeypatch.setenv("CDK_DEFAULT_REGION", "me-central-1")
    with pytest.raises(ValueError, match="smallModelId is missing"):
        load()
    assert load(smallModelId="global.anthropic.claude-haiku-5-5",
                largeModelId="global.anthropic.claude-opus-5-5").region == "me-central-1"


@pytest.mark.parametrize("context, message", [
    ({"supportAddress": "help@example.com"}, "must be on a subdomain"),
    ({"supportAddress": "help@other.example.org"}, "is not on sesIdentity"),
    ({"supportAddress": "not an address"}, "supportAddress 'not an address' is not valid"),
    ({"customerAliases": {"callcentre@example.com": "*"}}, "is the call-centre address"),
    ({"customerAliases": {"Help@help.example.com": "*"}}, "is the support address"),
    ({"customerAliases": {"you@example.org": "not an address"}}, "customerAliases"),
    ({"customerAliases": "not json"}, "customerAliases"),
    ({"customerAliases": {"you@example.org": []}}, "customerAliases"),
    ({"companyName": 'Any "Company"'}, "companyName"),
    ({"companyName": "AnyCompany, Inc."}, "companyName"),
    ({"companyName": "AnyCompany (Support)"}, "companyName"),
    ({"callCentreAddress": "a@example.com, b@example.com"}, "callCentreAddress"),
    ({"smallModelId": "custom.anthropic.claude-haiku-5-5"}, "must start with one of"),
    ({"smallModelThinking": "maybe"}, "smallModelThinking"),
    ({"alertAddress": "team@help.example.com"}, "alertAddress .* must not be on help.example.com"),
    ({"alertAddress": "not an address"}, "alertAddress"),
    ({"alertAddress": f"team@{'a' * 64}.example.org"}, "alertAddress"),
    ({"sesIdentity": f"{'a' * 64}.example.com"}, "sesIdentity"),
    ({"sesIdentity": "example..com"}, "sesIdentity"),
    ({"sesIdentity": "example"}, "sesIdentity"),
    ({"alertAddress": "team@example.org."}, "alertAddress"),
    ({"customerAliases": {"you@example.org\n": "ana@example.com"}}, "customerAliases"),
    ({"alertAddress": "callcentre@example.com",
      "connectInstanceArn": "arn:aws:connect:eu-west-3:111122223333:instance/11111111-2222-3333-4444-555555555555"},
     "not the Amazon Connect address"),
])
def test_a_wrong_setting_is_refused(context, message):
    with pytest.raises(ValueError, match=message):
        load(**context)


def test_the_stack_is_named_for_the_sample_unless_set():
    assert load().stack_name == "SpeedyDelivery"


@pytest.mark.parametrize("aliases, expected", [
    ({"You@Example.org": "ANA@example.com"}, ["ana@example.com"]),
    ('{"You@Example.org": "ANA@example.com"}', ["ana@example.com"]),
    ({"You@Example.org": ["ana@example.com", "carla@example.com"]}, ["ana@example.com", "carla@example.com"]),
    ({"You@Example.org": "*"}, ["*"]),
])
def test_customer_aliases_map_a_test_address_to_sample_customers(aliases, expected):
    assert load(customerAliases=aliases).customer_aliases == {"you@example.org": expected}
    assert load().customer_aliases == {}


def test_dmarc_is_required_unless_turned_off():
    assert load().require_dmarc is True
    assert load(requireDmarc="false").require_dmarc is False


# -- The stack -------------------------------------------------------------------------------

def test_cdk_nag_finds_no_errors():
    stack, _ = synth()
    assert Annotations.from_stack(stack).find_error("*", Match.any_value()) == []


def test_nothing_from_the_old_receiving_path_is_created():
    _, template = synth()
    for kind in ("AWS::SQS::Queue", "AWS::SES::ReceiptRuleSet", "AWS::SES::ReceiptRule", "AWS::S3::Bucket",
                 "AWS::Lambda::EventSourceMapping"):
        template.resource_count_is(kind, 0)
    template.resource_count_is("AWS::Lambda::Function", 1)  # the image build trigger


def test_the_messages_table_is_keyed_by_sender_and_message():
    _, template = synth()
    template.has_resource_properties("AWS::DynamoDB::Table", {
        "KeySchema": [{"AttributeName": "Sender", "KeyType": "HASH"}, {"AttributeName": "MessageId", "KeyType": "RANGE"}],
        "TimeToLiveSpecification": {"AttributeName": "ExpiresAt", "Enabled": True},
    })


def test_the_credits_table_has_one_item_per_order_and_no_expiry():
    _, template = synth()
    template.resource_count_is("AWS::DynamoDB::Table", 2)
    template.has_resource_properties("AWS::DynamoDB::Table", {
        "KeySchema": [{"AttributeName": "OrderId", "KeyType": "HASH"}],
        "TimeToLiveSpecification": Match.absent(),
        "PointInTimeRecoverySpecification": {"PointInTimeRecoveryEnabled": True},
    })


def test_the_runtime_may_add_a_credit_but_never_change_or_remove_one():
    _, template = synth()
    [credits] = [s for s in statements(template) if s.get("Sid") == "CreditsTable"]
    assert sorted(credits["Action"]) == ["dynamodb:GetItem", "dynamodb:PutItem"]


def test_the_runtime_may_count_handovers_in_the_messages_table_and_delete_nothing():
    _, template = synth()
    [messages] = [s for s in statements(template) if s.get("Sid") == "MessagesTable"]
    assert sorted(messages["Action"]) == ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query",
                                          "dynamodb:UpdateItem"]


def test_the_runtime_gets_the_settings():
    _, template = synth()
    template.has_resource_properties("AWS::BedrockAgentCore::Runtime", {"EnvironmentVariables": Match.object_like({
        "HANDOVER_FROM": "help@help.example.com", "CALL_CENTRE_ADDRESS": "callcentre@example.com", "CUSTOMER_ALIASES": "{}",
        "COMPANY_NAME": "AnyCompany", "SMALL_MODEL_ID": "eu.anthropic.claude-haiku-5-5",
        "SMALL_MODEL_THINKING": "off", "REQUIRE_DMARC": "true", "AWS_DEFAULT_REGION": "eu-west-3"})})


def statements(template):
    found = []
    for policy in template.find_resources("AWS::IAM::Policy").values():
        found += policy["Properties"]["PolicyDocument"]["Statement"]
    return found


def test_the_handover_may_go_only_from_the_support_address_to_the_call_centre():
    _, template = synth()
    [handover] = [s for s in statements(template) if s.get("Sid") == "HandOverToTheCallCentre"]
    assert handover["Condition"] == {
        "StringEquals": {"ses:FromAddress": "help@help.example.com"},
        "ForAllValues:StringEquals": {"ses:Recipients": ["callcentre@example.com"]},
        "Null": {"ses:Recipients": "false"}}


def test_the_models_are_granted_as_profile_and_foundation_model():
    _, template = synth()
    [models] = [s for s in statements(template) if s.get("Sid") == "Models"]
    text = json.dumps(models["Resource"])
    assert "inference-profile/eu.anthropic.claude-haiku-5-5" in text
    assert "arn:aws:bedrock:*::foundation-model/anthropic.claude-haiku-5-5" in text
    assert "foundation-model/anthropic.claude-opus-4-5-20251101-v1:0" in text


# -- Amazon Connect --------------------------------------------------------------------------

SAME_ACCOUNT = "arn:aws:connect:us-east-1:111122223333:instance/11111111-2222-3333-4444-555555555555"
OTHER_ACCOUNT = "arn:aws:connect:us-east-1:444455556666:instance/11111111-2222-3333-4444-555555555555"
OTHER_ROLE = "arn:aws:iam::444455556666:role/SpeedyDelivery-connect-handover"


def test_without_an_instance_the_runtime_emails_the_call_centre_and_nothing_else():
    _, template = synth()
    sids = {s.get("Sid") for s in statements(template)}
    assert "HandOverToTheCallCentre" in sids and "HandOverToAmazonConnect" not in sids
    template.has_resource_properties("AWS::BedrockAgentCore::Runtime", {"EnvironmentVariables": Match.object_like({
        "CONNECT_INSTANCE_ARN": "", "CONNECT_ROLE_ARN": ""})})


def test_an_instance_in_the_stacks_account_is_granted_start_email_contact_only():
    _, template = synth(connectInstanceArn=SAME_ACCOUNT)
    found = {s.get("Sid"): s for s in statements(template)}
    assert "HandOverToTheCallCentre" not in found, "no SES send permission once Amazon Connect has the handover"
    assert found["HandOverToAmazonConnect"]["Action"] == "connect:StartEmailContact"
    assert found["HandOverToAmazonConnect"]["Resource"] == [SAME_ACCOUNT, f"{SAME_ACCOUNT}/contact-flow/*",
                                                                f"{SAME_ACCOUNT}/contact/*"]
    template.has_resource_properties("AWS::BedrockAgentCore::Runtime", {"EnvironmentVariables": Match.object_like({
        "CONNECT_INSTANCE_ARN": SAME_ACCOUNT, "CONNECT_ROLE_ARN": "", "CONNECT_FLOW_ID": ""})})


def test_the_flow_that_opens_the_guide_reaches_the_runtime():
    _, template = synth(connectInstanceArn=SAME_ACCOUNT, connectFlowId="22222222-3333-4444-5555-666666666666")
    template.has_resource_properties("AWS::BedrockAgentCore::Runtime", {"EnvironmentVariables": Match.object_like({
        "CONNECT_FLOW_ID": "22222222-3333-4444-5555-666666666666"})})


def test_an_instance_in_another_account_is_reached_through_its_role_only():
    _, template = synth(connectInstanceArn=OTHER_ACCOUNT, connectRoleArn=OTHER_ROLE)
    found = {s.get("Sid"): s for s in statements(template)}
    assert found["HandOverToAmazonConnect"]["Action"] == "sts:AssumeRole"
    assert found["HandOverToAmazonConnect"]["Resource"] == OTHER_ROLE
    assert "connect:StartEmailContact" not in json.dumps(statements(template))
    template.has_output("ConnectRoleArn", {"Value": OTHER_ROLE})


@pytest.mark.parametrize("context, message", [
    ({"connectInstanceArn": "arn:aws:connect:us-east-1:444455556666:instance/not-an-id"}, "connectInstanceArn"),
    ({"connectInstanceArn": OTHER_ACCOUNT}, "connectRoleArn is missing"),
    ({"connectRoleArn": OTHER_ROLE}, "needs connectInstanceArn"),
    ({"connectInstanceArn": OTHER_ACCOUNT, "connectRoleArn": "arn:aws:iam::111122223333:role/x"}, "instance's account"),
    ({"connectInstanceArn": SAME_ACCOUNT, "connectRoleArn": "arn:aws:iam::111122223333:role/x"}, "only for an instance"),
    ({"connectInstanceArn": OTHER_ACCOUNT, "connectRoleArn": "not a role"}, "connectRoleArn"),
    ({"connectFlowId": "22222222-3333-4444-5555-666666666666"}, "connectFlowId needs connectInstanceArn"),
    ({"connectInstanceArn": SAME_ACCOUNT, "connectFlowId": f"{SAME_ACCOUNT}/contact-flow/x"}, "the flow's ID"),
])
def test_a_wrong_connect_setting_is_refused(context, message):
    with pytest.raises(ValueError, match=message):
        load(**context)


def test_the_connect_settings_give_the_instances_region_and_account():
    config = load(connectInstanceArn=OTHER_ACCOUNT, connectRoleArn=OTHER_ROLE)
    assert (config.connect_region, config.connect_account) == ("us-east-1", "444455556666")
    assert (load().connect_region, load().connect_account) == ("", "")


def test_nothing_in_the_stack_may_invoke_the_runtime():
    # Only the Reply action's role, made by the setup script, and administrators may invoke it.
    _, template = synth()
    assert "bedrock-agentcore:InvokeAgentRuntime" not in json.dumps(statements(template))


def test_the_outputs_the_setup_script_reads_are_there():
    _, template = synth()
    for name in ("RuntimeArn", "ArchiveId", "ArchiveArn", "SupportAddress", "SesIdentity", "CompanyName",
                 "MessagesTableName", "CreditsTableName", "RuntimeRoleArn", "ConnectRoleArn", "AlertTopicArn",
                 "AlertKeyArn", "AlertAddress"):
        template.has_output(name, Match.any_value())


# -- The team's alerts -----------------------------------------------------------------------

ALARMS_ONLY = {"StringEquals": {"aws:SourceAccount": "111122223333"},
               "ArnLike": {"aws:SourceArn": "arn:aws:cloudwatch:eu-west-3:111122223333:alarm:*"}}
CONFIGURATION_SETS_ONLY = {"StringEquals": {"aws:SourceAccount": "111122223333"},
                           "ArnLike": {"aws:SourceArn": "arn:aws:ses:eu-west-3:111122223333:configuration-set/*"}}


def test_the_alert_topic_is_encrypted_with_a_key_that_cloudwatch_alarms_may_use():
    _, template = synth()
    [key_id] = [k for k in template.find_resources("AWS::KMS::Key") if k.startswith("AlertKey")]
    key = template.find_resources("AWS::KMS::Key")[key_id]["Properties"]
    assert key["EnableKeyRotation"] is True
    [cloudwatch] = [s for s in key["KeyPolicy"]["Statement"] if s.get("Sid") == "CloudWatchAlarms"]
    assert cloudwatch["Principal"] == {"Service": "cloudwatch.amazonaws.com"}
    assert sorted(cloudwatch["Action"]) == ["kms:Decrypt", "kms:GenerateDataKey*"]
    assert cloudwatch["Condition"] == ALARMS_ONLY
    template.has_resource_properties("AWS::SNS::Topic", {"KmsMasterKeyId": {"Fn::GetAtt": [key_id, "Arn"]}})


def test_ses_may_use_the_key_and_publish_for_this_accounts_configuration_sets_only():
    # The threading configuration set's bounces and complaints go to the topic.
    _, template = synth()
    [key] = [k for name, k in template.find_resources("AWS::KMS::Key").items() if name.startswith("AlertKey")]
    [for_key] = [s for s in key["Properties"]["KeyPolicy"]["Statement"] if s.get("Sid") == "BouncesAndComplaints"]
    [policy] = template.find_resources("AWS::SNS::TopicPolicy").values()
    [for_topic] = [s for s in policy["Properties"]["PolicyDocument"]["Statement"]
                   if s.get("Sid") == "BouncesAndComplaints"]
    for statement in (for_key, for_topic):
        assert statement["Principal"] == {"Service": "ses.amazonaws.com"}
        assert statement["Condition"] == CONFIGURATION_SETS_ONLY
    assert sorted(for_key["Action"]) == ["kms:Decrypt", "kms:GenerateDataKey*"]
    assert for_topic["Action"] == "sns:Publish"


def test_only_cloudwatch_alarms_of_this_account_are_allowed_by_the_topic_policy_and_only_over_tls():
    _, template = synth()
    [policy] = template.find_resources("AWS::SNS::TopicPolicy").values()
    found = {s.get("Sid"): s for s in policy["Properties"]["PolicyDocument"]["Statement"]}
    assert found["CloudWatchAlarms"]["Principal"] == {"Service": "cloudwatch.amazonaws.com"}
    assert found["CloudWatchAlarms"]["Action"] == "sns:Publish"
    assert found["CloudWatchAlarms"]["Condition"] == ALARMS_ONLY
    assert any(s["Effect"] == "Deny" and s["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}
               for s in found.values())


def test_the_alert_address_is_subscribed_by_email():
    _, template = synth()
    template.has_resource_properties("AWS::SNS::Subscription", {"Protocol": "email",
                                                               "Endpoint": "support-team@example.com"})
