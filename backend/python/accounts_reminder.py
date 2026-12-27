"""Weekly accounts reminder: managers get a list of their projects (status 4-5, Due Out within the last 7 days)
whose invoice is missing / not matching. Replacement for the n8n workflow "Sales Reminder" (QBE 144 + SMTP).

Read-only against HireTrack (ODBC DSN "HireTrack DSN"); the only side effect is the e-mail.

Usage (config: accounts_reminder.config.json next to this file, or --config PATH):
  python accounts_reminder.py --dry-run        # build everything, write HTML to ./out/, send nothing
  python accounts_reminder.py --test           # send every mail ONLY to config["test_to"] (subject marked [TEST])
  python accounts_reminder.py                  # real run: to managers, bcc config["bcc"]

Config keys: dsn, smtp_host, smtp_port, smtp_security ("ssl"|"starttls"), smtp_user, smtp_password, from_addr,
bcc (list), test_to, days (default 7: what counts as "last week"), since (YYYY-MM-DD, backlog start, default 2026-01-01),
fallback_to (gets projects whose manager has no e-mail, default = first bcc),
attachments (list, default ["pdf", "xlsx"]: which files go with each mail).
Excel needs openpyxl: pip install --target ./lib openpyxl (same private lib folder as reportlab).
"""
import argparse
import datetime as dt
import html
import json
import os
import smtplib
import ssl
import sys
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

HERE = os.path.dirname(os.path.abspath(__file__))

SQL = """
SELECT CAST(JOBS.Status AS SMALLINT), JOBS."Due Out", CAST(JOBS.InvoiceState AS SMALLINT), JOBS.Job_Ref, JOBS.Job_Title,
       Users.Email, Users.FirstName, Users.LastName, JOBS.PrimarySite,
       JOBS.PredictedEquipmentConfirmedPlusIncome, JOBS.PredictedCrewConfirmedPlusIncome,
       JOBS.PredictedTransportConfirmedPlusIncome, JOBS.PredictedMiscConfirmedPlusIncome,
       JOBS.InvoicedEqlist, JOBS.InvoicedCrew, JOBS.InvoicedTransport, JOBS.InvoicedMisc,
       JOBS.LastQuotedEquipment, JOBS.LastQuotedCrew, JOBS.LastQuotedTransport, JOBS.LastQuotedMiscCosts
FROM JOBS INNER JOIN Users ON Users.UID = JOBS.SalesPerson
WHERE JOBS.Status BETWEEN 4 AND 5 AND JOBS."Due Out" <= Current_Timestamp AND JOBS."Due Out" >= TIMESTAMP '%s 00:00:00'
ORDER BY JOBS."Due Out"
"""

# Why not JOBS.InvoiceState: HireTrack compares the invoiced total with the LIVE "predicted confirmed income" of the
# job (re-priced on every list change), not with the last issued quote. In 2026-12 data 113 of 140 jobs flagged
# "mismatch" had an invoice equal to the last quote within the tolerance (RULES.JobInvoicedToleranceAmount, 1000).
# So here: invoice matches EITHER the last quote OR the live figure within tolerance -> not reported.

# InvoiceState -> text (same wording as QBE 144); 4 = already invoiced, 1 = do not invoice: not reminded
def money(x):
    return "{:,.0f}".format(x).replace(",", " ")


def signed(x):
    return ("+" if x > 0 else "−" if x < 0 else "") + money(abs(x))


RED, GREEN = "#c0392b", "#27ae60"


def diff_color(r):
    """invoice below the estimate = we were underpaid -> red; above -> green"""
    return RED if r["inv"] < r["est"] else GREEN


def describe(r):
    """html for the mail body"""
    if r["kind"] == "no_invoice":
        return "Инвойса нет, смета на %s руб." % money(r["est"])
    return ("Не сходится: по смете %s руб., в инвойсе %s руб., <span style=\"color:%s;font-weight:bold;\">разница %s руб.</span>"
            % (money(r["est"]), money(r["inv"]), diff_color(r), signed(r["inv"] - r["est"])))


