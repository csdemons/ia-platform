"""Build Word documents from the markdown deliverables.

Reads the three .md files in this folder and produces three .docx with
cover pages, table of contents, styled headings, tables and code blocks.
"""

import os
import re

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

BASE = os.path.dirname(os.path.abspath(__file__))

DOCS = [
    {
        "md": "ai-platform-architecture.md",
        "out": "01_Архитектура_ИИ-платформы.docx",
        "subtitle": "Целевая архитектура · версия 1.0",
        "landscape": False,
        "toc_levels": "1-1",
    },
    {
        "md": "ai-platform-plan.md",
        "out": "02_План_внедрения_ИИ-платформы.docx",
        "subtitle": "План на 24 недели · версия 1.0",
        "landscape": False,
        "toc_levels": "1-2",
    },
    {
        "md": "kii-239-matrix.md",
        "out": "03_Матрица_мер_ФСТЭК_239.docx",
        "subtitle": "Соответствие приказу ФСТЭК №239 · ЗО КИИ, категория 3",
        "landscape": True,
        "toc_levels": "1-2",
    },
    {
        "md": "deployment-runbook.md",
        "out": "04_Регламент_развёртывания.docx",
        "subtitle": "Порядок развёртывания · виртуальные машины и настройка · версия 1.0",
        "landscape": False,
        "toc_levels": "1-2",
    },
]

DATE_LINE = "27 ноября 2026 г."
LABEL = "ЗАКРЫТЫЙ КОНТУР  ·  ЗО КИИ, КАТЕГОРИЯ 3"

TOKEN = re.compile(r"(\*\*.+?\*\*|`[^`]+`|\[[^\]]+\]\([^)]+\))")
META_LINE = re.compile(r"^\*\*[^*]{1,60}:\*\*")


# ---------------------------------------------------------------- parsing

def split_row(line):
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def is_separator(line):
    return bool(re.match(r"^\|?[\s:|-]+\|?\s*$", line.strip())) and "-" in line


def parse_md(text):
    lines = text.split("\n")
    blocks = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]

        if line.strip().startswith("```"):
            i += 1
            code = []
            while i < n and not lines[i].strip().startswith("```"):
                code.append(lines[i])
                i += 1
            i += 1
            blocks.append(("code", "\n".join(code)))
            continue

        if not line.strip():
            i += 1
            continue

        m = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m:
            blocks.append(("h", len(m.group(1)), m.group(2).strip()))
            i += 1
            continue

        if line.strip() == "---":
            blocks.append(("hr",))
            i += 1
            continue

        if line.lstrip().startswith("|") and i + 1 < n and is_separator(lines[i + 1]):
            header = split_row(line)
            i += 2
            rows = []
            while i < n and lines[i].lstrip().startswith("|"):
                rows.append(split_row(lines[i]))
                i += 1
            blocks.append(("table", header, rows))
            continue

        if re.match(r"^\s*[-*]\s+", line):
            items = []
            while i < n and re.match(r"^\s*[-*]\s+", lines[i]):
                items.append(re.sub(r"^\s*[-*]\s+", "", lines[i]).strip())
                i += 1
            blocks.append(("ul", items))
            continue

        if re.match(r"^\s*\d+\.\s+", line):
            items = []
            while i < n and re.match(r"^\s*\d+\.\s+", lines[i]):
                items.append(re.sub(r"^\s*\d+\.\s+", "", lines[i]).strip())
                i += 1
            blocks.append(("ol", items))
            continue

        if line.lstrip().startswith(">"):
            quote = []
            while i < n and lines[i].lstrip().startswith(">"):
                quote.append(re.sub(r"^\s*>\s?", "", lines[i]).strip())
                i += 1
            blocks.append(("quote", " ".join(quote)))
            continue

        para = []
        while i < n and lines[i].strip():
            cur = lines[i]
            if (
                re.match(r"^#{1,6}\s", cur)
                or cur.lstrip().startswith("|")
                or re.match(r"^\s*[-*]\s+", cur)
                or re.match(r"^\s*\d+\.\s+", cur)
                or cur.strip().startswith("```")
                or cur.strip() == "---"
                or cur.lstrip().startswith(">")
            ):
                break
            # metadata lines ("**Объект:** ...") are separate paragraphs
            if para and META_LINE.match(cur.strip()):
                break
            para.append(cur.strip())
            i += 1
        if not para:  # safety: never stall
            para = [line.strip()]
            i += 1
        blocks.append(("p", " ".join(para)))
    return blocks


def plain(text):
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    return text.replace("**", "").replace("`", "")


# ---------------------------------------------------------------- helpers

def set_run_font(run, size=None, bold=None, italic=None, name=None, color=None):
    if name:
        run.font.name = name
    if size is not None:
        run.font.size = Pt(size)
    if bold is not None:
        run.bold = bold
    if italic is not None:
        run.italic = italic
    if color:
        run.font.color.rgb = RGBColor.from_string(color)


