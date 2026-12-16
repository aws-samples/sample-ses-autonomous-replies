#checkov:skip=CKV_DOCKER_2:Healthcheck handled by AgentCore Runtime
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

FROM public.ecr.aws/docker/library/python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Non-root user with UID 1000
RUN useradd -m -u 1000 bedrock_agentcore
USER bedrock_agentcore

# AgentCore Runtime calls the agent on port 8080
EXPOSE 8080

COPY . .

CMD ["opentelemetry-instrument", "python", "-m", "main"]
