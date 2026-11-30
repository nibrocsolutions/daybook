"""Dashboard, the next seven days, and the month calendar."""

from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.formatting import greeting, local_day_bounds, today_label, zone
from app.models import Customer, Job, Payment
from app.services.jobs import balance_cents, collectable, month_bounds, net_collected
from app.services.sample import sample_customer_count
from app.web.deps import get_db, require_user
from app.web.rendering import render

router = APIRouter()


def _load_jobs(db: Session, stmt):
    return db.scalars(
        stmt.options(selectinload(Job.customer), selectinload(Job.assignee), selectinload(Job.payments))
    ).all()


@router.get("/")
def dashboard(request: Request, db: Session = Depends(get_db)):
    require_user(request, db)
    from app.models import Shop

    shop_row = db.get(Shop, 1)
    tz_name = shop_row.timezone if shop_row else "America/New_York"
    now_local = datetime.now(zone(tz_name))
    start, end = local_day_bounds(now_local.date(), tz_name)
    today_jobs = _load_jobs(
        db,
        select(Job)
        .where(Job.scheduled_start >= start, Job.scheduled_start < end, Job.status != "cancelled")
        .order_by(Job.scheduled_start),
    )
    behind = _load_jobs(
        db,
        select(Job)
        .where(
            Job.status.in_(("scheduled", "in_progress")),
            Job.scheduled_start.is_not(None),
            Job.scheduled_start < datetime.now(zone(tz_name)).astimezone(start.tzinfo),
        )
        .order_by(Job.scheduled_start)
        .limit(8),
    )
    money_jobs = _load_jobs(
        db,
        select(Job).where(Job.status.in_(("completed", "invoiced"))).order_by(Job.completed_at),
    )
    to_collect = [job for job in money_jobs if collectable(job)]
    to_collect_cents = sum(balance_cents(job) for job in to_collect)
    month_start, month_end = month_bounds(tz_name)
    month_payments = db.scalars(
        select(Payment).where(
            (
                (Payment.received_at >= month_start)
                & (Payment.received_at < month_end)
                & (Payment.status.in_(("succeeded", "refunded")))
            )
            | (
                (Payment.refunded_at >= month_start)
                & (Payment.refunded_at < month_end)
                & (Payment.status == "refunded")
            )
        )
    ).all()
    in_progress = db.scalar(
        select(func.count()).select_from(Job).where(Job.status == "in_progress")
    ) or 0
    open_count = db.scalar(
        select(func.count()).select_from(Job).where(Job.status.in_(("inquiry", "scheduled", "in_progress")))
    ) or 0
    return render(
        request,
        db,
        "dashboard.html",
        greeting=greeting(tz_name),
        today_label=today_label(tz_name),
        today_jobs=today_jobs,
        behind=behind,
        to_collect=to_collect[:6],
        to_collect_count=len(to_collect),
        to_collect_cents=to_collect_cents,
        collected_cents=net_collected(month_payments, month_start, month_end),
        in_progress_count=in_progress,
        open_count=open_count,
        sample_count=sample_customer_count(db),
    )


@router.get("/schedule")
def schedule(request: Request, db: Session = Depends(get_db)):
    require_user(request, db)
    from app.models import Shop

    shop_row = db.get(Shop, 1)
    tz_name = shop_row.timezone if shop_row else "America/New_York"
    today = datetime.now(zone(tz_name)).date()
    week_start, _ = local_day_bounds(today, tz_name)
    week_end = week_start + timedelta(days=7)
    jobs = _load_jobs(
        db,
        select(Job)
        .where(
            Job.scheduled_start >= week_start,
            Job.scheduled_start < week_end,
            Job.status != "cancelled",
        )
        .order_by(Job.scheduled_start),
    )
    buckets = {today + timedelta(days=offset): [] for offset in range(7)}
    for job in jobs:
        if job.scheduled_start is None:
            continue
        local_day = job.scheduled_start.astimezone(zone(tz_name)).date()
        if local_day in buckets:
            buckets[local_day].append(job)
    days = []
    for offset, day in enumerate(buckets):
        if offset == 0:
            label = "Today"
        elif offset == 1:
            label = "Tomorrow"
        else:
            label = f"{day.strftime('%A')}, {day.strftime('%b')} {day.day}"
        days.append({"label": label, "jobs": buckets[day]})
    unscheduled = _load_jobs(
        db,
        select(Job)
        .where(
            Job.scheduled_start.is_(None),
            Job.status.in_(("inquiry", "scheduled", "in_progress", "completed")),
        )
        .order_by(Job.created_at.desc())
        .limit(40),
    )
    return render(request, db, "schedule.html", days=days, unscheduled=unscheduled)


