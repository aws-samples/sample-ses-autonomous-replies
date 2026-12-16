# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

import sys
from pathlib import Path

# The agent's modules import each other by bare name, as they do inside the container.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent-code"))
