from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import PlainTextResponse, JSONResponse
from typing import Optional, List, Tuple
from zoneinfo import ZoneInfo
from datetime import datetime, date, time, timedelta
from dateutil.relativedelta import relativedelta
import sqlite3, re, os, json

from dotenv import load_dotenv
load_dotenv()

CHANNEL_SECRET = os.getenv("CHANNEL_SECRET", "")
CHANNEL_ACCESS_TOKEN = os.getenv("CHANNEL_ACCESS_TOKEN", "")

if not CHANNEL_SECRET or not CHANNEL_ACCESS_TOKEN:
    print("[WARN] CHANNEL_SECRET or CHANNEL_ACCESS_TOKEN is empty. Fill .env before going live.")

from linebot import LineBotApi, WebhookHandler
from linebot.exceptions import InvalidSignatureError
from linebot.models import MessageEvent, TextMessage, TextSendMessage

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.triggers.date import DateTrigger

from RestrictedPython import compile_restricted
from RestrictedPython import safe_builtins
from RestrictedPython.Eval import default_guarded_getitem
from RestrictedPython.Guards import guarded_iter_unpack_sequence, guarded_unpack_sequence

TZ = ZoneInfo("Asia/Taipei")
app = FastAPI(title="LINE Finance MVP")

DB_PATH = "finance.db"

def db():
    return sqlite3.connect(DB_PATH)

def init_db():
    with db() as conn:
        c = conn.cursor()
        c.execute("""
        CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            t_type TEXT NOT NULL,
            amount INTEGER NOT NULL,
            description TEXT,
            txn_date TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""")
        c.execute("""
        CREATE TABLE IF NOT EXISTS salary_schedules (
            user_id TEXT PRIMARY KEY,
            amount INTEGER NOT NULL,
            day_of_month INTEGER NOT NULL,
            notify_only INTEGER NOT NULL DEFAULT 0,
            next_run TEXT NOT NULL
        )""")
        c.execute("""
        CREATE TABLE IF NOT EXISTS installment_plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            total INTEGER NOT NULL,
            months INTEGER NOT NULL,
            start_date TEXT NOT NULL,
            first_due_date TEXT NOT NULL,
            auto_debit INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )""")
        conn.commit()

init_db()

jobstores = {"default": SQLAlchemyJobStore(url="sqlite:///jobs.sqlite")}
scheduler = AsyncIOScheduler(jobstores=jobstores, timezone=TZ)
scheduler.start()

line_bot_api = LineBotApi(CHANNEL_ACCESS_TOKEN)
handler = WebhookHandler(CHANNEL_SECRET)

def today_local() -> date:
    return datetime.now(TZ).date()

def clamp_day(year: int, month: int, day: int) -> date:
    d = date(year, month, 1)
    d_next = d + relativedelta(months=+1)
    last_day = (d_next - timedelta(days=1)).day
    day = min(day, last_day)
    return date(year, month, day)

def compute_next_salary_date(base: date, day_of_month: int) -> date:
    this = clamp_day(base.year, base.month, day_of_month)
    if base <= this:
        return this
    nxt = base + relativedelta(months=+1)
    return clamp_day(nxt.year, nxt.month, day_of_month)

def split_amounts(total: int, months: int) -> List[int]:
    base = total // months
    rem = total - base * months
    arr = [base] * months
    arr[-1] += rem
    return arr

def add_transaction(user_id: str, t_type: str, amount: int, description: str, when: Optional[date]=None):
    if amount == 0:
        return
    sign = 1 if t_type in ("salary", "adjust_in") else -1
    amt = amount * sign
    with db() as conn:
        c = conn.cursor()
        c.execute("""INSERT INTO transactions (user_id, t_type, amount, description, txn_date, created_at)
                     VALUES (?, ?, ?, ?, ?, ?)""",                  (user_id, t_type, amt, description or "", (when or today_local()).isoformat(), datetime.now(TZ).isoformat()))
        conn.commit()

