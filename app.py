"""Update Epic plan wording and export the user's table layout to Word.

Run with: streamlit run app.py
Requires Streamlit and python-docx. Note text stays in the current session.
"""

from base64 import b64decode
from copy import deepcopy
from dataclasses import dataclass
from html import escape
from io import BytesIO
import re


PHRASES = ("Continue", "Will continue", "We will continue", "We shall continue")
CUSTOM = "Custom phrase"
FULL_NOTE = "Assessment, indications, and plan"
PLAN_ONLY = "Plan only"
WORD_FORMAT_VERSION = 7

INCLUDE_ATTESTATION = "Include attestation"
NO_ATTESTATION = "No attestation"
ATTESTATION_TEXT = (
    "I personally examined the patient separately and discussed the case with the "
    "resident/physician assistant and with any services involved in a multidisciplinary "
    "fashion. I agree with the resident/physician's assistant documentation with any "
    "exceptions noted below."
)
# Each body row is a tuple of cells. Keep Epic fields literal until pasted.
ATTESTATION_TABLES = (
    ("ATTESTATION", ((ATTESTATION_TEXT,),)),
    ("SUBJECTIVE", ()),
    ("INTERVAL EVENTS", (('{overnightevents:45212::"There were no acute events overnight."}',),)),
    ("REVIEW OF SYSTEMS", (("{ACKROS:45449}",),)),
    ("OBJECTIVE", ()),
    ("PHYSICAL EXAMINATION", (
        ("Neurologic Examination:", "{ACKNEUROEXAM:45450}"),
        ("Respiratory Examination:", "{ACKRESPEXAM:45451} "),
        ("Cardiovascular Examination:", "{ACKCVEXAM:45452}"),
        ("Abdominal Examination:", "{ACKABDEXAM:45453}"),
    )),
)
ATTESTATION_BLOCK = "\n\n".join(
    "\n".join([title] + ["\t".join(row) for row in rows])
    for title, rows in ATTESTATION_TABLES
)

_INDICATIONS = (
    r"(?:CLINICAL\s+)?INDICATIONS\s+FOR\s+"
    r"(?:CRITICAL\s+CARE(?:\s+SERVICES)?"
    r"(?:\s+(?:OR|AND)\s+HOSPITAL\s+CARE(?:\s+SERVICES)?)?"
    r"|(?:CONTINUED\s+)?HOSPITALIZATION"
    r"|HOSPITAL\s+(?:CARE(?:\s+SERVICES)?|SERVICES|ADMISSION))"
)
# Match only labels that explicitly identify critical care. General time spent
# and unrelated attestations should still be omitted from the updated note.
_CRITICAL_CARE_TIME = re.compile(
    r"(?P<title>(?:TOTAL\s+)?(?:"
    r"CRITICAL\s+CARE\s+TIME(?:\s+SPENT)?"
    r"|TIME\s+SPENT\s+(?:(?:IN|ON|PROVIDING)\s+)?CRITICAL\s+CARE"
    r")(?:\s*\((?:IN\s+)?(?P<unit>MIN(?:UTE)?S?|HOURS?|HRS?)\.?\))?)"
    r"(?:(?P<sep>\s*[:\u2013\u2014=-])\s*(?P<body>.*)|\s+(?P<value>(?:\d|\*{3}|[@{]).*))?",
    re.IGNORECASE,
)
_EXCLUDED = (
    r"PATIENT\s+(?:INFORMATION|INFO)|DIAGNOSES|SUBJECTIVE|OBJECTIVE"
    r"|INTERVAL\s+EVENTS|OVERNIGHT\s+EVENTS|REVIEW\s+OF\s+SYSTEMS|ROS"
    r"|PHYSICAL\s+EXAM(?:INATION)?|PE|VITAL\s+SIGNS"
    r"|(?:ATTENDING(?:\s+PHYSICIAN)?|PHYSICIAN)\s+ATTESTATION|TIME\s+SPENT"
)
_HEADINGS = re.compile(
    rf"^(?P<label>ATTESTATION|ASSESSMENT|PLAN|{_INDICATIONS}|CLINICAL\s+INDICATIONS|{_EXCLUDED})"
    r"\s*(?::\s*(?P<body>.*))?$",
    re.IGNORECASE,
)
_INDICATIONS_TOKEN = re.compile(r"^\{CKCLININDICATIONS:[^}]+\}$", re.IGNORECASE)
_LIST_MARKER = r"(?:\d+(?:\)\.?|[.)])|\(\d+\)|[a-zA-Z][.)]|[-\u2022\u25cf\u25aa\u2023])"
_MARKER_ONLY = re.compile(rf"^{_LIST_MARKER}$")


