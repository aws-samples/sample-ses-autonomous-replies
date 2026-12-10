#!/usr/bin/env node
// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0

import * as cdk from 'aws-cdk-lib';
import { CityToursStack } from '../lib/city-tours-stack';

const app = new cdk.App();
const context = (key: string) => app.node.tryGetContext(key);
// A number from cdk.context.json, or text from -c name=value. Unset or empty leaves the stack's default.
const numberFrom = (key: string) => (context(key) ?? '') === '' ? undefined : Number(context(key));
// An address without the spaces around it, which -c name="value " can leave. Unset or empty leaves
// the default.
const addressFrom = (key: string) => String(context(key) ?? '').trim() || undefined;

// The defaults are in this file, not in cdk.json: a key in cdk.json wins over the same key in
// cdk.context.json, where the README and AGENTS.md have people put their settings.
new CityToursStack(app, context('stackName') ?? 'CityTours', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: process.env.CDK_DEFAULT_REGION },
  description: 'Sample for Amazon SES Autonomous Replies: AnyCompany City Tours, an AgentCore agent as the Reply action engine.',
  agentName: context('agentName') ?? 'city_tours_agent',
  modelId: context('modelId') || undefined,
  contactEmail: addressFrom('contactEmail') ?? 'hello@example.com',
  requireSenderAuth: String(context('requireSenderAuth') ?? 'true') !== 'false',
  fromAddress: addressFrom('fromAddress'),
  handoverFrom: addressFrom('handoverFrom'),
  conciergeEmail: addressFrom('conciergeEmail'),
  teamEmail: addressFrom('teamEmail'),
  configurationSet: context('configurationSet') || undefined,
  requestAddress: addressFrom('requestAddress'),
  issueRequestsPerDay: numberFrom('issueRequestsPerDay'),
  // Off unless set, in cdk.context.json or with -c harness=true.
  harness: String(context('harness') ?? 'false') === 'true',
});