PAGE = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
</head>
<body style="margin:0;padding:0;background-color:#f4f4f4;font-family:Arial, sans-serif;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
    <tr>
      <td align="center" style="padding:20px;">
        <table role="presentation" cellpadding="0" cellspacing="0" width="600" style="background-color:#ffffff;border-radius:8px;padding:20px;">
          <tr>
            <td>
              <h2 style="margin-top:0;">{title}</h2>
              {content}
              <p style="font-size:12px;color:#999999;">Это письмо сформировано автоматически.</p>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


def load_config(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def classify(vals, tol):
    """-> None (nothing to remind) or dict(kind, est, inv)"""
    q = sum(x or 0 for x in vals[0:4])      # live predicted confirmed income (what HireTrack compares)
    v = sum(x or 0 for x in vals[4:8])      # invoiced
    lq = sum(x or 0 for x in vals[8:12])    # last issued quote
    est = lq if lq > 0 else q
    if v == 0:
        if q == 0 and lq == 0:
            return None                      # empty project: nothing to invoice
        return {"kind": "no_invoice", "est": est, "inv": 0}
    if abs(lq - v) <= tol or abs(q - v) <= tol:
        return None                          # invoice equals the quote (or the live figure) -> fine
    return {"kind": "mismatch", "est": est, "inv": v}


def fetch_rows(cfg):
    import pyodbc
    conn = pyodbc.connect("DSN=%s" % cfg.get("dsn", "HireTrack DSN"), autocommit=True)
    cur = conn.cursor()
    cur.execute("SELECT SiteId, JobInvoicedToleranceAmount FROM RULES")
    tols = {r[0]: float(r[1] or 0) for r in cur.fetchall()}
    cur.execute(SQL % cfg.get("since", "2026-01-01"))
    rows = []
    for rec in cur.fetchall():
        st, due, inv_state, ref, title, email, first, last, site = rec[:9]
        if ((inv_state or 0) & 0xFF) == 1:        # "do not invoice" set by hand
            continue
        c = classify([float(x) if x is not None else 0.0 for x in rec[9:21]], tols.get(site, 1000.0))
        if c is None:
            continue
        rows.append({
            "status": (st or 0) & 0xFF, "due": due, "ref": ref, "title": title or "",
            "email": (email or "").strip().lower(), "first": (first or "").strip(),
            "full": ("%s %s" % ((first or "").strip(), (last or "").strip())).strip(), **c,
        })
    conn.close()
    return rows


def group_by_manager(rows, days):
    """-> ({email: {"first": name, "recent": [...], "older": [...]}}, rows_without_email)"""
    now = dt.datetime.now()
    grouped, no_email = {}, []
    for r in rows:
        if not r["email"]:
            no_email.append(r)
            continue
        g = grouped.setdefault(r["email"], {"first": r["first"], "full": r["full"], "recent": [], "older": []})
        g["recent" if (now - r["due"]).days < days else "older"].append(r)
    for g in grouped.values():
        g["older"].sort(key=lambda r: r["due"])   # oldest (most overdue) first
    return grouped, no_email


def fmt_due(d):
    # n8n/Intl ru-RU style: 09.12.2026, 14:00
    return d.strftime("%d.%m.%Y, %H:%M") if hasattr(d, "strftime") else str(d)


def item_html(r, with_age):
    age = ""
    if with_age:
        n = (dt.datetime.now() - r["due"]).days
        color = "#c0392b" if n > 30 else "#7f8c8d"
        age = " <span style=\"color:%s\">(%d дн. назад)</span>" % (color, n)
    return ("<li style=\"margin-bottom:8px;\"><strong>%s</strong> — %s<br/>\n      Отправка оборудования – %s%s<br/><em>%s</em></li>"
            % (html.escape(str(r["ref"])), html.escape(r["title"]), fmt_due(r["due"]), age, describe(r)))


def build_html(g, title, days, owner_name=None):
    body = "<p>Добрый день, %s!</p>" % html.escape(owner_name if owner_name is not None else g["first"])
    if g["recent"]:
        body += ("<p><strong>Оборудование ушло за последние %d дн. — нужно позаботиться о выставлении счетов (%d):</strong></p><ul>" % (days, len(g["recent"])))
        body += "".join(item_html(r, False) for r in g["recent"]) + "</ul>"
    else:
        body += "<p>За последние %d дн. новых проектов без счёта нет.</p>" % days
    if g["older"]:
        head = "Не закрыто с прошлых недель — счёт так и не выставлен или не сходится (%d)" % len(g["older"])
        if len(g["older"]) <= INLINE_OLDER_MAX:
            body += "<p><strong style=\"color:#c0392b;\">%s:</strong></p><ul>" % head
            body += "".join(item_html(r, True) for r in g["older"]) + "</ul>"
        else:
            old30 = sum(1 for r in g["older"] if (dt.datetime.now() - r["due"]).days > 30)
            body += ("<p><strong style=\"color:#c0392b;\">%s.</strong><br/>Из них старше 30 дней: %d. "
                     "Полный список — в приложенных файлах (PDF и Excel).</p>" % (head, old30))
    return PAGE.format(title=html.escape(title), content=body)


INLINE_OLDER_MAX = 10   # older than this -> only a count in the mail body, the full list is in the PDF


def short_state(r):
    """reportlab Paragraph markup"""
    if r["kind"] == "no_invoice":
        return "нет инвойса, смета на %s" % money(r["est"])
    return "по смете %s, в инвойсе %s, <font color=\"%s\"><b>разница %s</b></font>" % (money(r["est"]), money(r["inv"]), diff_color(r), signed(r["inv"] - r["est"]))


def build_pdf(g, title, days, owner_name=None):
    """One-page-ish summary: counts + a compact table per section. Returns bytes. reportlab lives in ./lib (private install)."""
    sys.path.insert(0, os.path.join(HERE, "lib"))
    import io
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    pdfmetrics.registerFont(TTFont("Ar", "C:/Windows/Fonts/arial.ttf"))
    pdfmetrics.registerFont(TTFont("ArB", "C:/Windows/Fonts/arialbd.ttf"))
    h1 = ParagraphStyle("h1", fontName="ArB", fontSize=14, leading=18)
    sub = ParagraphStyle("sub", fontName="Ar", fontSize=9, leading=12, textColor=colors.HexColor("#555555"))
    h2 = ParagraphStyle("h2", fontName="ArB", fontSize=10.5, leading=14, spaceBefore=8, spaceAfter=3)
    cell = ParagraphStyle("c", fontName="Ar", fontSize=8, leading=10)
    now = dt.datetime.now()
    older_30 = sum(1 for r in g["older"] if (now - r["due"]).days > 30)
    name = owner_name if owner_name is not None else g["first"]

    def table(rows, with_age):
        data = [["Проект", "Название", "Отправка", "Дней", "Что не так"]]
        red = []
        for i, r in enumerate(rows, start=1):
            n = (now - r["due"]).days
            data.append([str(r["ref"]), Paragraph(html.escape(r["title"]), cell), r["due"].strftime("%d.%m.%y"), str(n), Paragraph(short_state(r), cell)])
            if n > 30:
                red.append(i)
        t = Table(data, colWidths=[18 * mm, 80 * mm, 20 * mm, 12 * mm, 45 * mm], repeatRows=1)
        st = [("FONT", (0, 0), (-1, -1), "Ar", 8), ("FONT", (0, 0), (-1, 0), "ArB", 8),
              ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee")), ("VALIGN", (0, 0), (-1, -1), "TOP"),
              ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f7f7f7")]),
              ("LINEBELOW", (0, 0), (-1, -1), 0.25, colors.HexColor("#dddddd")), ("ALIGN", (3, 0), (3, -1), "RIGHT")]
        for i in red:
            st.append(("TEXTCOLOR", (3, i), (3, i), colors.HexColor("#c0392b")))
        t.setStyle(TableStyle(st))
        return t

    story = [Paragraph("Счета: сводка по проектам", h1),
             Paragraph("%s · %s · за последние %d дн.: <b>%d</b> · хвост: <b>%d</b> (старше 30 дн.: %d)"
                       % (html.escape(name) if name else "менеджеры без e-mail", now.strftime("%d.%m.%Y"), days, len(g["recent"]), len(g["older"]), older_30), sub)]
    if g["recent"]:
        story += [Paragraph("Ушло за последние %d дн. — выставить счёт" % days, h2), table(g["recent"], False)]
    if g["older"]:
        story += [Paragraph("Не закрыто с прошлых недель (сначала самые старые)", h2), table(g["older"], True)]

    def footer(canv, doc):
        canv.setFont("Ar", 7); canv.setFillColor(colors.HexColor("#888888"))
        canv.drawString(15 * mm, 8 * mm, "Сформировано автоматически из HireTrack")
        canv.drawRightString(195 * mm, 8 * mm, "стр. %d" % doc.page)

    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=14 * mm, bottomMargin=14 * mm,
                      title=title).build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


