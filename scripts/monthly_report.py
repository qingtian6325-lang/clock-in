#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Monthly attendance dashboard
- runs on the 1st of each month; reports the WHOLE previous month
- reads clock records from Supabase
- builds an .xlsx dashboard: one row per employee, one column group per day
  (Clock In / Clock Out / Working Hours / OT Hours)
  - Working Hours: first 8 hours of net working time per day
    (net working time = clock-out minus clock-in, minus 1 hour rest;
    e.g. 9 hours on-site counts as 8 working hours)
  - OT Hours: net working time beyond 8 hours, in 30-minute units rounded down
    (less than 30 minutes is dropped)
  - overnight shifts: all hours count as working hours, OT = 0
  - missing punch: "NA"
- emails an HTML summary + the xlsx via SMTP (Gmail)

Environment variables:
  SUPABASE_URL          Supabase project URL
  SUPABASE_SERVICE_KEY  Supabase service_role key (server-side only, never in frontend)
  SMTP_HOST             default smtp.gmail.com
  SMTP_PORT             default 587
  SMTP_USER             sender Gmail address
  SMTP_PASS             Gmail app password
  REPORT_TO             recipient email
  REPORT_CC             CC recipients, comma-separated (optional)
  APP_TZ                timezone, default Asia/Kuala_Lumpur
  REPORT_MONTH          manually specify month YYYY-MM (for testing; forces a run)
