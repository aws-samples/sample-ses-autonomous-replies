# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Renders a City Tours newsletter issue as email HTML and plain text, with no AWS calls.

An issue is a folder under newsletter/, such as newsletter/boston-01/: an issue.json and the
images it names. issue.json holds structured text, never HTML, and every value is escaped
here. The tours come from the tours table and are filtered to the issue's city, so the
newsletter lists what the agent can book.

The newsletter exists to show Autonomous Replies, so every part of it asks for a reply: a
banner under the title, a reply prompt after each section, a ready-made booking reply on each
tour, and example questions at the end.

Each reader gets the version for their tier. Club members see their perks with a reply that
books a members-only departure. Newsletter subscribers see the same perks with a reply that
joins the club. The perks come from agent/tours.py, the code that applies them.

The newsletter email template layout includes a card with the hero
image at the top, an issue band, and the sections. The card fills the reading pane up to CARD_WIDTH
pixels, and narrows on a phone. Tables carry the layout, because some email clients ignore
max-width on a div. Outlook for Windows ignores max-width altogether and uses the width
attributes, which are OUTLOOK_WIDTH.

Images travel inside the message as inline attachments. The HTML refers to each one as
cid:<content id>, and send_newsletter.py attaches exactly the images render() returns.
"""

from __future__ import annotations

import hashlib
import html
import importlib.util
import json
import pathlib
from collections.abc import Callable

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
# The runtime's code package has this file beside the agent's modules, and the issue folders in
# issues/ (lib/city-tours-stack.ts), so the agent can send an issue a reader asks for. In the
# repository, the issue folders are in newsletter/.
ISSUES_DIR = HERE / "issues" if (HERE / "issues").is_dir() else ROOT / "newsletter"
COMPANY = "AnyCompany City Tours"

BRAND = "#0F5F63"
BRAND_TINT = "#EEF6F6"
INK = "#16181D"
MUTED = "#5B6270"
RULE = "#EEE9E1"
SANS = "system-ui,-apple-system,'Segoe UI',Roboto,Arial,sans-serif"
SERIF = "Georgia,'Times New Roman',serif"
REPLY_ARROW = "↩"

# At 560 pixels the card fills about a third of Outlook for Mac's reading pane, and at 720 about
# half of Outlook for Mac's and Gmail's. The text column stays within the section
# images' 1032 pixels, and the card within the hero's 1120, so no image is shown wider than it is.
CARD_WIDTH = 960
CARD_PADDING = 28
CONTENT_WIDTH = CARD_WIDTH - 2 * CARD_PADDING
# The width attributes, which Outlook for Windows uses because it ignores max-width. They stay at
# 720 so that a fixed card doesn't scroll sideways in a narrow reading pane. Unverified: how
# Outlook for Windows shows the newsletter, at any width.
OUTLOOK_WIDTH = 720
OUTLOOK_CONTENT_WIDTH = OUTLOOK_WIDTH - 2 * CARD_PADDING

# Gmail shows only about the first 102 KB of a message's HTML and hides the rest.
MAX_HTML_BYTES = 100 * 1024
MAX_HERO_BYTES = 250 * 1024
MAX_IMAGE_BYTES = 200 * 1024
CONTENT_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
WEEKDAY_NAMES = dict(zip(WEEKDAYS, ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")))
# The tool descriptions name these groups too, because readers quote the headings.
FEATURED_GROUPS = (("popular", "Most popular"), ("specialty", "Small specialty tours"))

DEFAULT_BANNER = {
    "heading": "This email talks back",
    "text": ("Hit reply and ask anything about our tours, prices or start times, or tell us the "
             "tour, the day and how many of you are coming. Our assistant books it in this thread."),
}
MEMBER = "member"
PERKS_HEADING = {MEMBER: "Member Perks: they're all yours", "other": "Member Perks: join the club, it's free"}
JOIN_REPLY = "Join the club"
JOIN_TEXT = ("Reply and we'll ask for three things: your first name, your home city and what you love doing. "
             "No address, no phone number, no card.")
PERKS_ACCENT = "#9A6A14"
CLOSING_HEADING = "Hit reply. It talks back."
CLOSING_TEXT = ("Ask about any tour, price or start time, check what's free on a day, or book by "
                "naming the tour, the day and how many of you are coming. Our assistant, an AI agent, "
                "answers in this thread, usually within a minute, and books the seats while you wait. "
                "To keep the conversation going, reply to our latest email.")


# -- Loading an issue ----------------------------------------------------------------------

def load_issue(name: str, issues_dir: pathlib.Path = ISSUES_DIR) -> dict:
    """The issue in issues_dir/<name>/, each image checked and given its content id."""
    folder = issues_dir / name
    issue = json.loads((folder / "issue.json").read_text(encoding="utf-8"))
    for key in ("issue", "city", "title", "subtitle", "hero", "sections", "tours"):
        if key not in issue:
            raise ValueError(f"{folder / 'issue.json'} has no {key!r}.")

    slots = [("hero", issue["hero"], MAX_HERO_BYTES)]
    slots += [(f"section-{n}", section["image"], MAX_IMAGE_BYTES)
              for n, section in enumerate(issue["sections"], 1) if section.get("image")]
    if issue["tours"].get("image"):
        slots.append(("tours", issue["tours"]["image"], MAX_IMAGE_BYTES))
    for key, image, limit in slots:
        path = folder / image["file"]
        content_type = CONTENT_TYPES.get(path.suffix.lower())
        if content_type is None:
            raise ValueError(f"{path.name}: use JPEG or PNG, which every email app shows.")
        if path.stat().st_size > limit:
            raise ValueError(f"{path.name} is {path.stat().st_size} bytes, over the {limit}-byte limit.")
        if not image.get("alt"):
            raise ValueError(f"{path.name} needs alt text.")
        # Content-IDs are at most 78 characters, with no angle brackets or spaces.
        image.update(cid=f"{key}.{issue['issue']}@city-tours", path=path, contentType=content_type)
    return issue


def archive_item(issue_id: str, issue: dict) -> dict:
    """What the agent keeps of an issue: its own text, without images, reply prompts or tour cards.

    The reply prompts and tour cards are left out because they repeat the tour catalog, which
    the agent reads from the tours table. contentHash changes whenever the kept text does.
    """
    item = {
        "issueId": issue_id,
        "issue": int(issue["issue"]),
        "city": issue["city"],
        "title": issue["title"],
        "subtitle": issue["subtitle"],
        "sections": [{"heading": section["heading"],
                      "text": "\n\n".join(_block_text(block) for block in section["blocks"])}
                     for section in issue["sections"]],
    }
    item["contentHash"] = hashlib.sha256(json.dumps(item, sort_keys=True).encode("utf-8")).hexdigest()
    return item


def images_of(issue: dict) -> list[dict]:
    """Every image the issue shows, in the order they appear."""
    found = [issue["hero"]] + [section["image"] for section in issue["sections"] if section.get("image")]
    if issue["tours"].get("image"):
        found.append(issue["tours"]["image"])
    return found


# -- Tours ---------------------------------------------------------------------------------

def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def _days(days: list[str]) -> str:
    if len(days) == 7:
        return "every day"
    indexes = sorted(WEEKDAYS.index(day) for day in days)
    if len(indexes) >= 3 and indexes == list(range(indexes[0], indexes[-1] + 1)):
        return f"{WEEKDAYS[indexes[0]]} to {WEEKDAYS[indexes[-1]]}"
    return _join([WEEKDAYS[index] for index in indexes])


def tour_facts(tour: dict) -> str:
    """Duration, price and when it runs, in one line."""
    hours = f"{int(tour['durationMinutes']) / 60:g} hours"
    if not tour.get("bookable"):
        return f"{hours} · from {tour['priceUsd']} USD per group · any day, quoted by our team"
    return (f"{hours} · {tour['priceUsd']} USD per person · "
            f"{_days(tour['days'])} at {_join(list(tour['times']))}")


def booking_example(tour: dict) -> str:
    """A reply that books the tour, or asks for its quote, using a departure it really has."""
    city = tour["city"]
    if not tour.get("bookable"):
        return f"Quote me a {tour['name']} in {city} for {min(4, int(tour['maxPartySize']))}"
    day = next((day for day in ("Sat", "Sun") if day in tour["days"]), tour["days"][0])
    return (f"Book the {tour['name']} in {city} on {WEEKDAY_NAMES[day]} at {tour['times'][0]} "
            f"for {min(2, int(tour['maxPartySize']))}")


def member_perks() -> list[str]:
    """The club's perks, from the agent code that applies them."""
    path = HERE / "tours.py" if (HERE / "tours.py").is_file() else ROOT / "agent" / "tours.py"
    spec = importlib.util.spec_from_file_location("city_tours_agent_tours", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.member_perks()


def member_booking_example(tours: list[dict], city: str) -> str | None:
    """A reply that books a members-only departure in the city, or None if it has none."""
    tour = next((tour for tour in sorted(tours, key=lambda tour: tour["tourId"])
                 if tour.get("city") == city and tour.get("bookable") and tour.get("memberTimes")), None)
    if tour is None:
        return None
    day = next((day for day in ("Sat", "Sun") if day in tour["days"]), tour["days"][0])
    return (f"Book the {tour['name']} in {city} on {WEEKDAY_NAMES[day]} at {tour['memberTimes'][-1]} "
            f"for {min(2, int(tour['maxPartySize']))}")


def tour_groups(tours: list[dict], city: str) -> list[tuple[str, list[dict]]]:
    """The city's tours under the newsletter's headings, each group sorted by name."""
    groups = []
    for featured, label in FEATURED_GROUPS:
        chosen = sorted((tour for tour in tours if tour.get("city") == city and tour.get("featured") == featured),
                        key=lambda tour: tour["name"])
        if chosen:
            groups.append((label, chosen))
    return groups


# -- Rendering -----------------------------------------------------------------------------

def _esc(value) -> str:
    return html.escape(str(value), quote=True)


def _quoted(text: str) -> str:
    return f"“{text}”"


def _esc_keep_last_words(text: str) -> str:
    """Escaped, with a non-breaking space before the last word, so "for 2" never splits."""
    head, _, last = _esc(text).rpartition(" ")
    return f"{head}&nbsp;{last}" if head else last


def _h2(text: str) -> str:
    return (f'<h2 style="margin:26px 0 10px;font-family:{SERIF};font-size:19px;line-height:1.3;'
            f'font-weight:600;color:{INK}">{_esc(text)}</h2>')


def _section_image(image: dict, src: Callable[[dict], str]) -> str:
    return (f'<img src="{_esc(src(image))}" alt="{_esc(image["alt"])}" width="{OUTLOOK_CONTENT_WIDTH}" '
            f'style="display:block;width:100%;max-width:{CONTENT_WIDTH}px;height:auto;border:0;'
            'border-radius:8px;margin:4px 0 14px">')


def _block_html(block: dict) -> str:
    if "p" in block:
        return f'<p style="margin:0 0 14px">{_esc(block["p"])}</p>'
    if "list" in block:
        items = "".join(
            '<li style="margin:0 0 8px">'
            + (f'<strong style="color:{INK}">{_esc(item["lead"])}</strong> ' if item.get("lead") else "")
            + f'{_esc(item["text"])}</li>'
            for item in block["list"]
        )
        return f'<ul style="margin:0 0 14px;padding-left:22px">{items}</ul>'
    raise ValueError(f"Unknown block {sorted(block)}: use 'p' or 'list'.")


def _block_text(block: dict) -> str:
    if "p" in block:
        return block["p"]
    return "\n".join("- " + " ".join(part for part in (item.get("lead"), item["text"]) if part)
                     for item in block["list"])


def _reply_prompt(text: str) -> str:
    """The reply prompt after a section: an arrow and the issue's own line for it."""
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="margin:2px 0 10px;background:{BRAND_TINT};border-left:4px solid {BRAND};border-radius:6px">'
        f'<tr><td style="padding:10px 14px;font-family:{SANS};font-size:14px;line-height:1.5;color:{INK}">'
        f'<span style="color:{BRAND};font-weight:700">{REPLY_ARROW}</span>&nbsp; {_esc(text)}</td></tr></table>'
    )