@dataclass(frozen=True)
class NoteResult:
    text: str
    replacements: int
    sections: tuple


def normalize_pasted_text(text):
    """Turn table cell separators into lines, retaining clinical text and lists."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\u00a0", " ")
    for separator in ("\x07", "\x0b", "\x0c", "\u2028", "\u2029"):
        text = text.replace(separator, "\n")

    lines = []
    for raw_line in text.split("\n"):
        if not raw_line.strip():
            lines.append("")
            continue
        # A clipboard table can use tabs for cells or for list-number spacing.
        cells = [cell.strip() for cell in raw_line.split("\t") if cell.strip()]
        for cell in cells:
            if lines and _MARKER_ONLY.fullmatch(lines[-1]):
                lines[-1] += " " + cell
            else:
                lines.append(cell)
    return "\n".join(lines).strip()


def _heading_candidate(line):
    """Use the same unwrapped label when recognizing and splitting a heading."""
    candidate = re.sub(r"^#{1,6}\s+", "", line.strip())
    return re.sub(r"^(\*\*|__)(.+?)\1", r"\2", candidate)


def identify_heading(line):
    """Classify explicit note headings without guessing from diagnoses."""
    candidate = _heading_candidate(line)
    if _INDICATIONS_TOKEN.fullmatch(candidate):
        return "indications"
    if _CRITICAL_CARE_TIME.fullmatch(candidate):
        return "critical_care_time"
    match = _HEADINGS.fullmatch(candidate)
    if not match:
        return None
    label = re.sub(r"\s+", " ", match.group("label")).upper()
    if label in ("ATTESTATION", "ASSESSMENT", "PLAN"):
        return label.lower()
    if "INDICATIONS" in label:
        return "indications"
    return "excluded"


def _is_time_statement(line):
    """Recognize an explicit critical care duration without a section heading."""
    return bool(
        re.match(r"^(?:I\s+(?:personally\s+)?(?:spent|provided)\b|(?:total\s+)?time\s+spent\s*:)", line, re.I)
        and re.search(r"\bcritical[\s-]+care\b", line, re.I)
        and re.search(r"(?:\d+|\*{3})\s*(?:min(?:ute)?s?|hours?|hrs?)\b", line, re.I)
    )


def _phrase_pattern(phrase):
    return r"[ \t]+".join(re.escape(word) for word in phrase.split())


def replace_plan_starters(text, source_phrase, replacement_phrase):
    """Replace instruction starters, not words inside other clinical sentences."""
    if source_phrase.casefold() == replacement_phrase.casefold():
        return text, 0
    source = _phrase_pattern(source_phrase)
    target = re.compile(_phrase_pattern(replacement_phrase) + r"(?!\w)", re.IGNORECASE)
    starter = re.compile(
        r"(?P<prefix>(?:^|(?<=[.!?:;])[ \t]+)[ \t]*"
        rf"(?:{_LIST_MARKER}[ \t]*)*(?:[\"\u201c])?)"
        rf"(?P<phrase>{source})(?!\w)",
        re.IGNORECASE,
    )
    replacements = 0

    def substitute(match):
        nonlocal replacements
        # Also makes custom replacements such as 'Continue with' idempotent.
        if target.match(text, match.start("phrase")):
            return match.group(0)
        replacements += 1
        return match.group("prefix") + replacement_phrase

    return starter.sub(substitute, text), replacements


def update_note(
    raw_text, source_phrase="Continue", replacement_phrase="Will continue",
    input_mode=FULL_NOTE, *, include_attestation=True,
):
    """Optionally prepend the sample attestation. Edit only the plan.

    A full-note paste needs a separate PLAN heading. Plan-only input is explicit
    so an unrecognized full note is never silently treated as a plan.
    """
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise ValueError("Paste the note you want to update.")
    for phrase in (source_phrase, replacement_phrase):
        if not isinstance(phrase, str) or not phrase.strip():
            raise ValueError("Enter both the phrase to find and its replacement.")
        if "\n" in phrase or "\r" in phrase or "\t" in phrase:
            raise ValueError("Each wording choice must be a single phrase on one line.")
    if input_mode not in (FULL_NOTE, PLAN_ONLY):
        raise ValueError("Choose the full note or plan-only input option.")

    source_phrase = source_phrase.strip()
    replacement_phrase = replacement_phrase.strip()
    lines = normalize_pasted_text(raw_text).split("\n")
    has_plan_heading = any(identify_heading(line) == "plan" for line in lines)
    if input_mode == FULL_NOTE and not has_plan_heading:
        raise ValueError(
            "A separate PLAN heading was not found. Include that heading when "
            "pasting the note, or select Plan only if you pasted just the plan."
        )
    if input_mode == PLAN_ONLY and not has_plan_heading:
        lines = ["PLAN", ""] + lines

    output = []
    sections = []
    current_section = None
    awaiting_time = False
    replacements = 0
    for line in lines:
        heading = identify_heading(line)
        # Epic may put "Time spent: 45 minutes" immediately below the title.
        # A separate, generic TIME SPENT section still ends the retained text.
        if awaiting_time and re.match(r"^TIME\s+SPENT\s*(?:$|:)", line, re.I):
            heading = None
        if line:
            awaiting_time = heading == "critical_care_time" and not _heading_parts(line)[1]
        if heading:
            # Never copy a prior attestation, even when updating our own output.
            current_section = None if heading in ("excluded", "attestation") else heading
            if current_section and current_section not in sections:
                sections.append(current_section)
        # Keep a standalone time statement even within an excluded attestation.
        # Do not bring the rest of that attestation back into the note.
        if current_section in (None, "plan") and _is_time_statement(line):
            if "critical_care_time" not in sections:
                sections.append("critical_care_time")
            output.append(line)
            continue
        if current_section is None:
            continue
        if current_section == "plan":
            # A heading may have its first instruction on the same line.
            line, changed = replace_plan_starters(line, source_phrase, replacement_phrase)
            replacements += changed
        output.append(line)

    result = re.sub(r"\n{3,}", "\n\n", "\n".join(output)).strip()
    if not result:
        raise ValueError("No assessment, clinical indications, plan, or critical care time was found.")
    if include_attestation:
        result = f"{ATTESTATION_BLOCK}\n\n{result}"
        sections[:0] = [title.lower().replace(" ", "_") for title, _ in ATTESTATION_TABLES]
    return NoteResult(result, replacements, tuple(sections))



# Blank Word tables 0 to 2 are the existing note layouts. Tables 3 to 8
# are the six layouts before ASSESSMENT, in the same order as ATTESTATION_TABLES.
_WORD_TEMPLATE = (
    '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'
)

_WORD_LIST_START = re.compile(r"^\s*(?:\d+(?:\)\.?|[.)])|\(\d+\)|[a-zA-Z][.)]|[-\u2022\u25cf\u25aa\u2023])\s*")
_WORD_LIST_FIRST = re.compile(r"^\s*(?:1(?:\)\.?|[.)])|\(1\)|[-\u2022\u25cf\u25aa\u2023])\s*")
_WORD_STANDARD_ACTIONS = ("Continue", "Will continue", "We will continue", "We shall continue")


def _word_action_pattern(action_phrases):
    if isinstance(action_phrases, str):
        action_phrases = (action_phrases,)
    choices = _WORD_STANDARD_ACTIONS + tuple(action_phrases or ())
    patterns = [
        r"[ \t]+".join(re.escape(word) for word in phrase.split())
        for phrase in choices if isinstance(phrase, str) and phrase.strip()
    ]
    return re.compile(r"^(?:" + "|".join(patterns) + r")(?!\w)", re.IGNORECASE)


def _word_trim_lines(lines):
    lines = list(lines)
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def _heading_parts(line):
    """Separate an inline section heading from its narrative, without rewriting it."""
    if line.strip().startswith("{"):
        return "", line.strip()
    time = _CRITICAL_CARE_TIME.fullmatch(_heading_candidate(line))
    if time:
        title = time["title"] + (time["sep"] or "")
        return title, time["body"] or time["value"] or ""
    match = re.match(r"^(.*?:)\s*(.*)$", line)
    if match:
        return match.group(1), match.group(2)
    return line, ""


def _critical_care_lines(heading, lines):
    """Keep units supplied only in the label when using the fixed Word title."""
    label = _CRITICAL_CARE_TIME.fullmatch(heading)
    if not lines or not label or not label["unit"]:
        return lines
    if re.search(r"(?<![A-Za-z])(?:min(?:ute)?s?|hours?|hrs?)\b", lines[0], re.I):
        return lines
    unit = label["unit"].lower()
    value = re.fullmatch(r"(\d+(?:\.\d+)?|\*{3,}|@[^@]+@|\{[^}]+\})(\.?)", lines[0])
    if value:
        if value[1][0].isdigit() and unit in ("hour", "hours", "minute", "minutes"):
            unit = unit.rstrip("s") + ("" if float(value[1]) == 1 else "s")
        first = f"{value[1]} {unit}{value[2]}"
    else:
        first = f"({unit}) {lines[0]}"
    return [first, *lines[1:]]


def _word_plan_blocks(lines, action_phrases=()):
    """Infer the fixed diagnosis-header/numbered-plan pattern conservatively.

    Every input line is retained. Text without a recognizable diagnosis header
    goes into an unlabelled plan row rather than being discarded or renamed.
    """
    blocks = []
    heading = []
    body = []
    action_pattern = _word_action_pattern(action_phrases)

    def flush():
        nonlocal heading, body
        if heading or any(line.strip() for line in body):
            blocks.append({
                "kind": "diagnosis" if heading else "plan_body",
                "heading": "\n".join(heading),
                "lines": _word_trim_lines(body),
            })
        heading, body = [], []

    for index, line in enumerate(lines):
        text = line.strip()
        following = next((value.strip() for value in lines[index + 1:] if value.strip()), "")
        is_list = bool(_WORD_LIST_START.match(text))
        is_placeholder = bool(re.fullmatch(r"\*{3,}", text))
        is_upper = any(char.isalpha() for char in text) and text.upper() == text
        before_first_item = bool(_WORD_LIST_FIRST.match(following))
        before_action = bool(action_pattern.match(following))
        previous = lines[index - 1].strip() if index else ""
        # A wrapped continuation such as 'as needed' is not a new diagnosis.
        # Mixed-case headings need a real group boundary as well as plan text.
        group_boundary = (
            index == 0
            or not previous
            or (bool(_WORD_LIST_START.match(previous)) and before_first_item)
        )
        title_shaped = (
            bool(text) and text[0].isupper()
            and len(text) <= 240
            and not text.endswith((".", ";", "?", "!"))
        )
        header_like = (
            bool(text)
            and not is_list
            and not action_pattern.match(text)
            and (
                is_placeholder
                or (is_upper and not text.endswith((".", ";", "?", "!")))
                or (group_boundary and title_shaped and (before_first_item or before_action))
            )
        )
        if header_like:
            # Clipboard wrapping may split one long diagnosis across two lines.
            if heading and is_upper and previous and not any(value.strip() for value in body):
                heading.append(line)
            else:
                flush()
                heading = [line]
        else:
            body.append(line)
    flush()
    return blocks


def note_table_blocks(note_text, action_phrases=()):
    """Describe the retained note as ordered, editable Word layout blocks."""
    if not isinstance(note_text, str) or not note_text.strip():
        raise ValueError("There is no updated note to export.")
    note_text = note_text.replace("\r\n", "\n").replace("\r", "\n")
    blocks = []
    # Separate the fixed template before parsing the patient's actual note.
    # Pasted subjective and exam findings remain excluded by update_note.
    if note_text.startswith(ATTESTATION_BLOCK + "\n"):
        for index, (title, rows) in enumerate(ATTESTATION_TABLES, start=3):
            blocks.append({
                "kind": title.lower().replace(" ", "_"), "heading": title,
                "template_index": index, "rows": rows,
            })
        note_text = note_text[len(ATTESTATION_BLOCK):].lstrip("\n")
    kind, heading, lines = None, "", []

    def flush():
        nonlocal lines
        kept_lines = _word_trim_lines(lines)
        if kind == "plan":
            blocks.append({"kind": "plan_heading", "heading": heading, "lines": []})
            blocks.extend(_word_plan_blocks(kept_lines, action_phrases=action_phrases))
        elif kind is not None and (heading or kept_lines):
            blocks.append({"kind": kind, "heading": heading, "lines": kept_lines})
        elif kept_lines:
            blocks.append({"kind": "plan_body", "heading": "", "lines": kept_lines})
        lines = []

    for line in note_text.split("\n"):
        section = identify_heading(line)
        if section in ("attestation", "assessment", "indications", "plan", "critical_care_time"):
            flush()
            kind = section
            heading, inline = _heading_parts(line)
            if inline:
                lines.append(inline)
        elif kind in (None, "attestation", "plan") and _is_time_statement(line):
            # Keep an unlabelled statement intact in its own time table.
            flush()
            blocks.append({"kind": "critical_care_time", "heading": "", "lines": [line]})
            kind, heading = None, ""
        else:
            lines.append(line)
    flush()
    return blocks


def build_word_note(note_text, action_phrases=()):
    """Return a DOCX using the supplied note's table, font and page formatting."""
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml.ns import qn
    from docx.shared import Inches
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    document = Document(BytesIO(b64decode(_WORD_TEMPLATE)))
    prototypes = [deepcopy(table._tbl) for table in document.tables]
    spacer = deepcopy(document.paragraphs[0]._p)
    narrative = deepcopy(document.paragraphs[1]._p)
    body = document._element.body
    for child in list(body):
        if child.tag != qn("w:sectPr"):
            body.remove(child)

    def fill_paragraph(element, text, bold=None, keep_next=False):
        paragraph = Paragraph(element, document)
        first_rpr = None
        if paragraph.runs and paragraph.runs[0]._r.rPr is not None:
            first_rpr = deepcopy(paragraph.runs[0]._r.rPr)
        paragraph.clear()
        run = paragraph.add_run(text)
        if first_rpr is not None:
            run._r.insert(0, first_rpr)
        if bold is not None:
            run.bold = bold
        if keep_next:
            paragraph.paragraph_format.keep_with_next = True
        return paragraph

    def fill_cell(cell, values, is_heading=False):
        prototype = deepcopy(cell.paragraphs[0]._p)
        for child in list(cell._tc):
            if child.tag != qn("w:tcPr"):
                cell._tc.remove(child)
        for value in values or [""]:
            p = deepcopy(prototype)
            cell._tc.append(p)
            fill_paragraph(p, value, keep_next=is_heading)

    def insert_spacer():
        body.insert_element_before(deepcopy(spacer), "w:sectPr")

    def insert_table(template_index, title, content, add_spacer=True, keep_rows=False):
        element = deepcopy(prototypes[template_index])
        body.insert_element_before(element, "w:sectPr")
        table = Table(element, document)
        if template_index == 2 and not title:
            element.remove(table.rows[0]._tr)
            fill_cell(table.cell(0, 0), content)
        else:
            title_cell = table.cell(0, 0)
            fill_cell(title_cell, [title], is_heading=True)
            # Only the main section titles are centered. Diagnosis rows keep their template alignment.
            if template_index in (0, 1):
                title_cell.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER
            if len(table.rows) > 1:
                fill_cell(table.cell(1, 0), content)
        # Headers stay attached to the first plan line. Longer body rows may
        # flow across pages, so added wording never forces clipping.
        for row_index, row in enumerate(table.rows):
            is_header = bool(title) and row_index == 0
            trpr = row._tr.get_or_add_trPr()
            if not is_header and not keep_rows:
                for cant_split in list(trpr.findall(qn("w:cantSplit"))):
                    trpr.remove(cant_split)
            for height in trpr.findall(qn("w:trHeight")):
                if height.get(qn("w:hRule")) == "exact":
                    height.set(qn("w:hRule"), "atLeast")
        if add_spacer:
            insert_spacer()
        return table

    blocks = note_table_blocks(note_text, action_phrases=action_phrases)
    if blocks and "template_index" in blocks[0]:
        # Match the sample's half-inch margins around the fixed-width tables.
        page = document.sections[0]
        page.top_margin = page.bottom_margin = Inches(0.5)
        page.left_margin = page.right_margin = Inches(0.5)
    elif not blocks or blocks[0]["kind"] != "attestation":
        insert_spacer()
    for block in blocks:
        kind = block["kind"]
        if "template_index" in block:
            element = deepcopy(prototypes[block["template_index"]])
            body.insert_element_before(element, "w:sectPr")
            table = Table(element, document)
            fill_cell(table.cell(0, 0), [block["heading"]], is_heading=True)
            for row_index, row in enumerate(block["rows"], start=1):
                for col_index, value in enumerate(row):
                    fill_cell(table.cell(row_index, col_index), [value])
            insert_spacer()
        elif kind == "attestation":
            insert_table(0, block["heading"], block["lines"])
        elif kind == "assessment":
            insert_table(0, block["heading"], block["lines"], add_spacer=False)
        elif kind == "critical_care_time" or (kind == "indications" and block["heading"]):
            if kind == "critical_care_time" and not block["lines"]:
                continue
            previous = body[-2] if len(body) > 1 else None
            if previous is None or previous.tag != qn("w:p") or Paragraph(previous, document).text.strip():
                insert_spacer()
            if kind == "critical_care_time":
                # The sample uses the same left-aligned, light-blue table as diagnoses.
                content = _critical_care_lines(block["heading"], block["lines"])
                insert_table(2, "CRITICAL CARE TIME:", content, keep_rows=True)
            else:
                insert_table(0, block["heading"], block["lines"])
        elif kind == "plan_heading":
            insert_table(1, block["heading"], [])
        elif kind in ("diagnosis", "plan_body"):
            insert_table(2, block["heading"], block["lines"])
        else:
            if block["heading"]:
                p = deepcopy(narrative)
                body.insert_element_before(p, "w:sectPr")
                fill_paragraph(p, block["heading"], bold=True, keep_next=True)
            for line in block["lines"]:
                p = deepcopy(narrative)
                body.insert_element_before(p, "w:sectPr")
                fill_paragraph(p, line)

    # Empty trailing space can push an otherwise finished note onto another page.
    while len(body) > 1 and body[-2].tag == qn("w:p") and not "".join(body[-2].itertext()).strip():
        body.remove(body[-2])
    output = BytesIO()
    document.save(output)
    return output.getvalue()


