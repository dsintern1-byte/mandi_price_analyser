"""ReportLab rendering for the weekly MandiLens market-intelligence report."""
from __future__ import annotations

from io import BytesIO
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


def _fmt(value, suffix=""):
    return "Insufficient Data" if value is None else f"{float(value):,.2f}{suffix}"


def _safe(value):
    return escape(str(value if value is not None else "—"))


def _page_footer(canvas, doc):
    canvas.saveState()
    width, _ = landscape(A4)
    canvas.setStrokeColor(colors.HexColor("#dce5df"))
    canvas.line(14 * mm, 10 * mm, width - 14 * mm, 10 * mm)
    canvas.setFont("MandiSans" if "MandiSans" in pdfmetrics.getRegisteredFontNames() else "Helvetica", 8)
    canvas.setFillColor(colors.HexColor("#65736a"))
    canvas.drawString(14 * mm, 6 * mm, "MandiLens · Rajasthan agricultural market intelligence")
    canvas.drawRightString(width - 14 * mm, 6 * mm, f"Page {doc.page}")
    canvas.restoreState()


def _register_fonts():
    regular = Path(__file__).resolve().parents[1] / "assets" / "DejaVuSans.ttf"
    bold = Path(__file__).resolve().parents[1] / "assets" / "DejaVuSans-Bold.ttf"
    if regular.exists() and bold.exists():
        if "MandiSans" not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont("MandiSans", str(regular)))
            pdfmetrics.registerFont(TTFont("MandiSans-Bold", str(bold)))
        return "MandiSans", "MandiSans-Bold"
    return "Helvetica", "Helvetica-Bold"


