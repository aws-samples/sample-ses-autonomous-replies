#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Write the harness's system prompt and tool schema, which the stack deploys.

Run it from the City_Tours_Newsletter_sample folder after changing agent/system_prompt.md,
agent/harness_instructions.md or the tools in agent/tours.py or agent/harness_tools.py:

    python3 scripts/build_harness.py

It writes agent/harness_prompt.txt and agent/harness_tools.json. tests/test_harness.py fails while
either is out of date.
"""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "agent"))

import harness_tools  # noqa: E402


def main() -> None:
    changed = harness_tools.build_files()
    print(f"Updated {', '.join(changed)}." if changed else "Both files were up to date.")


if __name__ == "__main__":
    main()
