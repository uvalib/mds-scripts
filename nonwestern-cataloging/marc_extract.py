#!/usr/bin/env python3
"""
marc_extract.py

A single combined tool that extracts bibliographic metadata from photographs
using a vision-capable LLM (either Anthropic's Claude API, or an OpenAI
model served through Amazon Bedrock) and writes the result straight to a
bilingual MARC21 record (binary .mrc and a human-readable text dump).

This replaces three earlier scripts written in this conversation:
    - extract_book_metadata.py          (Claude -> CSV)
    - extract_book_metadata_bedrock.py  (OpenAI-on-Bedrock -> CSV)
    - json_to_marc.py                   (CSV/JSON rows -> bilingual MARC)

...and adds a new capability that did not exist before in this
conversation: reading a photograph of an ALREADY-FORMATTED MARC record
(a printed tag-view dump or catalog card showing "=TAG  ii$a...$b...."
lines) and transcribing it directly into MARC, rather than inferring
bibliographic fields from a title/imprint page. There was no prior
"marc_from_image.py" script in this conversation to reuse -- the --source
printout path below is written from scratch to fill that role.

-----------------------------------------------------------------------
WHICH LLM GETS QUERIED: THE --model ARGUMENT
-----------------------------------------------------------------------
--model is REQUIRED and its value determines which API is used:
    - A model ID starting with "anthropic."  -> the Anthropic model on Amazon 
        Bedrockm e.g. --model anthropic.claude-sonnet-5
    - A model ID starting with "openai." -> an OpenAI model on Amazon
      Bedrock, queried through the OpenAI Python SDK's Bedrock provider
        e.g. --model openai.gpt-5.6-terra

-----------------------------------------------------------------------
WHAT GETS EXTRACTED: THE --source ARGUMENT (required)
-----------------------------------------------------------------------
--source page
    One or more photographs of a book's title page, imprint/copyright/CIP
    page, table of contents, or other relevant pages. The model extracts
    bibliographic concepts (title, author, publisher, ISBN, etc.) in
    original script + ALA-LC transliteration + English translation, and
    this script maps those onto standard MARC fields (100/245/264/300/
    650/etc.) with linked 880 fields for the original script -- the same
    logic as the earlier extract_book_metadata.py + json_to_marc.py
    pipeline, now done directly from images to MARC in one step.
    Accepts ONE OR MORE image files.

--source printout
    EXACTLY ONE photograph of an already-formatted, printed MARC record
    (a tag-view dump such as pymarc's str(record) output, or a catalog
    card showing MARC tags/indicators/subfields). The model transcribes
    the visible tag/indicator/subfield structure directly -- it does not
    re-derive bibliographic meaning, it OCRs the MARC structure as
    printed, including any 880 linking fields already shown on the page.
    Accepts EXACTLY ONE image file.

-----------------------------------------------------------------------
OUTPUT
-----------------------------------------------------------------------
Always writes both:
    - a MARC21 binary record (--marc-out, default record.mrc)
    - a human-readable MARC tag-view text dump (--text-out, default
      record.mrk)
and optionally the raw intermediate JSON the model returned (--json-out),
useful for debugging or re-running the MARC-building step without
calling the model again.

Use --append to add another record onto existing --marc-out/--text-out
files (MARC binary files are a standard concatenation of records, so this
builds a small multi-record batch file one book/printout at a time).

-----------------------------------------------------------------------
REQUIREMENTS
-----------------------------------------------------------------------
    pip install 'anthropic[bedrock]' pymarc            # for --model claude...
    pip install 'openai[bedrock]' pymarc     # for --model openai....
    pip install Wand    # imagemagick for resizing and converting to jpeg

-----------------------------------------------------------------------
EXAMPLES
-----------------------------------------------------------------------
    # Book pages, via Claude
    python3 marc_extract.py --source page --model claude-sonnet-5 \\
        title_page.jpg imprint_page.jpg -o record.mrc

    # Book pages, via an OpenAI model on Amazon Bedrock
    python3 marc_extract.py --source page --model openai.gpt-5.6-terra \\
        --region us-east-2 title_page.jpg imprint_page.jpg

    # A single photo of a printed MARC tag-view dump / catalog card
    python3 marc_extract.py --source printout --model claude-sonnet-5 \\
        catalog_card.jpg --marc-out card.mrc --text-out card.mrk

    # Append a second book's record onto an existing batch file
    python3 marc_extract.py --source page --model claude-sonnet-5 \\
        book2_p1.jpg book2_p2.jpg --append -o library.mrc --text-out library.mrk
"""

