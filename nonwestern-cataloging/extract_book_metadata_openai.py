#!/usr/bin/env python3
"""
extract_book_metadata_bedrock.py

Extract bibliographic metadata from photographs of a book's title page,
imprint/copyright page, table of contents, and other relevant pages, using
an OpenAI model served through Amazon Bedrock (accessed with the OpenAI
Python SDK's built-in Bedrock provider), and write the results to a CSV
file.

This is a drop-in replacement for extract_book_metadata.py: the extraction
rules, field list, ALA-LC transliteration requirement, English-translation
rules, and CSV output format (csv.QUOTE_ALL) are unchanged. Only the model
backend changed, from the Anthropic API to an OpenAI model hosted on
Amazon Bedrock.

How this reaches Bedrock
-------------------------
Amazon Bedrock exposes certain OpenAI models through an OpenAI-compatible
Responses API. The `openai` Python package (>=3.x) ships a built-in Bedrock
provider (`openai.providers.bedrock`) that wraps the standard `OpenAI`
client so it talks to Bedrock instead of api.openai.com -- you still write
normal OpenAI SDK calls (`client.responses.create(...)`), but requests are
routed to Bedrock and authenticated with AWS credentials or a Bedrock API
key rather than an OpenAI key.

Authentication (pick ONE; the script does not require flags for the
standard AWS credential chain):
    1. Standard AWS credentials (recommended for most setups) -- the usual
       environment variables / shared config / IAM role, exactly as any
       other AWS SDK call would use:
           AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, AWS_SESSION_TOKEN
           (or an EC2/ECS/Lambda role, or `aws configure` profiles)
       Nothing extra to set -- just make sure `aws sts get-caller-identity`
       works in your shell.
    2. A named AWS CLI profile:
           python3 extract_book_metadata_bedrock.py ... --aws-profile my-profile
    3. A Bedrock API key (a bearer token, distinct from an OpenAI key):
           export AWS_BEARER_TOKEN_BEDROCK="<your Bedrock API key>"
       See: https://docs.aws.amazon.com/bedrock/latest/userguide/

Requirements:
    pip install 'openai[bedrock]'

Usage:
    python3 extract_book_metadata_bedrock.py title_page.jpg imprint_page.jpg
    python3 extract_book_metadata_bedrock.py *.jpg -o my_book.csv
    python3 extract_book_metadata_bedrock.py book2_p1.jpg book2_p2.jpg \\
        --append -o library.csv --region us-east-2 --model openai.gpt-5.6-terra

Notes on model/Region availability:
    Not every OpenAI model on Bedrock is available in every AWS Region, and
    the lineup changes over time. Check current availability before relying
    on a specific --model/--region pair:
        https://docs.aws.amazon.com/bedrock/latest/userguide/models-region-compatibility.html
        https://docs.aws.amazon.com/bedrock/latest/userguide/model-cards-openai.html
"""

import argparse
import base64
import csv
import json
import mimetypes
import os
import sys

try:
    from openai import OpenAI, OpenAIError
    from openai.providers import bedrock
except ImportError:
    sys.exit(
        "The 'openai' package (with its Bedrock extra) is required. Install it with:\n"
        "    pip install 'openai[bedrock]'"
    )

DEFAULT_MODEL = "openai.gpt-5.6-terra"
DEFAULT_REGION = "us-east-2"

CSV_COLUMNS = ["Field", "Original (Arabic)", "Transliteration (ALA-LC)", "English Translation"]