"""

import html as html_lib
import os
import smtplib
import sys
import math
from calendar import monthrange
from datetime import date, datetime, time, timedelta, timezone
from email.header import Header
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from xml.sax.saxutils import escape as xml_escape
from zoneinfo import ZoneInfo

import requests
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Table, TableStyle

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")
SMTP_HOST = os.environ.get("SMTP_HOST") or "smtp.gmail.com"
SMTP_PORT = int(os.environ.get("SMTP_PORT") or "587")
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASS = os.environ.get("SMTP_PASS", "")
REPORT_TO = os.environ.get("REPORT_TO", "")
REPORT_CC = [e.strip() for e in os.environ.get("REPORT_CC", "").split(",") if e.strip()]
TZ = ZoneInfo(os.environ.get("APP_TZ") or "Asia/Kuala_Lumpur")

NA = "NA"
MISS_CLOCK = "Miss Clock"
# Night shift: a clock-out before this hour (MYT) belongs to the previous
# calendar day if that day has a clock-in but no clock-out yet.
NIGHT_OUT_CUTOFF_HOUR = 12


def is_unverified_auto_out(note):
    return bool(note and "auto clock-out" in note and "edited" not in note)


# ---------- date helpers ----------

def is_first_of_month(today=None):
    """whether today is the 1st (in the configured timezone)"""
    today = today or datetime.now(TZ).date()
    return today.day == 1


def target_month():
    """target month: previous month by default; REPORT_MONTH overrides (YYYY-MM)"""
    override = os.environ.get("REPORT_MONTH", "").strip()
    if override:
        y, m = map(int, override.split("-"))
        return y, m
    today = datetime.now(TZ).date()
    prev = today.replace(day=1) - timedelta(days=1)
    return prev.year, prev.month


def month_days(year, month):
    return [date(year, month, d) for d in range(1, monthrange(year, month)[1] + 1)]


# ---------- data fetching ----------

def sb_get(path, params, headers_extra=None):
    headers = {"apikey": SERVICE_KEY, "Authorization": f"Bearer {SERVICE_KEY}"}
    if headers_extra:
        headers.update(headers_extra)
    r = requests.get(
        f"{SUPABASE_URL}/rest/v1/{path}",
        params=params,
        headers=headers,
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def sb_get_all(path, params, page_size=1000):
    """Fetch all rows from Supabase PostgREST using Range pagination (avoids 1000-row cap)."""
    out = []
    offset = 0
    base_params = {k: v for k, v in params.items() if k != "limit"}
    while True:
        batch = sb_get(
            path,
            base_params,
            headers_extra={"Range-Unit": "items", "Range": f"{offset}-{offset + page_size - 1}"},
        )
        if not batch:
            break
        out.extend(batch)
        if len(batch) < page_size:
            break
        offset += page_size
    return out


def fetch_data(year, month):
    # Settle any expired >14h shifts first
    try:
        requests.post(
            f"{SUPABASE_URL}/rest/v1/rpc/auto_clock_out_expired",
            headers={"apikey": SERVICE_KEY, "Authorization": f"Bearer {SERVICE_KEY}"},
            timeout=15,
        )
    except Exception:
        pass

    # month boundaries in MYT, converted to UTC for the query.
    # Start is extended back by 16h and end is extended forward by 20h
    # so cross-month night shifts are cleanly paired in chronological order.
    start_utc = (datetime(year, month, 1, tzinfo=TZ) - timedelta(hours=16)).astimezone(timezone.utc)
    end_utc = (datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=TZ)
               + timedelta(hours=20)).astimezone(timezone.utc)
    employees = sb_get_all("employees", {
        "select": "id,name,staff_id,labor_type,active,lead_priority",
        "order": "name",
    })
    records = sb_get_all("records", {
        "select": "id,employee_id,action,ts,note",
        "and": f"(ts.gte.{start_utc.isoformat()},ts.lt.{end_utc.isoformat()})",
        "order": "ts.asc,id.asc",
    })
    return employees, records


# ---------- dashboard building (pure functions, easy to test) ----------

def fmt_time(dt):
    """'8:54:16 AM' style, like the reference dashboard"""
    return dt.strftime("%I:%M:%S %p").lstrip("0")


def calc_hours(in_dt, out_dt, note=""):
    """Working Hours / OT Hours for one day.

    Rule:
    - Net working time: clock-out minus clock-in; minus 1 hour rest if span >= 5 hours.
    - First 8 hours of net time are Working Hours (up to 8.0).
    - OT: Beyond 8 hours, in 30-minute units, rounded down.
    - OT Freeze: If out punch was an unverified 14h auto clock-out (note has 'auto clock-out (14h limit)'
      and does not contain 'edited'), OT is frozen to 0.0 until verified by admin.
    """
    if not in_dt or not out_dt or out_dt <= in_dt:
        return None, None
    in_m = in_dt.hour * 60 + in_dt.minute
    out_m = out_dt.hour * 60 + out_dt.minute
    span_m = (out_m + 1440 - in_m) if out_m < in_m else (out_m - in_m)
    span_h = span_m / 60.0

    # Deduct 1h rest only if span >= 5 hours
    rest_h = 1.0 if span_h >= 5.0 else 0.0
    net = max(0.0, span_h - rest_h)
    wh = min(8.0, net)

    # Freeze OT for unverified auto clock-out (14h limit)
    is_unverified_auto = bool(
        note and "auto clock-out (14h limit)" in note and "edited" not in note
    )
    if is_unverified_auto or net <= 8.0:
        ot = 0.0
    else:
        ot = math.floor((net - 8.0) * 2) / 2
    return round(wh, 1), ot


def build_dashboard(employees, records, year, month, now_utc=None):
    """One row per employee; per day: clock-in time, clock-out time, WH, OT.

    Pairs In -> Out chronologically per employee first (up to 20h span),
    then attributes each shift to the calendar date of its Clock In (MYT),
    or Clock Out date for orphan Missing-In punches.

    Miss Clock rules:
    - Unverified 14h auto clock-out: In = actual, Out/WH/OT = 'Miss Clock' (not counted in WH/OT)
    - Missing Out (another In follows, or open In > 14h): In = actual, Out/WH/OT = 'Miss Clock'
    - Missing In (orphan Out with no paired In within 20h): In = 'Miss Clock', Out = actual, WH/OT = 'Miss Clock'
    - Currently working (open In <= 14h as latest punch): In = actual, Out/WH/OT = 'NA'
    """
    days = month_days(year, month)
    max_shift = timedelta(hours=20)
    limit_14h = timedelta(hours=14)
    now_ref = now_utc or datetime.now(timezone.utc)

    per_emp = {
        e["id"]: {
            "name": e["name"],
            "staff_id": e.get("staff_id") or "",
            "labor_type": e.get("labor_type") or "",
            "active": e.get("active", True),
            "lead_priority": e["lead_priority"] if e.get("lead_priority") is not None else 999,
            "recs": [],
            "days": {},
        }
        for e in employees
    }

    for r in records:
        eid = r.get("employee_id")
        if eid in per_emp and r.get("ts"):
            per_emp[eid]["recs"].append(r)

    for eid, info in per_emp.items():
        info["recs"].sort(key=lambda r: (datetime.fromisoformat(r["ts"]), r.get("id") or 0))
        shifts = []
        open_shift = None
        for r in info["recs"]:
            raw = datetime.fromisoformat(r["ts"])
            if raw.tzinfo is None:
                raw = raw.replace(tzinfo=timezone.utc)
            local = raw.astimezone(TZ)
            act = r.get("action")
            note = r.get("note") or ""
            if act == "in":
                if open_shift is not None:
                    open_shift["miss"] = "missing_out"
                    shifts.append(open_shift)
                open_shift = {
                    "in": local, "in_raw": raw,
                    "out": None, "out_raw": None, "out_note": "",
                    "miss": None, "day_date": local.date(),
                }
            elif act == "out":
                if open_shift is not None and raw > open_shift["in_raw"] and (raw - open_shift["in_raw"]) <= max_shift:
                    open_shift["out"] = local
                    open_shift["out_raw"] = raw
                    open_shift["out_note"] = note
                    if is_unverified_auto_out(note):
                        open_shift["miss"] = "auto_14h"
                    shifts.append(open_shift)
                    open_shift = None
                else:
                    if open_shift is not None:
                        open_shift["miss"] = "missing_out"
                        shifts.append(open_shift)
                        open_shift = None
                    # Orphan Clock Out (no matching Clock In within 20h) -> Missing In
                    shifts.append({
                        "in": None, "in_raw": None,
                        "out": local, "out_raw": raw, "out_note": note,
                        "miss": "missing_in", "day_date": local.date(),
                    })
        if open_shift is not None:
            if (now_ref - open_shift["in_raw"]) > limit_14h:
                open_shift["miss"] = "missing_out"
            shifts.append(open_shift)

        for s in shifts:
            day_date = s["day_date"]
            if day_date.year != year or day_date.month != month:
                continue
            key = day_date.isoformat()
            existing = info["days"].get(key)
            if existing is None:
                info["days"][key] = dict(s)
            elif existing["in"] is None and s["in"] is not None:
                # Prefer a shift with a real Clock In over an orphan morning Out on the same date
                info["days"][key] = dict(s)
            elif existing["in"] is not None and s["in"] is None:
                # Keep existing shift with Clock In
                pass
            else:
                if existing["out"] is None and s["out"] is not None:
                    info["days"][key] = dict(s)
                elif existing["out"] is not None and s["out"] is not None:
                    if existing["miss"] is not None and s["miss"] is None:
                        info["days"][key] = dict(s)
                    elif existing["miss"] is None and s["miss"] is None:
                        same_day_split = (existing["out"].date() == day_date and s["out"].date() == day_date)
                        if same_day_split:
                            existing["out"] = s["out"]
                            existing["out_note"] = s["out_note"]
                        elif (s["out"] - s["in"]) > (existing["out"] - existing["in"]):
                            info["days"][key] = dict(s)

    rows = []
    for eid, info in per_emp.items():
        cells = {}  # day_iso -> dict(in, out, wh, ot, miss, miss_type)
        days_present = 0
        miss_count = 0
        miss_dates = []
        total_wh = 0.0
        total_ot = 0.0
        for day in days:
            key = day.isoformat()
            day_label = f"{day.day}-{day.strftime('%b')}"
            d = info["days"].get(key)
            cell = {"in": NA, "out": NA, "wh": NA, "ot": NA, "miss": False, "miss_type": None}
            if d:
                miss_type = d.get("miss")
                if miss_type in ("auto_14h", "missing_out"):
                    days_present += 1
                    miss_count += 1
                    miss_dates.append(day_label)
                    cell = {
                        "in": fmt_time(d["in"]),
                        "out": MISS_CLOCK,
                        "wh": MISS_CLOCK,
                        "ot": MISS_CLOCK,
                        "miss": True,
                        "miss_type": miss_type,
                    }
                elif miss_type == "missing_in":
                    days_present += 1
                    miss_count += 1
                    miss_dates.append(day_label)
                    cell = {
                        "in": MISS_CLOCK,
                        "out": fmt_time(d["out"]),
                        "wh": MISS_CLOCK,
                        "ot": MISS_CLOCK,
                        "miss": True,
                        "miss_type": "missing_in",
                    }
                elif d["in"]:
                    days_present += 1
                    cell["in"] = fmt_time(d["in"])
                    if d["out"] and d["out"] > d["in"]:
                        cell["out"] = fmt_time(d["out"])
                        wh, ot = calc_hours(d["in"], d["out"], d.get("out_note", ""))
                        if wh is not None:
                            cell["wh"] = wh
                            cell["ot"] = ot
                            total_wh += wh
                            total_ot += ot
            cells[key] = cell
        # Include all Active employees, plus Inactive employees who had punches in this month
        is_active = info.get("active", True)
        if not is_active and days_present == 0:
            continue
        display_name = info["name"] if is_active else f"{info['name']} (inactive)"
        rows.append({
            "staff_id": info["staff_id"],
            "name": display_name,
            "labor_type": info["labor_type"],
            "cells": cells,
            "days_present": days_present,
            "miss_count": miss_count,
            "miss_dates": miss_dates,
            "total_wh": round(total_wh, 1),
            "total_ot": round(total_ot, 1),
            "_lead_priority": info.get("lead_priority", 999),
            "_raw_name": info["name"] or "",
        })

    def _labor_rank(lt):
        u = (lt or "").strip().upper()
        if u == "IDL":
            return 0
        if u == "DL":
            return 1
        return 2

    # Unified sort order matching Admin Console: IDL -> DL -> OTHER, then lead_priority, then name
    rows.sort(key=lambda x: (_labor_rank(x["labor_type"]), x["_lead_priority"], x["_raw_name"].lower(), x["_raw_name"]))
    for r in rows:
        r.pop("_lead_priority", None)
        r.pop("_raw_name", None)
    return days, rows


def render_xlsx(year, month, days, rows, path):
    title = f"Attendance Dashboard - {date(year, month, 1).strftime('%B %Y')}"
    wb = Workbook()
    ws = wb.active
    ws.title = "Dashboard"

    thin = Side(style="thin", color="B0B0B0")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    hdr_fill = PatternFill("solid", fgColor="FF1F4E79")
    sub_fill = PatternFill("solid", fgColor="FFD9E2F3")
    zebra_fill = PatternFill("solid", fgColor="FFF8FAFC")
    miss_fill = PatternFill("solid", fgColor="FFFEE2E2")
    hdr_font = Font(bold=True, color="FFFFFF", size=11)
    sub_font = Font(bold=True, color="0F172A", size=9.5)
    data_font = Font(color="0F172A", size=10)
    na_font = Font(color="94A3B8", size=10)
    ot_font = Font(bold=True, color="1D4ED8", size=10)
    miss_font = Font(bold=True, color="B91C1C", size=10)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left_align = Alignment(horizontal="left", vertical="center", wrap_text=True)

    ncols = 3 + 4 * len(days)

    # Row 1: Title merged strictly within A1:C1 so it repeats cleanly with print_title_cols A:C
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=3)
    c = ws.cell(row=1, column=1, value=title)
    c.font = Font(bold=True, size=13, color="1F4E79")
    c.alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[1].height = 28

    # Row 2-3: Fixed left headers merged vertically (A2:A3, B2:B3, C2:C3)
    for ci, h in enumerate(["DL/IDL", "ID", "Name"], start=1):
        ws.merge_cells(start_row=2, start_column=ci, end_row=3, end_column=ci)
        cc = ws.cell(row=2, column=ci, value=h)
        cc.font = hdr_font
        cc.fill = hdr_fill
        cc.alignment = center
        ws.cell(row=3, column=ci).fill = hdr_fill

    # Row 2: Day headers (merged 4 cols each)
    for i, day in enumerate(days):
        col = 4 + i * 4
        ws.merge_cells(start_row=2, start_column=col, end_row=2, end_column=col + 3)
        cc = ws.cell(row=2, column=col, value=f"{day.day}-{day.strftime('%b')}")
        cc.font = hdr_font
        cc.fill = hdr_fill
        cc.alignment = center
        for j in range(1, 4):
            ws.cell(row=2, column=col + j).fill = hdr_fill
    ws.row_dimensions[2].height = 22

    # Row 3: Sub-headers per day
    sub_headers = ("Clock In Time", "Clock Out Time", "Working Hours", "OT")
    for i, day in enumerate(days):
        for j, h in enumerate(sub_headers):
            cc = ws.cell(row=3, column=4 + i * 4 + j, value=h)
            cc.font = sub_font
            cc.fill = sub_fill
            cc.alignment = center
    ws.row_dimensions[3].height = 28

    # Data rows: [Clock In Time][Clock Out Time][Working Hours][OT] per day
    for ri, r in enumerate(rows):
        excel_row = 4 + ri
        is_alt = ri % 2 == 1
        fixed_vals = [r["labor_type"] or NA, r["staff_id"], r["name"]]
        for ci, v in enumerate(fixed_vals, start=1):
            cc = ws.cell(row=excel_row, column=ci, value=v)
            cc.alignment = left_align if ci == 3 else center
            cc.font = na_font if v == NA else data_font
            if is_alt:
                cc.fill = zebra_fill
        for i, day in enumerate(days):
            cell = r["cells"][day.isoformat()]
            base = 4 + i * 4
            has_activity = cell["in"] != NA or cell["out"] != NA
            vals = [cell["in"], cell["out"], cell["wh"], cell["ot"]] if has_activity else [NA, NA, NA, NA]
            for j, v in enumerate(vals):
                cc = ws.cell(row=excel_row, column=base + j, value=v)
                cc.alignment = center
                if v == MISS_CLOCK:
                    cc.font = miss_font
                    cc.fill = miss_fill
                elif v == NA:
                    cc.font = na_font
                    if is_alt:
                        cc.fill = zebra_fill
                elif j == 3 and isinstance(v, (int, float)) and v > 0:
                    cc.font = ot_font
                    if is_alt:
                        cc.fill = zebra_fill
                else:
                    cc.font = data_font
                    if is_alt:
                        cc.fill = zebra_fill
        ws.row_dimensions[excel_row].height = 28 if len(r["name"]) > 24 else 20

    # Borders on table cells (rows 2..lastRow)
    for row in ws.iter_rows(min_row=2, max_row=3 + len(rows), min_col=1, max_col=ncols):
        for cell in row:
            cell.border = border

    # Column widths + freeze + print/PDF page setup
    ws.column_dimensions["A"].width = 10
    ws.column_dimensions["B"].width = 14
    ws.column_dimensions["C"].width = 26
    for i in range(len(days)):
        for j, w in enumerate((14, 14, 12, 11)):
            ws.column_dimensions[get_column_letter(4 + i * 4 + j)].width = w
    ws.freeze_panes = "D4"

    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = max(1, math.ceil(len(days) / 6))
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_title_cols = "A:C"
    ws.print_title_rows = "1:3"
    ws.page_margins.left = 0.25
    ws.page_margins.right = 0.25
    ws.page_margins.top = 0.35
    ws.page_margins.bottom = 0.35
    ws.page_margins.header = 0.15
    ws.page_margins.footer = 0.2
    ws.oddFooter.right.text = "Page &P of &N"

    # ---- Sheet 2: Summary ----
    ws_sum = wb.create_sheet(title="Summary")
    sum_headers = [
        "DL/IDL", "ID", "Name", "Days Present", "Miss Clock",
        "Total Working Hours", "Total OT", "Miss Clock Dates",
    ]
    ws_sum.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(sum_headers))
    st = ws_sum.cell(row=1, column=1, value=f"Attendance Summary - {date(year, month, 1).strftime('%B %Y')}")
    st.font = Font(bold=True, size=13, color="1F4E79")
    st.alignment = Alignment(horizontal="left", vertical="center")
    ws_sum.row_dimensions[1].height = 28

    for ci, h in enumerate(sum_headers, start=1):
        cc = ws_sum.cell(row=2, column=ci, value=h)
        cc.font = hdr_font
        cc.fill = hdr_fill
        cc.alignment = center
    ws_sum.row_dimensions[2].height = 24

    for ri, r in enumerate(rows):
        row_i = 3 + ri
        is_alt = ri % 2 == 1
        miss_cnt = r.get("miss_count", 0)
        miss_dates_str = ", ".join(r.get("miss_dates") or []) if miss_cnt > 0 else "-"
        vals = [
            r["labor_type"] or NA,
            r["staff_id"],
            r["name"],
            r["days_present"],
            miss_cnt,
            r["total_wh"],
            r["total_ot"],
            miss_dates_str,
        ]
        for ci, v in enumerate(vals, start=1):
            cc = ws_sum.cell(row=row_i, column=ci, value=v)
            cc.alignment = left_align if ci in (3, 8) else center
            if ci in (5, 8) and miss_cnt > 0:
                cc.font = miss_font
                cc.fill = miss_fill
            elif v == NA:
                cc.font = na_font
                if is_alt:
                    cc.fill = zebra_fill
            elif ci == 7 and isinstance(v, (int, float)) and v > 0:
                cc.font = ot_font
                if is_alt:
                    cc.fill = zebra_fill
            else:
                cc.font = data_font
                if is_alt:
                    cc.fill = zebra_fill
        ws_sum.row_dimensions[row_i].height = 28 if (len(r["name"]) > 24 or len(miss_dates_str) > 36) else 20

    for row in ws_sum.iter_rows(min_row=2, max_row=2 + len(rows), min_col=1, max_col=len(sum_headers)):
        for cell in row:
            cell.border = border

    for col_l, w in zip(["A", "B", "C", "D", "E", "F", "G", "H"], [10, 14, 26, 14, 13, 20, 12, 34]):
        ws_sum.column_dimensions[col_l].width = w
    ws_sum.freeze_panes = "A3"
    ws_sum.page_setup.orientation = ws_sum.ORIENTATION_LANDSCAPE
    ws_sum.page_setup.paperSize = ws_sum.PAPERSIZE_A4
    ws_sum.page_setup.fitToWidth = 1
    ws_sum.page_setup.fitToHeight = 0
    ws_sum.sheet_properties.pageSetUpPr.fitToPage = True
    ws_sum.print_title_rows = "1:2"

    wb.save(path)
    return title


class _NumberedCanvas(rl_canvas.Canvas):
    def __init__(self, *args, **kwargs):
        self._doc_title = kwargs.pop("doc_title", "")
        self._stamp = kwargs.pop("stamp", "")
        super().__init__(*args, **kwargs)
        self._saved_page_states = []

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        num_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self._draw_chrome(num_pages)
            super().showPage()
        super().save()

    def _draw_chrome(self, page_count):
        pw, ph = self._pagesize
        self.saveState()
        self.setFont("Helvetica-Bold", 12)
        self.setFillColor(colors.HexColor("#1F4E79"))
        self.drawString(20, ph - 28, self._doc_title)
        self.setStrokeColor(colors.HexColor("#1F4E79"))
        self.setLineWidth(1.0)
        self.line(20, ph - 34, pw - 20, ph - 34)
        self.setFont("Helvetica", 7.5)
        self.setFillColor(colors.HexColor("#64748B"))
        self.drawString(20, 14, self._stamp)
        self.drawRightString(pw - 20, 14, f"Page {self._pageNumber} of {page_count}")
        self.restoreState()


def render_pdf(year, month, days, rows, path):
    """Render an A4 Landscape PDF dashboard (Monthly Summary + 5-day-per-page daily breakdown)."""
    title = f"Attendance Dashboard - {date(year, month, 1).strftime('%B %Y')}"
    gen_stamp = f"Generated: {datetime.now(TZ).strftime('%Y-%m-%d %H:%M')} MYT"

    page_w, page_h = landscape(A4)
    usable_w = page_w - 40  # 20pt left + 20pt right margins

    c_navy = colors.HexColor("#1F4E79")
    c_sub = colors.HexColor("#D9E2F3")
    c_zebra = colors.HexColor("#F8FAFC")
    c_dark = colors.HexColor("#0F172A")
    c_mute = colors.HexColor("#94A3B8")
    c_ot = colors.HexColor("#1D4ED8")
    c_miss_bg = colors.HexColor("#FEE2E2")
    c_miss_fg = colors.HexColor("#B91C1C")
    c_grid = colors.HexColor("#CBD5E1")
    c_sep = colors.HexColor("#64748B")

    name_style_sum = ParagraphStyle(
        "NameSum", fontName="Helvetica", fontSize=8, leading=10,
        textColor=c_dark, alignment=TA_LEFT,
    )
    name_style_day = ParagraphStyle(
        "NameDay", fontName="Helvetica", fontSize=6.5, leading=8,
        textColor=c_dark, alignment=TA_LEFT,
    )

    doc = SimpleDocTemplate(
        path,
        pagesize=landscape(A4),
        leftMargin=20,
        rightMargin=20,
        topMargin=42,
        bottomMargin=28,
        title=title,
    )
    story = []

    # ---- Part 1: Monthly Summary ----
    sum_widths = [65, 105, 246.89, 90, 85, 120, 90]
    sum_data = [
        [f"Monthly Summary ({len(rows)} Employees)", "", "", "", "", "", ""],
        ["DL/IDL", "ID", "Name", "Days Present", "Miss Clock", "Total Working Hours", "Total OT"],
    ]
    sum_style = [
        ("SPAN", (0, 0), (-1, 0)),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, 0), 9),
        ("TEXTCOLOR", (0, 0), (-1, 0), c_sep),
        ("ALIGN", (0, 0), (-1, 0), "LEFT"),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 5),
        ("TOPPADDING", (0, 0), (-1, 0), 0),
        ("LEFTPADDING", (0, 0), (-1, 0), 0),
        ("BACKGROUND", (0, 1), (-1, 1), c_navy),
        ("TEXTCOLOR", (0, 1), (-1, 1), colors.white),
        ("FONTNAME", (0, 1), (-1, 1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 1), (-1, 1), 8.5),
        ("ALIGN", (0, 1), (-1, -1), "CENTER"),
        ("VALIGN", (0, 1), (-1, -1), "MIDDLE"),
        ("FONTNAME", (0, 2), (-1, -1), "Helvetica"),
        ("FONTSIZE", (0, 2), (-1, -1), 8),
        ("TEXTCOLOR", (0, 2), (-1, -1), c_dark),
        ("ALIGN", (2, 2), (2, -1), "LEFT"),
        ("LEFTPADDING", (0, 1), (-1, -1), 4),
        ("RIGHTPADDING", (0, 1), (-1, -1), 4),
        ("TOPPADDING", (0, 1), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 1), (-1, -1), 4),
        ("GRID", (0, 1), (-1, -1), 0.4, c_grid),
        ("BOX", (0, 1), (-1, -1), 0.75, c_sep),
    ]
    if not rows:
        sum_data.append(["No employee records for this month.", "", "", "", "", "", ""])
        sum_style.append(("SPAN", (0, 2), (-1, 2)))
        sum_style.append(("TEXTCOLOR", (0, 2), (-1, 2), c_mute))
    else:
        for idx, r in enumerate(rows):
            row_i = 2 + idx
            labor = r["labor_type"] or NA
            miss_cnt = r.get("miss_count", 0)
            sum_data.append([
                labor,
                r["staff_id"] or "-",
                Paragraph(xml_escape(r["name"]), name_style_sum),
                str(r["days_present"]),
                str(miss_cnt),
                str(r["total_wh"]),
                str(r["total_ot"]),
            ])
            if idx % 2 == 1:
                sum_style.append(("BACKGROUND", (0, row_i), (-1, row_i), c_zebra))
            if labor == NA:
                sum_style.append(("TEXTCOLOR", (0, row_i), (0, row_i), c_mute))
            if miss_cnt > 0:
                sum_style.append(("BACKGROUND", (4, row_i), (4, row_i), c_miss_bg))
                sum_style.append(("TEXTCOLOR", (4, row_i), (4, row_i), c_miss_fg))
                sum_style.append(("FONTNAME", (4, row_i), (4, row_i), "Helvetica-Bold"))
            if r["total_ot"] > 0:
                sum_style.append(("TEXTCOLOR", (6, row_i), (6, row_i), c_ot))
                sum_style.append(("FONTNAME", (6, row_i), (6, row_i), "Helvetica-Bold"))

    sum_table = Table(sum_data, colWidths=sum_widths, repeatRows=2, hAlign="LEFT")
    sum_table.setStyle(TableStyle(sum_style))
    story.append(sum_table)

    # ---- Part 2: Daily Detail (5 days per page, never splitting a day) ----
    days_per_page = 5
    left_w = [30, 54, 97]
    day_w = [41, 41, 26, 16]
    sub_hdrs = ["Clock In\nTime", "Clock Out\nTime", "Working\nHours", "OT"]

    for start_idx in range(0, len(days), days_per_page):
        chunk = days[start_idx : start_idx + days_per_page]
        n_days = len(chunk)
        ncols = 3 + 4 * n_days
        story.append(PageBreak())

        d0, d1 = chunk[0], chunk[-1]
        range_label = (
            f"Daily Detail: {d0.day}-{d0.strftime('%b')}"
            + (f" to {d1.day}-{d1.strftime('%b')}" if n_days > 1 else "")
        )

        banner_row = [range_label] + [""] * (ncols - 1)
        date_row = ["DL/IDL", "ID", "Name"]
        sub_row = ["", "", ""]
        for d in chunk:
            date_row.extend([f"{d.day}-{d.strftime('%b')}", "", "", ""])
            sub_row.extend(sub_hdrs)

        tbl_data = [banner_row, date_row, sub_row]
        tbl_style = [
            ("SPAN", (0, 0), (-1, 0)),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, 0), 9),
            ("TEXTCOLOR", (0, 0), (-1, 0), c_sep),
            ("ALIGN", (0, 0), (-1, 0), "LEFT"),
            ("BOTTOMPADDING", (0, 0), (-1, 0), 5),
            ("TOPPADDING", (0, 0), (-1, 0), 0),
            ("LEFTPADDING", (0, 0), (-1, 0), 0),
            ("SPAN", (0, 1), (0, 2)),
            ("SPAN", (1, 1), (1, 2)),
            ("SPAN", (2, 1), (2, 2)),
            ("BACKGROUND", (0, 1), (-1, 1), c_navy),
            ("BACKGROUND", (0, 2), (2, 2), c_navy),
            ("TEXTCOLOR", (0, 1), (-1, 1), colors.white),
            ("TEXTCOLOR", (0, 2), (2, 2), colors.white),
            ("FONTNAME", (0, 1), (-1, 1), "Helvetica-Bold"),
            ("FONTSIZE", (0, 1), (-1, 1), 7.5),
            ("BACKGROUND", (3, 2), (-1, 2), c_sub),
            ("TEXTCOLOR", (3, 2), (-1, 2), c_dark),
            ("FONTNAME", (3, 2), (-1, 2), "Helvetica-Bold"),
            ("FONTSIZE", (3, 2), (-1, 2), 5.6),
            ("LEADING", (3, 2), (-1, 2), 6.8),
            ("ALIGN", (0, 1), (-1, -1), "CENTER"),
            ("VALIGN", (0, 1), (-1, -1), "MIDDLE"),
            ("FONTNAME", (0, 3), (-1, -1), "Helvetica"),
            ("FONTSIZE", (0, 3), (-1, -1), 6.3),
            ("LEADING", (0, 3), (-1, -1), 7.5),
            ("TEXTCOLOR", (0, 3), (-1, -1), c_dark),
            ("ALIGN", (2, 3), (2, -1), "LEFT"),
            ("LEFTPADDING", (0, 1), (-1, -1), 1.5),
            ("RIGHTPADDING", (0, 1), (-1, -1), 1.5),
            ("LEFTPADDING", (2, 3), (2, -1), 3),
            ("RIGHTPADDING", (2, 3), (2, -1), 3),
            ("TOPPADDING", (0, 1), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 1), (-1, -1), 3),
            ("GRID", (0, 1), (-1, -1), 0.4, c_grid),
            ("BOX", (0, 1), (-1, -1), 0.75, c_sep),
        ]
        for di in range(n_days):
            base = 3 + di * 4
            tbl_style.append(("SPAN", (base, 1), (base + 3, 1)))
            tbl_style.append(("LINEBEFORE", (base, 1), (base, -1), 0.75, c_sep))

        if not rows:
            tbl_data.append(["No employee records for this month."] + [""] * (ncols - 1))
            tbl_style.append(("SPAN", (0, 3), (-1, 3)))
            tbl_style.append(("TEXTCOLOR", (0, 3), (-1, 3), c_mute))
        else:
            for idx, r in enumerate(rows):
                row_i = 3 + idx
                labor = r["labor_type"] or NA
                row_cells = [
                    labor,
                    r["staff_id"] or "-",
                    Paragraph(xml_escape(r["name"]), name_style_day),
                ]
                if idx % 2 == 1:
                    tbl_style.append(("BACKGROUND", (0, row_i), (-1, row_i), c_zebra))
                if labor == NA:
                    tbl_style.append(("TEXTCOLOR", (0, row_i), (0, row_i), c_mute))

                for di, d in enumerate(chunk):
                    base = 3 + di * 4
                    cell = r["cells"][d.isoformat()]
                    if cell.get("miss"):
                        in_v = str(cell["in"])
                        out_v = str(cell["out"])
                        row_cells.extend([in_v, out_v, MISS_CLOCK, ""])
                        if in_v == MISS_CLOCK:
                            tbl_style.append(("BACKGROUND", (base, row_i), (base, row_i), c_miss_bg))
                            tbl_style.append(("TEXTCOLOR", (base, row_i), (base, row_i), c_miss_fg))
                            tbl_style.append(("FONTNAME", (base, row_i), (base, row_i), "Helvetica-Bold"))
                        if out_v == MISS_CLOCK:
                            tbl_style.append(("BACKGROUND", (base + 1, row_i), (base + 1, row_i), c_miss_bg))
                            tbl_style.append(("TEXTCOLOR", (base + 1, row_i), (base + 1, row_i), c_miss_fg))
                            tbl_style.append(("FONTNAME", (base + 1, row_i), (base + 1, row_i), "Helvetica-Bold"))
                        tbl_style.append(("SPAN", (base + 2, row_i), (base + 3, row_i)))
                        tbl_style.append(("BACKGROUND", (base + 2, row_i), (base + 3, row_i), c_miss_bg))
                        tbl_style.append(("TEXTCOLOR", (base + 2, row_i), (base + 3, row_i), c_miss_fg))
                        tbl_style.append(("FONTNAME", (base + 2, row_i), (base + 3, row_i), "Helvetica-Bold"))
                    else:
                        has_activity = cell["in"] != NA or cell["out"] != NA
                        vals = [cell["in"], cell["out"], cell["wh"], cell["ot"]] if has_activity else [NA, NA, NA, NA]
                        for j, v in enumerate(vals):
                            col_i = base + j
                            row_cells.append(str(v))
                            if v == NA:
                                tbl_style.append(("TEXTCOLOR", (col_i, row_i), (col_i, row_i), c_mute))
                            elif j == 3 and isinstance(v, (int, float)) and v > 0:
                                tbl_style.append(("TEXTCOLOR", (col_i, row_i), (col_i, row_i), c_ot))
                                tbl_style.append(("FONTNAME", (col_i, row_i), (col_i, row_i), "Helvetica-Bold"))
                tbl_data.append(row_cells)

        col_widths = left_w + day_w * n_days
        tbl = Table(tbl_data, colWidths=col_widths, repeatRows=3, hAlign="LEFT")
        tbl.setStyle(TableStyle(tbl_style))
        story.append(tbl)

    doc.build(
        story,
        canvasmaker=lambda *a, **kw: _NumberedCanvas(*a, doc_title=title, stamp=gen_stamp, **kw),
    )
    return title


def render_html(title, rows):
    esc = lambda s: html_lib.escape(str(s if s is not None else ""))
    missed_emps = [r for r in rows if r.get("miss_count", 0) > 0]
    alert_html = ""
    if missed_emps:
        total_miss = sum(r["miss_count"] for r in missed_emps)
        items = "\n".join(
            f"<li><b>{esc(r['name'])}</b> ({esc(r['staff_id'] or '-')}) — "
            f"<b>{r['miss_count']}</b> Miss Clock ({esc(', '.join(r.get('miss_dates') or []))})</li>"
            for r in missed_emps
        )
        alert_html = f"""\
