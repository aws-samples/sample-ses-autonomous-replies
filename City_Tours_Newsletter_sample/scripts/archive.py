# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Versioned writes to the tables the agent reads: the newsletter issues and the knowledge files."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone


def content_hash(fields: dict) -> str:
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode("utf-8")).hexdigest()


def put_versioned(table, key_name: str, item: dict, first_attribute: str = "firstAt") -> str:
    """Writes item unless the stored copy has the same contentHash: "added", "updated" or "unchanged".

    The write is conditional, so uploading the same text again changes nothing.
    first_attribute keeps the time of the first write, and updatedAt the time of the latest.
    """
    from botocore.exceptions import ClientError

    fields = {key: value for key, value in item.items() if key != key_name}
    names = {f"#{index}": key for index, key in enumerate(fields)}
    values = {f":{index}": value for index, value in enumerate(fields.values())}
    names.update({"#key": key_name, "#hash": "contentHash", "#updated": "updatedAt", "#first": first_attribute})
    values[":now"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    values[":hash"] = item["contentHash"]
    try:
        response = table.update_item(
            Key={key_name: item[key_name]},
            UpdateExpression="SET " + ", ".join(f"#{index} = :{index}" for index in range(len(fields)))
                             + ", #updated = :now, #first = if_not_exists(#first, :now)",
            ConditionExpression="attribute_not_exists(#key) OR #hash <> :hash",
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
            ReturnValues="UPDATED_OLD",
        )
    except ClientError as error:
        if error.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return "unchanged"
        raise
    return "updated" if "contentHash" in response.get("Attributes", {}) else "added"