SYSTEM_PROMPT = """\
You are a bibliographic cataloging assistant. You will be shown photographs \
of pages from a single physical book: typically a title page, an imprint/\
copyright/CIP (cataloging-in-publication) page, and possibly a table of \
contents or other relevant pages. The text is likely to be in Arabic, but \
may include other non-Western (or Western) scripts and languages.

Your job is to extract bibliographic metadata and return it as a list of \
row objects (see the required output schema), following these exact rules:

FIELDS TO EXTRACT (only include a row for a field if it is actually present \
somewhere in the images -- never invent or guess a value):
  - Title
  - Part/Volume (e.g. "Part One"), if the book is part of a multi-part work
  - Subtitle
  - Author (the name itself, in its plain/direct form as printed, e.g. on \
the title page)
  - Author descriptor (any honorific/epithet printed with the author's name \
on the title page, e.g. "the Islamic thinker" -- only if present, kept as \
its own row, separate from the name)
  - Author (CIP catalog form, inverted) -- if the imprint/CIP page gives the \
author's name in inverted "Surname, Given name" catalog form, include this \
as its own separate row in addition to the plain form
  - Place of Publication
  - Publisher (primary)
  - Co-publisher / distributor -- if a second publisher, distributor, or \
printing house is listed (e.g. with separate contact info or a different \
city), include as its own row, labeled with the city if helpful
  - Publication Date -- if different pages show different dates (e.g. the \
title page says one year and the imprint/CIP page says another), output \
BOTH as separate rows, clearly labeled by source, e.g. "Publication Date \
(title page)" and "Publication Date (imprint/CIP page)". Do not pick one \
or reconcile them yourself.
  - Edition (e.g. "First Edition")
  - ISBN
  - Other identifying/deposit numbers (e.g. a national library deposit \
number), labeled with what it is and which country/institution issued it
  - Pagination (total page count as printed)
  - Subject headings / classification terms, if listed on a CIP page

Only include fields that actually appear in the images. Do not fabricate, \
guess, or fill in placeholder values for missing fields.

For EACH row, produce:
  - "field": a short English label for what the row is (see the field list \
above; you may add a parenthetical to disambiguate, as shown above)
  - "original": the text exactly as printed, in its original script \
(Arabic or other non-Western/Western script). Preserve original punctuation \
such as quotation marks. For purely numeric/Latin-script fields (ISBN, \
deposit numbers, page counts, dates already in Arabic numerals), just repeat \
the value as printed.
  - "transliteration": the ALA-LC romanization of the "original" text, \
using standard ALA-LC diacritics (e.g. macrons for long vowels, ʻayn as \
ʻ (U+02BB or similar), hamza as ʼ, ḥ/ṣ/ḍ/ṭ/ẓ/ū/ā/ī with proper diacritics). \
For numeric/Latin fields (ISBN, dates, deposit numbers, page counts), repeat \
the value unchanged.
  - "translation": a genuine English translation of the meaning, but ONLY \
where translation is meaningful and appropriate:
      * Titles, subtitles, part labels, author descriptors/epithets, place \
names (use the standard English exonym, e.g. "Amman"), publisher names \
(literal translation of their meaning), edition labels, and subject \
headings SHOULD be translated into natural English.
      * Personal names (author names, whether in plain or inverted catalog \
form) must NOT be translated. For those rows, set "translation" to exactly: \
"[personal name - not translated]"
      * Purely numeric or identifier fields (ISBN, deposit numbers, dates, \
page counts) have no real translation -- just repeat the value as printed \
in the "translation" field too.
  - If you are not confident in a reading (blurry, cut off, ambiguous), \
still provide your best-effort transcription/transliteration/translation, \
but keep it as close to literal as possible.

Return your answer as a JSON object matching the schema you were given, \
with a single "rows" array holding these row objects. If a photograph does \
not appear to show a book page with bibliographic information at all, still \
do your best to extract whatever is legible.
"""

USER_PROMPT = (
    "Here are photographs of pages from a book (title page, imprint/CIP "
    "page, and/or other relevant pages). Extract the bibliographic metadata "
    "according to the rules you were given."
)

