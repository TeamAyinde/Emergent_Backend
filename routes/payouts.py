"""Promoter payouts: weekly or every-2-weeks automatic payouts + month-by-month earnings history."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Annotated, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from server import WITHDRAWAL_FEE, create_withdrawal, current_user, db

router = APIRouter(prefix="/api")
UserDep = Annotated[dict, Depends(current_user)]
PAYOUT_EVERY_S = 3600
MIN_PAYOUT = WITHDRAWAL_FEE + 1  # never send a payout that is mostly fee
GAP = {"weekly": timedelta(days=6), "biweekly": timedelta(days=13)}  # payouts run on Mondays (UTC)
log = logging.getLogger("payouts")


def _aware(d: Optional[datetime]) -> Optional[datetime]:
    return d if d is None or d.tzinfo else d.replace(tzinfo=timezone.utc)


def next_payout(schedule: str, last: Optional[datetime], now: Optional[datetime] = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    monday = day + timedelta(days=(7 - day.weekday()) % 7)
    if monday < now and monday.date() != now.date():
        monday += timedelta(days=7)
    last = _aware(last)
    while last and monday - last < GAP[schedule]:
        monday += timedelta(days=7)
    return monday


def _due(u: dict, now: datetime, field: str = "last_payout_at") -> bool:
    last = _aware(u.get(field))
    return now.weekday() == 0 and (not last or now - last >= GAP[u.get("payout_schedule") or "weekly"])


async def _earned_since(uid: str, since: Optional[datetime]) -> dict:
    """Ladies / tickets / tables earned since the last payout (or ever)."""
    when = {"created_at": {"$gt": since}} if since else {}
    out = {"ladies": [0, 0.0], "tickets": [0, 0.0], "tables": [0, 0.0]}
    async for r in db.promoter_ledger.aggregate([{"$match": {"promoter_id": uid, **when}},
                                                 {"$group": {"_id": "$kind", "n": {"$sum": 1}, "a": {"$sum": "$amount"}}}]):
        k = {"ladies": "ladies", "table": "tables"}.get(r["_id"])
        if k:
            out[k] = [r["n"], r["a"]]
    async for r in db.tickets.aggregate([{"$match": {"promoter_id": uid, **when}},
                                         {"$group": {"_id": None, "q": {"$sum": "$quantity"}, "e": {"$sum": "$promoter_earning"}}}]):
        out["tickets"] = [r["q"], r["e"] or 0.0]
    return out


def payout_html(name: str, earned: dict, sent: Optional[dict], balance: float, next_day: datetime) -> str:
    from html import escape

    from services.emailer import EMAIL_FROM_NAME

    rows = "".join(
        f'<tr><td style="padding:6px 16px 6px 0">{label}</td><td style="padding:6px 16px 6px 0">{n}</td>'
        f'<td style="padding:6px 0;font-weight:bold">${a:,.2f}</td></tr>'
        for label, (n, a) in (("Ladies guest list", earned["ladies"]), ("Tickets", earned["tickets"]), ("Tables &amp; bottles", earned["tables"])))
    total = sum(a for _, a in earned.values())
    if sent:
        head = "Your payout is on its way" if sent["status"] == "paid" else "Your payout is processing"
        lead = (f'<p>We sent <strong>${sent["net"]:,.2f}</strong> to your bank '
                f'(${sent["withdrawn"]:,.2f} minus the ${sent["fee"]:,.2f} payout fee).</p>')
    else:
        head = "You have earnings waiting"
        lead = (f"<p>You have <strong>${balance:,.2f}</strong> in your Nocturne wallet. Connect your bank under "
                "Profile &rarr; Payout settings so your next payout arrives automatically.</p>")
    return (
        '<table role="presentation" width="100%"><tr><td style="padding:24px;font-family:Arial,sans-serif;color:#111">'
        f'<h2 style="margin:0 0 12px">{head}</h2><p>Hi {escape(name.split(" ")[0])},</p>{lead}'
        '<p style="margin:16px 0 4px;font-weight:bold">Earned since your last payout</p>'
        f'<table role="presentation" style="border-collapse:collapse">{rows}'
        f'<tr><td style="padding:6px 16px 6px 0;border-top:1px solid #ddd">Total</td><td style="border-top:1px solid #ddd"></td>'
        f'<td style="padding:6px 0;border-top:1px solid #ddd;font-weight:bold">${total:,.2f}</td></tr></table>'
        f'<p>Next payout day: <strong>{next_day.strftime("%A, %B %d")}</strong>.</p>'
        f'<p style="font-size:12px;color:#888;margin-top:24px">Sent by {escape(EMAIL_FROM_NAME)}. Turn off payout emails under '
        "Profile &rarr; Notifications.</p></td></tr></table>")


async def _payout_email(u: dict, since: Optional[datetime], sent: Optional[dict], now: datetime) -> None:
    if not u.get("email") or not (u.get("email_prefs") or {}).get("payouts", True):
        return
    from routes.notify import background  # noqa: E402
    from services.emailer import send_email  # noqa: E402

    earned = await _earned_since(u["id"], _aware(since))
    sched = u.get("payout_schedule") or "weekly"
    subject = (f"Payout sent: ${sent['net']:,.2f}" if sent else f"${u['wallet_balance']:,.2f} waiting — connect your bank")
    html = payout_html(u.get("full_name") or "there", earned, sent, float(u.get("wallet_balance", 0)),
                       next_payout(sched, now + timedelta(minutes=1), now + timedelta(minutes=1)))
    background(send_email(to=u["email"], subject=subject, html=html))


async def run_payouts(now: Optional[datetime] = None) -> int:
    """Pays every promoter whose payout day has come and emails them a statement; promoters without a bank
    get a reminder instead. Safe to call repeatedly (claims each user first)."""
    now = now or datetime.now(timezone.utc)
    paid = 0
    async for u in db.users.find({"role": "promoter", "wallet_balance": {"$gte": MIN_PAYOUT}}, {"_id": 0}):
        # no bank yet: a reminder on payout day (tracked separately so the statement window stays intact)
        field = "last_payout_at" if u.get("stripe_payouts_enabled") else "last_reminder_at"
        if not _due(u, now, field):
            continue
        claim = await db.users.update_one({"id": u["id"], field: u.get(field)}, {"$set": {field: now}})
        if not claim.modified_count:
            continue  # another worker took it
        if field == "last_reminder_at":
            await _payout_email(u, u.get("last_payout_at"), None, now)  # balance stays in the wallet
            continue
        try:
            sent = await create_withdrawal(u, float(u["wallet_balance"]), scheduled=True)
            await _payout_email(u, u.get("last_payout_at"), sent, now)
            paid += 1
        except Exception as exc:
            # nothing was sent: release the claim so the next run retries
            await db.users.update_one({"id": u["id"], "last_payout_at": now}, {"$set": {"last_payout_at": u.get("last_payout_at")}})
            if not isinstance(exc, HTTPException):
                log.exception("scheduled payout failed for %s", u["id"])
    return paid


async def payout_loop() -> None:
    while True:
        try:
            await run_payouts()
        except Exception:
            log.exception("payout loop")
        await asyncio.sleep(PAYOUT_EVERY_S)


class ScheduleIn(BaseModel):
    schedule: Literal["weekly", "biweekly"]


class MonthRow(BaseModel):
    month: str  # YYYY-MM
    ladies: int
    ladies_earnings: float
    tickets: int
    ticket_earnings: float
    tables: int
    table_earnings: float
    total: float
    paid_out: float


class PayoutRow(BaseModel):
    id: str
    amount: float
    net: float
    status: str
    scheduled: bool
    created_at: datetime


class PayoutsOut(BaseModel):
    schedule: Literal["weekly", "biweekly"]
    next_payout: datetime
    balance: float
    bank_connected: bool
    months: List[MonthRow]
    payouts: List[PayoutRow]


def _promoter(user: dict) -> None:
    if user["role"] not in ("promoter", "admin"):
        raise HTTPException(403, "Promoters only")


@router.put("/promoter/payout-schedule")
async def set_schedule(body: ScheduleIn, user: UserDep):
    _promoter(user)
    await db.users.update_one({"id": user["id"]}, {"$set": {"payout_schedule": body.schedule}})
    return {"schedule": body.schedule, "next_payout": next_payout(body.schedule, user.get("last_payout_at"))}


@router.get("/promoter/payouts", response_model=PayoutsOut)
async def my_payouts(user: UserDep):
    _promoter(user)
    uid = user["id"]
    month = {"$dateToString": {"format": "%Y-%m", "date": "$created_at"}}
    rows: dict = {}

    def row(m: str) -> dict:
        return rows.setdefault(m, {"month": m, "ladies": 0, "ladies_earnings": 0.0, "tickets": 0, "ticket_earnings": 0.0,
                                   "tables": 0, "table_earnings": 0.0, "paid_out": 0.0})

    async for r in db.promoter_ledger.aggregate([{"$match": {"promoter_id": uid}},
                                                 {"$group": {"_id": {"m": month, "k": "$kind"}, "n": {"$sum": 1}, "a": {"$sum": "$amount"}}}]):
        k = r["_id"]["k"]
        if k in ("ladies", "table"):
            x = row(r["_id"]["m"])
            x["ladies" if k == "ladies" else "tables"] += r["n"]
            x[f"{'ladies' if k == 'ladies' else 'table'}_earnings"] += r["a"]
    async for r in db.tickets.aggregate([{"$match": {"promoter_id": uid, "created_at": {"$type": "date"}}},
                                         {"$group": {"_id": month, "q": {"$sum": "$quantity"}, "e": {"$sum": "$promoter_earning"}}}]):
        x = row(r["_id"])
        x["tickets"] += r["q"]
        x["ticket_earnings"] += r["e"] or 0
    async for r in db.withdrawals.aggregate([{"$match": {"user_id": uid, "status": "paid", "created_at": {"$type": "date"}}},
                                             {"$group": {"_id": month, "a": {"$sum": "$net"}}}]):
        row(r["_id"])["paid_out"] += r["a"]
    months = []
    for m in sorted(rows, reverse=True)[:12]:
        x = rows[m]
        x["total"] = x["ladies_earnings"] + x["ticket_earnings"] + x["table_earnings"]
        months.append(MonthRow(**{k: round(v, 2) if isinstance(v, float) else v for k, v in x.items()}))
    pays = await db.withdrawals.find({"user_id": uid}, {"_id": 0}).sort("created_at", -1).to_list(20)
    sched = user.get("payout_schedule") or "weekly"
    return PayoutsOut(schedule=sched, next_payout=next_payout(sched, user.get("last_payout_at")),
                      balance=round(user.get("wallet_balance", 0), 2), bank_connected=bool(user.get("stripe_payouts_enabled")),
                      months=months, payouts=[PayoutRow(id=p["id"], amount=p["amount"], net=p["net"], status=p["status"],
                                                        scheduled=bool(p.get("scheduled")), created_at=p["created_at"]) for p in pays])


@router.get("/promoter/statement.csv")
async def yearly_statement(user: UserDep, year: Optional[int] = None):
    """Year-end earnings statement for taxes: month by month, totals, then every payout."""
    import csv
    import io

    from fastapi.responses import Response

    _promoter(user)
    y = year or datetime.now(timezone.utc).year
    if not 2020 <= y <= 2100:
        raise HTTPException(400, "Unknown year")
    start, end = datetime(y, 1, 1, tzinfo=timezone.utc), datetime(y + 1, 1, 1, tzinfo=timezone.utc)
    uid = user["id"]
    rng = {"created_at": {"$gte": start, "$lt": end}}
    month = {"$dateToString": {"format": "%m", "date": "$created_at"}}
    m = {f"{i:02d}": {"ladies": 0, "ladies_e": 0.0, "tickets": 0, "tickets_e": 0.0, "tables": 0, "tables_e": 0.0, "paid": 0.0} for i in range(1, 13)}
    async for r in db.promoter_ledger.aggregate([{"$match": {"promoter_id": uid, **rng}},
                                                 {"$group": {"_id": {"m": month, "k": "$kind"}, "n": {"$sum": 1}, "a": {"$sum": "$amount"}}}]):
        k = {"ladies": "ladies", "table": "tables"}.get(r["_id"]["k"])
        if k:
            m[r["_id"]["m"]][k] += r["n"]
            m[r["_id"]["m"]][f"{k}_e"] += r["a"]
    async for r in db.tickets.aggregate([{"$match": {"promoter_id": uid, **rng}},
                                         {"$group": {"_id": month, "q": {"$sum": "$quantity"}, "e": {"$sum": "$promoter_earning"}}}]):
        m[r["_id"]]["tickets"] += r["q"]
        m[r["_id"]]["tickets_e"] += r["e"] or 0
    pays = await db.withdrawals.find({"user_id": uid, **rng}, {"_id": 0}).sort("created_at", 1).to_list(None)
    for p in pays:
        if p["status"] == "paid":
            m[_aware(p["created_at"]).strftime("%m")]["paid"] += p["net"]

    buf = io.StringIO()
    w = csv.writer(buf)
    name = (user.get("full_name") or "").lstrip("=+-@")
    w.writerow([f"Nocturne promoter earnings statement {y}"])
    w.writerow(["Promoter", name, "Email", user["email"]])
    w.writerow([])
    w.writerow(["Month", "Ladies checked in", "Ladies earnings (USD)", "Tickets sold", "Ticket earnings (USD)",
                "Tables booked", "Table earnings (USD)", "Total earned (USD)", "Paid to bank (USD)"])
    tot = {k: 0.0 for k in ("ladies", "ladies_e", "tickets", "tickets_e", "tables", "tables_e", "paid")}
    for key in sorted(m):
        r = m[key]
        for k in tot:
            tot[k] += r[k]
        w.writerow([datetime(y, int(key), 1).strftime("%B"), r["ladies"], f"{r['ladies_e']:.2f}", r["tickets"], f"{r['tickets_e']:.2f}",
                    r["tables"], f"{r['tables_e']:.2f}", f"{r['ladies_e'] + r['tickets_e'] + r['tables_e']:.2f}", f"{r['paid']:.2f}"])
    w.writerow(["TOTAL", int(tot["ladies"]), f"{tot['ladies_e']:.2f}", int(tot["tickets"]), f"{tot['tickets_e']:.2f}", int(tot["tables"]),
                f"{tot['tables_e']:.2f}", f"{tot['ladies_e'] + tot['tickets_e'] + tot['tables_e']:.2f}", f"{tot['paid']:.2f}"])
    w.writerow([])
    w.writerow(["Payouts", "Date", "Gross (USD)", "Fee (USD)", "Net (USD)", "Status", "Type"])
    for p in pays:
        w.writerow(["", _aware(p["created_at"]).strftime("%Y-%m-%d"), f"{p['amount']:.2f}", f"{p['fee']:.2f}", f"{p['net']:.2f}",
                    "Sent" if p["status"] == "paid" else "Processing", "Scheduled" if p.get("scheduled") else "Manual"])
    w.writerow([])
    w.writerow(["This statement summarises your Nocturne earnings for your records; it is not tax advice."])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="nocturne-earnings-{y}.csv"'})
