from datetime import datetime, timezone
import io
import os

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from fpdf import FPDF
from fpdf.enums import XPos, YPos


def _fmt(val):
    try:
        n = float(val or 0)
    except (TypeError, ValueError):
        return "0"
    if n.is_integer():
        return f"{int(n):,}"
    return f"{n:,.2f}"


def _find_unicode_font():
    candidates = [
        (r"C:\Windows\Fonts\arial.ttf", r"C:\Windows\Fonts\arialbd.ttf"),
        (r"C:\Windows\Fonts\segoeui.ttf", r"C:\Windows\Fonts\segoeuib.ttf"),
        ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    ]
    for reg, bold in candidates:
        if os.path.exists(reg):
            return reg, bold if os.path.exists(bold) else reg
    return None, None


class _ReportPDF(FPDF):
    def __init__(self, scope_label, font_family="Helvetica", unicode_enabled=False):
        super().__init__(orientation="P", unit="mm", format="A4")
        self.scope_label = scope_label
        self.font_family_name = font_family
        self.unicode_enabled = unicode_enabled
        self.set_auto_page_break(auto=True, margin=15)

    def safe(self, text):
        s = str(text if text is not None else "")
        if self.unicode_enabled:
            # Strip 4-byte emoji characters unsupported by standard BMP TTFs
            return "".join(ch for ch in s if ord(ch) <= 0xFFFF)
        return s.replace("\u2014", "-").replace("\u2013", "-").replace("\u2026", "...").encode("latin-1", "replace").decode("latin-1")

    def header(self):
        if self.page_no() == 1:
            return
        self.set_font(self.font_family_name, "", 8)
        self.set_text_color(100, 116, 139)
        self.cell(0, 6, self.safe(f"Data Analyzer Report - {self.scope_label}"), align="L")
        self.ln(7)

    def footer(self):
        self.set_y(-12)
        self.set_font(self.font_family_name, "", 8)
        self.set_text_color(148, 163, 184)
        self.cell(0, 6, f"Page {self.page_no()}", align="C")