def build_table_preview(word_bytes):
    """Show the generated Word tables with literal, escaped clinical text."""
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml.ns import qn
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    document = Document(BytesIO(word_bytes))

    def paragraph_html(paragraph):
        if not paragraph.text:
            return '<p class="gap">&#160;</p>'
        parts = []
        for run in paragraph.runs:
            content = escape(run.text).replace("\n", "<br>")
            if run.bold:
                content = "<strong>" + content + "</strong>"
            if run.italic:
                content = "<em>" + content + "</em>"
            if run.underline:
                content = "<u>" + content + "</u>"
            parts.append(content)
        opening = '<p style="text-align: center">' if paragraph.alignment == WD_ALIGN_PARAGRAPH.CENTER else "<p>"
        return opening + ("".join(parts) or escape(paragraph.text)) + "</p>"

    blocks = []
    for element in document.element.body:
        if element.tag == qn("w:p"):
            blocks.append(paragraph_html(Paragraph(element, document)))
        elif element.tag == qn("w:tbl"):
            table = Table(element, document)
            columns = ""
            if len(table.columns) > 1:
                widths = [column.width or 1 for column in table.columns]
                total = sum(widths)
                columns = "<colgroup>" + "".join(
                    f'<col style="width:{100 * width / total:.3f}%">' for width in widths
                ) + "</colgroup>"
            rows = []
            for row in table.rows:
                cells = []
                # python-docx repeats a merged cell once per grid column.
                previous_cell = None
                for cell in row.cells:
                    if cell._tc is previous_cell:
                        continue
                    previous_cell = cell._tc
                    span = cell._tc.grid_span
                    colspan = f' colspan="{span}"' if span > 1 else ""
                    shading = cell._tc.tcPr.find(qn("w:shd"))
                    fill = shading.get(qn("w:fill"), "FFFFFF") if shading is not None else "FFFFFF"
                    if not re.fullmatch(r"[0-9A-Fa-f]{6}", fill):
                        fill = "FFFFFF"
                    contents = "".join(paragraph_html(p) for p in cell.paragraphs)
                    cells.append(f'<td{colspan} style="background-color:#{fill}">{contents}</td>')
                rows.append("<tr>" + "".join(cells) + "</tr>")
            blocks.append("<table>" + columns + "".join(rows) + "</table>")
    return """<!doctype html><html lang="en"><head><meta charset="utf-8">
<style>
  body { margin: 0; padding: 12px; background: white; color: black;
    font-family: Aptos, Calibri, Arial, sans-serif; font-size: 12pt; line-height: 1.15; }
  table { border-collapse: collapse; width: 100%; table-layout: fixed; }
  td { border: 0.5pt solid black; padding: 2px 6px; overflow-wrap: break-word; }
  p { margin: 0; white-space: pre-wrap; }
  p.gap { height: 1em; }
</style></head><body>""" + "".join(blocks) + "</body></html>"