def build_digest_pdf(groups, title, days):
    """Weekly overview for the heads: all managers, every project without a proper invoice. groups = [(label, g)]."""
    sys.path.insert(0, os.path.join(HERE, "lib"))
    import io
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    pdfmetrics.registerFont(TTFont("Ar", "C:/Windows/Fonts/arial.ttf"))
    pdfmetrics.registerFont(TTFont("ArB", "C:/Windows/Fonts/arialbd.ttf"))
    h1 = ParagraphStyle("h1", fontName="ArB", fontSize=14, leading=18)
    sub = ParagraphStyle("sub", fontName="Ar", fontSize=9, leading=12, textColor=colors.HexColor("#555555"))
    h2 = ParagraphStyle("h2", fontName="ArB", fontSize=10.5, leading=14, spaceBefore=10, spaceAfter=3)
    cell = ParagraphStyle("c", fontName="Ar", fontSize=8, leading=10)
    now = dt.datetime.now()

    def old30(g):
        return sum(1 for r in g["older"] if (now - r["due"]).days > 30)

    def style(red_rows, head_bg="#eeeeee", right_col=None):
        st = [("FONT", (0, 0), (-1, -1), "Ar", 8), ("FONT", (0, 0), (-1, 0), "ArB", 8),
              ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(head_bg)), ("VALIGN", (0, 0), (-1, -1), "TOP"),
              ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f7f7f7")]),
              ("LINEBELOW", (0, 0), (-1, -1), 0.25, colors.HexColor("#dddddd"))]
        for col, i in red_rows:
            st.append(("TEXTCOLOR", (col, i), (col, i), colors.HexColor("#c0392b")))
        return st

    # top summary
    data = [["Менеджер", "За %d дн." % days, "Хвост", "из них > 30 дн."]]
    tot = [0, 0, 0]
    for label, g in groups:
        data.append([label, str(len(g["recent"])), str(len(g["older"])), str(old30(g))])
        tot[0] += len(g["recent"]); tot[1] += len(g["older"]); tot[2] += old30(g)
    data.append(["Итого", str(tot[0]), str(tot[1]), str(tot[2])])
    top = Table(data, colWidths=[85 * mm, 28 * mm, 28 * mm, 34 * mm])
    ts = style([])
    ts += [("ALIGN", (1, 0), (-1, -1), "RIGHT"), ("FONT", (0, len(data) - 1), (-1, len(data) - 1), "ArB", 8)]
    top.setStyle(TableStyle(ts))

    story = [Paragraph("Счета: сводка по всем менеджерам", h1),
             Paragraph("%s · проекты без выставленного или сходящегося счёта: за последние %d дн. и хвост с начала года"
                       % (now.strftime("%d.%m.%Y"), days), sub), Spacer(1, 4 * mm), top]

    for label, g in groups:
        rows = [("new", r) for r in g["recent"]] + [("old", r) for r in g["older"]]
        if not rows:
            continue
        data = [["Проект", "Название", "Отправка", "Дней", "Что не так"]]
        red = []
        for i, (kind, r) in enumerate(rows, start=1):
            n = (now - r["due"]).days
            data.append([str(r["ref"]), Paragraph(html.escape(r["title"]), cell), r["due"].strftime("%d.%m.%y"), str(n), Paragraph(short_state(r), cell)])
            if n > 30:
                red.append((3, i))
        t = Table(data, colWidths=[18 * mm, 80 * mm, 20 * mm, 12 * mm, 45 * mm], repeatRows=1)
        st = style(red) + [("ALIGN", (3, 0), (3, -1), "RIGHT")]
        # line between "this week" and the tail
        if g["recent"] and g["older"]:
            st.append(("LINEBELOW", (0, len(g["recent"])), (-1, len(g["recent"])), 1, colors.HexColor("#999999")))
        t.setStyle(TableStyle(st))
        story += [Paragraph("%s — за %d дн.: %d, хвост: %d" % (html.escape(label), days, len(g["recent"]), len(g["older"])), h2), t]

    def footer(canv, doc):
        canv.setFont("Ar", 7); canv.setFillColor(colors.HexColor("#888888"))
        canv.drawString(15 * mm, 8 * mm, "Сформировано автоматически из HireTrack")
        canv.drawRightString(195 * mm, 8 * mm, "стр. %d" % doc.page)

    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=14 * mm, bottomMargin=14 * mm,
                      title=title).build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