import argparse
import base64
import csv  # noqa: F401 (kept available for anyone extending this with CSV output again)
import json
import mimetypes
import os
import re
import sys
from pathlib import Path
from wand.image import Image
from datetime import datetime, timezone


# ==========================================================================
# Lazy, backend-specific imports (only the backend actually used needs its
# package installed)
# ==========================================================================

try:
    from anthropic import AnthropicBedrockMantle
except ImportError:
    sys.exit(
    "The 'anthropic' package is required. Install it with:\n"
    "    pip install -U \"anthropic[bedrock]\""
    )

def _import_bedrock_openai():
    try:
        from openai import OpenAI, OpenAIError
        from openai.providers import bedrock
        return OpenAI, OpenAIError, bedrock
    except ImportError:
        sys.exit(
            "The 'openai' package (with its Bedrock extra) is required for openai.* "
            "models on Amazon Bedrock. Install it with:\n"
            "    pip install 'openai[bedrock]'"
        )


def _import_pymarc():
    try:
        from pymarc import Record, Field, Subfield
        return Record, Field, Subfield
    except ImportError:
        sys.exit("The 'pymarc' package is required. Install it with:\n    pip install pymarc")


# ==========================================================================
# Shared helpers
# ==========================================================================

def norm(s):
    return (s or "").strip()


def encode_image(path):
    """Read an image file and return (media_type, base64_data)."""    
    
    with Image(filename=path) as img:        
        path = resize_image(path, img)

    media_type, _ = mimetypes.guess_type(path)    
    if media_type not in ("image/jpeg", "image/png", "image/gif", "image/webp"):
        media_type = media_type or "image/jpeg"
    with open(path, "rb") as f:
        data = base64.standard_b64encode(f.read()).decode("utf-8")
    return media_type, data


def strip_code_fences(text):
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("```")[1]
        if cleaned.startswith("json"):
            cleaned = cleaned[4:]
        cleaned = cleaned.strip()
    return cleaned

#use imagemagick to resize and convert images to jpeg (heic is not supported by Claude)
def resize_image(path, img):
    print("Resizing and converting", path)
    
    new_path = path.replace(Path(path).name, Path(path).stem + ".jpg")
    
    img.transform(resize='1600x1600>')
    img.format = 'jpeg'
    img.save(filename=new_path)     
    
    return new_path

# ==========================================================================
# Prompts and JSON schemas for each --source mode
# ==========================================================================

PAGE_SYSTEM_PROMPT = """\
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

Return your answer as a JSON object with a single "rows" array holding \
these row objects -- an object like {"rows": [ {...}, {...} ]}. No markdown \
code fences, no commentary, no preamble, no explanation -- raw JSON only. \
If a photograph does not appear to show a book page with bibliographic \
information at all, still do your best to extract whatever is legible.
"""

PAGE_USER_PROMPT = (
    "Here are photographs of pages from a book (title page, imprint/CIP "
    "page, and/or other relevant pages). Extract the bibliographic metadata "
    "according to the rules you were given, and return only the JSON object."
)