def add_hyperlink(paragraph, url, text, size=10.5):
    part = paragraph.part
    r_id = part.relate_to(url, RT.HYPERLINK, is_external=True)
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), r_id)
    run = OxmlElement("w:r")
    rpr = OxmlElement("w:rPr")
    color = OxmlElement("w:color")
    color.set(qn("w:val"), "1F4E79")
    rpr.append(color)
    und = OxmlElement("w:u")
    und.set(qn("w:val"), "single")
    rpr.append(und)
    sz = OxmlElement("w:sz")
    sz.set(qn("w:val"), str(int(size * 2)))
    rpr.append(sz)
    run.append(rpr)
    t = OxmlElement("w:t")
    t.set(qn("xml:space"), "preserve")
    t.text = text
    run.append(t)
    link.append(run)
    paragraph._p.append(link)


def add_inline(paragraph, text, size=10.5, bold=False, italic=False):
    for part in TOKEN.split(text):
        if not part:
            continue
        if part.startswith("**") and part.endswith("**") and len(part) > 4:
            run = paragraph.add_run(part[2:-2])
            set_run_font(run, size, True, italic)
        elif part.startswith("`") and part.endswith("`") and len(part) > 2:
            run = paragraph.add_run(part[1:-1])
            set_run_font(run, size - 1.5, False, False, "Consolas")
        elif part.startswith("[") and "](" in part:
            m = re.match(r"\[([^\]]+)\]\(([^)]+)\)", part)
            label, url = m.group(1), m.group(2)
            if url.lower().endswith(".md"):
                run = paragraph.add_run(f"«{label}»")
                set_run_font(run, size, False, False, None, "404040")
            else:
                add_hyperlink(paragraph, url, label, size)
        else:
            run = paragraph.add_run(part)
            set_run_font(run, size, bold, italic)


def shade(element, color):
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), color)
    element.append(shd)


def add_code(doc, code):
    p = doc.add_paragraph()
    p.paragraph_format.left_indent = Cm(0.3)
    p.paragraph_format.space_before = Pt(4)
    p.paragraph_format.space_after = Pt(6)
    shade(p._p.get_or_add_pPr(), "F2F2F2")
    lines = code.split("\n")
    for idx, line in enumerate(lines):
        run = p.add_run(line if line else " ")
        set_run_font(run, 7.5, False, False, "Consolas")
        if idx < len(lines) - 1:
            run.add_break()


def add_hr(doc):
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(2)
    p.paragraph_format.space_after = Pt(6)
    pbdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), "6")
    bottom.set(qn("w:space"), "1")
    bottom.set(qn("w:color"), "BFBFBF")
    pbdr.append(bottom)
    p._p.get_or_add_pPr().append(pbdr)


def column_widths(header, rows, avail_cm):
    ncols = max(len(header), max((len(r) for r in rows), default=0))
    lengths = []
    for c in range(ncols):
        values = [header[c] if c < len(header) else ""]
        values += [r[c] if c < len(r) else "" for r in rows]
        lengths.append(max((len(v) for v in values), default=4))
    est = [min(max(v * 0.165 + 0.45, 1.5), 9.0) for v in lengths]
    total = sum(est)
    scaled = [max(e * avail_cm / total, 1.5) for e in est]
    norm = sum(scaled)
    return [w * avail_cm / norm for w in scaled]


def set_table_cell_margins(table, left_cm=0.08, right_cm=0.08):
    tbl_pr = table._tbl.tblPr
    mar = OxmlElement("w:tblCellMar")
    for side, value in (("left", left_cm), ("right", right_cm)):
        node = OxmlElement(f"w:{side}")
        node.set(qn("w:w"), str(int(value * 567)))
        node.set(qn("w:type"), "dxa")
        mar.append(node)
    tbl_pr.append(mar)


