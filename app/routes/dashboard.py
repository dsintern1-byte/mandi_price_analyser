import csv
import io
from datetime import date, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..scheduler import next_run_time
from ..services import queries
from ..services.queries import Filters
from ..services.source_status import source_status
from ..sources.registry import build_sources
from ..services.validation import ALLOWED_COMMODITIES
from ..commodities import normalize_commodity

router = APIRouter(prefix="/api", tags=["dashboard"])


def get_filters(
    commodity: str | None = Query(None, description="Wheat, Mustard, Bajra, Soybean or Gram"),
    district: str | None = Query(None),
    market: str | None = Query(None),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
) -> Filters:
    if commodity:
        norm = normalize_commodity(commodity)
        if not norm:
            raise HTTPException(422, f"commodity must be one of {sorted(ALLOWED_COMMODITIES.values())}")
        commodity = norm
    if date_from and date_to and date_from > date_to:
        raise HTTPException(422, "date_from must be on or before date_to")
    return Filters(commodity, (district or "").strip() or None, (market or "").strip() or None,
                   date_from, date_to)


def require_commodity(f: Filters = Depends(get_filters)) -> Filters:
    if not f.commodity:
        raise HTTPException(422, f"commodity is required (one of {sorted(ALLOWED_COMMODITIES.values())}); "
                                 "prices of different commodities must not be mixed")
    return f


@router.get("/filters")
def filters(f: Filters = Depends(get_filters), db: Session = Depends(get_db)):
    """Dropdown options. Pass commodity/district to narrow districts and markets."""
    return queries.filter_options(db, f)


@router.get("/kpis")
def kpis(f: Filters = Depends(get_filters), db: Session = Depends(get_db)):
    commodities = [f.commodity] if f.commodity else list(queries.COMMODITIES)
    return {
        "commodities": {c: queries.kpis_for_commodity(db, f, c) for c in commodities},
        "freshness": queries.freshness(db, settings.refresh_interval_hours, next_run_time()),
        "note": "Percentage changes compare only markets that reported on both dates.",
    }


@router.get("/trends")
def trends(
    group_by: Literal["none", "market", "district"] = "none",
    top: int = Query(5, ge=1, le=10),
    f: Filters = Depends(require_commodity),
    db: Session = Depends(get_db),
):
    return {"commodity": f.commodity, "group_by": group_by,
            "series": queries.trends(db, f, group_by, top)}


@router.get("/markets/compare")
def compare(
    level: Literal["market", "district"] = "market",
    on: date | None = Query(None, alias="date", description="Defaults to the latest date available"),
    limit: int = Query(30, ge=1, le=200),
    f: Filters = Depends(require_commodity),
    db: Session = Depends(get_db),
):
    return {"commodity": f.commodity, **queries.compare_markets(db, f, level, on, limit)}


@router.get("/prices")
def prices(
    sort_by: Literal["date", "district", "market", "commodity", "min_price", "max_price", "modal_price"] = "date",
    order: Literal["asc", "desc"] = "desc",
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    f: Filters = Depends(get_filters),
    db: Session = Depends(get_db),
):
    return queries.list_prices(db, f, sort_by, order, page, page_size)


