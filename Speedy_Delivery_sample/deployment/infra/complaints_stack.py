# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The Speedy Delivery engine: the AgentCore runtime, its two tables, its permissions, the archive,
and the team's alert topic.

The SES and Mail Manager pieces that CloudFormation can't express yet (the configuration set with
message threading, and the rule set with the Reply action) are made by
scripts/setup_ses.py, from this stack's outputs.
"""
import json
from pathlib import Path

from aws_cdk import (
    CfnOutput,
    RemovalPolicy,
    Stack,
    aws_dynamodb as ddb,
    aws_iam as iam,
    aws_kms as kms,
    aws_ses as ses,
    aws_sns as sns,
    aws_sns_subscriptions as subscriptions,
)
from cdk_nag import NagSuppressions
from constructs import Construct

from .agentcore_app import AgentCoreAppPattern, AgentCoreAppPatternProps
from .settings import Settings

AGENT_CODE = Path(__file__).resolve().parents[2] / "source" / "agent-code"


def connect_contact_resources(instance_arn: str) -> list[str]:
    """What StartEmailContact authorizes. The service authorization reference lists the instance's
    flows, but IAM checks the instance itself, and with RelatedContactId the related contact too
    (seen 2026-12-02), so all three are granted. The flow that runs is the one associated with the
    destination email address."""
    return [instance_arn, f"{instance_arn}/contact-flow/*", f"{instance_arn}/contact/*"]


class ComplaintsStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, settings: Settings, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        table = ddb.Table(
            self, "MessagesTable",
            partition_key=ddb.Attribute(name="Sender", type=ddb.AttributeType.STRING),
            sort_key=ddb.Attribute(name="MessageId", type=ddb.AttributeType.STRING),
            billing_mode=ddb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="ExpiresAt",
            point_in_time_recovery_specification=ddb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
            removal_policy=RemovalPolicy.DESTROY,
        )
        # One item per order that got a credit. A conditional write on OrderId gives one credit per order.
        credits = ddb.Table(
            self, "CreditsTable",
            partition_key=ddb.Attribute(name="OrderId", type=ddb.AttributeType.STRING),
            billing_mode=ddb.BillingMode.PAY_PER_REQUEST,
            point_in_time_recovery_specification=ddb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
            removal_policy=RemovalPolicy.DESTROY,
        )

        # Every email of every conversation, both ways: the configuration set archives what is
        # sent, and the rule set's Archive action what arrives.
        archive = ses.CfnMailManagerArchive(
            self, "Archive",
            retention=ses.CfnMailManagerArchive.ArchiveRetentionProperty(retention_period="THREE_MONTHS"),
        )
        archive.apply_removal_policy(RemovalPolicy.DESTROY)

        # The team's topic. The setup script's CloudWatch alarms publish to it, and so does the rule
        # for emails too large for the Reply action, with their headers, and the
        # threading configuration set, with its bounces and complaints. The headers hold customers'
        # addresses, so it is encrypted, with a customer managed key: CloudWatch can't publish to a
        # topic encrypted with the AWS managed key (CloudWatch User Guide, read 2026-12-06).
        alarms = {"StringEquals": {"aws:SourceAccount": self.account},
                  "ArnLike": {"aws:SourceArn": f"arn:aws:cloudwatch:{self.region}:{self.account}:alarm:*"}}
        # Any configuration set in this account: the setup script names the threading set after the
        # stack is deployed.
        email_events = {"StringEquals": {"aws:SourceAccount": self.account},
                        "ArnLike": {"aws:SourceArn": f"arn:aws:ses:{self.region}:{self.account}:configuration-set/*"}}
        alert_key = kms.Key(self, "AlertKey", enable_key_rotation=True, removal_policy=RemovalPolicy.DESTROY,
                            description=f"Encrypts the {settings.company_name} alert topic.")
        alerts = sns.Topic(self, "AlertTopic", master_key=alert_key, enforce_ssl=True,
                           display_name=f"{settings.company_name} alerts"[:100])
        for sid, service, conditions in (("CloudWatchAlarms", "cloudwatch.amazonaws.com", alarms),
                                         ("BouncesAndComplaints", "ses.amazonaws.com", email_events)):
            alert_key.add_to_resource_policy(iam.PolicyStatement(
                sid=sid, principals=[iam.ServicePrincipal(service)],
                actions=["kms:Decrypt", "kms:GenerateDataKey*"], resources=["*"], conditions=conditions,
            ))
            alerts.add_to_resource_policy(iam.PolicyStatement(
                sid=sid, principals=[iam.ServicePrincipal(service)],
                actions=["sns:Publish"], resources=[alerts.topic_arn], conditions=conditions,
            ))
        # AWS emails the address a link to confirm the subscription. Until someone follows it, the
        # alerts go nowhere.
        alerts.add_subscription(subscriptions.EmailSubscription(settings.alert_address))

        app = AgentCoreAppPattern(
            self, "AgentCoreApp",
            AgentCoreAppPatternProps(
                agent_runtime_name=settings.runtime_name,
                source_code_path=str(AGENT_CODE),
                agent_runtime_environment_variables={
                    "MESSAGES_TABLE": table.table_name,
                    "CREDITS_TABLE": credits.table_name,
                    "CUSTOMER_ALIASES": json.dumps(settings.customer_aliases, sort_keys=True),
                    "HANDOVER_FROM": settings.support_address,
                    "CALL_CENTRE_ADDRESS": settings.call_centre_address,
                    "COMPANY_NAME": settings.company_name,
                    "SMALL_MODEL_ID": settings.small_model_id,
                    "LARGE_MODEL_ID": settings.large_model_id,
                    "SMALL_MODEL_THINKING": settings.small_model_thinking,
                    "REQUIRE_DMARC": "true" if settings.require_dmarc else "false",
                    "TTL_DAYS": "180",
                    "CONNECT_INSTANCE_ARN": settings.connect_instance_arn,
                    "CONNECT_ROLE_ARN": settings.connect_role_arn,
                    "CONNECT_FLOW_ID": settings.connect_flow_id,
                },
            ),
        )
        role = app.role

        # UpdateItem: each sender's daily count of handovers (store.py).
        role.add_to_policy(iam.PolicyStatement(
            sid="MessagesTable",
            actions=["dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem", "dynamodb:UpdateItem"],
            resources=[table.table_arn],
        ))
        # No UpdateItem or DeleteItem: the runtime can add a credit, never change or remove one.
        role.add_to_policy(iam.PolicyStatement(
            sid="CreditsTable",
            actions=["dynamodb:GetItem", "dynamodb:PutItem"],
            resources=[credits.table_arn],
        ))

        # A geographic or global inference profile can route a request to the foundation model in
        # any Region it covers, so the model is granted in every Region.
        profiles = sorted({settings.small_model_id, settings.large_model_id})
        role.add_to_policy(iam.PolicyStatement(
            sid="Models",
            actions=["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
            resources=[f"arn:aws:bedrock:{self.region}:{self.account}:inference-profile/{p}" for p in profiles]
                      + [f"arn:aws:bedrock:*::foundation-model/{p.split('.', 1)[1]}" for p in profiles],
        ))

        if settings.connect_role_arn:
            # The Amazon Connect instance is in another account: the role there starts the contacts.
            role.add_to_policy(iam.PolicyStatement(
                sid="HandOverToAmazonConnect",
                actions=["sts:AssumeRole"],
                resources=[settings.connect_role_arn],
            ))
        elif settings.connect_instance_arn:
            role.add_to_policy(iam.PolicyStatement(
                sid="HandOverToAmazonConnect",
                actions=["connect:StartEmailContact"],
                resources=connect_contact_resources(settings.connect_instance_arn),
            ))
        else:
            # The handover email: from the support address, to the call centre only. Null is needed
            # because ForAllValues matches when the key is missing.
            from_domain = settings.support_address.split("@", 1)[1]
            identities = sorted({settings.ses_identity, from_domain, settings.support_address})
            role.add_to_policy(iam.PolicyStatement(
                sid="HandOverToTheCallCentre",
                actions=["ses:SendEmail"],
                resources=[f"arn:aws:ses:{self.region}:{self.account}:identity/{i}" for i in identities],
                conditions={
                    "StringEquals": {"ses:FromAddress": settings.support_address},
                    "ForAllValues:StringEquals": {"ses:Recipients": [settings.call_centre_address]},
                    "Null": {"ses:Recipients": "false"},
                },
            ))

        NagSuppressions.add_resource_suppressions(
            role,
            [{"id": "AwsSolutions-IAM5", "reason": "The foundation model is granted in every Region its inference profile "
              "can route to, and Amazon Connect authorizes StartEmailContact on the instance's flows"}],
            apply_to_children=True,
        )

        runtime = app.agentcore_runtime
        outputs = {
            "RuntimeArn": runtime.attr_agent_runtime_arn,
            "RuntimeId": runtime.attr_agent_runtime_id,
            "RuntimeRoleArn": role.role_arn,
            "MessagesTableName": table.table_name,
            "CreditsTableName": credits.table_name,
            "ArchiveId": archive.attr_archive_id,
            "ArchiveArn": archive.attr_archive_arn,
            "SupportAddress": settings.support_address,
            "CallCentreAddress": settings.call_centre_address,
            "ConnectInstanceArn": settings.connect_instance_arn or "none",
            "ConnectRoleArn": settings.connect_role_arn or "none",
            "SesIdentity": settings.ses_identity,
            "CompanyName": settings.company_name,
            "AlertTopicArn": alerts.topic_arn,
            "AlertKeyArn": alert_key.key_arn,
            "AlertAddress": settings.alert_address,
        }
        for name, value in outputs.items():
            CfnOutput(self, name, value=value)