def add_table(doc, header, rows, avail_cm=17.0):
    ncols = max(len(header), max((len(r) for r in rows), default=0))
    table = doc.add_table(rows=1, cols=ncols)
    table.style = "Table Grid"
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = False

    calendar = ncols > 20 and header and header[0].strip().lower().startswith("неделя")
    if calendar:
        widths = [2.6] + [(avail_cm - 2.6) / (ncols - 1)] * (ncols - 1)
        font_size = 6.5
        set_table_cell_margins(table, 0.0, 0.0)
    else:
        widths = column_widths(header, rows, avail_cm)
        font_size = 8.5
        set_table_cell_margins(table)

    for idx, width in enumerate(widths):
        table.columns[idx].width = Cm(width)

    head_cells = table.rows[0].cells
    for idx in range(ncols):
        text = header[idx] if idx < len(header) else ""
        cell = head_cells[idx]
        cell.width = Cm(widths[idx])
        cell.text = ""
        p = cell.paragraphs[0]
        p.paragraph_format.space_after = Pt(1)
        if calendar:
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        add_inline(p, text, font_size, True)
        shade(cell._tc.get_or_add_tcPr(), "D9E2F3")

    tr_pr = table.rows[0]._tr.get_or_add_trPr()
    tbl_header = OxmlElement("w:tblHeader")
    tbl_header.set(qn("w:val"), "true")
    tr_pr.append(tbl_header)

    for row in rows:
        row_obj = table.add_row()
        row_tr_pr = row_obj._tr.get_or_add_trPr()
        cant = OxmlElement("w:cantSplit")
        row_tr_pr.append(cant)
        cells = row_obj.cells
        for idx in range(ncols):
            cell = cells[idx]
            cell.width = Cm(widths[idx])
            cell.text = ""
            p = cell.paragraphs[0]
            p.paragraph_format.space_after = Pt(1)
            if calendar:
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            add_inline(p, row[idx] if idx < len(row) else "", font_size)

    spacer = doc.add_paragraph()
    spacer.paragraph_format.space_after = Pt(2)


def add_toc(doc, levels, entries):
    title = doc.add_paragraph()
    title.paragraph_format.space_before = Pt(0)
    title.paragraph_format.space_after = Pt(10)
    run = title.add_run("СОДЕРЖАНИЕ")
    set_run_font(run, 14, True, False, None, "1F3864")

    entries = entries or ["Оглавление обновится при открытии документа."]

    first = doc.add_paragraph()
    first.paragraph_format.space_after = Pt(3)

    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = f'TOC \\o "{levels}" \\h \\z \\u'
    sep = OxmlElement("w:fldChar")
    sep.set(qn("w:fldCharType"), "separate")
    head_run = first.add_run()
    head_run._r.append(begin)
    head_run._r.append(instr)
    head_run._r.append(sep)

    entry_run = first.add_run(entries[0])
    set_run_font(entry_run, 10.5)

    last = first
    for entry in entries[1:]:
        last = doc.add_paragraph()
        last.paragraph_format.space_after = Pt(3)
        entry_run = last.add_run(entry)
        set_run_font(entry_run, 10.5)

    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    last.add_run()._r.append(end)

    note = doc.add_paragraph()
    note.paragraph_format.space_before = Pt(10)
    run = note.add_run(
        "Нумерация страниц появится после обновления оглавления "
        "(в Word: правка поля или F9)."
    )
    set_run_font(run, 8.5, False, True, None, "808080")


def add_page_number(paragraph):
    run = paragraph.add_run()
    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = "PAGE"
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    run._r.append(begin)
    run._r.append(instr)
    run._r.append(end)


def update_fields_on_open(doc):
    settings = doc.settings.element
    upd = OxmlElement("w:updateFields")
    upd.set(qn("w:val"), "true")
    late = {
        "compat", "docVars", "rsids", "mathPr", "themeFontLang",
        "clrSchemeMapping", "decimalSymbol", "listSeparator",
    }
    index = len(settings)
    for pos, child in enumerate(settings):
        if child.tag.split("}")[-1] in late:
            index = pos
            break
    settings.insert(index, upd)


def setup_styles(doc):
    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(10.5)
    normal.element.rPr.rFonts.set(qn("w:eastAsia"), "Calibri")
    normal.paragraph_format.space_after = Pt(4)
    normal.paragraph_format.line_spacing = 1.12

    spec = [
        ("Heading 1", 15, "1F3864", 16, 6),
        ("Heading 2", 12.5, "2E5496", 12, 4),
        ("Heading 3", 11, "404040", 8, 3),
    ]
    for name, size, color, before, after in spec:
        style = doc.styles[name]
        style.font.name = "Calibri"
        style.font.size = Pt(size)
        style.font.bold = True
        style.font.color.rgb = RGBColor.from_string(color)
        style.paragraph_format.space_before = Pt(before)
        style.paragraph_format.space_after = Pt(after)
        style.paragraph_format.keep_with_next = True


def setup_page(doc, landscape):
    section = doc.sections[0]
    width, height = (29.7, 21.0) if landscape else (21.0, 29.7)
    section.page_width = Cm(width)
    section.page_height = Cm(height)
    section.left_margin = Cm(2.2)
    section.right_margin = Cm(1.8)
    section.top_margin = Cm(2.0)
    section.bottom_margin = Cm(2.0)
    section.different_first_page_header_footer = True

    header = section.header
    hp = header.paragraphs[0]
    hp.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    hr = hp.add_run("ИИ-платформа · закрытый контур")
    set_run_font(hr, 8, False, False, None, "808080")

    footer = section.footer
    fp = footer.paragraphs[0]
    fp.alignment = WD_ALIGN_PARAGRAPH.CENTER
    add_page_number(fp)


