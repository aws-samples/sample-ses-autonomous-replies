# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The AgentCore Runtime entry point. The Mail Manager Reply action invokes it for each email, and
again when a call times out or fails in a way that may pass (Amazon SES Developer Guide, The reply
engine contract, read 2026-12-10).

The SDK serves GET /ping and POST /invocations on port 8080. It runs this synchronous handler
in its thread pool, so health checks are answered while a complaint is processed, and it sends
the returned dict back as the JSON body.
"""
from bedrock_agentcore import BedrockAgentCoreApp

import inbound

app = BedrockAgentCoreApp()


@app.entrypoint
def invoke(payload):
    return inbound.handle_safely(payload)


if __name__ == "__main__":
    app.run()