# JSON Schema for Structured Outputs: forces the model to return exactly
# this shape, so no markdown-fence-stripping or lenient parsing is needed.
ROWS_SCHEMA = {
    "type": "object",
    "properties": {
        "rows": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "field": {"type": "string"},
                    "original": {"type": "string"},
                    "transliteration": {"type": "string"},
                    "translation": {"type": "string"},
                },
                "required": ["field", "original", "transliteration", "translation"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["rows"],
    "additionalProperties": False,
}


def encode_image(path):
    """Read an image file and return (media_type, base64_data)."""
    media_type, _ = mimetypes.guess_type(path)
    if media_type not in ("image/jpeg", "image/png", "image/gif", "image/webp"):
        media_type = media_type or "image/jpeg"
    with open(path, "rb") as f:
        data = base64.standard_b64encode(f.read()).decode("utf-8")
    return media_type, data


def build_input_content(image_paths):
    content = []
    for path in image_paths:
        if not os.path.isfile(path):
            sys.exit(f"Error: image file not found: {path}")
        media_type, data = encode_image(path)
        content.append({
            "type": "input_image",
            "image_url": f"data:{media_type};base64,{data}",
            "detail": "high",
        })
    content.append({"type": "input_text", "text": USER_PROMPT})
    return content


def build_client(region, endpoint, profile, api_key, access_key_id, secret_access_key, session_token):
    """Build an OpenAI client wired to Amazon Bedrock. If no explicit
    credential arguments are given, the Bedrock provider falls back to the
    standard AWS credential chain (env vars, shared config/profile, or an
    attached IAM role) -- the normal way AWS SDKs resolve credentials."""
    kwargs = {"region": region, "endpoint": endpoint}
    if profile:
        kwargs["profile"] = profile
    if api_key:
        kwargs["api_key"] = api_key
    if access_key_id:
        kwargs["access_key_id"] = access_key_id
        kwargs["secret_access_key"] = secret_access_key
        if session_token:
            kwargs["session_token"] = session_token

    try:
        return OpenAI(provider=bedrock(**kwargs))
    except OpenAIError as e:
        sys.exit(f"Error configuring the Bedrock-backed OpenAI client: {e}")


def call_model(client, image_paths, model, store):
    try:
        response = client.responses.create(
            model=model,
            instructions=SYSTEM_PROMPT,
            input=[{"role": "user", "content": build_input_content(image_paths)}],
            text={
                "format": {
                    "type": "json_schema",
                    "name": "book_metadata_rows",
                    "schema": ROWS_SCHEMA,
                    "strict": True,
                },
            },
            store=store,
        )
    except OpenAIError as e:
        sys.exit(f"Error calling the model via Amazon Bedrock: {e}")

    return response.output_text.strip()


def parse_rows(raw_text):
    """Parse the model's JSON response (the {"rows": [...]} object required
    by the schema) into a list of row dicts. Tolerates stray markdown code
    fences in case a model/provider doesn't strictly honor the schema."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("```")[1]
        if cleaned.startswith("json"):
            cleaned = cleaned[4:]
        cleaned = cleaned.strip()

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as e:
        sys.exit(
            "Error: could not parse JSON from the model's response.\n"
            f"Parse error: {e}\n\n"
            "Raw response was:\n" + raw_text
        )

    if isinstance(parsed, dict) and "rows" in parsed:
        rows = parsed["rows"]
    elif isinstance(parsed, list):
        rows = parsed
    else:
        sys.exit("Error: expected a JSON object with a 'rows' array (or a bare array) from the model.")

    if not isinstance(rows, list):
        sys.exit("Error: 'rows' was not a JSON array.")

    normalized = []
    for row in rows:
        normalized.append([
            row.get("field", ""),
            row.get("original", ""),
            row.get("transliteration", ""),
            row.get("translation", ""),
        ])
    return normalized


def write_csv(rows, output_path, append=False):
    file_exists = os.path.isfile(output_path)
    mode = "a" if append and file_exists else "w"
    write_header = not (append and file_exists)

    with open(output_path, mode, newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f, quoting=csv.QUOTE_ALL)
        if write_header:
            writer.writerow(CSV_COLUMNS)
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(
        description="Extract bibliographic metadata from book page photographs via an OpenAI model on Amazon Bedrock."
    )
    parser.add_argument(
        "images",
        nargs="+",
        help="One or more image files (title page, imprint page, table of contents, etc.)",
    )
    parser.add_argument(
        "-o", "--output",
        default="book_metadata.csv",
        help="Output CSV file path (default: book_metadata.csv)",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Bedrock OpenAI model ID, e.g. 'openai.gpt-5.6-terra' (default: {DEFAULT_MODEL}). "
             "Must be a vision-capable model available in --region.",
    )
    parser.add_argument(
        "--region",
        default=DEFAULT_REGION,
        help=f"AWS Region hosting the model (default: {DEFAULT_REGION}). "
             "Falls back to AWS_REGION/AWS_DEFAULT_REGION if not given.",
    )
    parser.add_argument(
        "--endpoint",
        choices=["mantle", "runtime"],
        default="mantle",
        help="Which Bedrock OpenAI-compatible endpoint to use (default: mantle). "
             "'runtime' may be required for some model/Region combinations.",
    )
    parser.add_argument(
        "--aws-profile",
        dest="profile",
        default=None,
        help="Named AWS CLI profile to use for credentials (default: standard AWS credential chain).",
    )
    parser.add_argument(
        "--bedrock-api-key",
        dest="api_key",
        default=None,
        help="A Bedrock API key (bearer token) to authenticate with, instead of AWS credentials. "
             "Can also be set via the AWS_BEARER_TOKEN_BEDROCK environment variable.",
    )
    parser.add_argument(
        "--aws-access-key-id",
        dest="access_key_id",
        default=None,
        help="Static AWS access key ID (must be paired with --aws-secret-access-key).",
    )
    parser.add_argument(
        "--aws-secret-access-key",
        dest="secret_access_key",
        default=None,
        help="Static AWS secret access key (must be paired with --aws-access-key-id).",
    )
    parser.add_argument(
        "--aws-session-token",
        dest="session_token",
        default=None,
        help="Optional AWS session token, for temporary/STS credentials.",
    )
    parser.add_argument(
        "--append",
        action="store_true",
        help="Append rows to an existing CSV instead of overwriting it (e.g. to add another book)",
    )
    parser.add_argument(
        "--store",
        action="store_true",
        help="Allow AWS to retain this request/response for up to 30 days (Bedrock's Responses API "
             "default). Off by default so book photos aren't retained longer than necessary; "
             "support for disabling retention may vary by model.",
    )

    args = parser.parse_args()

    if (args.access_key_id is None) != (args.secret_access_key is None):
        sys.exit("Error: --aws-access-key-id and --aws-secret-access-key must be given together.")

    client = build_client(
        region=args.region,
        endpoint=args.endpoint,
        profile=args.profile,
        api_key=args.api_key,
        access_key_id=args.access_key_id,
        secret_access_key=args.secret_access_key,
        session_token=args.session_token,
    )

    print(f"Sending {len(args.images)} image(s) to {args.model} via Amazon Bedrock ({args.region})...", file=sys.stderr)
    raw_response = call_model(client, args.images, args.model, store=args.store)
    rows = parse_rows(raw_response)

    if not rows:
        sys.exit("Error: no metadata rows were extracted from the images.")

    write_csv(rows, args.output, append=args.append)
    print(f"Wrote {len(rows)} row(s) to {args.output}", file=sys.stderr)


if __name__ == "__main__":
    main()