def build_pdf_report(analysis, scope_label="All stored datasets"):
    """Build a formatted PDF analytics report and return bytes."""
    reg_font, bold_font = _find_unicode_font()
    unicode_ok = reg_font is not None
    font_name = "DocFont" if unicode_ok else "Helvetica"

    pdf = _ReportPDF(scope_label=scope_label, font_family=font_name, unicode_enabled=unicode_ok)
    if unicode_ok:
        pdf.add_font(font_name, "", reg_font)
        pdf.add_font(font_name, "B", bold_font)

    pdf.add_page()
    usable_w = pdf.w - pdf.l_margin - pdf.r_margin
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    # Banner header
    pdf.set_fill_color(79, 70, 229)
    pdf.rect(pdf.l_margin, pdf.t_margin, usable_w, 24, style="F")
    pdf.set_xy(pdf.l_margin + 5, pdf.t_margin + 4)
    pdf.set_text_color(255, 255, 255)
    pdf.set_font(font_name, "B", 16)
    pdf.cell(0, 8, pdf.safe("Data Analyzer - Analytics Report"), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_x(pdf.l_margin + 5)
    pdf.set_font(font_name, "", 9)
    pdf.cell(0, 6, pdf.safe(f"Scope: {scope_label}   |   Generated: {now_str}"), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_y(pdf.t_margin + 29)

    # KPI Summary grid (2 rows x 4 cols)
    sc = analysis.get("status_counts", {})
    kpis = [
        ("Rows Stored", _fmt(analysis.get("rows_stored", 0))),
        ("Active Files", _fmt(analysis.get("files", 0))),
        ("Unique Items", _fmt(len(analysis.get("items", [])))),
        ("Total Value", _fmt(analysis.get("total_value", 0))),
        ("Total Qty / Count", _fmt(analysis.get("total_units", 0))),
        ("Average Value", _fmt(analysis.get("avg_value", 0))),
        ("Median Value", _fmt(analysis.get("median_value", 0))),
        ("Top-3 Share", f"{analysis.get('top3_share_pct', 0)}%"),
    ]
    box_w = (usable_w - 6) / 4
    box_h = 15
    for idx, (label, val) in enumerate(kpis):
        col = idx % 4
        row = idx // 4
        if col == 0 and row > 0:
            pdf.ln(box_h + 3)
        x = pdf.l_margin + col * (box_w + 2)
        y = pdf.get_y()
        pdf.set_fill_color(248, 250, 252)
        pdf.set_draw_color(226, 232, 240)
        pdf.rect(x, y, box_w, box_h, style="FD")
        pdf.set_xy(x + 3, y + 2.5)
        pdf.set_font(font_name, "", 7.5)
        pdf.set_text_color(100, 116, 139)
        pdf.cell(box_w - 6, 4, pdf.safe(label.upper()), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.set_x(x + 3)
        pdf.set_font(font_name, "B", 11)
        pdf.set_text_color(15, 23, 42)
        pdf.cell(box_w - 6, 6, pdf.safe(val))
        pdf.set_xy(pdf.l_margin, y)

    pdf.set_y(pdf.get_y() + box_h + 6)

    # Status & Monthly Plan summary
    items = analysis.get("items", [])
    plan = analysis.get("planning", {})
    profile = analysis.get("profile") or {}
    show_plan = profile.get("show_planner", True)
    pdf.set_font(font_name, "", 9.5)
    pdf.set_text_color(51, 65, 85)
    status_line = (
        f"Performance Breakdown: Top performers = {sc.get('star', 0)}, "
        f"Steady = {sc.get('steady', 0)}, Low/Attention = {sc.get('avoid', 0)}."
    )
    if show_plan:
        status_line += (
            f" Monthly Plan (over {plan.get('months_span', 1)} mo): "
            f"High-demand +{plan.get('high_boost_pct', 25)}% boost, "
            f"Low-sale active cap = {plan.get('low_level_qty', 5)} units/mo, "
            f"Total recommended = {_fmt(plan.get('total_recommended_qty', 0))} units/mo."
        )
    if items:
        leader = items[0]
        status_line += f" Leader: {leader['name']} ({_fmt(leader['value'])}, {leader['share_pct']}% share)."
    pdf.multi_cell(usable_w, 5.5, pdf.safe(status_line))
    pdf.ln(3)

    # Top performers & Avoid summary
    def _section_list(title, rows, empty_msg):
        pdf.set_font(font_name, "B", 11)
        pdf.set_text_color(15, 23, 42)
        pdf.cell(0, 7, pdf.safe(title), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.set_font(font_name, "", 8.8)
        pdf.set_text_color(51, 65, 85)
        if not rows:
            pdf.cell(0, 5.5, pdf.safe(empty_msg), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        else:
            for idx, r in enumerate(rows, start=1):
                if show_plan:
                    line = (
                        f"{idx}. {r['name']} - Value: {_fmt(r['value'])}, "
                        f"Pace: {_fmt(r.get('monthly_qty', r['qty']))}/mo -> "
                        f"Rec: {r.get('recommended_qty', 0)}/mo ({r['share_pct']}%)"
                    )
                else:
                    line = (
                        f"{idx}. {r['name']} - {profile.get('value_label', 'Value')}: {_fmt(r['value'])}, "
                        f"{profile.get('entries_label', 'Entries')}: {r['entries']} ({r['share_pct']}%)"
                    )
                pdf.cell(0, 5.5, pdf.safe(line), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.ln(3)

    _section_list("Top Performers (Top 5)", items[:5], "No items recorded yet.")
    avoid_items = [p for p in items if p.get("status") == "avoid"]
    low_heading = "Low Performers (Lean Monthly Level)" if show_plan else "Low / Needs Attention"
    _section_list(low_heading, avoid_items[:15], "None - no low-performing items.")

    # Full Items Table
    pdf.set_font(font_name, "B", 11)
    pdf.set_text_color(15, 23, 42)
    table_heading = (
        f"All Items Ranking & Monthly Targets ({len(items)} total)"
        if show_plan
        else f"All {profile.get('item_label', 'Item')} Ranking ({len(items)} total)"
    )
    pdf.cell(0, 7, pdf.safe(table_heading), new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    if show_plan:
        col_widths = [9, 50, 16, 19, 20, 24, 18, 16, 18]  # sums to 190mm (A4 usable width)
        headers = ["#", "Product", "Entries", "Qty", "Rec/Mo", "Value", "Avg", "Share", "Status"]
        aligns = ["C", "L", "R", "R", "R", "R", "R", "R", "C"]
    else:
        col_widths = [9, 58, 22, 20, 27, 20, 16, 18]  # sums to 190mm
        headers = ["#", profile.get("item_label", "Item")[:14], profile.get("entries_label", "Entries")[:11], "Qty", profile.get("value_label", "Value")[:12], "Avg", "Share", "Tier"]
        aligns = ["C", "L", "R", "R", "R", "R", "R", "C"]

    def _draw_table_header():
        pdf.set_fill_color(15, 23, 42)
        pdf.set_text_color(255, 255, 255)
        pdf.set_font(font_name, "B", 8.2)
        for w, h, al in zip(col_widths, headers, aligns):
            pdf.cell(w, 7, pdf.safe(h), border=0, align=al, fill=True)
        pdf.ln()

    if items:
        _draw_table_header()
        status_labels = {"star": "Top", "steady": "Steady", "avoid": "Low"}
        for idx, p in enumerate(items, start=1):
            if pdf.get_y() > pdf.h - 22:
                pdf.add_page()
                _draw_table_header()
            fill = idx % 2 == 0
            pdf.set_fill_color(248, 250, 252) if fill else pdf.set_fill_color(255, 255, 255)
            pdf.set_font(font_name, "", 8.0)
            if show_plan:
                row_vals = [
                    str(idx),
                    str(p["name"])[:27],
                    str(p["entries"]),
                    _fmt(p["qty"]),
                    str(p.get("recommended_qty", 0)),
                    _fmt(p["value"]),
                    _fmt(p["avg_value"]),
                    f"{p['share_pct']}%",
                    status_labels.get(p["status"], p["status"]),
                ]
            else:
                row_vals = [
                    str(idx),
                    str(p["name"])[:32],
                    str(p["entries"]),
                    _fmt(p["qty"]),
                    _fmt(p["value"]),
                    _fmt(p["avg_value"]),
                    f"{p['share_pct']}%",
                    status_labels.get(p["status"], p["status"]),
                ]
            status_col_idx = len(row_vals) - 1
            for c_idx, (w, val, al) in enumerate(zip(col_widths, row_vals, aligns)):
                if c_idx == status_col_idx:
                    if p["status"] == "star":
                        pdf.set_text_color(16, 185, 129)
                    elif p["status"] == "avoid":
                        pdf.set_text_color(220, 38, 38)
                    else:
                        pdf.set_text_color(100, 116, 139)
                elif show_plan and c_idx == 4:
                    pdf.set_text_color(79, 70, 229)
                else:
                    pdf.set_text_color(30, 41, 59)
                pdf.cell(w, 6.5, pdf.safe(val), border="B", align=al, fill=fill)
            pdf.ln()

        # Analysis & Suggestions section
        pdf.ln(5)
        pdf.set_font(font_name, "B", 11)
        pdf.set_text_color(15, 23, 42)
        sugg_heading = "Product Analysis & Monthly Suggestions" if show_plan else "Analysis & Insights"
        pdf.cell(0, 7, pdf.safe(sugg_heading), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        for idx, p in enumerate(items[:40], start=1):
            if pdf.get_y() > pdf.h - 22:
                pdf.add_page()
            pdf.set_font(font_name, "B", 8.8)
            pdf.set_text_color(15, 23, 42)
            head_line = (
                f"{idx}. {p['name']} [{p.get('tier_label', p['status'])}] - Rec: {p.get('recommended_qty', 0)} units/mo"
                if show_plan
                else f"{idx}. {p['name']} [{p.get('tier_label', p['status'])}]"
            )
            pdf.cell(0, 5.5, pdf.safe(head_line), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.set_font(font_name, "", 8.4)
            pdf.set_text_color(71, 85, 105)
            pdf.multi_cell(usable_w, 4.8, pdf.safe(p.get("suggestion", "")))
            pdf.ln(1)
    else:
        pdf.set_font(font_name, "", 9)
        pdf.set_text_color(100, 116, 139)
        pdf.cell(0, 6, "No items available.", new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    # Trend summary if dates present
    trend_rows = analysis.get("monthly") if len(analysis.get("daily", [])) > 31 else analysis.get("daily", [])
    if trend_rows:
        pdf.ln(5)
        label = "Monthly Trend" if len(analysis.get("daily", [])) > 31 else "Daily Trend"
        pdf.set_font(font_name, "B", 11)
        pdf.set_text_color(15, 23, 42)
        pdf.cell(0, 7, pdf.safe(label), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.set_font(font_name, "B", 8.5)
        pdf.set_fill_color(79, 70, 229)
        pdf.set_text_color(255, 255, 255)
        pdf.cell(60, 6.5, "Period", fill=True)
        pdf.cell(65, 6.5, "Value", align="R", fill=True)
        pdf.cell(65, 6.5, "Rows", align="R", fill=True)
        pdf.ln()
        pdf.set_font(font_name, "", 8.5)
        for tr in trend_rows[:40]:
            if pdf.get_y() > pdf.h - 20:
                pdf.add_page()
            pdf.set_text_color(30, 41, 59)
            period = tr.get("month") or tr.get("date") or ""
            pdf.cell(60, 6, pdf.safe(period), border="B")
            pdf.cell(65, 6, pdf.safe(_fmt(tr.get("value", 0))), border="B", align="R")
            pdf.cell(65, 6, pdf.safe(str(tr.get("count", 0))), border="B", align="R")
            pdf.ln()

    out = pdf.output()
    return bytes(out)


def _shade_cell(cell, hex_color):
    shading = OxmlElement("w:shd")
    shading.set(qn("w:fill"), hex_color)
    cell._tc.get_or_add_tcPr().append(shading)


def build_docx_report(analysis, scope_label="All stored datasets"):
    """Build a formatted Word (.docx) analytics report and return bytes."""
    doc = Document()
    for section in doc.sections:
        section.top_margin = Inches(0.65)
        section.bottom_margin = Inches(0.65)
        section.left_margin = Inches(0.7)
        section.right_margin = Inches(0.7)

    normal_style = doc.styles["Normal"]
    normal_style.font.name = "Calibri"
    normal_style.font.size = Pt(10.5)

    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    title = doc.add_heading("Data Analyzer — Analytics Report", level=0)
    for run in title.runs:
        run.font.color.rgb = RGBColor(79, 70, 229)

    meta = doc.add_paragraph(f"Scope: {scope_label}   |   Generated: {now_str}")
    meta.runs[0].font.color.rgb = RGBColor(100, 116, 139)
    meta.runs[0].font.size = Pt(9.5)

    # KPI Summary Table
    doc.add_heading("Key Metrics Summary", level=1)
    sc = analysis.get("status_counts", {})
    kpi_pairs = [
        ("Rows Stored", _fmt(analysis.get("rows_stored", 0)), "Active Files", _fmt(analysis.get("files", 0))),
        ("Unique Items", _fmt(len(analysis.get("items", []))), "Total Value", _fmt(analysis.get("total_value", 0))),
        ("Total Qty / Count", _fmt(analysis.get("total_units", 0)), "Average Value", _fmt(analysis.get("avg_value", 0))),
        ("Median Value", _fmt(analysis.get("median_value", 0)), "Top-3 Share", f"{analysis.get('top3_share_pct', 0)}%"),
        ("Min / Max Item Value", f"{_fmt(analysis.get('min_value', 0))} – {_fmt(analysis.get('max_value', 0))}",
         "Status Counts", f"Top: {sc.get('star', 0)} · Steady: {sc.get('steady', 0)} · Avoid: {sc.get('avoid', 0)}"),
    ]
    kt = doc.add_table(rows=len(kpi_pairs), cols=4)
    kt.alignment = WD_TABLE_ALIGNMENT.CENTER
    kt.style = "Table Grid"
    for r_idx, (l1, v1, l2, v2) in enumerate(kpi_pairs):
        row = kt.rows[r_idx].cells
        row[0].text = l1
        row[1].text = v1
        row[2].text = l2
        row[3].text = v2
        _shade_cell(row[0], "EEF2FF")
        _shade_cell(row[2], "EEF2FF")
        for c_i in (0, 2):
            for p in row[c_i].paragraphs:
                for run in p.runs:
                    run.bold = True

    items = analysis.get("items", [])
    plan = analysis.get("planning", {})
    profile = analysis.get("profile") or {}
    show_plan = profile.get("show_planner", True)
    if items:
        leader = items[0]
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(8)
        r = p.add_run("Key Insight & Monthly Plan: " if show_plan else "Key Insight: ")
        r.bold = True
        summary_txt = f"{leader['name']} leads with {_fmt(leader['value'])} ({leader['share_pct']}% share)."
        if show_plan:
            summary_txt += (
                f" Monthly stocking plan ({plan.get('months_span', 1)} mo basis): +{plan.get('high_boost_pct', 25)}% boost for high-demand items, "
                f"lean {plan.get('low_level_qty', 5)} units/mo target for active low-sale items, "
                f"totaling {_fmt(plan.get('total_recommended_qty', 0))} units/mo."
            )
        p.add_run(summary_txt)

    # Top performers & Avoid
    doc.add_heading("Top Performers (Top 5)", level=1)
    if items:
        for idx, item in enumerate(items[:5], start=1):
            if show_plan:
                txt = (
                    f"{idx}. {item['name']} — Value: {_fmt(item['value'])}, Pace: {_fmt(item.get('monthly_qty', item['qty']))}/mo → "
                    f"Recommended: {item.get('recommended_qty', 0)}/mo ({item['share_pct']}% share)"
                )
            else:
                txt = f"{idx}. {item['name']} — {profile.get('value_label', 'Value')}: {_fmt(item['value'])} ({item['share_pct']}% share)"
            doc.add_paragraph(txt, style="List Bullet")
    else:
        doc.add_paragraph("No items stored yet.")

    doc.add_heading("Low Performers (Lean Monthly Level)" if show_plan else "Low / Needs Attention", level=1)
    avoid_items = [p for p in items if p.get("status") == "avoid"]
    if avoid_items:
        for idx, item in enumerate(avoid_items[:20], start=1):
            if show_plan:
                txt = (
                    f"{idx}. {item['name']} — Value: {_fmt(item['value'])}, Pace: {_fmt(item.get('monthly_qty', item['qty']))}/mo → "
                    f"Keep at {item.get('recommended_qty', 0)}/mo ({item['share_pct']}% share)"
                )
            else:
                txt = f"{idx}. {item['name']} — {profile.get('value_label', 'Value')}: {_fmt(item['value'])} ({item['share_pct']}% share)"
            doc.add_paragraph(txt, style="List Bullet")
    else:
        doc.add_paragraph("Nothing to avoid — no low-performing items detected.")

    # Full Items Table
    doc.add_heading(
        f"All Items Ranking & Monthly Targets ({len(items)})" if show_plan else f"All {profile.get('item_label', 'Item')} Ranking ({len(items)})",
        level=1,
    )
    if items:
        headers = (
            ["#", "Product", "Entries", "Qty", "Rec/Mo", "Value", "Share %", "Status", "Suggestion"]
            if show_plan
            else ["#", profile.get("item_label", "Item"), profile.get("entries_label", "Entries"), "Qty", profile.get("value_label", "Value"), "Share %", "Tier", "Insight"]
        )
        tbl = doc.add_table(rows=1, cols=len(headers))
        tbl.style = "Table Grid"
        hdr_cells = tbl.rows[0].cells
        for i, h in enumerate(headers):
            hdr_cells[i].text = h
            _shade_cell(hdr_cells[i], "1E293B")
            for p in hdr_cells[i].paragraphs:
                for run in p.runs:
                    run.bold = True
                    run.font.color.rgb = RGBColor(255, 255, 255)
                    run.font.size = Pt(8.5)

        status_labels = {"star": "Top", "steady": "Steady", "avoid": "Low"}
        for idx, item in enumerate(items, start=1):
            cells = tbl.add_row().cells
            if show_plan:
                vals = [
                    str(idx),
                    str(item["name"]),
                    str(item["entries"]),
                    _fmt(item["qty"]),
                    str(item.get("recommended_qty", 0)),
                    _fmt(item["value"]),
                    f"{item['share_pct']}%",
                    status_labels.get(item["status"], item["status"]),
                    item.get("suggestion", ""),
                ]
            else:
                vals = [
                    str(idx),
                    str(item["name"]),
                    str(item["entries"]),
                    _fmt(item["qty"]),
                    _fmt(item["value"]),
                    f"{item['share_pct']}%",
                    item.get("tier_label", status_labels.get(item["status"], item["status"])),
                    item.get("suggestion", ""),
                ]
            for i, val in enumerate(vals):
                cells[i].text = val
                if idx % 2 == 0:
                    _shade_cell(cells[i], "F8FAFC")
                for p in cells[i].paragraphs:
                    for run in p.runs:
                        run.font.size = Pt(8.5)
    else:
        doc.add_paragraph("No items to display.")

    # Trend Table if dates exist
    trend_rows = analysis.get("monthly") if len(analysis.get("daily", [])) > 31 else analysis.get("daily", [])
    if trend_rows:
        label = "Monthly Trend" if len(analysis.get("daily", [])) > 31 else "Daily Trend"
        doc.add_heading(label, level=1)
        tt = doc.add_table(rows=1, cols=3)
        tt.style = "Table Grid"
        for i, h in enumerate(["Period", "Value", "Rows"]):
            tt.rows[0].cells[i].text = h
            _shade_cell(tt.rows[0].cells[i], "4F46E5")
            for p in tt.rows[0].cells[i].paragraphs:
                for run in p.runs:
                    run.bold = True
                    run.font.color.rgb = RGBColor(255, 255, 255)
        for tr in trend_rows[:60]:
            rc = tt.add_row().cells
            rc[0].text = str(tr.get("month") or tr.get("date") or "")
            rc[1].text = _fmt(tr.get("value", 0))
            rc[2].text = str(tr.get("count", 0))

    # Top Groups if present
    groups = analysis.get("groups", [])
    if groups:
        doc.add_heading("Top Groups / IDs", level=1)
        gt = doc.add_table(rows=1, cols=3)
        gt.style = "Table Grid"
        for i, h in enumerate(["Group / ID", "Value", "Rows"]):
            gt.rows[0].cells[i].text = h
            _shade_cell(gt.rows[0].cells[i], "EC4899")
            for p in gt.rows[0].cells[i].paragraphs:
                for run in p.runs:
                    run.bold = True
                    run.font.color.rgb = RGBColor(255, 255, 255)
        for g in groups:
            rc = gt.add_row().cells
            rc[0].text = str(g["name"])
            rc[1].text = _fmt(g["value"])
            rc[2].text = str(g["rows"])

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