def build_digest_html(groups, days):
    body = "<p>Добрый день! Недельная сводка по счетам — все менеджеры, подробный список в приложенных файлах (PDF и Excel).</p><table cellpadding=\"6\" cellspacing=\"0\" style=\"border-collapse:collapse;font-size:14px;\">"
    body += "<tr style=\"background:#eeeeee;\"><th align=\"left\">Менеджер</th><th>За %d дн.</th><th>Хвост</th><th>> 30 дн.</th></tr>" % days
    now = dt.datetime.now()
    t = [0, 0, 0]
    for label, g in groups:
        o30 = sum(1 for r in g["older"] if (now - r["due"]).days > 30)
        body += ("<tr style=\"border-bottom:1px solid #dddddd;\"><td>%s</td><td align=\"right\">%d</td><td align=\"right\">%d</td><td align=\"right\">%d</td></tr>"
                 % (html.escape(label), len(g["recent"]), len(g["older"]), o30))
        t[0] += len(g["recent"]); t[1] += len(g["older"]); t[2] += o30
    body += "<tr style=\"font-weight:bold;\"><td>Итого</td><td align=\"right\">%d</td><td align=\"right\">%d</td><td align=\"right\">%d</td></tr></table>" % tuple(t)
    return PAGE.format(title="Сводка по счетам", content=body)