PAGE_ROWS_SCHEMA = {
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


PRINTOUT_SYSTEM_PROMPT = """\
You are a MARC21 cataloging transcriptionist. You will be shown ONE \
photograph of an already-formatted, PRINTED MARC bibliographic record. \
This is typically a "tag view" text dump -- lines that look like:

    =LDR  00000nam a2200000 a 4500
    =020  \\\\$a978-9923-802-12-0
    =100  1\\$aKabhā, Muḥammad Nabīl$6880-01
    =245  10$aal-ʻAzf ʻalá Awtār al-Rūḥ$6880-02
    =880  10$6245-02$aالعزف على أوتار الروح

...or a library catalog card printed with similar MARC tag/indicator/
subfield notation. Each field line starts with "=" followed by a 3-character \
tag, then either a raw data value (for CONTROL fields, tag < "010", such as \
001, 003, 005, 006, 007, 008 -- these have no indicators or subfield codes), \
or two single-character indicators (often shown as a blank space or a \
backslash "\\" meaning "blank/undefined") followed by one or more subfields, \
each introduced by a "$" and a single subfield code letter/number, up to the \
next "$" or end of line.

Your job is to TRANSCRIBE exactly what is printed -- do not reinterpret, \
reorder, summarize, or correct the cataloging; just read off the structure \
as a careful human transcriptionist would, preserving:
  - the leader string (the "=LDR" line), if visible, as plain text, \
exactly as printed (do not interpret its positions)
  - every field, in the same top-to-bottom order as printed, with:
      * "tag": the 3-character tag (e.g. "245", "100", "880", "020", "008")
      * for a CONTROL field (tag numerically less than "010", i.e. 001-009): \
set "control_value" to the raw text after the tag, and leave "subfields" as \
an empty list and "indicator1"/"indicator2" as empty strings
      * for any other field: set "indicator1" and "indicator2" to the two \
indicator characters as printed (use a single space " " for a blank/\
undefined indicator, shown in the printout as a blank or a backslash "\\"), \
and "subfields" to an ordered list of {"code": <single character after \
"$">, "value": <the text up to the next "$" or end of line>}; leave \
"control_value" as an empty string
  - preserve all diacritics, non-Latin script (e.g. Arabic), and punctuation \
exactly as they appear, character for character -- this is a transcription \
task, not a translation or correction task
  - if a line or character is blurry, cut off, or ambiguous, still provide \
your best-effort reading rather than omitting it

Return your answer as a single JSON object: \
{"leader": "<leader text or empty string if not visible>", \
"fields": [ {"tag": ..., "indicator1": ..., "indicator2": ..., \
"subfields": [...], "control_value": ...}, ... ]}. \
No markdown code fences, no commentary, no preamble -- raw JSON only.
"""

PRINTOUT_USER_PROMPT = (
    "Here is a photograph of a printed MARC record (a tag-view dump or "
    "catalog card). Transcribe its leader and every field exactly as "
    "printed, following the rules you were given, and return only the "
    "JSON object."
)

PRINTOUT_SCHEMA = {
    "type": "object",
    "properties": {
        "leader": {"type": "string"},
        "fields": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "tag": {"type": "string"},
                    "indicator1": {"type": "string"},
                    "indicator2": {"type": "string"},
                    "subfields": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "code": {"type": "string"},
                                "value": {"type": "string"},
                            },
                            "required": ["code", "value"],
                            "additionalProperties": False,
                        },
                    },
                    "control_value": {"type": "string"},
                },
                "required": ["tag", "indicator1", "indicator2", "subfields", "control_value"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["leader", "fields"],
    "additionalProperties": False,
}


# ==========================================================================
# LLM backends
# ==========================================================================

def infer_provider(model):
    if model.startswith("anthropic."):
        return "anthropic"
    if model.startswith("openai."):
        return "bedrock"
    sys.exit(
        f"Error: could not infer the provider from --model '{model}'. "
        "Model IDs starting with 'anthropic.' use the Anthropic API; model IDs "
        "starting with 'openai.' use an OpenAI model on Amazon Bedrock. "
    )


def call_anthropic(args, image_paths, system_prompt, user_prompt):
    #anthropic = _import_anthropic()
    api_key = args.api_key or os.environ.get("AWS_BEARER_TOKEN_BEDROCK")
    if not api_key:
        sys.exit(
            "Error: no API key found for the Bedrock API. Set the "
            "AWS_BEARER_TOKEN_BEDROCK environment variable or pass --api_key."
        )
        
    client = AnthropicBedrockMantle(aws_region="us-east-1")

    content = []
    for path in image_paths:
        if not os.path.isfile(path):
            sys.exit(f"Error: image file not found: {path}")
        media_type, data = encode_image(path)
        content.append({
            "type": "image",
            "source": {"type": "base64", "media_type": media_type, "data": data},
        })
    content.append({"type": "text", "text": user_prompt})

    response = client.messages.create(
        model=args.model,
        max_tokens=9600,
        system=system_prompt,
        messages=[{"role": "user", "content": content}],
    )
    text_parts = [block.text for block in response.content if getattr(block, "type", None) == "text"]
    return "".join(text_parts).strip()


def call_bedrock_openai(args, image_paths, system_prompt, user_prompt, json_schema, schema_name):
    OpenAI, OpenAIError, bedrock = _import_bedrock_openai()

    kwargs = {"region": args.region, "endpoint": args.endpoint}
    if args.profile:
        kwargs["profile"] = args.profile
    if args.api_key:
        kwargs["api_key"] = args.api_key or os.environ.get("AWS_BEARER_TOKEN_BEDROCK")
    if args.access_key_id:
        kwargs["access_key_id"] = args.access_key_id
        kwargs["secret_access_key"] = args.secret_access_key
        if args.session_token:
            kwargs["session_token"] = args.session_token

    try:
        client = OpenAI(provider=bedrock(**kwargs))
    except OpenAIError as e:
        sys.exit(f"Error configuring the Bedrock-backed OpenAI client: {e}")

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
    content.append({"type": "input_text", "text": user_prompt})

    try:
        response = client.responses.create(
            model=args.model,
            instructions=system_prompt,
            input=[{"role": "user", "content": content}],
            text={
                "format": {
                    "type": "json_schema",
                    "name": schema_name,
                    "schema": json_schema,
                    "strict": True,
                },
            },
            store=args.store,
        )
    except OpenAIError as e:
        sys.exit(f"Error calling the model via Amazon Bedrock: {e}")

    return response.output_text.strip()