<div style="background:#FEE2E2;border:1px solid #FCA5A5;border-radius:8px;padding:12px 16px;margin:14px 0;color:#991B1B;">
  <div style="font-weight:bold;font-size:15px;margin-bottom:6px;">⚠️ Miss Clock Alert ({total_miss} issue(s) across {len(missed_emps)} employee(s))</div>
  <ul style="margin:0;padding-left:20px;line-height:1.6;">
    {items}
  </ul>
  <div style="font-size:12px;margin-top:6px;">Working Hours and OT for Miss Clock days are excluded until verified and edited in the Admin Console.</div>
</div>"""

    row_htmls = []
    for r in rows:
        miss_cnt = r.get("miss_count", 0)
        if miss_cnt > 0:
            dates_str = ", ".join(r.get("miss_dates") or [])
            miss_td = (
                f'<td style="background:#FEE2E2;color:#B91C1C;font-weight:bold;text-align:center;">'
                f'{miss_cnt} ({esc(dates_str)})</td>'
            )
        else:
            miss_td = '<td style="text-align:center;">0</td>'
        row_htmls.append(
            f"<tr><td style='text-align:center;'>{esc(r['labor_type'] or NA)}</td>"
            f"<td style='text-align:center;'>{esc(r['staff_id'])}</td>"
            f"<td>{esc(r['name'])}</td>"
            f"<td style='text-align:center;'>{r['days_present']}</td>"
            f"{miss_td}"
            f"<td style='text-align:center;'>{r['total_wh']}</td>"
            f"<td style='text-align:center;'>{r['total_ot']}</td></tr>"
        )
    body_rows = "\n".join(row_htmls) or '<tr><td colspan="7" style="text-align:center;">No records this month</td></tr>'
    return f"""\
