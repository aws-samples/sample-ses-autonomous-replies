# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

import os
import sys

import aws_cdk
import cdk_nag

from infra import ComplaintsStack, settings

app = aws_cdk.App()
try:
    config = settings.load(app.node)
except ValueError as error:
    sys.exit(str(error))

ComplaintsStack(
    app, config.stack_name,
    settings=config,
    env=aws_cdk.Environment(account=config.account, region=config.region),
    description="AnyCompany Speedy Delivery: delivery emails answered with Amazon SES Autonomous Replies and Amazon Bedrock AgentCore (sample)",
)

aws_cdk.Aspects.of(app).add(cdk_nag.AwsSolutionsChecks())

app.synth()