def query_model(args, image_paths, system_prompt, user_prompt, json_schema, schema_name):
    provider = infer_provider(args.model)
    print(f"Sending {len(image_paths)} image(s) to {args.model} via "
          f"Amazon Bedrock ({args.region})...",
          file=sys.stderr)

    if provider == "anthropic":
        return call_anthropic(args, image_paths, system_prompt, user_prompt)
    else:
        return call_bedrock_openai(args, image_paths, system_prompt, user_prompt, json_schema, schema_name)


def parse_json_object(raw_text, required_top_key):
    cleaned = strip_code_fences(raw_text)
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as e:
        sys.exit(
            f"Error: could not parse JSON from the model's response.\nParse error: {e}\n\n"
            "Raw response was:\n" + raw_text
        )
    if not isinstance(parsed, dict) or required_top_key not in parsed:
        # Tolerate a bare array for the "rows" case, mirroring the earlier scripts' leniency.
        if required_top_key == "rows" and isinstance(parsed, list):
            return {"rows": parsed}
        sys.exit(f"Error: expected a JSON object with a '{required_top_key}' key from the model.")
    return parsed


# ==========================================================================
# --source page: bibliographic-concept rows -> MARC (ported from json_to_marc.py)
# ==========================================================================

MARC_COUNTRY_CODES = {
    "amman": "jo ", "jordan": "jo ",
    "cairo": "ua ", "egypt": "ua ",
    "beirut": "le ", "lebanon": "le ",
    "damascus": "sy ", "syria": "sy ",
    "baghdad": "iq ", "iraq": "iq ",
    "riyadh": "su ", "jeddah": "su ", "saudi arabia": "su ",
    "doha": "qa ", "qatar": "qa ",
    "kuwait": "ku ",
    "abu dhabi": "ts ", "dubai": "ts ", "united arab emirates": "ts ",
    "rabat": "mr ", "casablanca": "mr ", "morocco": "mr ",
    "tunis": "ti ", "tunisia": "ti ",
    "algiers": "ae ", "algeria": "ae ",
    "khartoum": "sj ", "sudan": "sj ",
    "ramallah": "wj ", "gaza": "gz ", "jerusalem": "js ", "palestine": "wj ",
    "tripoli": "ly ", "libya": "ly ",
    "sanaa": "ye ", "yemen": "ye ",
    "muscat": "mu ", "oman": "mu ",
    "manama": "ba ", "bahrain": "ba ",
}

LANGUAGE_NAMES = {
    "ara": "Arabic", "per": "Persian", "fas": "Persian", "urd": "Urdu",
    "tur": "Turkish", "heb": "Hebrew", "eng": "English",
}


def field_matches(row, *keywords_any, exclude=()):
    label = norm(row.get("field")).lower()
    if any(x.lower() in label for x in exclude):
        return False
    return any(k.lower() in label for k in keywords_any)


def is_untranslated_name(translation):
    return norm(translation).lower().startswith("[personal name")


def guess_country_code(place_text):
    place_text = (place_text or "").lower()
    for key, code in MARC_COUNTRY_CODES.items():
        if key in place_text:
            return code
    return "xx "


def split_multi(text):
    if not text:
        return []
    parts = re.split(r"//|;", text)
    return [p.strip() for p in parts if p.strip()]


def only_digits_or_punct(s):
    return bool(re.fullmatch(r"[\d\s./,()\-–—:]*", s or ""))


class LinkedFieldBuilder:
    """Collects romanized fields plus their paired 880 (original-script)
    fields, assigning sequential $6 linking numbers as MARC requires."""

    def __init__(self, record, Field, Subfield):
        self.record = record
        self.Field = Field
        self.Subfield = Subfield
        self.seq = 0
        self.pending_880s = []

    def next_seq(self):
        self.seq += 1
        return f"{self.seq:02d}"

    def add(self, tag, indicators, specs):
        Field, Subfield = self.Field, self.Subfield
        translit_subs = [Subfield(code, val) for code, val, _orig in specs if norm(val)]
        orig_pairs = [
            (code, orig) for code, _val, orig in specs
            if norm(orig) and not only_digits_or_punct(orig)
        ]

        if not translit_subs:
            return

        if orig_pairs:
            seq = self.next_seq()
            translit_subs.append(Subfield("6", f"880-{seq}"))
            self.record.add_field(Field(tag=tag, indicators=indicators, subfields=translit_subs))

            orig_subs = [Subfield("6", f"{tag}-{seq}")]
            orig_subs.extend(Subfield(code, orig) for code, orig in orig_pairs)
            self.pending_880s.append(Field(tag="880", indicators=indicators, subfields=orig_subs))
        else:
            self.record.add_field(Field(tag=tag, indicators=indicators, subfields=translit_subs))

    def flush(self):
        for f in self.pending_880s:
            self.record.add_field(f)
        self.pending_880s = []