def _tour_card(tour: dict) -> str:
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="margin:0 0 10px;border:1px solid {RULE};border-left:4px solid {BRAND};'
        'border-radius:8px;background:#FBFAF7"><tr><td style="padding:12px 14px">'
        f'<div style="font-family:{SANS};font-size:15px;font-weight:600;color:{INK}">{_esc(tour["name"])}</div>'
        f'<div style="margin-top:3px;font-size:14px;line-height:1.5;color:#333333">{_esc(tour["summary"])}</div>'
        f'<div style="margin-top:6px;font-family:{SANS};font-size:12px;color:{MUTED}">{_esc(tour_facts(tour))}</div>'
        f'<div style="margin-top:8px;font-family:{SANS};font-size:13px;line-height:1.4;color:{BRAND}">'
        f'<strong>{REPLY_ARROW} Reply</strong> {_esc_keep_last_words(_quoted(booking_example(tour)))}</div>'
        '</td></tr></table>'
    )


def perks_reply(tier: str, tours: list[dict], city: str) -> str:
    """What the callout asks the reader to reply: book a member's departure, or join."""
    if tier == MEMBER:
        return member_booking_example(tours, city) or "What are my member perks?"
    return JOIN_REPLY


def _perks_box(tier: str, perks: list[str], reply: str) -> str:
    items = "".join(f'<li style="margin:0 0 4px">{_esc(perk)}</li>' for perk in perks)
    note = "" if tier == MEMBER else (f'<div style="margin-top:8px;font-family:{SANS};font-size:13px;line-height:1.5;'
                                      f'color:{MUTED}">{_esc(JOIN_TEXT)}</div>')
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="margin:20px 0 6px;border:1px solid #F1DDA8;border-left:4px solid {PERKS_ACCENT};border-radius:10px;background:#FFF9EA">'
        '<tr><td style="padding:16px 18px">'
        f'<div style="font-family:{SERIF};font-size:19px;font-weight:600;color:{INK}">'
        f'{_esc(PERKS_HEADING[MEMBER if tier == MEMBER else "other"])}</div>'
        f'<ul style="margin:8px 0 0;padding-left:20px;font-family:{SANS};font-size:14px;line-height:1.5;color:{INK}">{items}</ul>'
        f'<div style="margin-top:10px;font-family:{SANS};font-size:14px;line-height:1.4;color:{PERKS_ACCENT}">'
        f'<strong>{REPLY_ARROW} Reply</strong> {_esc_keep_last_words(_quoted(reply))}</div>'
        f'{note}</td></tr></table>'
    )


