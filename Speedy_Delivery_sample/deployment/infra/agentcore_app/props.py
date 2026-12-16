# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

from aws_cdk import (
    aws_codebuild as codebuild,
    aws_lambda as _lambda,
)

from dataclasses import dataclass, field
from typing import Dict, Optional


@dataclass
class AgentCoreAppPatternProps:
    agent_runtime_name: str
    source_code_path: str

    agent_runtime_environment_variables: Dict[str, str] = field(default_factory=dict)
    agent_runtime_network_mode: Optional[str] = 'PUBLIC'

    codebuild_environment: codebuild.BuildEnvironment = field(default_factory=lambda: codebuild.BuildEnvironment(
        build_image=codebuild.LinuxArmBuildImage.AMAZON_LINUX_2_STANDARD_3_0,
        compute_type=codebuild.ComputeType.LARGE,
        privileged=True,
    ))

    python_runtime: Optional[_lambda.Runtime] = _lambda.Runtime.PYTHON_3_15
    image_tag: Optional[str] = 'latest'