def classify_page_rows(rows):
    roles = {
        "title": None, "subtitle": None, "part": None,
        "author_plain": None, "author_inverted": None, "author_descriptor": None,
        "place": None, "publishers": [], "dates": [], "edition": None,
        "isbn": None, "other_ids": [], "pagination": None, "subjects": None,
        "unclassified": [],
    }
    for row in rows:
        if not norm(row.get("field")):
            continue
        if field_matches(row, "subtitle"):
            roles["subtitle"] = row
        elif field_matches(row, "part", "volume"):
            roles["part"] = row
        elif field_matches(row, "title", exclude=("title page", "descriptor")):
            roles["title"] = row
        elif field_matches(row, "author") and field_matches(row, "descriptor"):
            roles["author_descriptor"] = row
        elif field_matches(row, "author") and field_matches(row, "inverted", "catalog", "cip"):
            roles["author_inverted"] = row
        elif field_matches(row, "author"):
            roles["author_plain"] = row
        elif field_matches(row, "place of publication", "place"):
            roles["place"] = row
        elif field_matches(row, "publisher", "co-publisher", "distributor"):
            roles["publishers"].append(row)
        elif field_matches(row, "publication date", "date"):
            roles["dates"].append(row)
        elif field_matches(row, "edition"):
            roles["edition"] = row
        elif field_matches(row, "isbn"):
            roles["isbn"] = row
        elif field_matches(row, "deposit", "identifying number", "identifier"):
            roles["other_ids"].append(row)
        elif field_matches(row, "pagination", "page"):
            roles["pagination"] = row
        elif field_matches(row, "subject"):
            roles["subjects"] = row
        else:
            roles["unclassified"].append(row)
    return roles


def build_008(pub_year, country_code, lang_code, ambiguous_date):
    today = datetime.now().strftime("%y%m%d")
    date_type = "q" if ambiguous_date else "s"
    year = re.sub(r"\D", "", pub_year or "")[:4].ljust(4, "u") if pub_year else "uuuu"
    date2 = "    "
    country_code = (country_code or "xx ")[:3].ljust(3)
    lang_code = (lang_code or "und")[:3].ljust(3)

    field = (
        today + date_type + year + date2 + country_code +
        "        " + " " + "0" + "0" + "0" + "0" + " " + "0" + " " +
        lang_code + " " + "d"
    )
    field = (field + " " * 40)[:40]
    return field