def _closing_box(examples: list[str]) -> str:
    items = "".join(f'<li style="margin:0 0 4px">{_esc_keep_last_words(_quoted(example))}</li>' for example in examples)
    tries = (f'<div style="margin-top:10px;font-family:{SANS};font-size:13px;font-weight:600;color:{INK}">'
             f'Try one of these:</div><ul style="margin:6px 0 0;padding-left:20px;font-family:{SANS};'
             f'font-size:14px;line-height:1.5;color:{BRAND}">{items}</ul>') if examples else ""
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        'style="margin:20px 0 6px;border:1px solid #F0D9BF;border-radius:10px;background:#FDF6EE">'
        '<tr><td style="padding:16px 18px">'
        f'<div style="font-family:{SERIF};font-size:19px;font-weight:600;color:{INK}">{_esc(CLOSING_HEADING)}</div>'
        f'<div style="margin-top:6px;font-family:{SANS};font-size:14px;line-height:1.5;color:{MUTED}">{_esc(CLOSING_TEXT)}</div>'
        f'{tries}</td></tr></table>'
    )


def render(issue: dict, first_name: str, tours: list[dict],
           image_src: Callable[[dict], str] | None = None, tier: str = "subscriber",
           perks: list[str] | None = None, intro: list[str] | None = None) -> dict:
    """{subject, html, text, images} for one reader. images are the attachments the HTML uses.

    tier picks the version of the Member Perks callout. image_src gives an image's src
    attribute. It defaults to cid:<content id>; a preview passes one that points at the image
    files instead. intro is paragraphs after the greeting, for an issue a reader asked for.
    """
    src = image_src or (lambda image: f"cid:{image['cid']}")
    city = issue["city"]
    band = f"{COMPANY} · Issue No. {issue['issue']} · {city}"
    banner = {**DEFAULT_BANNER, **(issue.get("banner") or {})}
    preheader = issue.get("preheader") or banner["text"]
    examples = list(issue["tours"].get("askExamples") or [])
    footer = [f"{COMPANY} is a fictional company. This newsletter demonstrates Amazon SES Autonomous "
              "Replies: an AI agent reads your reply and answers in the same thread.",
              'Reply "unsubscribe" to stop getting this newsletter.']

    body = [f'<p style="margin:0 0 14px">Hello {_esc(first_name)},</p>']
    body += [f'<p style="margin:0 0 14px">{_esc(paragraph)}</p>' for paragraph in intro or []]
    text = [band, issue["title"], issue["subtitle"], "",
            f"{REPLY_ARROW} {banner['heading'].upper()}", banner["text"], "", f"Hello {first_name},"]
    for paragraph in intro or []:
        text += ["", paragraph]
    for section in issue["sections"]:
        body.append(_h2(section["heading"]))
        if section.get("image"):
            body.append(_section_image(section["image"], src))
        body += [_block_html(block) for block in section["blocks"]]
        text += ["", section["heading"].upper()] + [_block_text(block) for block in section["blocks"]]
        if section.get("reply"):
            body.append(_reply_prompt(section["reply"]))
            text.append(f"{REPLY_ARROW} {section['reply']}")

    tours_part = issue["tours"]
    body.append(_h2(tours_part["heading"]))
    if tours_part.get("image"):
        body.append(_section_image(tours_part["image"], src))
    body.append(f'<p style="margin:0 0 6px">{_esc(tours_part["intro"])}</p>')
    text += ["", tours_part["heading"].upper(), tours_part["intro"]]
    for label, chosen in tour_groups(tours, city):
        body.append(f'<div style="margin:18px 0 8px;font-family:{SANS};font-size:12px;font-weight:600;'
                    f'letter-spacing:0.08em;text-transform:uppercase;color:{BRAND}">{_esc(label)}</div>')
        body += [_tour_card(tour) for tour in chosen]
        text += ["", f"{label}:"]
        for tour in chosen:
            text += [f"- {tour['name']}: {tour['summary']} {tour_facts(tour)}.",
                     f"  {REPLY_ARROW} Reply {_quoted(booking_example(tour))}"]
    perks = perks if perks is not None else member_perks()
    reply = perks_reply(tier, tours, city)
    body.append(_perks_box(tier, perks, reply))
    text += ["", PERKS_HEADING[MEMBER if tier == MEMBER else "other"].upper()] + [f"- {perk}" for perk in perks]
    text.append(f"{REPLY_ARROW} Reply {_quoted(reply)}")
    if tier != MEMBER:
        text.append(JOIN_TEXT)
    body.append(_closing_box(examples))
    text += ["", CLOSING_HEADING, CLOSING_TEXT]
    if examples:
        text += ["", "Try one of these:"] + [f"- {_quoted(example)}" for example in examples]
    text += ["", *footer, "", f"The {COMPANY} team"]

    hero = issue["hero"]
    markup = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_esc(issue["title"])}</title></head>