@router.get("/export/csv")
def export_csv(f: Filters = Depends(get_filters), db: Session = Depends(get_db)):
    rows = queries.export_rows(db, f)
    buf = io.StringIO()
    buf.write("\ufeff")  # BOM so Excel shows Hindi/UTF-8 names correctly
    writer = csv.DictWriter(buf, fieldnames=queries.EXPORT_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    name = f"mandi_prices_{(f.commodity or 'all').lower()}_{datetime.now():%Y%m%d_%H%M}.csv"
    return Response(
        content=buf.getvalue(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


# ------------------------------------------------------- multi-commodity analytics
@router.get("/commodities")
def commodities(f: Filters = Depends(get_filters), db: Session = Depends(get_db)):
    """All five supported commodities with data availability (so the UI can grey out empty ones)."""
    return {"commodities": queries.commodity_availability(db, f)}


@router.get("/compare/commodities")
def compare_commodities(
    on: date | None = Query(None, alias="date", description="Exact date; default = each commodity's latest"),
    f: Filters = Depends(get_filters), db: Session = Depends(get_db),
):
    """Side-by-side latest prices, change and MSP position of every commodity.
    The `commodity` filter is ignored here on purpose; district/market/date filters apply."""
    return queries.commodity_comparison(db, f, on)


@router.get("/compare/trends")
def compare_trends(f: Filters = Depends(get_filters), db: Session = Depends(get_db)):
    """Historical daily average modal price per commodity (with base-100 index and MSP)."""
    return queries.commodity_trends(db, f)


@router.get("/districts/analysis")
def districts_analysis(
    on: date | None = Query(None, alias="date"),
    limit: int = Query(60, ge=1, le=200),
    f: Filters = Depends(require_commodity), db: Session = Depends(get_db),
):
    return queries.district_analysis(db, f, on, limit)


@router.get("/districts/matrix")
def districts_matrix(f: Filters = Depends(get_filters), db: Session = Depends(get_db)):
    return queries.district_matrix(db, f)


@router.get("/msp")
def msp(on: date | None = Query(None, alias="date"),
        f: Filters = Depends(get_filters), db: Session = Depends(get_db)):
    """Latest price vs MSP for every commodity, plus the MSP rate table."""
    return queries.msp_overview(db, f, on)


@router.get("/msp/breakdown")
def msp_breakdown(
    level: Literal["market", "district"] = "market",
    on: date | None = Query(None, alias="date"),
    limit: int = Query(100, ge=1, le=500),
    f: Filters = Depends(require_commodity), db: Session = Depends(get_db),
):
    return queries.msp_breakdown(db, f, level, on, limit)


@router.get("/export/report")
def export_report(
    kind: Literal["commodity_summary", "district_analysis", "msp", "history"] = "commodity_summary",
    on: date | None = Query(None, alias="date"),
    f: Filters = Depends(get_filters), db: Session = Depends(get_db),
):
    """CSV reports: commodity summary, district analysis, MSP comparison, price history."""
    columns, rows = queries.report_rows(db, f, kind, on)
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.DictWriter(buf, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: ("" if v is None else v) for k, v in row.items()})
    name = f"mandi_report_{kind}_{(f.commodity or 'all').lower()}_{datetime.now():%Y%m%d_%H%M}.csv"
    return Response(
        content=buf.getvalue(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.get("/sources")
def sources_status(db: Session = Depends(get_db)):
    """Per-source availability, last successful fetch, failed requests and freshness."""
    return source_status(db, build_sources(), settings.refresh_interval_hours)


@router.get("/freshness")
def freshness(db: Session = Depends(get_db)):
    return queries.freshness(db, settings.refresh_interval_hours, next_run_time())


@router.get("/weekly/summary")
def weekly_summary(f: Filters = Depends(get_filters), db: Session = Depends(get_db)):
    """Seven-day and previous-seven-day market summary for all supported crops."""
    return queries.weekly_market_report(db, f)


@router.get("/weekly/report.pdf")
def weekly_report_pdf(f: Filters = Depends(get_filters), db: Session = Depends(get_db)):
    """Download a movement-focused weekly market report PDF."""
    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    except ImportError as exc:
        raise HTTPException(503, "PDF support is unavailable. Install reportlab from requirements.txt.") from exc

    summary = queries.weekly_market_report(db, f)
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4), rightMargin=14*mm, leftMargin=14*mm, topMargin=14*mm, bottomMargin=14*mm)
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="SmallNote", parent=styles["Normal"], fontSize=8, leading=11, textColor=colors.HexColor("#555555")))
    styles.add(ParagraphStyle(name="SectionHead", parent=styles["Heading2"], textColor=colors.HexColor("#176b46"), spaceBefore=10, spaceAfter=5))
    story = [Paragraph("MandiLens | Weekly Market Movement Report", styles["Title"]),
             Paragraph(f'Reporting period: {summary.get("period_start") or "No data"} to {summary.get("period_end") or "—"}', styles["Normal"]),
             Paragraph(f'Comparison period: {summary.get("previous_start") or "—"} to {summary.get("previous_end") or "—"}', styles["Normal"]), Spacer(1, 8)]
    rows = [["Commodity", "Current avg (₹/qtl)", "Previous avg (₹/qtl)", "Change (₹)", "Change (%)", "Direction", "Markets", "Records"]]
    for r in summary.get("rows", []):
        change = r.get("change_rupees")
        direction = {
            "insufficient_comparison_data": "No comparison",
            "increased": "Rising",
            "decreased": "Falling",
            "unchanged": "Unchanged",
        }.get(r.get("direction"), "—")
        rows.append([Paragraph(str(r["commodity"]), styles["Normal"]),
                     Paragraph(f'{r["weekly_average"]:,.2f}' if r.get("weekly_average") is not None else "—", styles["Normal"]),
                     Paragraph(f'{r["previous_average"]:,.2f}' if r.get("previous_average") is not None else "—", styles["Normal"]),
                     Paragraph(f'{change:+,.2f}' if change is not None else "—", styles["Normal"]),
                     Paragraph(f'{r["change_pct"]:+.2f}%' if r.get("change_pct") is not None else "—", styles["Normal"]),
                     Paragraph(direction, styles["Normal"]),
                     Paragraph(str(r.get("markets", 0)), styles["Normal"]),
                     Paragraph(str(r.get("records", 0)), styles["Normal"])])
    table = Table(rows, repeatRows=1, colWidths=[26*mm, 34*mm, 34*mm, 22*mm, 20*mm, 27*mm, 16*mm, 16*mm])
    table.setStyle(TableStyle([("BACKGROUND", (0,0),(-1,0),colors.HexColor("#176b46")), ("TEXTCOLOR",(0,0),(-1,0),colors.white),
        ("FONTNAME",(0,0),(-1,0),"Helvetica-Bold"), ("GRID",(0,0),(-1,-1),0.4,colors.HexColor("#d4ded8")),
        ("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#f4f8f5")]), ("VALIGN",(0,0),(-1,-1),"MIDDLE"), ("PADDING",(0,0),(-1,-1),5)]))
    story.extend([table, Spacer(1, 10), Paragraph("Weekly highlights", styles["SectionHead"] )])
    points = summary.get("summary_points") or []
    if points:
        for point in points:
            story.append(Paragraph("• " + point.get("text", ""), styles["Normal"]))
    else:
        story.append(Paragraph("No movement highlights could be calculated from the available records.", styles["Normal"]))
    missing_comparisons = [r for r in summary.get("rows", []) if not r.get("comparison_available")]
    if missing_comparisons:
        missing_names = ", ".join(r["commodity"] for r in missing_comparisons)
        story.append(Paragraph("Comparison data is unavailable for: " + missing_names + ". The database needs modal-price records in the comparison-period date range before weekly movement can be calculated.", styles["SmallNote"]))
    story.extend([Spacer(1, 6), Paragraph("Market interpretation", styles["SectionHead"]),
        Paragraph("Price increases or decreases may be influenced by arrivals and local supply, buyer demand, seasonality, weather, transport or trading conditions. These are possible factors to investigate, not causes confirmed by the price data in this report.", styles["SmallNote"]),
        Spacer(1, 5), Paragraph(summary.get("note", "Movement calculations are based on stored records."), styles["SmallNote"]),
        Paragraph("Source basis: MandiLens stored mandi modal-price records. Coverage and reporting dates may vary by market; missing comparison periods are shown as unavailable rather than estimated.", styles["SmallNote"] )])
    doc.build(story)
    name = f'mandilens_weekly_movement_report_{summary.get("period_end") or "no-data"}.pdf'
    return Response(content=buf.getvalue(), media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{name}"'})