def build_record_from_page(rows, orig_lang, country_override, agency, Record, Field, Subfield):
    roles = classify_page_rows(rows)
    record = Record()
    record.leader = "00000nam a2200000 a 4500"
    lb = LinkedFieldBuilder(record, Field, Subfield)
    notes = []

    if roles["isbn"]:
        isbn_val = norm(roles["isbn"].get("original")) or norm(roles["isbn"].get("transliteration"))
        if isbn_val:
            record.add_field(Field(tag="020", indicators=[" ", " "], subfields=[Subfield("a", isbn_val)]))

    record.add_field(Field(
        tag="040", indicators=[" ", " "],
        subfields=[Subfield("a", agency), Subfield("b", "eng"), Subfield("e", "rda"), Subfield("c", agency)],
    ))

    record.add_field(Field(tag="041", indicators=["0", " "], subfields=[Subfield("a", orig_lang)]))

    author_row = roles["author_inverted"] or roles["author_plain"]
    author_added = False
    if author_row:
        translit = norm(author_row.get("transliteration")) or norm(author_row.get("original"))
        original = norm(author_row.get("original"))
        specs = [("a", translit, original)]
        if roles["author_descriptor"]:
            desc_translit = norm(roles["author_descriptor"].get("transliteration"))
            desc_original = norm(roles["author_descriptor"].get("original"))
            if desc_translit:
                specs.append(("c", desc_translit, desc_original))
        lb.add("100", ["1", " "], specs)
        author_added = True

        if roles["author_descriptor"]:
            desc_translation = norm(roles["author_descriptor"].get("translation"))
            desc_original = norm(roles["author_descriptor"].get("original"))
            if desc_translation or desc_original:
                notes.append(f"Author described on title page as: {desc_original} "
                             f"({norm(roles['author_descriptor'].get('transliteration'))}"
                             f"{' -- ' + desc_translation if desc_translation else ''}).")

        other = roles["author_plain"] if author_row is roles["author_inverted"] else roles["author_inverted"]
        if other and norm(other.get("transliteration")) and norm(other.get("transliteration")) != translit:
            notes.append(f"Name also appears as: {norm(other.get('transliteration'))} "
                         f"({norm(other.get('original'))}).")

    if roles["title"]:
        title_translit = norm(roles["title"].get("transliteration")) or norm(roles["title"].get("original"))
        title_original = norm(roles["title"].get("original"))
        specs = [("a", title_translit, title_original)]

        if roles["subtitle"]:
            sub_translit = norm(roles["subtitle"].get("transliteration"))
            sub_original = norm(roles["subtitle"].get("original"))
            if sub_translit:
                specs.append(("b", sub_translit, sub_original))

        if roles["part"]:
            part_translit = norm(roles["part"].get("transliteration"))
            part_original = norm(roles["part"].get("original"))
            if part_translit:
                specs.append(("n", part_translit, part_original))

        if author_row:
            resp_translit = norm(author_row.get("transliteration")) or norm(author_row.get("original"))
            resp_original = norm(author_row.get("original"))
            if resp_translit:
                specs.append(("c", resp_translit, resp_original))

        ind1 = "1" if author_added else "0"
        lb.add("245", [ind1, "0"], specs)

        title_translation = norm(roles["title"].get("translation"))
        if title_translation and not is_untranslated_name(title_translation):
            notes.append(f"Title translates as: \"{title_translation}\".")
        if roles["subtitle"]:
            sub_translation = norm(roles["subtitle"].get("translation"))
            if sub_translation and not is_untranslated_name(sub_translation):
                notes.append(f"Subtitle translates as: \"{sub_translation}\".")

    if roles["edition"]:
        ed_translit = norm(roles["edition"].get("transliteration"))
        ed_original = norm(roles["edition"].get("original"))
        if ed_translit:
            lb.add("250", [" ", " "], [("a", ed_translit, ed_original)])

    place_translit = norm(roles["place"].get("transliteration")) if roles["place"] else ""
    place_original = norm(roles["place"].get("original")) if roles["place"] else ""
    country_code = country_override or guess_country_code(place_translit or place_original)

    primary_date = None
    ambiguous_date = False
    if roles["dates"]:
        primary_date = roles["dates"][0]
        if len(roles["dates"]) > 1:
            ambiguous_date = True
            date_texts = []
            for d in roles["dates"]:
                label = norm(d.get("field"))
                val = norm(d.get("transliteration")) or norm(d.get("original"))
                date_texts.append(f"{label}: {val}")
            notes.append("Conflicting publication dates found -- " + "; ".join(date_texts) + ".")

    date_val = norm(primary_date.get("transliteration")) if primary_date else ""

    if roles["publishers"]:
        for i, pub in enumerate(roles["publishers"]):
            pub_translit = norm(pub.get("transliteration"))
            pub_original = norm(pub.get("original"))
            is_distributor = field_matches(pub, "distributor") and not field_matches(pub, "publisher")
            ind2 = "2" if is_distributor else "1"
            specs = []
            if i == 0 and place_translit:
                specs.append(("a", place_translit, place_original))
            if pub_translit:
                specs.append(("b", pub_translit, pub_original))
            if i == 0 and date_val:
                specs.append(("c", date_val, None))
            if specs:
                lb.add("264", [" ", ind2], specs)

            pub_translation = norm(pub.get("translation"))
            if pub_translation and not is_untranslated_name(pub_translation):
                notes.append(f"{'Distributor' if is_distributor else 'Publisher'} name translates as: "
                             f"\"{pub_translation}\" ({pub_original}).")
    elif place_translit or date_val:
        specs = []
        if place_translit:
            specs.append(("a", place_translit, place_original))
        if date_val:
            specs.append(("c", date_val, None))
        lb.add("264", [" ", "1"], specs)

    if roles["pagination"]:
        pag_translit = norm(roles["pagination"].get("transliteration")) or norm(roles["pagination"].get("original"))
        pag_original = norm(roles["pagination"].get("original"))
        if pag_translit:
            lb.add("300", [" ", " "], [("a", pag_translit, pag_original)])

    lang_name = LANGUAGE_NAMES.get(orig_lang, orig_lang)
    record.add_field(Field(
        tag="546", indicators=[" ", " "],
        subfields=[Subfield("a", f"Text in {lang_name}; title and access points romanized (ALA-LC).")],
    ))

    if roles["subjects"]:
        subj_translit_terms = split_multi(norm(roles["subjects"].get("transliteration")))
        subj_original_terms = split_multi(norm(roles["subjects"].get("original")))
        subj_translation_terms = split_multi(norm(roles["subjects"].get("translation")))
        for idx, term in enumerate(subj_translit_terms):
            orig_term = subj_original_terms[idx] if idx < len(subj_original_terms) else None
            lb.add("650", [" ", "4"], [("a", term, orig_term)])
        if subj_translation_terms:
            notes.append("Subject headings translate as: " + "; ".join(subj_translation_terms) + ".")

    for other in roles["other_ids"]:
        label = norm(other.get("field"))
        val = norm(other.get("transliteration")) or norm(other.get("original"))
        if val:
            notes.append(f"{label}: {val}.")

    for row in roles["unclassified"]:
        label = norm(row.get("field"))
        val = norm(row.get("transliteration")) or norm(row.get("original"))
        if label and val:
            notes.append(f"{label}: {val}.")

    lb.flush()

    for note in notes:
        record.add_field(Field(tag="500", indicators=[" ", " "], subfields=[Subfield("a", note)]))

    record.add_field(Field(tag="008", data=build_008(date_val, country_code, orig_lang, ambiguous_date)))

    control_id = None
    if roles["isbn"]:
        control_id = re.sub(r"[^0-9Xx]", "", norm(roles["isbn"].get("original")) or "")
    if not control_id:
        control_id = "local" + datetime.now().strftime("%Y%m%d%H%M%S")
    record.add_field(Field(tag="001", data=control_id))
    record.add_field(Field(tag="005", data=datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S.0")))

    return record


# ==========================================================================
# --source printout: direct MARC tag/indicator/subfield transcription
# ==========================================================================

def build_record_from_printout(data, Record, Field, Subfield):
    record = Record()
    leader = norm(data.get("leader"))
    if leader and len(leader) >= 5:
        record.leader = (leader + " " * 24)[:24]
    else:
        record.leader = "00000nam a2200000 a 4500"

    for f in data.get("fields", []):
        raw_tag = norm(f.get("tag"))
        if not raw_tag:
            continue
        tag = raw_tag.zfill(3)[-3:] if raw_tag.isdigit() else raw_tag[:3].upper()

        is_control = tag.isdigit() and tag < "010"
        if is_control:
            record.add_field(Field(tag=tag, data=f.get("control_value") or ""))
            continue

        ind1 = (f.get("indicator1") or " ")
        ind2 = (f.get("indicator2") or " ")
        ind1 = ind1[0] if ind1 else " "
        ind2 = ind2[0] if ind2 else " "

        subs = []
        for sf in f.get("subfields", []):
            code = norm(sf.get("code"))
            value = sf.get("value", "")
            if code and value:
                subs.append(Subfield(code[0], value))

        if not subs:
            continue

        record.add_field(Field(tag=tag, indicators=[ind1, ind2], subfields=subs))

    return record


# ==========================================================================
# Output helpers
# ==========================================================================

def write_marc_outputs(record, out_prefix, append):
    
    #write MARC binary
    marc_exists = os.path.isfile(out_prefix + ".mrc")
    mode = "ab" if append and marc_exists else "wb"
    with open(out_prefix + ".mrc", mode) as f:
        f.write(record.as_marc())
    print(f"Wrote MARC21 record to {out_prefix}.mrc{' (appended)' if mode == 'ab' else ''}", file=sys.stderr)

    #write MRK text
    text_exists = os.path.isfile(out_prefix + ".mrk")
    mode = "a" if append and text_exists else "w"
    with open(out_prefix + ".mrk", mode, encoding="utf-8") as f:
        if mode == "a":
            f.write("\n")
        f.write(str(record))
    print(f"Wrote MARC tag-view text to {out_prefix}.mrk{' (appended)' if mode == 'a' else ''}", file=sys.stderr)

# ==========================================================================
# CLI
# ==========================================================================

def main():
    parser = argparse.ArgumentParser(
        description=(
            "Extract bibliographic metadata from photographs via Claude or an "
            "OpenAI model on Amazon Bedrock, and write a bilingual MARC21 record."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "images",
        nargs="+",
        help="Image file(s). --source page accepts one or more; --source printout accepts exactly one.",
    )
    parser.add_argument(
        "--source",
        choices=["page", "printout"],
        required=True,
        help="'page': one or more photos of a book's title/imprint/CIP/contents pages. "
             "'printout': exactly one photo of an already-formatted, printed MARC record "
             "(a tag-view dump or catalog card) to transcribe directly.",
    )
    parser.add_argument(
        "--model",
        default="anthropic.claude-sonnet-5",
        help="Model ID to query. A model ID starting with 'anthropic' (e.g. anthropic.claude-sonnet-5) "
             "queries the Anthropic model on Amazon Bedrock; a model ID starting with 'openai.' "
             "(e.g. openai.gpt-5.6-terra) queries that OpenAI model on Amazon Bedrock. "
             "Use --provider to override this inference.",
    )
    parser.add_argument(
        "--provider",
        choices=["anthropic", "bedrock"],
        default=None,
        help="Override the provider inferred from --model.",
    )

    # Output
    parser.add_argument("-o", "--out-prefix", dest="out_prefix", default="record", help="Output MARC21 binary file path (default: record.mrc)")
    parser.add_argument("--json-out", default=None, help="Optional path to also save the raw JSON the model returned")
    parser.add_argument("--append", action="store_true", help="Append this record onto existing --out-prefix files instead of overwriting them")

    # --source page specific (MARC-building options; ignored for --source printout)
    parser.add_argument("--orig-lang", default="ara", help="[page] MARC language code of the original text (default: ara)")
    parser.add_argument("--country", default=None, help="[page] Override the MARC country code (e.g. 'jo ' for Jordan); auto-guessed from place of publication if omitted")
    parser.add_argument("--agency", default="XX-LclLib", help="[page] MARC organization code for the cataloging agency (040 $a/$c)")    

    # Bedrock-specific
    parser.add_argument("--api_key", default=None, help="AWS Bedrock API key (defaults to the AWS_BEARER_TOKEN_BEDROCK environment variable)")
    parser.add_argument("--region", default="us-east-2", help="[openai.* models] AWS Region hosting the model (default: us-east-2)")
    parser.add_argument("--endpoint", choices=["mantle", "runtime"], default="mantle", help="[openai.* models] Bedrock OpenAI-compatible endpoint (default: mantle)")
    parser.add_argument("--aws-profile", dest="profile", default=None, help="[openai.* models] Named AWS CLI profile (default: standard AWS credential chain)")
    parser.add_argument("--aws-access-key-id", dest="access_key_id", default=None, help="[openai.* models] Static AWS access key ID (pair with --aws-secret-access-key)")
    parser.add_argument("--aws-secret-access-key", dest="secret_access_key", default=None, help="[openai.* models] Static AWS secret access key")
    parser.add_argument("--aws-session-token", dest="session_token", default=None, help="[openai.* models] Optional AWS session token for temporary/STS credentials")
    parser.add_argument("--store", action="store_true", help="[openai.* models] Allow AWS to retain the request/response (Bedrock's default); off by default")

    args = parser.parse_args()

    if args.source == "printout" and len(args.images) != 1:
        sys.exit("Error: --source printout accepts exactly one image file.")

    if (args.access_key_id is None) != (args.secret_access_key is None):
        sys.exit("Error: --aws-access-key-id and --aws-secret-access-key must be given together.")

    Record, Field, Subfield = _import_pymarc()

    if args.source == "page":
        raw_text = query_model(
            args, args.images, PAGE_SYSTEM_PROMPT, PAGE_USER_PROMPT,
            PAGE_ROWS_SCHEMA, "book_metadata_rows",
        )
        parsed = parse_json_object(raw_text, "rows")
        rows = parsed["rows"]
        if not isinstance(rows, list) or not rows:
            sys.exit("Error: no metadata rows were extracted from the images.")

        if args.json_out:
            with open(args.json_out, "w", encoding="utf-8") as f:
                json.dump(rows, f, ensure_ascii=False, indent=2)
            print(f"Wrote raw extracted JSON to {args.json_out}", file=sys.stderr)

        record = build_record_from_page(
            rows, args.orig_lang, args.country, args.agency, Record, Field, Subfield,
        )

    else:  # printout
        raw_text = query_model(
            args, args.images, PRINTOUT_SYSTEM_PROMPT, PRINTOUT_USER_PROMPT,
            PRINTOUT_SCHEMA, "marc_transcription",
        )
        
        parsed = parse_json_object(raw_text, "fields")
        if not parsed.get("fields"):
            sys.exit("Error: no MARC fields were transcribed from the image.")

        if args.json_out:
            with open(args.json_out, "w", encoding="utf-8") as f:
                json.dump(parsed, f, ensure_ascii=False, indent=2)
            print(f"Wrote raw extracted JSON to {args.json_out}", file=sys.stderr)

        record = build_record_from_printout(parsed, Record, Field, Subfield)

    write_marc_outputs(record, args.out_prefix, args.append)


if __name__ == "__main__":
    main()
