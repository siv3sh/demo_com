"""This file will generate the report"""
import os
from datetime import datetime
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Image, Table, TableStyle
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from services.insights_service import generate_insights
from services.report_services import (
    get_total_tickets_status, get_ticket_trend, get_issue_distribution,
    get_tickets_by_customer, get_kpi_summary, get_ticket_trend_monthly
)

REPORT_FOLDER = "reports"
os.makedirs(REPORT_FOLDER, exist_ok=True)


def add_page_number(canvas, doc):
    canvas.drawRightString(90 * mm, 5 * mm, str(canvas.getPageNumber()))


def generate_trend_chart(days, period):
    if period in ["6months", "yearly"]:
        months = 6 if period == "6months" else 12
        data = get_ticket_trend_monthly(months)
        dates = [datetime.strptime(d["month"], "%Y-%m").strftime("%b %Y") for d in data]
        values = [d["tickets"] for d in data]
        title = f"Ticket Trend ({months} Months)"
    else:
        data = get_ticket_trend(days)
        dates = [datetime.strptime(d["date"], "%Y-%m-%d").strftime("%d %b") for d in data]
        values = [d["tickets"] for d in data]
        title = f"Ticket Trend ({days} Days)"

    file_path = f"{REPORT_FOLDER}/trend_chart_{period}.png"
    plt.figure(figsize=(8, 4))
    plt.plot(dates, values, marker='o', linewidth=2)
    plt.xticks(rotation=45)
    plt.title(title)
    plt.grid(True, linestyle="--", alpha=0.5)
    plt.tight_layout()
    plt.savefig(file_path)
    plt.close()
    return file_path


def generate_issue_chart(period):
    days_map = {"weekly": 7, "monthly": 30, "6months": 180, "yearly": 365}
    days = days_map.get(period)
    data = sorted(get_issue_distribution(days), key=lambda x: x["count"], reverse=True)
    top = data[:5]
    other = data[5:]
    labels, values = [], []
    for i in top:
        name = (i["issue"] or "Unknown")[:12] + ("..." if len(i["issue"] or "") > 12 else "")
        labels.append(name)
        values.append(i["count"])
    if other:
        labels.append("Other")
        values.append(sum(i["count"] for i in other))

    file_path = f"{REPORT_FOLDER}/issue_chart_{period}.png"
    plt.figure(figsize=(6, 4))
    colors_list = ["#2E86C1", "#28B463", "#F39C12", "#E74C3C", "#8E44AD", "#7F8C8D"]
    wedges, texts, autotexts = plt.pie(values, autopct='%1.0f%%', startangle=100, colors=colors_list)
    plt.legend(wedges, labels, loc="center left", bbox_to_anchor=(1, 0.5), fontsize=8.5)
    plt.title("Issue Distribution")
    plt.tight_layout()
    plt.savefig(file_path, dpi=300)
    plt.close()
    return file_path


def generate_pdf_report(period="monthly"):
    file_name = f"{REPORT_FOLDER}/support_report_{period}_{datetime.now().date()}.pdf"
    styles = getSampleStyleSheet()
    elements = []

    elements.append(Paragraph("Support Ticket Analytics Report", styles['Title']))
    elements.append(Spacer(1, 25))

    days_map = {"weekly": 7, "monthly": 30, "6months": 180, "yearly": 365}
    days = days_map.get(period, 30)

    kpi = get_kpi_summary(days)
    elements.append(Paragraph("Executive Summary", styles['Heading2']))
    elements.append(Spacer(1, 15))
    kpi_table = Table([
        ["Metric", "Value"],
        ["Total Tickets", kpi["total_tickets"]],
        ["Avg Resolution (hrs)", kpi["avg_resolution_time"]],
        ["Top Customer", kpi["top_customer"]],
        ["Top Issue", kpi["top_issue"]],
    ], colWidths=[200, 170])
    kpi_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.darkblue),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("ALIGN", (1, 1), (-1, -1), "CENTER"),
        ("BACKGROUND", (0, 1), (-1, -1), colors.lightgrey),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
    ]))
    elements.append(kpi_table)
    elements.append(Spacer(1, 20))

    status = get_total_tickets_status()
    elements.append(Paragraph("Tickets Summary", styles['Heading2']))
    elements.append(Spacer(1, 15))
    status_table = Table([
        ["Metric", "Value"],
        ["Total", status["total"]],
        ["Open", status["open"]],
        ["Pending", status["pending"]],
        ["Closed", status["closed"]],
    ], colWidths=[200, 170])
    status_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.darkblue),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("ALIGN", (1, 1), (-1, -1), "CENTER"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ("BACKGROUND", (0, 1), (-1, -1), colors.beige),
    ]))
    elements.append(status_table)
    elements.append(Spacer(1, 30))

    elements.append(Paragraph("Ticket Trend", styles['Heading2']))
    elements.append(Image(generate_trend_chart(days, period), width=400, height=250))
    elements.append(Spacer(1, 30))

    elements.append(Paragraph("Issue Distribution", styles['Heading2']))
    elements.append(Spacer(1, 20))
    elements.append(Image(generate_issue_chart(period), width=320, height=200))
    elements.append(Spacer(1, 20))

    elements.append(Paragraph("Tickets By Customer", styles['Heading2']))
    elements.append(Spacer(1, 20))
    cust_data = [["Company", "Tickets"]] + [[c["company"], c["tickets"]] for c in get_tickets_by_customer()]
    cust_table = Table(cust_data, colWidths=[300, 100])
    cust_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.darkblue),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("ALIGN", (1, 1), (-1, -1), "CENTER"),
        ("BACKGROUND", (0, 1), (-1, -1), colors.beige),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
    ]))
    elements.append(cust_table)
    elements.append(Spacer(1, 25))

    elements.append(Paragraph("Key Insights", styles['Heading2']))
    elements.append(Spacer(1, 3))
    for insight in generate_insights():
        elements.append(Paragraph(f"• {insight}", styles['BodyText']))

    doc = SimpleDocTemplate(file_name, pagesize=A4, topMargin=30, bottomMargin=30, leftMargin=40, rightMargin=40)
    doc.build(elements, onFirstPage=add_page_number, onLaterPages=add_page_number)
    return file_name