def build_weekly_pdf(summary: dict, filters=None) -> bytes:
    regular_font, bold_font = _register_fonts()
    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4),
        rightMargin=14*mm, leftMargin=14*mm, topMargin=13*mm, bottomMargin=16*mm,
        title="MandiLens Weekly Market Report", author="MandiLens")
    base = getSampleStyleSheet()
    styles = {
        "title": ParagraphStyle("ReportTitle", parent=base["Title"], fontName=bold_font,
            fontSize=21, leading=25, textColor=colors.HexColor("#155b3c"), alignment=TA_LEFT, spaceAfter=4),
        "subtitle": ParagraphStyle("Subtitle", parent=base["Normal"], fontSize=9, leading=13,
            textColor=colors.HexColor("#53645a"), spaceAfter=3),
        "section": ParagraphStyle("Section", parent=base["Heading2"], fontName=bold_font, fontSize=12, leading=15, textColor=colors.HexColor("#176b46"), spaceBefore=10, spaceAfter=5),
        "body": ParagraphStyle("BodySmall", parent=base["BodyText"], fontName=regular_font, fontSize=8.5, leading=12, spaceAfter=3),
        "note": ParagraphStyle("NoteSmall", parent=base["BodyText"], fontName=regular_font, fontSize=7.5, leading=10,
            textColor=colors.HexColor("#58645d"), spaceAfter=3),
        "cell": ParagraphStyle("Cell", parent=base["BodyText"], fontName=regular_font, fontSize=7.5, leading=9, alignment=TA_LEFT),
        "header": ParagraphStyle("Header", parent=base["BodyText"], fontName=bold_font,
            fontSize=7.5, leading=9, textColor=colors.white),
    }
    story = [Paragraph("Weekly Market Report", styles["title"]),
        Paragraph("MandiLens | Rajasthan mandi price intelligence", styles["subtitle"]),
        Paragraph(f"Report generated: {_safe(datetime.now(ZoneInfo('Asia/Kolkata')).strftime('%d %b %Y, %I:%M %p IST'))}", styles["subtitle"]),
        Paragraph(f"Current period: {_safe(summary.get('period_start'))} to {_safe(summary.get('period_end'))} &nbsp; | &nbsp; "
                  f"Previous period: {_safe(summary.get('previous_start'))} to {_safe(summary.get('previous_end'))}", styles["subtitle"]),
        Spacer(1, 5)]

    coverage = summary.get("coverage") or {}
    scope = []
    if filters:
        scope = [f for f in (getattr(filters, "commodity", None), getattr(filters, "district", None), getattr(filters, "market", None)) if f]
    previous_coverage = summary.get("previous_coverage") or {}
    story += [Paragraph("Data source and coverage", styles["section"]),
        Paragraph("Source basis: stored mandi modal-price observations collected by MandiLens from its configured Agmarknet/data.gov.in and legacy mirror integrations. Source attribution is shown where available; older records may be untracked.", styles["body"]),
        Paragraph(f"Current-period coverage: {coverage.get('records', 0):,} records · {coverage.get('districts', 0):,} districts · "
                  f"{coverage.get('markets', 0):,} mandis · {coverage.get('commodities', 0):,} commodities.", styles["body"]),
        Paragraph(f"Previous-period coverage: {previous_coverage.get('records', 0):,} records · {previous_coverage.get('districts', 0):,} districts · "
                  f"{previous_coverage.get('markets', 0):,} mandis · {previous_coverage.get('commodities', 0):,} commodities.", styles["body"])]
    if scope:
        story.append(Paragraph("Applied scope: " + _safe(" · ".join(scope)), styles["note"]))
    source_rows = coverage.get("sources") or []
    if source_rows:
        story.append(Paragraph("Source attribution: " + _safe("; ".join(f"{r['source']}: {r['records']}" for r in source_rows)), styles["note"]))

    story.append(Paragraph("Weekly market overview", styles["section"]))
    comparable = [r for r in summary.get("rows", []) if r.get("comparison_available")]
    story.append(Paragraph(f"{len(comparable)} of {len(summary.get('rows', []))} supported commodities have comparable modal-price averages. "
        f"{len(summary.get('rising_commodities', []))} rising, {len(summary.get('falling_commodities', []))} falling, "
        f"{len(summary.get('stable_commodities', []))} unchanged. A comparison is not presented where either period lacks a usable average.", styles["body"]))

    story.append(Paragraph("Commodity-wise weekly comparison", styles["section"]))
    headers = ["Commodity", "Previous Week Avg (₹/Qtl)", "Current Week Avg (₹/Qtl)", "Change (₹/Qtl)", "Change (%)", "Trend"]
    table_data = [[Paragraph(h, styles["header"]) for h in headers]]
    for r in summary.get("rows", []):
        direction = {"increased": "Rising", "decreased": "Falling", "unchanged": "Stable",
                     "insufficient_comparison_data": "Insufficient Data"}.get(r.get("direction"), "Insufficient Data")
        values = [r.get("commodity", "—"), _fmt(r.get("previous_average")), _fmt(r.get("weekly_average")),
                  _fmt(r.get("change_rupees")), _fmt(r.get("change_pct"), "%"), direction]
        table_data.append([Paragraph(_safe(v), styles["cell"]) for v in values])
    widths = [38*mm, 48*mm, 48*mm, 43*mm, 34*mm, 34*mm]
    table = Table(table_data, colWidths=widths, repeatRows=1, hAlign="LEFT")
    table.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#176b46")),
        ("GRID", (0,0), (-1,-1), .35, colors.HexColor("#d5dfd9")),
        ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#f3f7f4")]),
        ("VALIGN", (0,0), (-1,-1), "MIDDLE"),
        ("LEFTPADDING", (0,0), (-1,-1), 6), ("RIGHTPADDING", (0,0), (-1,-1), 6),
        ("TOPPADDING", (0,0), (-1,-1), 6), ("BOTTOMPADDING", (0,0), (-1,-1), 6),
    ]))
    story.append(table)

    story.append(Paragraph("Weekly market intelligence", styles["section"]))
    for title, key, field in (("Biggest price increase", "largest_increase", "change_rupees"),
                              ("Biggest price decrease", "largest_decrease", "change_rupees"),
                              ("Biggest percentage increase", "most_increased_pct", "change_pct"),
                              ("Biggest percentage decrease", "most_decreased_pct", "change_pct")):
        item = summary.get(key)
        if item:
            unit = "%" if field == "change_pct" else " ₹/quintal"
            story.append(Paragraph(f"<b>{title}:</b> {_safe(item.get('commodity'))} — {_fmt(item.get(field))}{unit}.", styles["body"]))
        else:
            story.append(Paragraph(f"<b>{title}:</b> Insufficient comparison data.", styles["body"]))
    for title, names in (("Rising", summary.get("rising_commodities", [])),
                         ("Falling", summary.get("falling_commodities", [])),
                         ("Stable", [r["commodity"] for r in summary.get("stable_commodities", [])])):
        story.append(Paragraph(f"<b>{title} commodities:</b> {_safe(', '.join(names) if names else 'None identified from available comparisons')}.", styles["body"]))

    top_districts = coverage.get("top_districts") or []
    top_markets = coverage.get("top_markets") or []
    story.append(KeepTogether([
        Paragraph("Markets and districts contributing observations", styles["section"]),
        Paragraph("Districts: " + _safe("; ".join(f"{r['district']} ({r['records']} records)" for r in top_districts) or "No district observations"), styles["body"]),
        Paragraph("Mandis: " + _safe("; ".join(f"{r['market']} — {r['district']} ({r['records']} records)" for r in top_markets) or "No mandi observations"), styles["body"]),
    ]))

    story.append(Paragraph("Possible factors influencing price movements", styles["section"]))
    story.append(Paragraph("Market arrivals and supply, buyer demand, harvest timing and seasonality, weather, minimum support price (MSP) and procurement activity, and transportation or logistics may influence mandi prices. These are possible factors for further investigation only. The stored price observations do not independently establish that any one factor caused a reported movement.", styles["body"]))
    story.append(Paragraph("Data limitations and missing-data notes", styles["section"]))
    story.append(Paragraph("The configured legacy mirror documents date-specific queries for a rolling 30-day window. The current data.gov.in resource is a current-daily feed and does not provide a verified date-range backfill interface in this integration. Historical coverage beyond the mirror's retention window therefore depends on records already stored by MandiLens or another verified historical source. Empty dates and missing modal prices are not imputed. Different reporting coverage between weeks can affect the averages. 'Insufficient Data' means the required period average is unavailable; percentage change is also unavailable when the previous average is zero.", styles["note"]))
    story.append(Paragraph(_safe(summary.get("note") or "Weekly movements are calculated from stored modal-price observations."), styles["note"]))

    doc.build(story, onFirstPage=_page_footer, onLaterPages=_page_footer)
    return buffer.getvalue()