def _xlsx_sheet(ws, items, with_manager):
    """items = [(manager_label, period 'За неделю'|'Хвост', row)]. Numbers are real numbers (sortable, summable)."""
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    now = dt.datetime.now()
    head = (["Менеджер"] if with_manager else []) + ["Проект", "Название", "Отправка", "Дней", "Период", "Что не так",
                                                    "Смета, руб.", "Инвойс, руб.", "Разница, руб."]
    ws.append(head)
    hfill = PatternFill("solid", fgColor="EEEEEE")
    for c in ws[1]:
        c.font = Font(bold=True)
        c.fill = hfill
        c.alignment = Alignment(vertical="center", wrap_text=True)
    off = 1 if with_manager else 0
    red, green = Font(color="C0392B", bold=True), Font(color="27AE60", bold=True)
    for label, period, r in items:
        n = (now - r["due"]).days
        diff = r["inv"] - r["est"]
        ws.append(([label] if with_manager else []) + [
            r["ref"], r["title"], r["due"], n, period, "Нет инвойса" if r["kind"] == "no_invoice" else "Не сходится",
            round(r["est"]), round(r["inv"]), round(diff)])
        i = ws.max_row
        ws.cell(i, 3 + off).number_format = "DD.MM.YYYY"
        for col in (7 + off, 8 + off, 9 + off):
            ws.cell(i, col).number_format = '#,##0;[Red]-#,##0'
        ws.cell(i, 9 + off).font = red if diff < 0 else green if diff > 0 else Font()
        if n > 30:
            ws.cell(i, 4 + off).font = red
    last = ws.max_row
    widths = ([26] if with_manager else []) + [10, 48, 12, 7, 12, 14, 14, 14, 14]
    for k, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(k)].width = w
    ws.freeze_panes = "A2"
    if last > 1:
        ws.auto_filter.ref = "A1:%s%d" % (get_column_letter(len(head)), last)
        # totals follow the filter (SUBTOTAL 109 ignores rows hidden by it)
        ws.cell(last + 2, 6 + off, "Итого по видимым строкам").font = Font(bold=True)
        for col in (7 + off, 8 + off, 9 + off):
            L = get_column_letter(col)
            c = ws.cell(last + 2, col, "=SUBTOTAL(109,%s2:%s%d)" % (L, L, last))
            c.font = Font(bold=True)
            c.number_format = '#,##0;[Red]-#,##0'