<html><body style="font-family:sans-serif;color:#0F172A;">
<h2>📋 {esc(title)}</h2>
<p>See the attached Excel and PDF files for the full daily breakdown.</p>
{alert_html}
<table border="1" cellpadding="8" cellspacing="0" style="border-collapse:collapse;border-color:#CBD5E1;">
<tr style="background:#1F4E79;color:#FFFFFF;"><th>DL/IDL</th><th>ID</th><th>Name</th><th>Days Present</th><th>Miss Clock</th><th>Total Working Hours</th><th>Total OT</th></tr>
{body_rows}
</table>
<p style="color:#888;font-size:12px;margin-top:14px;">Generated automatically by the attendance system. Please do not reply.</p>
</body></html>"""


# ---------- email sending ----------

def send_email(subject, html_body, attachments):
    msg = MIMEMultipart()
    msg["From"] = SMTP_USER
    msg["To"] = REPORT_TO
    if REPORT_CC:
        msg["Cc"] = ", ".join(REPORT_CC)
    msg["Subject"] = Header(subject, "utf-8")
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    for attach_path, attach_name, subtype in attachments:
        with open(attach_path, "rb") as f:
            part = MIMEApplication(
                f.read(),
                Name=attach_name,
                _subtype=subtype,
            )
        part["Content-Disposition"] = f'attachment; filename="{attach_name}"'
        msg.attach(part)

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as s:
        s.starttls()
        s.login(SMTP_USER, SMTP_PASS)
        s.sendmail(SMTP_USER, [REPORT_TO] + REPORT_CC, msg.as_string())


# ---------- main ----------

def main():
    if not all([SUPABASE_URL, SERVICE_KEY, SMTP_USER, SMTP_PASS, REPORT_TO]):
        print("missing required environment variables", file=sys.stderr)
        return 1

    forced = bool(os.environ.get("REPORT_MONTH", "").strip())
    if not forced and not is_first_of_month():
        print("today is not the 1st, skipping (report runs on the 1st for last month)")
        return 0

    year, month = target_month()
    print(f"generating dashboard for {year}-{month:02d}...")

    employees, records = fetch_data(year, month)
    days, rows = build_dashboard(employees, records, year, month)

    xlsx_name = f"attendance-dashboard-{year}-{month:02d}.xlsx"
    pdf_name = f"attendance-dashboard-{year}-{month:02d}.pdf"
    title = render_xlsx(year, month, days, rows, xlsx_name)
    render_pdf(year, month, days, rows, pdf_name)

    html = render_html(title, rows)
    send_email(
        title,
        html,
        [
            (xlsx_name, xlsx_name, "vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            (pdf_name, pdf_name, "pdf"),
        ],
    )

    print(f"sent Excel + PDF to {REPORT_TO}: {len(rows)} employees, {len(days)} days")
    return 0


if __name__ == "__main__":
    sys.exit(main())