def get_balance(user_id: str) -> int:
    with db() as conn:
        c = conn.cursor()
        c.execute("SELECT COALESCE(SUM(amount),0) FROM transactions WHERE user_id = ?", (user_id,))
        val = c.fetchone()[0] or 0
        return val

def recent_expense_summary(user_id: str, days: int=30) -> Tuple[int, int]:
    since = today_local() - timedelta(days=days)
    with db() as conn:
        c = conn.cursor()
        c.execute("""SELECT COALESCE(-SUM(amount),0) FROM transactions
                     WHERE user_id=? AND amount<0 AND txn_date>=?""",                  (user_id, since.isoformat()))
        total_spent = c.fetchone()[0] or 0
        c.execute("""SELECT COUNT(*) FROM transactions
                     WHERE user_id=? AND amount<0 AND txn_date>=?""",                  (user_id, since.isoformat()))
        cnt = c.fetchone()[0] or 0
        return total_spent, cnt

def job_salary_deposit(user_id: str):
    with db() as conn:
        c = conn.cursor()
        c.execute("SELECT amount, day_of_month, notify_only, next_run FROM salary_schedules WHERE user_id=?", (user_id,))
        row = c.fetchone()
    if not row: return
    amount, day_of_month, notify_only, next_run = row
    due_date = date.fromisoformat(next_run)
    if not notify_only:
        add_transaction(user_id, "salary", amount, f"每月薪資入帳 ({due_date.isoformat()})", when=due_date)
        text = f"💰 薪資入帳\n日期：{due_date.isoformat()}\n金額：NT${amount:,}\n目前餘額：NT${get_balance(user_id):,}"
    else:
        text = f"💬 薪資提醒（未自動入帳）\n日期：{due_date.isoformat()}\n金額：NT${amount:,}"
    try:
        line_bot_api.push_message(user_id, TextSendMessage(text=text))
    except Exception as e:
        print(f"[ERROR] push_message salary: {e}")
    base = due_date + relativedelta(days=+1)
    nxt = compute_next_salary_date(base, day_of_month)
    with db() as conn:
        c = conn.cursor()
        c.execute("UPDATE salary_schedules SET next_run=? WHERE user_id= ?", (nxt.isoformat(), user_id))
        conn.commit()
    run_dt = datetime.combine(nxt, time(9,0,0), tzinfo=TZ)
    scheduler.add_job(job_salary_deposit, trigger=DateTrigger(run_date=run_dt),
                      args=[user_id], id=f"salary:{user_id}", replace_existing=True)

def schedule_salary(user_id: str, amount: int, day_of_month: int, notify_only: bool=False):
    base = today_local()
    nxt = compute_next_salary_date(base, day_of_month)
    with db() as conn:
        c = conn.cursor()
        c.execute("""INSERT INTO salary_schedules(user_id, amount, day_of_month, notify_only, next_run)
                     VALUES(?,?,?,?,?)
                     ON CONFLICT(user_id) DO UPDATE SET amount=excluded.amount, day_of_month=excluded.day_of_month,
                                                      notify_only=excluded.notify_only, next_run=excluded.next_run
                  """, (user_id, amount, day_of_month, 1 if notify_only else 0, nxt.isoformat()))
        conn.commit()
    run_dt = datetime.combine(nxt, time(9,0,0), tzinfo=TZ)
    scheduler.add_job(job_salary_deposit, trigger=DateTrigger(run_date=run_dt),
                      args=[user_id], id=f"salary:{user_id}", replace_existing=True)

def job_installment_reminder(user_id: str, plan_id: int, nth: int, months: int, amount: int, due_iso: str, auto_debit: bool):
    text = f"分期提醒 #{plan_id}\n第 {nth}/{months} 期 到期日：{due_iso}\n本期金額：約 NT$ {amount:,}"
    if auto_debit:
        add_transaction(user_id, "installment", amount, f"分期 #{plan_id} 第{nth}期 扣款", when=date.fromisoformat(due_iso))
        text += f"\n已自動記帳：-NT${amount:,}\n目前餘額：NT${get_balance(user_id):,}"
    try:
        line_bot_api.push_message(user_id, TextSendMessage(text=text))
    except Exception as e:
        print(f"[ERROR] push_message installment: {e}")