_MONTH = re.compile(r"^(\d{4})-(\d{2})$")
_DAY = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_WEEKDAYS = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")


def _parse_month(value: str | None, today: date) -> tuple[int, int]:
    match = _MONTH.match((value or "").strip())
    if match is None:
        return today.year, today.month
    year, month = int(match.group(1)), int(match.group(2))
    if year < 2000 or year > 2100 or not 1 <= month <= 12:
        return today.year, today.month
    return year, month


def _parse_day(value: str | None) -> date | None:
    match = _DAY.match((value or "").strip())
    if match is None:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


def _month_cells(year: int, month: int) -> list[date]:
    cal = calendar.Calendar(firstweekday=calendar.SUNDAY)
    cells = list(cal.itermonthdates(year, month))
    while len(cells) < 42:
        cells.append(cells[-1] + timedelta(days=1))
    return cells[:42]


def _dot_kinds(jobs) -> list[str]:
    statuses = {job.status for job in jobs}
    dots = []
    if "in_progress" in statuses:
        dots.append("progress")
    if statuses & {"inquiry", "scheduled"}:
        dots.append("scheduled")
    if statuses & {"completed", "invoiced", "paid"}:
        dots.append("done")
    return dots


@router.get("/calendar")
def month_calendar(request: Request, db: Session = Depends(get_db)):
    require_user(request, db)
    from app.models import Shop

    shop_row = db.get(Shop, 1)
    tz_name = shop_row.timezone if shop_row else "America/New_York"
    today = datetime.now(zone(tz_name)).date()
    year, month = _parse_month(request.query_params.get("month"), today)
    cells = _month_cells(year, month)
    chosen = _parse_day(request.query_params.get("day"))
    if chosen not in cells:
        chosen = today if today in cells else date(year, month, 1)
    start, _ = local_day_bounds(cells[0], tz_name)
    _, end = local_day_bounds(cells[-1], tz_name)
    jobs = _load_jobs(
        db,
        select(Job)
        .where(Job.scheduled_start >= start, Job.scheduled_start < end, Job.status != "cancelled")
        .order_by(Job.scheduled_start),
    )
    by_day: dict[date, list] = {day: [] for day in cells}
    for job in jobs:
        if job.scheduled_start is None:
            continue
        local_day = job.scheduled_start.astimezone(zone(tz_name)).date()
        if local_day in by_day:
            by_day[local_day].append(job)
    month_key = f"{year:04d}-{month:02d}"
    grid = []
    for day in cells:
        count = len(by_day[day])
        if count == 1:
            summary = "1 job"
        elif count:
            summary = f"{count} jobs"
        else:
            summary = "no jobs"
        grid.append(
            {
                "iso": day.isoformat(),
                "number": day.day,
                "outside": day.month != month,
                "today": day == today,
                "selected": day == chosen,
                "href": f"/calendar?month={month_key}&day={day.isoformat()}",
                "dots": _dot_kinds(by_day[day]),
                "label": f"{day.strftime('%A')}, {day.strftime('%B')} {day.day}, {day.year}, {summary}",
            }
        )
    prev_year, prev_month = _shift_month(year, month, -1)
    next_year, next_month = _shift_month(year, month, 1)
    return render(
        request,
        db,
        "calendar.html",
        month_title=f"{calendar.month_name[month]} {year}",
        weekdays=_WEEKDAYS,
        grid=grid,
        selected_label=chosen.strftime("%A, %B ") + str(chosen.day) + chosen.strftime(", %Y"),
        selected_jobs=by_day[chosen],
        prev_href=f"/calendar?month={prev_year:04d}-{prev_month:02d}&day={date(prev_year, prev_month, 1).isoformat()}",
        next_href=f"/calendar?month={next_year:04d}-{next_month:02d}&day={date(next_year, next_month, 1).isoformat()}",
        today_href=f"/calendar?month={today:%Y-%m}&day={today.isoformat()}",
    )