<body style="margin:0;padding:0;background:#F5F6F7">
<div style="display:none;max-height:0;overflow:hidden;opacity:0">{_esc(preheader)}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#F5F6F7">
<tr><td align="center" style="padding:24px 12px">
<table role="presentation" width="{OUTLOOK_WIDTH}" cellpadding="0" cellspacing="0" border="0" style="width:100%;max-width:{CARD_WIDTH}px;background:#FFFFFF;border:1px solid #E3E5E8;border-radius:12px;overflow:hidden">
<tr><td><img src="{_esc(src(hero))}" alt="{_esc(hero["alt"])}" width="{OUTLOOK_WIDTH}" style="display:block;width:100%;max-width:{CARD_WIDTH}px;height:auto;border:0"></td></tr>
<tr><td style="padding:20px {CARD_PADDING}px 16px;border-bottom:1px solid {RULE};background:#FBFAF7">
<div style="font-family:{SANS};font-size:12px;letter-spacing:0.12em;text-transform:uppercase;color:{MUTED}">{_esc(band)}</div>
<div style="margin-top:8px;font-family:{SERIF};font-size:24px;line-height:1.25;font-weight:600;color:{INK}">{_esc(issue["title"])}</div>
<div style="margin-top:6px;font-family:{SANS};font-size:14px;line-height:1.5;color:{MUTED}">{_esc(issue["subtitle"])}</div>
</td></tr>
<tr><td style="padding:14px {CARD_PADDING}px;background:{BRAND};font-family:{SANS};font-size:14px;line-height:1.5;color:#FFFFFF">
<strong style="font-size:15px">{REPLY_ARROW} {_esc(banner["heading"])}</strong><br>{_esc(banner["text"])}
</td></tr>
<tr><td style="padding:18px {CARD_PADDING}px 10px;font-family:{SERIF};font-size:16px;line-height:1.6;color:#222222">
{chr(10).join(body)}
</td></tr>
<tr><td style="padding:14px {CARD_PADDING}px 20px;border-top:1px solid {RULE};font-family:{SANS};font-size:12px;line-height:1.5;color:{MUTED}">
{"<br>".join(_esc(line) for line in footer)}<br><span style="color:{BRAND};font-weight:600">The {COMPANY} team</span>
</td></tr>
</table>
</td></tr>
</table>
</body></html>
"""
    return {"subject": issue["title"], "html": markup, "text": "\n".join(text) + "\n", "images": images_of(issue)}


# -- The SES v2 request ----------------------------------------------------------------------
# Here rather than in send_newsletter.py, so the agent can send an issue a reader asks for with
# the same request. Nothing here calls AWS.

def attachments(images: list[dict]) -> list[dict]:
    """The issue's images as SES v2 inline attachments, one per Content-ID the HTML uses."""
    return [{
        "FileName": image["path"].name,
        "ContentType": image["contentType"],
        "ContentDisposition": "INLINE",
        "ContentId": image["cid"],
        # SES base64-encodes the image in the MIME message. The default, SEVEN_BIT, does not
        # suit binary data.
        "ContentTransferEncoding": "BASE64",
        "RawContent": image["path"].read_bytes(),
    } for image in images]


def email_request(email: dict, to: str, from_address: str, configuration_set: str | None,
                  reply_to: str | None = None) -> dict:
    """The SES v2 SendEmail request for one rendered issue."""
    request = {
        "FromEmailAddress": from_address,
        "Destination": {"ToAddresses": [to]},
        "Content": {"Simple": {
            "Subject": {"Data": email["subject"], "Charset": "UTF-8"},
            "Body": {"Text": {"Data": email["text"], "Charset": "UTF-8"},
                     "Html": {"Data": email["html"], "Charset": "UTF-8"}},
            "Attachments": attachments(email["images"]),
        }},
    }
    if reply_to:
        request["ReplyToAddresses"] = [reply_to]
    if configuration_set:
        request["ConfigurationSetName"] = configuration_set
    return request