def build_xlsx(g, days):
    """Manager's workbook: one sheet, this week + backlog, filterable."""
    sys.path.insert(0, os.path.join(HERE, "lib"))
    import io
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "Проекты"
    items = [("", "За неделю", r) for r in g["recent"]] + [("", "Хвост", r) for r in g["older"]]
    _xlsx_sheet(ws, items, False)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_digest_xlsx(groups, days):
    """Heads' workbook: sheet 'Сводка' per manager + sheet 'Все проекты' (filter by manager, period, status)."""
    sys.path.insert(0, os.path.join(HERE, "lib"))
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    now = dt.datetime.now()
    wb = Workbook()
    ws = wb.active
    ws.title = "Сводка"
    ws.append(["Менеджер", "За %d дн." % days, "Хвост", "из них > 30 дн.", "Недовыставлено, руб."])
    for c in ws[1]:
        c.font = Font(bold=True)
        c.fill = PatternFill("solid", fgColor="EEEEEE")
        c.alignment = Alignment(wrap_text=True, vertical="center")
    for label, g in groups:
        rows = g["recent"] + g["older"]
        ws.append([label, len(g["recent"]), len(g["older"]), sum(1 for r in g["older"] if (now - r["due"]).days > 30),
                   round(sum(r["est"] - r["inv"] for r in rows))])
    n = ws.max_row
    ws.append(["Итого"] + ["=SUM(%s2:%s%d)" % (L, L, n) for L in "BCDE"])
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
    for i in range(2, ws.max_row + 1):
        ws.cell(i, 5).number_format = '#,##0;[Red]-#,##0'
    for L, w in zip("ABCDE", (36, 12, 10, 16, 20)):
        ws.column_dimensions[L].width = w
    ws.freeze_panes = "A2"
    items = []
    for label, g in groups:
        items += [(label, "За неделю", r) for r in g["recent"]] + [(label, "Хвост", r) for r in g["older"]]
    _xlsx_sheet(wb.create_sheet("Все проекты"), items, True)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


XLSX_MIME = ("application", "vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def build_message(cfg, to_addr, subject, html_body, bcc, pdf=None, pdf_name="invoices.pdf", xlsx=None, xlsx_name="invoices.xlsx"):
    msg = EmailMessage()
    msg["From"] = cfg["from_addr"]
    msg["To"] = to_addr
    if bcc:
        msg["Bcc"] = ", ".join(bcc)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=cfg["from_addr"].split("@")[-1])
    msg.set_content("Откройте письмо в HTML-режиме.")
    msg.add_alternative(html_body, subtype="html")
    if pdf:
        msg.add_attachment(pdf, maintype="application", subtype="pdf", filename=pdf_name)
    if xlsx:
        msg.add_attachment(xlsx, maintype=XLSX_MIME[0], subtype=XLSX_MIME[1], filename=xlsx_name)
    return msg