def word_filename(label):
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", label.strip()).strip("_")[:60]
    return f"u_{cleaned}.docx" if cleaned else "updated_note.docx"


def main():
    import streamlit as st

    st.set_page_config(page_title="Epic Plan Updater", layout="wide")
    st.title("Epic Plan Updater")
    st.caption(
        "Paste your assessment, clinical indications, plan, and any critical care time. "
        "Update the plan wording and download a Word note in your usual table layout."
    )

    defaults = {
        "note_input": "",
        "note_result": None,
        "note_error": "",
        "input_mode": FULL_NOTE,
        "attestation_choice": INCLUDE_ATTESTATION,
        "source_choice": "Continue",
        "replacement_choice": "Will continue",
        "custom_source": "",
        "custom_replacement": "",
        "file_label": "",
    }
    for key, value in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = value

    def clear_note():
        # Reset patient data before Streamlit redraws the inputs. Keep preferences.
        for key in ("note_input", "file_label", "note_result", "note_error"):
            st.session_state[key] = defaults[key]

    def next_patient_button(key):
        st.button(
            "Clear for next patient",
            key=key,
            on_click=clear_note,
            help="Clear the note, room label, preview and download. Keep your attestation, wording and input choices.",
        )

    mode_column, label_column, clear_column = st.columns((3, 2, 1.6))
    with mode_column:
        input_mode = st.radio("Pasted content", (FULL_NOTE, PLAN_ONLY), key="input_mode", horizontal=True)
    with label_column:
        file_label = st.text_input("Room or file label (optional)", key="file_label", help="Used only for the Word filename.")
    with clear_column:
        next_patient_button("clear_above_note")
    note_input = st.text_area(
        "Paste from Epic here",
        key="note_input",
        height=310,
        help="Include the PLAN heading for a full note. Word output uses the table style from your template.",
    )
    left, right = st.columns(2)
    with left:
        source_choice = st.selectbox("Find phrase", PHRASES + (CUSTOM,), key="source_choice")
        source = st.text_input("Phrase to find", key="custom_source") if source_choice == CUSTOM else source_choice
    with right:
        replacement_choice = st.selectbox("Replace with", PHRASES + (CUSTOM,), key="replacement_choice")
        replacement = (
            st.text_input("Replacement phrase", key="custom_replacement")
            if replacement_choice == CUSTOM else replacement_choice
        )
    st.caption("Only plan instructions are edited. Critical care time is kept as entered when included.")

    attestation_choice = st.radio(
        "Attestation", (INCLUDE_ATTESTATION, NO_ATTESTATION),
        key="attestation_choice", horizontal=True,
        help="This choice applies to the whole template above Assessment.",
    )
    include_attestation = attestation_choice == INCLUDE_ATTESTATION
    if include_attestation:
        st.caption("Includes Subjective, Interval Events, Review of Systems, Objective and Physical Examination.")
        st.caption(ATTESTATION_TEXT)

    current_input = (note_input, source, replacement, input_mode, include_attestation)
    generate = st.button("Update note", type="primary")

    if generate:
        st.session_state["note_result"] = None
        st.session_state["note_error"] = ""
        try:
            result = update_note(
                note_input, source, replacement, input_mode,
                include_attestation=include_attestation,
            )
            word_bytes = build_word_note(result.text, action_phrases=(source, replacement))
            st.session_state["note_result"] = {
                "text": result.text,
                "replacements": result.replacements,
                "input": current_input,
                "word_bytes": word_bytes,
                "table_preview": build_table_preview(word_bytes),
                "format_version": WORD_FORMAT_VERSION,
            }
        except ModuleNotFoundError as error:
            if error.name != "docx":
                raise
            st.session_state["note_error"] = (
                "Word export needs python-docx. Add python-docx to your requirements.txt, "
                "as in your original app, then reload."
            )
        except ValueError as error:
            st.session_state["note_error"] = str(error)

    if st.session_state["note_error"]:
        st.error(st.session_state["note_error"])

    saved = st.session_state["note_result"]
    if saved and ("word_bytes" not in saved or saved.get("format_version") != WORD_FORMAT_VERSION):
        # A running session can still hold a result from the previous app version.
        st.session_state["note_result"] = None
        saved = None
        st.info("Select Update note to prepare your Word download.")
    if saved and saved["input"] != current_input:
        st.info("The note or your choices have changed. Select Update note to refresh the result.")
    elif saved:
        count = saved["replacements"]
        if count:
            st.success(f"Updated {count} plan {'phrase' if count == 1 else 'phrases'}.")
        else:
            st.info("No plan phrases needed replacement. Your Word note is ready.")
        download_column, next_column = st.columns(2)
        with download_column:
            st.download_button(
                "Download Word note",
                data=saved["word_bytes"],
                file_name=word_filename(file_label),
                mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                key="word_download",
                type="primary",
            )
        with next_column:
            next_patient_button("clear_after_download")
        st.subheader("Table preview")
        panel = saved["table_preview"]
        if hasattr(st, "iframe"):
            st.iframe(panel, height=600)
        else:
            # Preserve compatibility with existing apps on older Streamlit.
            import streamlit.components.v1 as components

            components.html(panel, height=600, scrolling=True)


if __name__ == "__main__":
    main()
