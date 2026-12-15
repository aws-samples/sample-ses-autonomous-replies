#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Upload knowledge files to the City Tours agent: notes about tours and cities.

Usage, from the City_Tours_Newsletter_sample folder:
    python3 scripts/upload_knowledge.py knowledge/                 # every .md file in the folder
    python3 scripts/upload_knowledge.py notes.md [more.md ...] [--dry-run]
    python3 scripts/upload_knowledge.py --list
    python3 scripts/upload_knowledge.py --remove market-food-walk-boston

A knowledge file is a note: Markdown whose front matter names the tours it is about, by tour id.

    ---
    title: Market Food Walk in Boston, guide notes
    tours: market-food-walk-boston, market-food-walk-paris
    ---
    ...

The agent gets a tour's notes whenever it looks the tour up. A note can name a city instead of
tours ("city: Paris"), and the agent reads it with read_notes. Its id is its file name.

The agent's tables keep one copy of each file: uploading the same text again changes nothing,
and uploading an edit replaces it.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import archive  # noqa: E402  (beside this file)

ROOT = pathlib.Path(__file__).resolve().parent.parent
CATALOG = ROOT / "data" / "tours.json"
# A knowledge file goes into the model's context whole, so each one is kept short.
MAX_TEXT_CHARS = 20_000


class NotUploadable(ValueError):
    """The file cannot be uploaded as it is."""


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:64]


def front_matter(text: str) -> tuple[dict[str, str], str]:
    """The "key: value" lines between the first two "---" lines, and the text after them."""
    lines = text.lstrip("﻿").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    meta = {}
    for index, line in enumerate(lines[1:], 1):
        if line.strip() == "---":
            return meta, "\n".join(lines[index + 1:]).strip()
        key, _, value = line.partition(":")
        if key.strip():
            meta[key.strip().lower()] = value.strip().strip('"').strip("'")
    raise NotUploadable("The front matter has no closing '---' line.")


def parse_note(doc_id: str, text: str, tour_ids: set[str]) -> dict:
    meta, body = front_matter(text)
    if not meta.get("title"):
        raise NotUploadable("A note needs a 'title:' in its front matter.")
    tours = [tour.strip() for tour in meta.get("tours", "").split(",") if tour.strip()]
    unknown = sorted(set(tours) - tour_ids)
    if unknown:
        raise NotUploadable(f"No such tour: {', '.join(unknown)}. Use tour ids from data/tours.json.")
    if not tours and not meta.get("city"):
        raise NotUploadable("A note needs 'tours:' or 'city:' in its front matter, so the agent knows what it is about.")
    return {"docId": meta.get("id") or doc_id, "kind": "notes", "title": meta["title"],
            "city": meta.get("city", ""), "tours": tours, "text": body, "sources": []}


def read_inputs(paths: list[pathlib.Path]) -> list[tuple[str, str]]:
    """(id, text) for every .md file named, or in a folder named."""
    found = []
    for path in paths:
        if path.is_dir():
            # README.md and files starting with "_", such as _template.md, are not knowledge.
            found += [(slug(md.stem), md.read_text(encoding="utf-8")) for md in sorted(path.glob("*.md"))
                      if not md.name.startswith(("_", ".")) and md.name.lower() != "readme.md"]
        elif path.suffix.lower() == ".md":
            found.append((slug(path.stem), path.read_text(encoding="utf-8")))
        else:
            raise NotUploadable(f"{path}: give .md files or a folder of them.")
    return found


def build_documents(paths: list[pathlib.Path], city: str = "", tours: list[dict] | None = None) -> list[dict]:
    tours = tours if tours is not None else json.loads(CATALOG.read_text(encoding="utf-8"))["tours"]
    tour_ids = {tour["tourId"] for tour in tours}
    documents = []
    for doc_id, text in read_inputs(paths):
        document = parse_note(doc_id, text, tour_ids)
        document["city"] = document["city"] or city
        if not document["text"]:
            raise NotUploadable(f"{doc_id} has no text.")
        if len(document["text"]) > MAX_TEXT_CHARS:
            raise NotUploadable(f"{doc_id} is {len(document['text'])} characters, over {MAX_TEXT_CHARS}. Split it.")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", document["docId"]):
            raise NotUploadable(f"{document['docId']!r}: an id is lowercase letters, digits and hyphens.")
        document["contentHash"] = archive.content_hash(document)
        documents.append(document)
    ids = [document["docId"] for document in documents]
    duplicates = sorted({doc_id for doc_id in ids if ids.count(doc_id) > 1})
    if duplicates:
        raise NotUploadable(f"Two files have the id {', '.join(duplicates)}.")
    return documents


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("paths", nargs="*", type=pathlib.Path, help=".md files, or folders of them.")
    parser.add_argument("--city", default="", help="The city the files are about, when they don't say.")
    parser.add_argument("--stack-name", default="CityTours")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be uploaded, and upload nothing.")
    parser.add_argument("--list", action="store_true", help="List what the agent has.")
    parser.add_argument("--remove", action="append", default=[], metavar="ID", help="Remove a file from the agent.")
    args = parser.parse_args()
    if not (args.paths or args.list or args.remove):
        parser.error("give files to upload, --list or --remove.")

    documents = build_documents(args.paths, args.city) if args.paths else []
    for document in documents:
        about = ", ".join(document["tours"]) or document["city"] or "no tour or city"
        print(f"{document['docId']}: {document['kind']}, about {about}, {len(document['text'])} characters, "
              f"{len(document['sources'])} sources")
    if args.dry_run:
        return

    import boto3

    stack = boto3.client("cloudformation").describe_stacks(StackName=args.stack_name)["Stacks"][0]
    outputs = {output["OutputKey"]: output["OutputValue"] for output in stack.get("Outputs", [])}
    table = boto3.resource("dynamodb").Table(outputs["KnowledgeTableName"])
    for document in documents:
        print(f"  {document['docId']}: {archive.put_versioned(table, 'docId', document)}")
    for doc_id in args.remove:
        table.delete_item(Key={"docId": doc_id})
        print(f"  {doc_id}: removed")
    if args.list:
        items = table.scan().get("Items", [])
        for item in sorted(items, key=lambda item: item["docId"]):
            print(f"{item['docId']}  [{item['kind']}]  {item['title']}  ({', '.join(item.get('tours', [])) or item.get('city', '')})  "
                  f"updated {item.get('updatedAt', '')}")


if __name__ == "__main__":
    main()