def smtp_connect(cfg):
    ctx = ssl.create_default_context()
    if cfg.get("smtp_security", "ssl") == "ssl":
        s = smtplib.SMTP_SSL(cfg["smtp_host"], int(cfg.get("smtp_port", 465)), context=ctx, timeout=30)
    else:
        s = smtplib.SMTP(cfg["smtp_host"], int(cfg.get("smtp_port", 587)), timeout=30)
        s.starttls(context=ctx)
    s.login(cfg["smtp_user"], cfg["smtp_password"])
    return s


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(HERE, "accounts_reminder.config.json"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--digest-only", action="store_true", help="send only the heads' overview (digest_to), not the per-manager letters")
    ap.add_argument("--only", help="send/build only the letter of this manager e-mail")
    args = ap.parse_args()
    cfg = load_config(args.config)

    today = dt.date.today()
    period = "%s-%s" % ((today - dt.timedelta(days=7)).strftime("%d.%m.%y"), today.strftime("%d.%m.%y"))
    subject = "Напоминание проверить инвойсы за " + period

    days = int(cfg.get("days", 7))
    fmts = [x.lower() for x in cfg.get("attachments", ["pdf", "xlsx"])]   # which files go with the mail
    rows = fetch_rows(cfg)
    grouped, no_email = group_by_manager(rows, days)
    print("rows=%d, managers=%d, without_email=%d" % (len(rows), len(grouped), len(no_email)))

    # projects whose manager has no e-mail go to a separate digest for fallback_to
    letters = []   # (to, g, owner_name)
    for email, g in grouped.items():
        letters.append((email, g, None))
    if no_email and not cfg.get("digest_to"):
        orphan = {"first": "", "recent": [], "older": []}
        for r in no_email:
            orphan["recent" if (dt.datetime.now() - r["due"]).days < days else "older"].append(r)
        orphan["older"].sort(key=lambda r: r["due"])
        fb = cfg.get("fallback_to") or (cfg.get("bcc") or [""])[0]
        letters.append((fb, orphan, "коллеги (менеджеры без e-mail в HireTrack)"))

    # heads' overview: all managers incl. those without e-mail
    groups = sorted(((g["full"] or e, g) for e, g in grouped.items()), key=lambda x: -len(x[1]["older"]))
    if no_email:
        orphan_g = {"first": "", "full": "", "recent": [], "older": []}
        for r in no_email:
            orphan_g["recent" if (dt.datetime.now() - r["due"]).days < days else "older"].append(r)
        orphan_g["older"].sort(key=lambda r: r["due"])
        groups.append(("Менеджеры без e-mail в HireTrack", orphan_g))
    digest_to = list(cfg.get("digest_to") or [])

    def send_digest(smtp):
        to = [cfg["test_to"]] if args.test else digest_to
        subj = ("[TEST digest] " if args.test else "") + "Сводка по счетам: все менеджеры за " + period
        stem = "invoices_summary_%s" % today.strftime("%Y-%m-%d")
        msg = build_message(cfg, ", ".join(to), subj, build_digest_html(groups, days), [],
                            build_digest_pdf(groups, subj, days) if "pdf" in fmts else None, stem + ".pdf",
                            build_digest_xlsx(groups, days) if "xlsx" in fmts else None, stem + ".xlsx")
        smtp.send_message(msg, to_addrs=to)
        print("  digest sent to %s" % ", ".join(to))

    if args.digest_only:
        letters = []

    if args.only:
        letters = [l for l in letters if l[0] == args.only.lower()]

    if args.dry_run:
        out = os.path.join(HERE, "out")
        os.makedirs(out, exist_ok=True)
        for email, g, owner in letters:
            fn = os.path.join(out, email.replace("@", "_at_") + ".html")
            with open(fn, "w", encoding="utf-8") as f:
                f.write(build_html(g, subject, days, owner))
            with open(fn[:-5] + ".pdf", "wb") as f:
                f.write(build_pdf(g, subject, days, owner))
            with open(fn[:-5] + ".xlsx", "wb") as f:
                f.write(build_xlsx(g, days))
            print("  %s: recent=%d older=%d -> %s (+pdf, +xlsx)" % (email, len(g["recent"]), len(g["older"]), fn))
        if digest_to or args.digest_only:
            with open(os.path.join(out, "_digest.pdf"), "wb") as f:
                f.write(build_digest_pdf(groups, subject, days))
            with open(os.path.join(out, "_digest.xlsx"), "wb") as f:
                f.write(build_digest_xlsx(groups, days))
            print("  digest -> out/_digest.pdf, out/_digest.xlsx")
        return 0

    if not letters and not (digest_to or args.digest_only):
        print("nothing to send")
        return 0

    smtp = smtp_connect(cfg)
    sent = 0
    try:
        for email, g, owner in letters:
            if args.test:
                to, subj, bcc = cfg["test_to"], "[TEST -> %s] %s" % (email, subject), []
            else:
                to, subj, bcc = email, subject, cfg.get("bcc", [])
            stem = "invoices_%s" % today.strftime("%Y-%m-%d")
            msg = build_message(cfg, to, subj, build_html(g, subject, days, owner), bcc,
                                build_pdf(g, subject, days, owner) if "pdf" in fmts else None, stem + ".pdf",
                                build_xlsx(g, days) if "xlsx" in fmts else None, stem + ".xlsx")
            smtp.send_message(msg, to_addrs=[to] + list(bcc))
            sent += 1
            print("  sent to %s (recent=%d older=%d)%s" % (to, len(g["recent"]), len(g["older"]), " [test for %s]" % email if args.test else ""))
        if (digest_to or args.digest_only) and not args.only:
            send_digest(smtp)
    finally:
        smtp.quit()
    print("sent=%d" % sent)
    return 0


if __name__ == "__main__":
    sys.exit(main())