def schedule_installments(plan_id: int, user_id: str, first_due: date, months: int, amounts: List[int], auto_debit: bool):
    for i in range(months):
        due = first_due + relativedelta(months=+i)
        run_dt = datetime.combine(due, time(9,0,0), tzinfo=TZ)
        scheduler.add_job(job_installment_reminder, trigger=DateTrigger(run_date=run_dt),
                          args=[user_id, plan_id, i+1, months, amounts[i], due.isoformat(), auto_debit],
                          id=f"plan:{plan_id}:nth:{i+1}", replace_existing=True)

def cancel_plan_jobs(plan_id: int):
    for job in scheduler.get_jobs():
        if job.id.startswith(f"plan:{plan_id}:"):
            scheduler.remove_job(job.id)

DATE_PATTERNS = [
    r'(\d{4})[/-](\d{1,2})[/-](\d{1,2})',
    r'(\d{4})年(\d{1,2})月(\d{1,2})日',
]

def parse_installment(text: str, today: date):
    m_total = re.search(r'總金額\s*([0-9,]+)', text)
    m_months = re.search(r'分\s*([0-9]+)\s*期', text)
    if not (m_total and m_months): return None
    total = int(m_total.group(1).replace(",", ""))
    months = int(m_months.group(1))
    start = today
    for pat in DATE_PATTERNS:
        m = re.search(pat, text)
        if m:
            y, mth, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            start = date(y, mth, d); break
    first_due_next_month = "下個月" in text or "次月" in text or "隔月" in text
    first_due = (start + relativedelta(months=+1)) if first_due_next_month else start
    auto_debit = ("自動扣款" in text) or ("自動記帳" in text)
    return {"total": total, "months": months, "start": start, "first_due": first_due, "auto_debit": auto_debit}

def parse_salary(text: str):
    if not ("薪水" in text or "入帳" in text): return None
    m_day = re.search(r'每?月?\s*([0-9]{1,2})\s*日', text)
    m_amt = re.search(r'([0-9][0-9,]{2,})', text)
    if not (m_day and m_amt): return None
    day = int(m_day.group(1))
    amount = int(m_amt.group(1).replace(",", ""))
    notify_only = ("提醒" in text and "不" in text) or ("只提醒" in text)
    return {"day": day, "amount": amount, "notify_only": notify_only}

def parse_expense(text: str):
    if not ("花費" in text or "支出" in text or "記帳" in text): return None
    m_amt = re.search(r'([0-9][0-9,]*)', text)
    if not m_amt: return None
    amount = int(m_amt.group(1).replace(",", ""))
    desc = text.split(m_amt.group(0), 1)[-1].strip()
    if desc:
        desc = re.sub(r'^[^\w\u4e00-\u9fa5]+', '', desc)
    return {"amount": amount, "description": desc or "支出"}

def run_plugin(code: str, user_id: str, params: dict) -> str:
    byte_code = compile_restricted(code, filename="<plugin>", mode="exec")
    loc = {}
    allowed_builtins = dict(safe_builtins)
    allowed_builtins["_getiter_"] = iter
    policy = {
        "__builtins__": allowed_builtins,
        "_getattr_": getattr,
        "_setattr_": setattr,
        "_getitem_": default_guarded_getitem,
        "_getiter_": iter,
        "_iter_unpack_sequence_": guarded_iter_unpack_sequence,
        "_unpack_sequence_": guarded_unpack_sequence,
    }
    api = {
        "add_transaction": add_transaction,
        "get_balance": get_balance,
        "schedule_salary": schedule_salary,
    }
    glob = dict(policy)
    glob["api"] = api
    exec(byte_code, glob, loc)
    fn = loc.get("run") or glob.get("run")
    if fn is None: return "插件缺少 run(api, user_id, params)"
    try:
        res = fn(api, user_id, params or {})
        return str(res) if res is not None else "插件執行完成"
    except Exception as e:
        return f"插件執行錯誤：{e}"