def add_cover(doc, title, subtitle):
    for _ in range(4):
        doc.add_paragraph()

    label = doc.add_paragraph()
    label.paragraph_format.space_after = Pt(18)
    run = label.add_run(LABEL)
    set_run_font(run, 9, True, False, None, "808080")

    p = doc.add_paragraph()
    p.paragraph_format.space_after = Pt(10)
    run = p.add_run(title)
    set_run_font(run, 26, True, False, None, "1F3864")

    p = doc.add_paragraph()
    p.paragraph_format.space_after = Pt(40)
    run = p.add_run(subtitle)
    set_run_font(run, 13, False, False, None, "404040")

    p = doc.add_paragraph()
    run = p.add_run(DATE_LINE)
    set_run_font(run, 11, False, False, None, "404040")

    for _ in range(8):
        doc.add_paragraph()

    note = doc.add_paragraph()
    run = note.add_run("Документ для внутреннего использования")
    set_run_font(run, 9, False, True, None, "808080")

    doc.add_page_break()


def build(cfg):
    md_path = os.path.join(BASE, cfg["md"])
    with open(md_path, encoding="utf-8") as fh:
        text = fh.read()

    blocks = parse_md(text)
    title = next((b[2] for b in blocks if b[0] == "h" and b[1] == 1), os.path.basename(md_path))
    sections = [plain(b[2]) for b in blocks if b[0] == "h" and b[1] == 2]

    doc = Document()
    setup_styles(doc)
    setup_page(doc, cfg["landscape"])

    add_cover(doc, title, cfg["subtitle"])
    add_toc(doc, cfg["toc_levels"], sections)
    doc.add_page_break()

    level_map = {2: 1, 3: 2, 4: 3, 5: 3}
    avail_cm = 25.7 if cfg["landscape"] else 17.0

    for index, block in enumerate(blocks):
        kind = block[0]

        if kind == "h":
            level, text_ = block[1], block[2]
            if level == 1:
                continue
            mapped = level_map.get(level, 3)
            nxt = blocks[index + 1] if index + 1 < len(blocks) else None
            if (
                nxt
                and nxt[0] == "table"
                and nxt[1]
                and nxt[1][0].strip().lower().startswith("неделя")
                and len(nxt[1]) > 20
            ):
                # keep the whole schedule table on one page, under its heading
                doc.add_page_break()
            heading = doc.add_heading(level=mapped)
            add_inline(heading, text_, 15 if mapped == 1 else (12.5 if mapped == 2 else 11), True)

        elif kind == "p":
            p = doc.add_paragraph()
            p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
            add_inline(p, block[1])

        elif kind == "ul":
            for item in block[1]:
                if item.startswith("[ ] "):
                    item = "☐ " + item[4:]
                p = doc.add_paragraph(style="List Bullet")
                p.paragraph_format.space_after = Pt(2)
                add_inline(p, item)

        elif kind == "ol":
            for num, item in enumerate(block[1], 1):
                p = doc.add_paragraph()
                p.paragraph_format.left_indent = Cm(0.9)
                p.paragraph_format.first_line_indent = Cm(-0.5)
                p.paragraph_format.space_after = Pt(2)
                run = p.add_run(f"{num}. ")
                set_run_font(run, 10.5, True)
                add_inline(p, item)

        elif kind == "quote":
            p = doc.add_paragraph()
            p.paragraph_format.left_indent = Cm(0.8)
            p.paragraph_format.space_before = Pt(4)
            p.paragraph_format.space_after = Pt(6)
            add_inline(p, block[1], 10, False, True)

        elif kind == "code":
            add_code(doc, block[1])

        elif kind == "table":
            add_table(doc, block[1], block[2], avail_cm)

        elif kind == "hr":
            add_hr(doc)

    doc.core_properties.title = title
    doc.core_properties.subject = cfg["subtitle"]
    doc.core_properties.author = "ИИ-платформа"
    doc.core_properties.comments = "Закрытый контур. ЗО КИИ, категория 3."

    update_fields_on_open(doc)

    out_path = os.path.join(BASE, cfg["out"])
    doc.save(out_path)
    return out_path


def verify(path):
    doc = Document(path)
    paragraphs = len(doc.paragraphs)
    tables = len(doc.tables)
    headings = sum(1 for p in doc.paragraphs if p.style.name.startswith("Heading"))
    size = os.path.getsize(path)
    return paragraphs, tables, headings, size


def main():
    for cfg in DOCS:
        path = build(cfg)
        paragraphs, tables, headings, size = verify(path)
        print(
            f"OK  {os.path.basename(path)}  "
            f"paragraphs={paragraphs} tables={tables} headings={headings} bytes={size}"
        )


if __name__ == "__main__":
    main()