@app.post("/callback")
async def callback(request: Request):
    signature = request.headers.get("X-Line-Signature", "")
    body = await request.body()
    body_text = body.decode("utf-8")
    try:
        handler.handle(body_text, signature)
    except InvalidSignatureError:
        raise HTTPException(status_code=400, detail="Invalid signature")
    return PlainTextResponse("OK")

@handler.add(MessageEvent, message=TextMessage)
def handle_message(event: MessageEvent):
    user_id = event.source.user_id
    text = event.message.text.strip()

    if text.startswith("新增功能"):
        m = re.search(r"```python(.*?)```", text, re.S | re.M)
        if not m:
            line_bot_api.reply_message(event.reply_token, TextSendMessage(text="請用 ```python ... ``` 包住功能程式碼，需定義 run(api, user_id, params)"))
            return
        code = m.group(1)
        msg = run_plugin(code, user_id, params={})
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=f"功能結果：\n{msg}"))
        return

    if any(k in text for k in ["查餘額", "餘額", "查帳", "對帳"]):
        bal = get_balance(user_id)
        spent30, cnt = recent_expense_summary(user_id, 30)
        line_bot_api.reply_message(event.reply_token, TextSendMessage(
            text=f"目前餘額：NT${bal:,}\n近30天支出：NT${spent30:,}（{cnt}筆）"
        ))
        return

    exp = parse_expense(text)
    if exp:
        add_transaction(user_id, "expense", exp["amount"], exp["description"])
        bal = get_balance(user_id)
        line_bot_api.reply_message(event.reply_token, TextSendMessage(
            text=f"已記支出：-NT${exp['amount']:,}（{exp['description']}）\n目前餘額：NT${bal:,}"
        ))
        return

    sal = parse_salary(text)
    if sal:
        schedule_salary(user_id, sal["amount"], sal["day"], sal["notify_only"])
        line_bot_api.reply_message(event.reply_token, TextSendMessage(
            text=f"已設定薪水入帳：每月{sal['day']}日 NT${sal['amount']:,}；從下次到期日開始自動（09:00）"
        ))
        return

    if "分期" in text:
        ins = parse_installment(text, today_local())
        if ins:
            with db() as conn:
                c = conn.cursor()
                c.execute("""INSERT INTO installment_plans(user_id, total, months, start_date, first_due_date, auto_debit, created_at)
                             VALUES (?, ?, ?, ?, ?, ?, ?)""",                          (user_id, ins["total"], ins["months"], ins["start"].isoformat(),
                           ins["first_due"].isoformat(), 1 if ins["auto_debit"] else 0, datetime.now(TZ).isoformat()))
                plan_id = c.lastrowid
                conn.commit()
            amounts = split_amounts(ins["total"], ins["months"])
            schedule_installments(plan_id, user_id, ins["first_due"], ins["months"], amounts, ins["auto_debit"])
            line_bot_api.reply_message(event.reply_token, TextSendMessage(
                text=f"已建立分期 #{plan_id}\n總額：NT${ins['total']:,} / {ins['months']}期\n首期到期：{ins['first_due'].isoformat()}\n自動記帳：{'是' if ins['auto_debit'] else '否'}"
            ))
            return

    help_msg = (
        "可用指令：\n"
        "• 設定薪水：例如「設定薪水 每月15日 50000」\n"
        "• 記支出：例如「花費 300 早餐」、「支出200 買書」\n"
        "• 查餘額/查帳/對帳：看餘額與近30天支出\n"
        "• 分期：例如「總金額60000 從今天開始分6期，下個月起通知。自動扣款」\n"
        "• 新增功能：\n"
        "  新增功能```python\n"
        "  def run(api, user_id, params):\n"
        "      api['add_transaction'](user_id, 'adjust_in', 100, '補貼')\n"
        "      return f\"餘額：NT${api['get_balance'](user_id):,}\"\n"
        "  ```\n"
    )
    line_bot_api.reply_message(event.reply_token, TextSendMessage(text=help_msg))

@app.get("/health")
async def health():
    return JSONResponse({"ok": True})
