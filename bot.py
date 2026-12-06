import asyncio
import base64
import calendar
from datetime import date, datetime, timedelta
import hashlib
from html import escape as h
import io
import json
import os
import random
import re
import socket
import threading
import urllib.request
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, types
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    InlineKeyboardButton as IBtn,
    InlineKeyboardMarkup as IMarkup,
    KeyboardButton as KBtn,
    ReplyKeyboardMarkup as RMarkup,
)
from aiohttp import web
import aiohttp
from dotenv import load_dotenv
from google import genai
from google.genai import types as genai_types
import gspread

# =====================================================================
# 1. КОНФИГУРАЦИЯ И РАЗГРАНИЧЕНИЕ ПРАВ (.ENV И /disa2026)
# =====================================================================

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "").strip()

DEFAULT_SHEET = "1IjR1yXggPyOiziDKMiQ7GJSijbc8bVbxuMiKCnUGYAA"
DEFAULT_FOLDER = "13ze6D8nDnjGtZ7QDOQAr5iZnyrVnLcEH"

SPREADSHEET_ID = (os.getenv("SPREADSHEET_ID") or DEFAULT_SHEET).strip()
RECEIPTS_FOLDER_ID = (os.getenv("RECEIPTS_FOLDER_ID") or DEFAULT_FOLDER).strip()

ADMIN_PASSWORD = (os.getenv("ADMIN_PASSWORD") or "disa2026").strip()
MANAGER_PASSWORD = (os.getenv("MANAGER_PASSWORD") or "disa_manager").strip()

# Доступ к ФИНАНСАМ и правам Главного Админа — СТРОГО только по ID из ADMIN_IDS в .env
RAW_ADMINS = os.getenv("ADMIN_IDS", "").strip()
ENV_ADMIN_IDS = frozenset(
    int(x.strip()) for x in re.split(r"[,\s]+", RAW_ADMINS) if x.strip().isdigit()
)

TZ_ASTANA = ZoneInfo("Asia/Almaty")
SHIFT_INTERVAL_H = 6       # Каждые 6 часов смены — проверка продления и начисление обеденных
SHIFT_TIMEOUT_H = 5        # 5 часов на подтверждение продления смены после отметки 6 ч.
MEAL_AMOUNT = float(os.getenv("MEAL_AMOUNT") or 2500.0)

PAYMENT_NOTICE_HTML = (
    "<blockquote>⚠️ <b>Внимание: оплата производится с 1 по 5 и с 16 по 20 число.</b></blockquote>"
)

DUTY_ROLES = [
    ("pult", "Пультовая"),
    ("duty", "Дежурство"),
    ("light", "Пропись света"),
    ("stageman", "Стейджмен"),
]
DUTY_CODE_TO_NAME = {code: name for code, name in DUTY_ROLES}
DEFAULT_DUTY_RATES = {
    "Пультовая": 50000.0,
    "Дежурство": 25000.0,
    "Пропись света": 15000.0,
    "Стейджмен": 10000.0,
}

tg_session = AiohttpSession(timeout=90.0)
if hasattr(tg_session, "_connector_init") and isinstance(tg_session._connector_init, dict):
  tg_session._connector_init["family"] = socket.AF_INET
  tg_session._connector_init["force_close"] = True

bot = Bot(token=BOT_TOKEN, session=tg_session)
dp = Dispatcher(storage=MemoryStorage())

ai_client = genai.Client(
    api_key=GEMINI_KEY,
    http_options={"api_version": "v1beta"},
)

gc = gspread.service_account(
    filename="credentials.json",
    scopes=[
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ],
)
spreadsheet = gc.open_by_key(SPREADSHEET_ID)
sheets_lock = threading.RLock()

managers = set()                    # Доступ к управлению сменами (/disa2026 или роль в таблице)
password_managers = set()           # Менеджеры, вошедшие по паролю (не затираются при sync)
staff_personal_expanded = set()     # ID руководителей, у которых сейчас открыто «Личное меню»
emp_cache = {}
duty_rates_cache = {}               # {uid_or_name: {"Пультовая": float, ...}}
active_shifts = {}
shift_extend_locks = {}             # {uid: asyncio.Lock()}
pending_receipt_batches = {}        # {batch_id: {"uid": ..., "emp": ..., "items": [...], "as_personal": bool}}
media_group_buffers = {}
media_group_tasks = {}
pending_shifts = {}
pending_meal_requests = {}
pending_duties = {}
pending_payouts = {}                # {pid: {"emp": str, "debt": float}}
waiting_reqs = set()
last_gemini_error = ""

MONTHS_RU = [
    "", "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
]

NAV_BTNS = {
    "⚙️ Управление", "⚡ Быстрый расход", "💸 Взаиморасчеты", "⏱ Смены онлайн",
    "➕ Пополнить кассу", "📊 Отчёт за период", "👤 Личное меню", "🔽 Свернуть личное",
    "⏱ Моя смена", "🔴 Завершить смену", "🎛 Дежурство",
    "🍔 Запросить обед", "🚕 Такси", "🧾 Прочие расходы",
    "💰 Мой баланс", "💳 Реквизиты",
}


class Form(StatesGroup):
  shift_comment = State()
  retro_time = State()
  retro_comment = State()
  retro_full_time = State()
  retro_full_comment = State()
  end_by_time = State()
  meal_comment = State()
  duty_comment = State()
  duty_edit_rate = State()
  admin_topup = State()
  fast_expense = State()
  custom_payout = State()
  advance_amount = State()


def now_astana() -> datetime:
  return datetime.now(TZ_ASTANA)


def get_pay_period(dt: datetime | date) -> str:
  m_name = MONTHS_RU[dt.month]
  half = "01-15" if dt.day <= 15 else f"16-{calendar.monthrange(dt.year, dt.month)[1]}"
  return f"{m_name} {dt.year} ({half})"


def get_previous_pay_period(dt: datetime | date) -> str:
  if dt.day <= 15:
    prev_last_day = date(dt.year, dt.month, 1) - timedelta(days=1)
    m_name = MONTHS_RU[prev_last_day.month]
    return f"{m_name} {prev_last_day.year} (16-{prev_last_day.day})"
  m_name = MONTHS_RU[dt.month]
  return f"{m_name} {dt.year} (01-15)"


def get_pay_period_from_str(date_str: str) -> str:
  try:
    dt = datetime.strptime(date_str.strip(), "%d.%m.%Y").date()
    return get_pay_period(dt)
  except ValueError:
    return get_pay_period(now_astana())


def is_admin(uid: int) -> bool:
  return uid in ENV_ADMIN_IDS


def is_staff_lead(uid: int) -> bool:
  return uid in ENV_ADMIN_IDS or uid in managers


def is_personal_mode(uid: int) -> bool:
  if not is_staff_lead(uid):
    return True
  return uid in staff_personal_expanded


def parse_kzt(val: str | float | int) -> float:
  if isinstance(val, (int, float)):
    return float(val)
  try:
    cleaned = re.sub(r"[^\d.-]", "", str(val).replace(",", "."))
    return float(cleaned) if cleaned and cleaned not in ("-", ".", "-.") else 0.0
  except ValueError:
    return 0.0


def row_total_kzt(r: list) -> float:
  taxi_v = parse_kzt(r[4]) if len(r) > 4 else 0.0
  meal_v = parse_kzt(r[5]) if len(r) > 5 else 0.0
  other_v = parse_kzt(r[6]) if len(r) > 6 else 0.0
  if len(r) > 7 and str(r[7]).strip():
    val = parse_kzt(r[7])
    if val != 0.0 or (taxi_v == 0.0 and meal_v == 0.0 and other_v == 0.0):
      return val
  return taxi_v + meal_v + other_v


def clean_sheet_comment(text: str, max_len: int = 220) -> str:
  cleaned = re.sub(r"[\r\n]+", " ", str(text or "")).replace('"', "«").strip()
  return cleaned[:max_len]


def safe_sheet_text(text: str) -> str:
  s = clean_sheet_comment(text, max_len=500)
  return f"'{s}" if s.startswith(("=", "+", "-", "@")) else s


def extract_leading_amount_and_note(text: str, default_note: str = "") -> tuple[float, str]:
  """Извлекает сумму в начале или конце строки и остальной текст как комментарий."""
  raw = text.strip()
  m = re.match(r"^\s*(\d[\d\s]*(?:[.,]\d+)?)\s*(?:тг|тенге|₸|т\b)?\s*(.*)$", raw, flags=re.IGNORECASE)
  if m:
    num_str = re.sub(r"\s+", "", m.group(1)).replace(",", ".")
    try:
      amt = float(num_str)
    except ValueError:
      amt = 0.0
    if amt > 0:
      note = m.group(2).strip(" -—:;,.") or default_note
      return amt, note

  m_end = re.match(r"^(.*?)\s+(\d[\d\s]*(?:[.,]\d+)?)\s*(?:тг|тенге|₸|т\b)?\s*$", raw, flags=re.IGNORECASE)
  if m_end:
    num_str = re.sub(r"\s+", "", m_end.group(2)).replace(",", ".")
    try:
      amt = float(num_str)
    except ValueError:
      amt = 0.0
    if amt > 0:
      note = m_end.group(1).strip(" -—:;,.") or default_note
      return amt, note

  return 0.0, raw or default_note


def fmt_kzt(val: float | int) -> str:
  num = round(float(val or 0))
  return f"{num:,}".replace(",", " ") + " ₸"


def parse_single_time(text: str, base_date: date) -> datetime | None:
  """Распознаёт время с точностью до минуты ('15 28', '15:28', '15.28', '1528', '15ч 28м', '6 вечера')."""
  raw_low = text.strip().lower()
  if "назад" in raw_low:
    return None

  is_evening = bool(re.search(r"\b(вечера|дня)\b", raw_low))
  is_night = bool(re.search(r"\bночи\b", raw_low))

  cleaned = re.sub(r"\b(в|с|от|со|до|по)\b", " ", raw_low)
  cleaned = re.sub(
      r"(\d)\s*(?:ч|час|часов|часа|утра|вечера|дня|ночи)\b", r"\1 ", cleaned
  )
  cleaned = re.sub(r"(\d)\s*(?:м|мин|минут|минуты)\b", r"\1", cleaned)
  cleaned = re.sub(r"\s+", " ", cleaned).strip()

  h, mn = None, None
  m = re.search(r"\b(\d{1,2})[:.,\s]+(\d{1,2})\b", cleaned)
  if m:
    h, mn = int(m.group(1)), int(m.group(2))
  else:
    m4 = re.search(r"\b(\d{2})(\d{2})\b", cleaned)
    if m4:
      h, mn = int(m4.group(1)), int(m4.group(2))
    else:
      mh = re.search(r"\b(\d{1,2})\b", cleaned)
      if mh:
        h, mn = int(mh.group(1)), 0

  if h is None or mn is None or not (0 <= h <= 23 and 0 <= mn <= 59):
    return None

  if is_evening and 1 <= h <= 11:
    h += 12
  elif is_night and h == 12:
    h = 0

  return datetime(
      base_date.year,
      base_date.month,
      base_date.day,
      h,
      mn,
      0,
      tzinfo=TZ_ASTANA,
  )


def parse_time_range(text: str, base_date: date) -> tuple[datetime | None, datetime | None]:
  """Распознаёт интервалы с переходом через полночь ('22:00 - 04:00', 'с 21 до 3', '06:30 - 19:15')."""
  cleaned = text.strip().lower()
  cleaned = re.sub(r"\b(с|от|со)\b", " ", cleaned)
  parts = re.split(r"\s*(?:до|по|-|—|–)\s*", cleaned.strip())
  parts = [p.strip() for p in parts if p.strip()]
  if len(parts) < 2:
    return None, None

  start_dt = parse_single_time(parts[0], base_date)
  end_dt = parse_single_time(parts[1], base_date)
  if not start_dt or not end_dt or end_dt == start_dt:
    return None, None

  if end_dt < start_dt:
    end_dt += timedelta(days=1)

  return start_dt, end_dt


def is_night_ride(receipt_time: str) -> bool:
  match = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", str(receipt_time or ""))
  if match:
    hour = int(match.group(1))
    return hour >= 22 or hour < 7
  return False


async def download_photo_bytes(photo: types.PhotoSize, retries: int = 3) -> bytes:
  last_err = None
  for attempt in range(1, retries + 1):
    try:
      buf = io.BytesIO()
      file_info = await bot.get_file(photo.file_id, request_timeout=60)
      await bot.download_file(file_info.file_path, destination=buf, timeout=60)
      return buf.getvalue()
    except TelegramNetworkError as e:
      last_err = e
      if attempt < retries:
        await asyncio.sleep(1.5 * attempt)
  raise last_err


async def download_document_bytes(doc: types.Document, retries: int = 3) -> bytes:
  last_err = None
  for attempt in range(1, retries + 1):
    try:
      buf = io.BytesIO()
      file_info = await bot.get_file(doc.file_id, request_timeout=60)
      await bot.download_file(file_info.file_path, destination=buf, timeout=60)
      return buf.getvalue()
    except TelegramNetworkError as e:
      last_err = e
      if attempt < retries:
        await asyncio.sleep(1.5 * attempt)
  raise last_err


# =====================================================================
# 2. ИИ (GEMINI OCR) И GOOGLE ДИСК
# =====================================================================


async def ask_gemini_direct_rest(img_bytes: bytes, prompt: str, mime_type: str = "image/jpeg") -> dict | None:
  b64 = base64.b64encode(img_bytes).decode("utf-8")
  url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={GEMINI_KEY}"
  payload = {
      "contents": [{
          "parts": [
              {"inline_data": {"mime_type": mime_type, "data": b64}},
              {"text": prompt},
          ]
      }],
      "generationConfig": {
          "responseMimeType": "application/json",
          "temperature": 0.1,
      },
  }
  try:
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
      async with session.post(url, json=payload) as resp:
        if resp.status == 200:
          data = await resp.json()
          txt = data["candidates"][0]["content"]["parts"][0]["text"]
          s, e = txt.find("{"), txt.rfind("}")
          if s != -1 and e != -1:
            return json.loads(txt[s : e + 1])
  except Exception as e:
    print(f"Direct REST Error: {e}")
  return None


async def ask_gemini(contents, raw_bytes: bytes = None, prompt_str: str = "", mime_type: str = "image/jpeg") -> dict | None:
  global last_gemini_error
  last_gemini_error = ""
  models = ["gemini-3.8-flash", "gemini-3.0-flash", "gemini-2.5-flash", "gemini-2.0-flash"]
  cfg = genai_types.GenerateContentConfig(
      response_mime_type="application/json",
      temperature=0.1,
  )
  for m in models:
    try:
      resp = await ai_client.aio.models.generate_content(
          model=m,
          contents=contents,
          config=cfg,
      )
      if resp and resp.text:
        raw = resp.text.strip()
        start = raw.find("{")
        end = raw.rfind("}")
        if start != -1 and end != -1:
          return json.loads(raw[start : end + 1])
    except Exception as e:
      last_gemini_error = f"[{m}] {str(e)[:200]}"
      print(f"❌ SDK Gemini Error: {last_gemini_error}")

  if raw_bytes and prompt_str:
    res = await ask_gemini_direct_rest(raw_bytes, prompt_str, mime_type=mime_type)
    if res:
      return res
  return None


def upload_to_drive_sync(file_bytes: bytes, filename: str, mime_type: str = "image/jpeg") -> str | None:
  try:
    with sheets_lock:
      creds = getattr(gc, "auth", None) or getattr(getattr(gc, "http_client", None), "auth", None)
      if not creds:
        from google.oauth2.service_account import Credentials
        creds = Credentials.from_service_account_file(
            "credentials.json",
            scopes=["https://www.googleapis.com/auth/drive"],
        )
      if not creds.token or getattr(creds, "expired", False):
        from google.auth.transport.requests import Request
        creds.refresh(Request())
      token = creds.token

    boundary = "===boundary==="
    metadata = {"name": filename, "mimeType": mime_type}
    if RECEIPTS_FOLDER_ID:
      metadata["parents"] = [RECEIPTS_FOLDER_ID]
    meta_bytes = json.dumps(metadata).encode()

    body = (
        f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode()
        + meta_bytes
        + f"\r\n--{boundary}\r\nContent-Type: {mime_type}\r\n\r\n".encode()
        + file_bytes
        + f"\r\n--{boundary}--\r\n".encode()
    )
    req = urllib.request.Request(
        "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&fields=webViewLink",
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/related; boundary={boundary}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as r:
      return json.loads(r.read().decode()).get("webViewLink")
  except Exception as e:
    print(f"Drive upload error: {e}")
    return None


# =====================================================================
# 3. СИНХРОНИЗАЦИЯ С ТАБЛИЦЕЙ, СТАВКИ ДЕЖУРСТВ И ПРОВЕРКА ДУБЛИКАТОВ
# =====================================================================


def get_chat_id_by_emp_sync(emp_name: str) -> str:
  emp_clean = str(emp_name).strip().lower()
  for uid, name in emp_cache.items():
    if name.strip().lower() == emp_clean:
      return str(uid)
  try:
    with sheets_lock:
      ws_pay = spreadsheet.worksheet("Выплаты команде")
      for r in ws_pay.get_all_values()[1:]:
        if r and r[0].strip().lower() == emp_clean and len(r) >= 12:
          cid = str(r[11]).strip()
          if cid:
            return cid

      ws_ref = spreadsheet.worksheet("Справочники")
      for r in ws_ref.get_all_records():
        if str(r.get("Имя", "")).strip().lower() == emp_clean:
          cid = str(r.get("Chat ID", "")).strip()
          if cid:
            return cid
  except Exception as e:
    print(f"Chat ID lookup error: {e}")
  return ""


def build_hours_map_from_rows(sh_rows: list[list], target_period: str) -> tuple[dict[str, tuple[float, int]], dict[str, tuple[float, int]]]:
  by_cid: dict[str, list] = {}
  by_name: dict[str, list] = {}
  for r in sh_rows:
    if len(r) < 7 or str(r[2]).strip() != target_period:
      continue
    row_emp = str(r[3]).strip().lower()
    hrs = parse_kzt(r[6])
    row_cid = str(r[9]).strip() if len(r) > 9 else ""
    if row_cid:
      cur = by_cid.setdefault(row_cid, [0.0, 0])
      cur[0] += hrs
      cur[1] += 1
    if row_emp:
      cur_n = by_name.setdefault(row_emp, [0.0, 0])
      cur_n[0] += hrs
      cur_n[1] += 1
  return (
      {k: (round(v[0], 2), v[1]) for k, v in by_cid.items()},
      {k: (round(v[0], 2), v[1]) for k, v in by_name.items()},
  )


def build_hours_map_sync(target_period: str) -> tuple[dict[str, tuple[float, int]], dict[str, tuple[float, int]]]:
  try:
    with sheets_lock:
      ws = spreadsheet.worksheet("Смены")
      rows = ws.get_all_values()[1:]
    return build_hours_map_from_rows(rows, target_period)
  except Exception as e:
    print(f"Build hours map error: {e}")
    return {}, {}


def get_worked_hours_sync(emp_name: str, uid: int | str, target_period: str) -> tuple[float, int]:
  by_cid, by_name = build_hours_map_sync(target_period)
  cid_str = str(uid).strip()
  emp_low = str(emp_name).strip().lower()
  if cid_str and cid_str in by_cid:
    return by_cid[cid_str]
  if emp_low and emp_low in by_name:
    return by_name[emp_low]
  return 0.0, 0


def get_or_create_duty_sheet():
  with sheets_lock:
    try:
      return spreadsheet.worksheet("Ставки дежурств")
    except gspread.WorksheetNotFound:
      ws = spreadsheet.add_worksheet(title="Ставки дежурств", rows=100, cols=6)
      ws.append_row(["Chat ID", "Сотрудник", "Пультовая", "Дежурство", "Пропись света", "Стейджмен"])
      return ws


def load_duty_rates_sync():
  try:
    with sheets_lock:
      ws = get_or_create_duty_sheet()
      rows = ws.get_all_values()
      if not rows:
        ws.append_row(["Chat ID", "Сотрудник", "Пультовая", "Дежурство", "Пропись света", "Стейджмен"])
        return
    duty_rates_cache.clear()
    for r in rows[1:]:
      if len(r) < 2:
        continue
      cid = str(r[0]).strip()
      emp = str(r[1]).strip()
      rates = {
          "Пультовая": parse_kzt(r[2]) if len(r) > 2 else DEFAULT_DUTY_RATES["Пультовая"],
          "Дежурство": parse_kzt(r[3]) if len(r) > 3 else DEFAULT_DUTY_RATES["Дежурство"],
          "Пропись света": parse_kzt(r[4]) if len(r) > 4 else DEFAULT_DUTY_RATES["Пропись света"],
          "Стейджмен": parse_kzt(r[5]) if len(r) > 5 else DEFAULT_DUTY_RATES["Стейджмен"],
      }
      if cid:
        duty_rates_cache[cid] = rates
      if emp:
        duty_rates_cache[emp.lower()] = rates
  except Exception as e:
    print(f"Load duty rates error: {e}")


def get_employee_duty_rate(uid: int | str, emp_name: str, role_name: str) -> float:
  cid = str(uid).strip()
  if cid in duty_rates_cache and role_name in duty_rates_cache[cid]:
    return duty_rates_cache[cid][role_name]
  emp_key = str(emp_name).strip().lower()
  if emp_key in duty_rates_cache and role_name in duty_rates_cache[emp_key]:
    return duty_rates_cache[emp_key][role_name]
  return DEFAULT_DUTY_RATES.get(role_name, 0.0)


def save_employee_duty_rate_sync(uid: int | str, emp_name: str, role_name: str, new_rate: float):
  try:
    with sheets_lock:
      ws = get_or_create_duty_sheet()
      rows = ws.get_all_values()
      cid = str(uid).strip()
      cid_val = int(cid) if cid.isdigit() else cid
      emp_clean = str(emp_name).strip()
      role_col_map = {"Пультовая": 3, "Дежурство": 4, "Пропись света": 5, "Стейджмен": 6}
      col_idx = role_col_map.get(role_name)
      if not col_idx:
        return

      target_row_idx = None
      for idx, r in enumerate(rows[1:], start=2):
        r_cid = str(r[0]).strip() if len(r) > 0 else ""
        r_emp = str(r[1]).strip().lower() if len(r) > 1 else ""
        if (cid and r_cid == cid) or (emp_clean and r_emp == emp_clean.lower()):
          target_row_idx = idx
          break

      if target_row_idx:
        ws.update_cell(target_row_idx, col_idx, new_rate)
        if cid:
          ws.update_cell(target_row_idx, 1, cid_val)
      else:
        new_row = [
            cid_val,
            emp_clean,
            new_rate if role_name == "Пультовая" else DEFAULT_DUTY_RATES["Пультовая"],
            new_rate if role_name == "Дежурство" else DEFAULT_DUTY_RATES["Дежурство"],
            new_rate if role_name == "Пропись света" else DEFAULT_DUTY_RATES["Пропись света"],
            new_rate if role_name == "Стейджмен" else DEFAULT_DUTY_RATES["Стейджмен"],
        ]
        next_r = len(ws.col_values(2)) + 1
        ws.update(f"A{next_r}:F{next_r}", [new_row], value_input_option="USER_ENTERED")

      current = dict(duty_rates_cache.get(cid) or duty_rates_cache.get(emp_clean.lower()) or DEFAULT_DUTY_RATES)
      current[role_name] = new_rate
      if cid:
        duty_rates_cache[cid] = current
      if emp_clean:
        duty_rates_cache[emp_clean.lower()] = current
  except Exception as e:
    print(f"Save duty rate error: {e}")


def check_duplicate_receipt_sync(
    file_hash: str, amount: float, merchant: str,
    fiscal_id: str = "", receipt_date: str = "", receipt_time: str = "",
) -> dict:
  try:
    with sheets_lock:
      ws = spreadsheet.worksheet("Операции")
      rows = ws.get_all_values()[1:]
    amount = float(amount)
    merchant_clean = str(merchant).strip().lower()
    fiscal_clean = str(fiscal_id).strip().lower() if fiscal_id else ""
    r_date = str(receipt_date).strip().lower()
    r_time = str(receipt_time).strip().lower()

    for r in rows:
      if len(r) < 9:
        continue
      status = r[8].strip()
      is_credited = status.lower() in ["к возмещению", "выплачено", "на согласовании"]
      row_amt = row_total_kzt(r)
      comment = r[9].strip().lower() if len(r) > 9 else ""
      row_hash = r[11].strip() if len(r) > 11 else ""

      matched = False
      if file_hash and row_hash and file_hash == row_hash:
        matched = True
      elif fiscal_clean and len(fiscal_clean) >= 5 and fiscal_clean in comment:
        matched = True
      elif abs(row_amt - amount) < 0.01 and r_date and r_time:
        if r_date in comment and r_time in comment:
          if merchant_clean and (merchant_clean in comment or (merchant_clean in ["яндекс go", "такси"] and "такси" in comment)):
            matched = True

      if matched:
        return {
            "is_duplicate": True,
            "is_credited": is_credited,
            "status": status,
            "tx_id": r[0].strip(),
            "date": r[1].strip(),
            "emp": r[3].strip(),
            "amount": row_amt,
        }
  except Exception as e:
    print(f"Check duplicate error: {e}")
  return {"is_duplicate": False}


def sync_roles_and_formulas():
  try:
    with sheets_lock:
      ws_op = spreadsheet.worksheet("Операции")
      op_headers = ws_op.row_values(1)
      if len(op_headers) < 12 or not op_headers[11].strip():
        ws_op.update_cell(1, 12, "Хэш чека")

      ws_pay = spreadsheet.worksheet("Выплаты команде")
      pay_rows = ws_pay.get_all_values()
      ws_ref = spreadsheet.worksheet("Справочники")
      ref_rows = ws_ref.get_all_records()

      mgr_names = set()
      mgr_cids = set()
      cur_period = get_pay_period(now_astana())
      batch_data = []
      emp_cache.clear()

      for idx, row in enumerate(pay_rows[1:], start=2):
        if not row or not row[0].strip():
          continue
        name = row[0].strip()
        role = row[1].strip().lower() if len(row) > 1 else ""
        row_cid = str(row[11]).strip() if len(row) > 11 else ""
        if any(w in role for w in ["управл", "менедж", "manager"]):
          mgr_names.add(name.lower())
          if row_cid.isdigit():
            mgr_cids.add(int(row_cid))

        batch_data.append({
            "range": f"D{idx}:L{idx}",
            "values": [[
                f'=IF(L{idx}<>""; SUMIFS(Операции!H:H; Операции!K:K; L{idx}; Операции!I:I; "К возмещению"); SUMIFS(Операции!H:H; Операции!D:D; A{idx}; Операции!I:I; "К возмещению"))',
                f'=IF(L{idx}<>""; SUMIFS(Операции!E:E; Операции!K:K; L{idx}; Операции!C:C; J{idx}; Операции!I:I; "К возмещению"); SUMIFS(Операции!E:E; Операции!D:D; A{idx}; Операции!C:C; J{idx}; Операции!I:I; "К возмещению"))',
                f'=IF(L{idx}<>""; SUMIFS(Операции!F:F; Операции!K:K; L{idx}; Операции!C:C; J{idx}; Операции!I:I; "К возмещению"); SUMIFS(Операции!F:F; Операции!D:D; A{idx}; Операции!C:C; J{idx}; Операции!I:I; "К возмещению"))',
                f'=IF(L{idx}<>""; SUMIFS(Операции!G:G; Операции!K:K; L{idx}; Операции!C:C; J{idx}; Операции!I:I; "К возмещению"); SUMIFS(Операции!G:G; Операции!D:D; A{idx}; Операции!C:C; J{idx}; Операции!I:I; "К возмещению"))',
                f"=E{idx}+F{idx}+G{idx}",
                f'=IF(L{idx}<>""; SUMIFS(Операции!H:H; Операции!K:K; L{idx}; Операции!I:I; "Выплачено"); SUMIFS(Операции!H:H; Операции!D:D; A{idx}; Операции!I:I; "Выплачено"))',
                cur_period,
                f'=IF(L{idx}<>""; SUMIFS(\'Смены\'!G:G; \'Смены\'!J:J; L{idx}; \'Смены\'!C:C; J{idx}); SUMIFS(\'Смены\'!G:G; \'Смены\'!D:D; A{idx}; \'Смены\'!C:C; J{idx}))',
                f'=IFERROR(VLOOKUP(A{idx}; \'Справочники\'!A:C; 3; FALSE); "")',
            ]],
        })

      if batch_data:
        ws_pay.batch_update(batch_data, value_input_option="USER_ENTERED")

      for r in ref_rows:
        r_name = str(r.get("Имя", "")).strip().lower()
        cid = str(r.get("Chat ID", "")).strip()
        if cid.isdigit() and r_name in mgr_names:
          mgr_cids.add(int(cid))

      managers.clear()
      managers.update(mgr_cids | password_managers)

    load_duty_rates_sync()
  except Exception as e:
    print(f"Sync error: {e}")


def count_credited_shift_meals_sync(emp_name: str, uid: int | str, date_str: str, shift_id: str = "") -> int:
  """Считает, сколько обеденных за смену уже начислено сотруднику за указанную смену/дату."""
  try:
    with sheets_lock:
      ws = spreadsheet.worksheet("Операции")
      rows = ws.get_all_values()[1:]
    cid_str = str(uid).strip()
    emp_low = str(emp_name).strip().lower()
    sid_low = str(shift_id).strip().lower()
    count = 0
    for r in rows:
      if len(r) < 10:
        continue
      if str(r[1]).strip() != date_str:
        continue
      if "отклон" in str(r[8]).strip().lower():
        continue
      if parse_kzt(r[5]) <= 0:
        continue
      comm = str(r[9]).strip().lower()
      if "ч. смены" not in comm:
        continue
      row_emp = str(r[3]).strip().lower()
      row_cid = str(r[10]).strip() if len(r) > 10 else ""
      if (cid_str and row_cid == cid_str) or (emp_low and row_emp == emp_low):
        # Если в комментарии указан конкретный ID другой смены — пропускаем
        m_sid = re.search(r"\bsh-\d+\b", comm)
        if sid_low and m_sid and m_sid.group(0) != sid_low:
          continue
        count += 1
    return count
  except Exception as e:
    print(f"Count shift meals error: {e}")
    return 0


def _parse_date_time_flexible(date_str: str, time_str: str) -> datetime | None:
  d_part = None
  for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d/%m/%Y"):
    try:
      d_part = datetime.strptime(date_str.strip(), fmt).date()
      break
    except ValueError:
      pass
  if not d_part:
    return None

  t_part = None
  for fmt in ("%H:%M", "%H:%M:%S"):
    try:
      t_part = datetime.strptime(time_str.strip(), fmt).time()
      break
    except ValueError:
      pass
  if not t_part:
    return None
  return datetime(d_part.year, d_part.month, d_part.day, t_part.hour, t_part.minute, tzinfo=TZ_ASTANA)


async def restore_active_shifts_async():
  """Восстанавливает активные смены после рестарта и закрывает те, где 5 ч. на продление уже истекли."""
  try:
    def _read_shifts():
      with sheets_lock:
        return spreadsheet.worksheet("Смены").get_all_values()[1:]

    rows = await asyncio.to_thread(_read_shifts)
    now = now_astana()
    restored = 0

    for r in rows:
      if len(r) < 9 or str(r[8]).strip().lower() != "в работе":
        continue
      shift_id = str(r[0]).strip()
      date_str = str(r[1]).strip()
      emp = str(r[3]).strip()
      start_str = str(r[4]).strip()
      comment = str(r[7]).strip()
      cid_str = str(r[9]).strip() if len(r) > 9 else ""
      if not cid_str:
        cid_str = await asyncio.to_thread(get_chat_id_by_emp_sync, emp)
      if not cid_str.isdigit():
        continue
      uid = int(cid_str)

      start_dt = _parse_date_time_flexible(date_str, start_str)
      if not start_dt:
        continue

      norm_date_str = start_dt.strftime("%d.%m.%Y")
      credited = await asyncio.to_thread(count_credited_shift_meals_sync, emp, uid, norm_date_str, shift_id)
      next_milestone = start_dt + timedelta(hours=(credited + 1) * SHIFT_INTERVAL_H)

      shift_obj = {
          "id": shift_id,
          "date": norm_date_str,
          "start": start_dt,
          "emp": emp,
          "comment": comment,
          "next_check": next_milestone,
          "waiting": False,
          "prompt_at": None,
          "meals_credited": credited,
          "fed_on_site": False,
          "uid": uid,
      }

      if now >= next_milestone + timedelta(hours=SHIFT_TIMEOUT_H):
        active_shifts[uid] = shift_obj
        txt = await finish_shift(uid, end_dt=next_milestone, auto=True)
        if txt:
          try:
            await bot.send_message(uid, txt, reply_markup=main_kb(uid), parse_mode="HTML")
          except Exception:
            pass
        continue

      if now >= next_milestone:
        shift_obj["waiting"] = True
        shift_obj["prompt_at"] = next_milestone
        active_shifts[uid] = shift_obj
        milestone_h = (credited + 1) * SHIFT_INTERVAL_H
        deadline_str = (next_milestone + timedelta(hours=SHIFT_TIMEOUT_H)).strftime("%H:%M")
        kb = IMarkup(inline_keyboard=[
            [IBtn(text=f"🟢 Продолжаю работать (+{SHIFT_INTERVAL_H} ч)", callback_data="shift_extend")],
            [IBtn(text="🔴 Завершить смену", callback_data="shift_end_inline")],
        ])
        try:
          await bot.send_message(
              uid,
              f"⏰ <b>Прошло {milestone_h} ч. смены!</b>\n━━━━━━━━━━━━━━\n"
              f"📅 Дата: <b>{h(norm_date_str)}</b>\n📝 Площадка: {h(comment)}\n\n"
              f"Подтвердите продление смены в течение <b>{SHIFT_TIMEOUT_H} часов</b> (до <b>{deadline_str}</b>), "
              f"чтобы начислились обеденные ({fmt_kzt(MEAL_AMOUNT)}).",
              reply_markup=kb,
              parse_mode="HTML",
          )
        except Exception:
          pass
      else:
        active_shifts[uid] = shift_obj

      restored += 1
    if restored:
      print(f"✅ Восстановлено активных смен: {restored}")
  except Exception as e:
    print(f"Restore active shifts error: {e}")


def get_employee_sync(user: types.User) -> str:
  uid = str(user.id)
  if uid in emp_cache:
    return emp_cache[uid]

  uname = f"@{user.username.lower()}" if user.username else ""
  tg_display = (user.full_name or "Сотрудник").strip()
  matched_name = None

  try:
    with sheets_lock:
      ws_pay = spreadsheet.worksheet("Выплаты команде")
      pay_rows = ws_pay.get_all_values()[1:]
      for r in pay_rows:
        if len(r) >= 12 and str(r[11]).strip() == uid:
          raw_name = str(r[0]).strip()
          if raw_name:
            matched_name = raw_name
            break

      if not matched_name:
        ws_ref = spreadsheet.worksheet("Справочники")
        records = ws_ref.get_all_records()
        for r in records:
          if str(r.get("Chat ID", "")).strip() == uid:
            matched_name = str(r.get("Имя", "")).strip()
            break

        if not matched_name and uname:
          for r in records:
            if str(r.get("Telegram никнейм", "")).strip().lower() == uname:
              matched_name = str(r.get("Имя", "")).strip()
              idx = records.index(r) + 2
              ws_ref.update_cell(idx, 3, int(uid) if uid.isdigit() else uid)
              break

      if not matched_name:
        matched_name = tg_display
        ws_ref = spreadsheet.worksheet("Справочники")
        next_ref = len(ws_ref.col_values(1)) + 1
        ws_ref.update(
            f"A{next_ref}:C{next_ref}",
            [[safe_sheet_text(matched_name), f"@{user.username}" if user.username else "-", int(uid) if uid.isdigit() else uid]],
            value_input_option="USER_ENTERED",
        )

      existing_names = [x.strip().lower() for x in ws_pay.col_values(1)]
      if matched_name.lower() not in existing_names:
        r_idx = len(existing_names) + 1
        cur_period = get_pay_period(now_astana())
        ws_pay.update(
            f"A{r_idx}:L{r_idx}",
            [[
                safe_sheet_text(matched_name), "Команда", "-",
                f'=IF(L{r_idx}<>""; SUMIFS(Операции!H:H; Операции!K:K; L{r_idx}; Операции!I:I; "К возмещению"); SUMIFS(Операции!H:H; Операции!D:D; A{r_idx}; Операции!I:I; "К возмещению"))',
                f'=IF(L{r_idx}<>""; SUMIFS(Операции!E:E; Операции!K:K; L{r_idx}; Операции!C:C; J{r_idx}; Операции!I:I; "К возмещению"); SUMIFS(Операции!E:E; Операции!D:D; A{r_idx}; Операции!C:C; J{r_idx}; Операции!I:I; "К возмещению"))',
                f'=IF(L{r_idx}<>""; SUMIFS(Операции!F:F; Операции!K:K; L{r_idx}; Операции!C:C; J{r_idx}; Операции!I:I; "К возмещению"); SUMIFS(Операции!F:F; Операции!D:D; A{r_idx}; Операции!C:C; J{r_idx}; Операции!I:I; "К возмещению"))',
                f'=IF(L{r_idx}<>""; SUMIFS(Операции!G:G; Операции!K:K; L{r_idx}; Операции!C:C; J{r_idx}; Операции!I:I; "К возмещению"); SUMIFS(Операции!G:G; Операции!D:D; A{r_idx}; Операции!C:C; J{r_idx}; Операции!I:I; "К возмещению"))',
                f"=E{r_idx}+F{r_idx}+G{r_idx}",
                f'=IF(L{r_idx}<>""; SUMIFS(Операции!H:H; Операции!K:K; L{r_idx}; Операции!I:I; "Выплачено"); SUMIFS(Операции!H:H; Операции!D:D; A{r_idx}; Операции!I:I; "Выплачено"))',
                cur_period,
                f'=IF(L{r_idx}<>""; SUMIFS(\'Смены\'!G:G; \'Смены\'!J:J; L{r_idx}; \'Смены\'!C:C; J{r_idx}); SUMIFS(\'Смены\'!G:G; \'Смены\'!D:D; A{r_idx}; \'Смены\'!C:C; J{r_idx}))',
                int(uid) if uid.isdigit() else uid,
            ]],
            value_input_option="USER_ENTERED",
        )
  except Exception as e:
    print(f"Emp sync error: {e}")
    matched_name = tg_display

  emp_cache[uid] = matched_name
  return matched_name


async def get_emp(user: types.User) -> str:
  return emp_cache.get(str(user.id)) or await asyncio.to_thread(get_employee_sync, user)


# --- ПОСЛЕДОВАТЕЛЬНАЯ ЗАПИСЬ СМЕН В ЛИСТ «СМЕНЫ» ---
def log_shift_start_sync(shift_id: str, date_str: str, emp: str, start_dt: datetime, comment: str, chat_id: int | str = ""):
  try:
    with sheets_lock:
      ws = spreadsheet.worksheet("Смены")
      period = get_pay_period_from_str(date_str)
      cid_str = str(chat_id).strip() if chat_id else get_chat_id_by_emp_sync(emp)
      cid_val = int(cid_str) if cid_str.isdigit() else cid_str

      next_row = len(ws.col_values(1)) + 1
      ws.update(
          f"A{next_row}:J{next_row}",
          [[
              shift_id, date_str, period, emp,
              start_dt.strftime("%H:%M"), "—", 0, safe_sheet_text(comment), "В работе", cid_val,
          ]],
          value_input_option="USER_ENTERED",
      )
  except Exception as e:
    print(f"Shift start log error: {e}")


def log_shift_end_sync(
    shift_id: str,
    end_dt: datetime,
    hours_worked: float,
    auto: bool = False,
    custom_status: str = None,
    shift_data: dict = None,
):
  try:
    with sheets_lock:
      ws = spreadsheet.worksheet("Смены")
      rows = ws.get_all_values()
      status = custom_status or ("Автозакрытие" if auto else "Завершена")
      h_val = round(hours_worked, 2)
      for idx, r in enumerate(rows[1:], start=2):
        if r and r[0].strip() == shift_id:
          ws.batch_update(
              [
                  {"range": f"F{idx}:G{idx}", "values": [[end_dt.strftime("%H:%M"), h_val]]},
                  {"range": f"I{idx}", "values": [[status]]},
              ],
              value_input_option="USER_ENTERED",
          )
          return

      date_str = (shift_data or {}).get("date", end_dt.strftime("%d.%m.%Y"))
      period = get_pay_period_from_str(date_str)
      emp = (shift_data or {}).get("emp", "Сотрудник")
      start_str = shift_data["start"].strftime("%H:%M") if (shift_data and shift_data.get("start")) else "—"
      comment = safe_sheet_text((shift_data or {}).get("comment", ""))
      raw_cid = str((shift_data or {}).get("uid") or get_chat_id_by_emp_sync(emp)).strip()
      cid_val = int(raw_cid) if raw_cid.isdigit() else raw_cid

      next_row = len(ws.col_values(1)) + 1
      ws.update(
          f"A{next_row}:J{next_row}",
          [[
              shift_id, date_str, period, emp,
              start_str, end_dt.strftime("%H:%M"),
              h_val, comment, status, cid_val,
          ]],
          value_input_option="USER_ENTERED",
      )
  except Exception as e:
    print(f"Shift end log error: {e}")


def log_full_completed_shift_sync(shift_id: str, date_str: str, emp: str, start_dt: datetime, end_dt: datetime, comment: str, chat_id: int | str = ""):
  try:
    with sheets_lock:
      ws = spreadsheet.worksheet("Смены")
      period = get_pay_period_from_str(date_str)
      if end_dt < start_dt:
        end_dt += timedelta(days=1)
      dur = max(timedelta(0), end_dt - start_dt)
      hours_worked = round(dur.total_seconds() / 3600.0, 2)
      cid_str = str(chat_id).strip() if chat_id else get_chat_id_by_emp_sync(emp)
      cid_val = int(cid_str) if cid_str.isdigit() else cid_str

      next_row = len(ws.col_values(1)) + 1
      ws.update(
          f"A{next_row}:J{next_row}",
          [[
              shift_id, date_str, period, emp,
              start_dt.strftime("%H:%M"), end_dt.strftime("%H:%M"),
              hours_worked, safe_sheet_text(comment), "Завершена", cid_val,
          ]],
          value_input_option="USER_ENTERED",
      )
  except Exception as e:
    print(f"Full retro shift log error: {e}")


# --- КАССА ГЛАВНОГО УПРАВЛЯЮЩЕГО ---
def get_admin_cash_summary_sync() -> dict:
  try:
    with sheets_lock:
      ws = spreadsheet.worksheet("Касса управляющего")
      rows = ws.get_all_values()[1:]
    inc = 0.0
    exp = 0.0
    for r in rows:
      if not r or not any(cell.strip() for cell in r[:7]):
        continue
      if len(r) > 5:
        inc += parse_kzt(r[5])
      if len(r) > 6:
        exp += parse_kzt(r[6])
    return {"income": inc, "expense": exp, "balance": inc - exp}
  except Exception as e:
    print(f"Admin cash read error: {e}")
    return {"income": 0.0, "expense": 0.0, "balance": 0.0}


def add_admin_cash_entry_sync(
    calc_date: str, op_type: str, category: str, income: float,
    expense: float, comment: str, drive_link: str = None,
):
  try:
    with sheets_lock:
      ws = spreadsheet.worksheet("Касса управляющего")
      tx = f"ADM-{random.randint(10000, 99999)}"
      period = get_pay_period_from_str(calc_date)
      safe_comment = clean_sheet_comment(comment)
      if drive_link and safe_comment:
        cell_h = f'=HYPERLINK("{drive_link}"; "📎 Чек | {safe_comment}")'
      elif drive_link:
        cell_h = f'=HYPERLINK("{drive_link}"; "📎 Открыть чек")'
      else:
        cell_h = safe_sheet_text(safe_comment) if safe_comment else "—"

      next_row = len(ws.col_values(1)) + 1
      ws.update(
          f"A{next_row}:H{next_row}",
          [[tx, calc_date, period, op_type, category, income, expense, cell_h]],
          value_input_option="USER_ENTERED",
      )
  except Exception as e:
    print(f"Admin cash write error: {e}")


def get_all_team_members_sync():
  try:
    with sheets_lock:
      ws_pay = spreadsheet.worksheet("Выплаты команде")
      rows = ws_pay.get_all_values()[1:]
      sh_rows = spreadsheet.worksheet("Смены").get_all_values()[1:]
    cur_period = get_pay_period(now_astana())
    by_cid, by_name = build_hours_map_from_rows(sh_rows, cur_period)
    team = []
    for r in rows:
      if r and r[0].strip():
        name = r[0].strip()
        bal = parse_kzt(r[3]) if len(r) > 3 else 0.0
        cid = str(r[11]).strip() if len(r) > 11 else ""
        hrs, _ = by_cid.get(cid) or by_name.get(name.lower()) or (0.0, 0)
        team.append((name, bal, hrs))
    return team
  except Exception:
    return []


# --- ОПЕРАЦИИ КОМАНДЫ И ЛИЧНЫЕ НАЧИСЛЕНИЯ ---
def add_operation_sync(
    calc_date: str, category: str, amount: float, employee: str,
    comment: str, status: str = "К возмещению", drive_link: str = None,
    tx_id: str = None, chat_id: int | str = "", file_hash: str = "",
):
  with sheets_lock:
    ws = spreadsheet.worksheet("Операции")
    tx = tx_id or f"TX-{random.randint(10000, 99999)}"
    period = get_pay_period_from_str(calc_date)
    cid_str = str(chat_id).strip() if chat_id else get_chat_id_by_emp_sync(employee)
    cid_val = int(cid_str) if cid_str.isdigit() else cid_str

    next_row = len(ws.col_values(1)) + 1
    taxi_val = amount if category == "Такси" else 0
    meals_val = amount if category == "Обеденные" else 0
    other_val = amount if category == "Прочие расходы" else 0
    safe_comment = clean_sheet_comment(comment)
    if drive_link and safe_comment:
      check_cell = f'=HYPERLINK("{drive_link}"; "📎 Чек | {safe_comment}")'
    elif drive_link:
      check_cell = f'=HYPERLINK("{drive_link}"; "📎 Открыть чек")'
    else:
      check_cell = safe_sheet_text(safe_comment) if safe_comment else "Без чека"

    ws.update(
        f"A{next_row}:L{next_row}",
        [[
            tx, calc_date, period, employee, taxi_val, meals_val, other_val,
            f"=E{next_row}+F{next_row}+G{next_row}", status, check_cell,
            cid_val, file_hash,
        ]],
        value_input_option="USER_ENTERED",
    )


def get_debts_sync(filter_emp: str = None, filter_uid: int | str = None):
  with sheets_lock:
    rows = spreadsheet.worksheet("Операции").get_all_values()[1:]
  debts = {}
  items = []
  target_cid = str(filter_uid).strip() if filter_uid else ""
  target_name = filter_emp.strip().lower() if filter_emp else ""

  for r in rows:
    if len(r) < 9 or "к возмещению" not in r[8].strip().lower():
      continue
    who = r[3].strip()
    row_cid = str(r[10]).strip() if len(r) > 10 else ""
    if not who and not row_cid:
      continue
    taxi_amt = parse_kzt(r[4])
    meal_amt = parse_kzt(r[5])
    total_row = row_total_kzt(r)
    debts[who] = debts.get(who, 0.0) + total_row

    matches = False
    if target_cid and row_cid:
      matches = (row_cid == target_cid)
    elif target_name and who:
      matches = (who.lower() == target_name)

    if matches:
      cat = "Такси" if taxi_amt != 0 else ("Обеденные" if meal_amt != 0 else "Прочие расходы")
      items.append({
          "date": r[1],
          "period": r[2] if len(r) > 2 else "",
          "cat": cat,
          "amount": total_row,
          "comment": r[9] if len(r) > 9 else "-",
      })
  return debts, items


# =====================================================================
# 4. ФОРМИРОВАНИЕ ПЕРИОДИЧЕСКИХ ОТЧЁТОВ И НАПОМИНАНИЙ
# =====================================================================


def is_duty_operation(comment: str) -> bool:
  low = str(comment or "").lower()
  return any(role.lower() in low for _, role in DUTY_ROLES)


def build_employee_period_summary_from_rows(
    emp_name: str, uid: int | str, target_period: str, is_final: bool,
    op_rows: list[list], pay_rows: list[list],
    by_cid: dict[str, tuple[float, int]], by_name: dict[str, tuple[float, int]],
) -> str:
  cid_str = str(uid).strip()
  emp_low = emp_name.strip().lower()
  hrs, shifts_cnt = by_cid.get(cid_str) or by_name.get(emp_low) or (0.0, 0)

  reqs = "Не указаны"
  for pr in pay_rows:
    if not pr:
      continue
    p_name = pr[0].strip().lower()
    p_cid = str(pr[11]).strip() if len(pr) > 11 else ""
    if (cid_str and p_cid == cid_str) or (emp_low and p_name == emp_low):
      if len(pr) > 2 and pr[2].strip() not in ("", "-"):
        reqs = pr[2].strip().lstrip("'")
      break

  taxi_period = 0.0
  meals_period = 0.0
  duties_period = 0.0
  duties_count = 0
  other_period = 0.0
  paid_period = 0.0
  total_unpaid_balance = 0.0
  advance_issued = 0.0

  for r in op_rows:
    if len(r) < 9:
      continue
    r_period = str(r[2]).strip()
    r_who = str(r[3]).strip().lower()
    r_cid = str(r[10]).strip() if len(r) > 10 else ""
    if not ((cid_str and r_cid == cid_str) or (emp_low and r_who == emp_low)):
      continue

    st_low = str(r[8]).strip().lower()
    taxi_v = parse_kzt(r[4])
    meal_v = parse_kzt(r[5])
    other_v = parse_kzt(r[6])
    tot_v = row_total_kzt(r)
    comm = str(r[9]) if len(r) > 9 else ""

    if st_low == "к возмещению":
      total_unpaid_balance += tot_v
      if tot_v < 0:
        advance_issued += abs(tot_v)

    if r_period == target_period and st_low in ("к возмещению", "выплачено"):
      if st_low == "выплачено":
        paid_period += tot_v
      if taxi_v > 0:
        taxi_period += taxi_v
      if meal_v > 0:
        meals_period += meal_v
      if other_v > 0:
        if is_duty_operation(comm):
          duties_period += other_v
          duties_count += 1
        else:
          other_period += other_v

  period_total = taxi_period + meals_period + duties_period + other_period

  if total_unpaid_balance > 0.01:
    bal_line = f"💵 <b>Итоговый баланс к выплате: {fmt_kzt(total_unpaid_balance)}</b>"
  elif total_unpaid_balance < -0.01:
    bal_line = f"🟢 <b>Аванс / подотчётный остаток: +{fmt_kzt(abs(total_unpaid_balance))}</b>"
  else:
    bal_line = "✨ <b>Все расчёты закрыты (0 ₸)</b>"

  adv_line = f"\n• Выдано авансом / подотчёт: <b>{fmt_kzt(advance_issued)}</b>" if advance_issued > 0 else ""
  paid_line = f"\n• Уже выплачено за период: <b>{fmt_kzt(paid_period)}</b>" if paid_period > 0 else ""

  if is_final:
    title = f"📊 <b>Итоговый отчёт за расчётный период</b>\n📅 Период: <b>{h(target_period)}</b>"
    footer = f"💳 Реквизиты для выплаты: <code>{h(reqs)}</code>\n\n{PAYMENT_NOTICE_HTML}"
  else:
    title = (
        f"⏰ <b>Напоминание: завтра закрытие расчётного периода!</b>\n"
        f"📅 Период: <b>{h(target_period)}</b>\n"
        f"<i>Пожалуйста, догрузите все оставшиеся чеки и закройте смены до конца периода.</i>"
    )
    footer = f"\n{PAYMENT_NOTICE_HTML}"

  return (
      f"{title}\n━━━━━━━━━━━━━━\n"
      f"👤 Сотрудник: <b>{h(emp_name)}</b>\n"
      f"⏱ Смен: <b>{shifts_cnt}</b> | Отработано: <b>{hrs:.2f} ч.</b>\n\n"
      f"📋 <b>Накоплено за период ({fmt_kzt(period_total)}):</b>\n"
      f"• 🎛 Дежурства и пультовые ({duties_count} вых.): <b>{fmt_kzt(duties_period)}</b>\n"
      f"• 🚕 Такси: <b>{fmt_kzt(taxi_period)}</b>\n"
      f"• 🍔 Обеденные: <b>{fmt_kzt(meals_period)}</b>\n"
      f"• 🧾 Прочие расходы: <b>{fmt_kzt(other_period)}</b>"
      f"{paid_line}{adv_line}\n━━━━━━━━━━━━━━\n"
      f"{bal_line}\n\n"
      f"{footer}"
  )


def build_admin_period_report_sync(target_period: str) -> tuple[str, list[tuple[str, float]]]:
  with sheets_lock:
    cash_rows = spreadsheet.worksheet("Касса управляющего").get_all_values()[1:]
    pay_rows = spreadsheet.worksheet("Выплаты команде").get_all_values()[1:]
    op_rows = spreadsheet.worksheet("Операции").get_all_values()[1:]
    sh_rows = spreadsheet.worksheet("Смены").get_all_values()[1:]
    cash_summary = get_admin_cash_summary_sync()

  period_in = 0.0
  period_out_by_cat = {}
  for r in cash_rows:
    if len(r) < 7 or str(r[2]).strip() != target_period:
      continue
    inc_v = parse_kzt(r[5])
    exp_v = parse_kzt(r[6])
    cat_name = str(r[4]).strip() or "Прочее"
    period_in += inc_v
    if exp_v > 0:
      period_out_by_cat[cat_name] = period_out_by_cat.get(cat_name, 0.0) + exp_v

  total_period_out = sum(period_out_by_cat.values())
  cat_lines = [f"  — {h(c)}: <b>{fmt_kzt(v)}</b>" for c, v in period_out_by_cat.items()]
  cat_block = "\n".join(cat_lines) if cat_lines else "  — Расходов из кассы за период не было"

  by_cid, by_name = build_hours_map_from_rows(sh_rows, target_period)

  pending_ops = [r for r in op_rows if len(r) >= 9 and str(r[2]).strip() == target_period and "на согласовании" in str(r[8]).strip().lower()]
  open_shifts = [r for r in sh_rows if len(r) >= 9 and str(r[2]).strip() == target_period and "в работе" in str(r[8]).strip().lower()]

  team_lines = []
  payable_list = []
  grand_to_pay = 0.0

  for pr in pay_rows:
    if not pr or not pr[0].strip():
      continue
    emp = pr[0].strip()
    reqs = pr[2].strip().lstrip("'") if (len(pr) > 2 and pr[2].strip() not in ("", "-")) else "—"
    cid = str(pr[11]).strip() if len(pr) > 11 else ""
    hrs, sh_cnt = by_cid.get(cid) or by_name.get(emp.lower()) or (0.0, 0)

    emp_low = emp.lower()
    period_accrued = 0.0
    unpaid_bal = 0.0

    for r in op_rows:
      if len(r) < 9:
        continue
      r_who = str(r[3]).strip().lower()
      r_cid = str(r[10]).strip() if len(r) > 10 else ""
      if not ((cid and r_cid == cid) or (emp_low and r_who == emp_low)):
        continue
      st_low = str(r[8]).strip().lower()
      tot_v = row_total_kzt(r)
      if st_low == "к возмещению":
        unpaid_bal += tot_v
      if str(r[2]).strip() == target_period and st_low in ("к возмещению", "выплачено") and tot_v > 0:
        period_accrued += tot_v

    if hrs == 0 and period_accrued == 0 and abs(unpaid_bal) < 0.01:
      continue

    if unpaid_bal > 0.01:
      grand_to_pay += unpaid_bal
      payable_list.append((emp, unpaid_bal))
      st_str = f"🔴 К оплате: <b>{fmt_kzt(unpaid_bal)}</b>"
    elif unpaid_bal < -0.01:
      st_str = f"🟢 Аванс: <b>+{fmt_kzt(abs(unpaid_bal))}</b>"
    else:
      st_str = "⚪️ 0 ₸"

    team_lines.append(
        f"• <b>{h(emp)}</b>: {hrs:.2f} ч. ({sh_cnt} см.) | За период: {fmt_kzt(period_accrued)} | {st_str}\n"
        f"  💳 <code>{h(reqs)}</code>"
    )

  team_block = "\n".join(team_lines) if team_lines else "• Активности по команде за этот период нет."

  alerts = []
  if pending_ops:
    alerts.append(f"⚠️ Несогласованных чеков/поездок за период: <b>{len(pending_ops)}</b>")
  if open_shifts:
    alerts.append(f"⚠️ Незакрытых смен («В работе») за период: <b>{len(open_shifts)}</b>")
  alerts_block = ("\n\n" + "\n".join(alerts)) if alerts else ""

  report_text = (
      f"📑 <b>РАСШИРЕННЫЙ ОТЧЁТ АДМИНИСТРАТОРА</b>\n"
      f"📅 Период: <b>{h(target_period)}</b>\n━━━━━━━━━━━━━━\n"
      f"💼 <b>Касса управляющего за период:</b>\n"
      f"• Пополнено за период: <b>+{fmt_kzt(period_in)}</b>\n"
      f"• Расходы из кассы за период: <b>-{fmt_kzt(total_period_out)}</b>\n"
      f"{cat_block}\n"
      f"• Текущий остаток кассы: <b>{fmt_kzt(cash_summary['balance'])}</b>\n━━━━━━━━━━━━━━\n"
      f"👥 <b>Ведомость по команде:</b>\n"
      f"{team_block}\n━━━━━━━━━━━━━━\n"
      f"💰 <b>Всего к выплате команде: {fmt_kzt(grand_to_pay)}</b>"
      f"{alerts_block}\n\n"
      f"{PAYMENT_NOTICE_HTML}"
  )
  return report_text, payable_list


def check_and_mark_scheduler_flag_sync(flag_key: str) -> bool:
  try:
    with sheets_lock:
      ws_ref = spreadsheet.worksheet("Справочники")
      raw = str(ws_ref.acell("H1").value or "").strip()
      sent_keys = [x.strip() for x in raw.split("|") if x.strip()]
      if flag_key in sent_keys:
        return False
      sent_keys.append(flag_key)
      ws_ref.update_acell("H1", "|".join(sent_keys[-30:]))
      return True
  except Exception as e:
    print(f"Scheduler flag check error: {e}")
    return False


async def send_period_reports_to_all(target_period: str, is_final: bool = True):
  try:
    def _load_all_report_data():
      with sheets_lock:
        pay_rows = spreadsheet.worksheet("Выплаты команде").get_all_values()[1:]
        op_rows = spreadsheet.worksheet("Операции").get_all_values()[1:]
        sh_rows = spreadsheet.worksheet("Смены").get_all_values()[1:]
      return pay_rows, op_rows, sh_rows

    pay_rows, op_rows, sh_rows = await asyncio.to_thread(_load_all_report_data)
    by_cid, by_name = build_hours_map_from_rows(sh_rows, target_period)

    notified_uids = set()
    for r in pay_rows:
      if not r or not r[0].strip():
        continue
      emp_name = r[0].strip()
      cid_str = str(r[11]).strip() if len(r) > 11 else ""
      if not cid_str.isdigit():
        continue
      uid = int(cid_str)
      if uid in notified_uids:
        continue
      notified_uids.add(uid)

      msg_txt = build_employee_period_summary_from_rows(
          emp_name, uid, target_period, is_final,
          op_rows, pay_rows, by_cid, by_name,
      )
      try:
        await bot.send_message(uid, msg_txt, parse_mode="HTML")
      except Exception as e:
        print(f"Send period report to {emp_name} ({uid}) error: {e}")
      await asyncio.sleep(0.05)

    if is_final:
      admin_txt, payable_list = await asyncio.to_thread(build_admin_period_report_sync, target_period)
      kb = []
      for emp, bal in payable_list[:15]:
        kb.append([IBtn(text=f"💸 Оплатить: {emp} ({fmt_kzt(bal)})", callback_data=f"pay|{emp[:20]}")])
      markup = IMarkup(inline_keyboard=kb) if kb else None
      for aid in ENV_ADMIN_IDS:
        try:
          await bot.send_message(aid, admin_txt, reply_markup=markup, parse_mode="HTML")
        except Exception as e:
          print(f"Send admin period report error: {e}")
  except Exception as e:
    print(f"Broadcast period reports error: {e}")


# =====================================================================
# 5. КЛАВИАТУРЫ: УПРАВЛЕНИЕ НА ГЛАВНОЙ СТРАНИЦЕ, ЛИЧНОЕ СВОРАЧИВАЕТСЯ
# =====================================================================


def main_kb(uid: int) -> RMarkup:
  shift_btn = KBtn(text="🔴 Завершить смену") if uid in active_shifts else KBtn(text="⏱ Моя смена")

  if is_admin(uid):
    if uid in staff_personal_expanded:
      kb = [
          [KBtn(text="🔽 Свернуть личное"), KBtn(text="⚙️ Управление")],
          [shift_btn, KBtn(text="🎛 Дежурство")],
          [KBtn(text="🍔 Запросить обед"), KBtn(text="🚕 Такси")],
          [KBtn(text="🧾 Прочие расходы"), KBtn(text="💰 Мой баланс")],
          [KBtn(text="💳 Реквизиты")],
      ]
    else:
      kb = [
          [KBtn(text="⚙️ Управление"), KBtn(text="⚡ Быстрый расход")],
          [KBtn(text="💸 Взаиморасчеты"), KBtn(text="⏱ Смены онлайн")],
          [KBtn(text="➕ Пополнить кассу"), KBtn(text="📊 Отчёт за период")],
          [KBtn(text="👤 Личное меню")],
      ]
    return RMarkup(keyboard=kb, resize_keyboard=True)

  if is_staff_lead(uid):
    if uid in staff_personal_expanded:
      kb = [
          [KBtn(text="🔽 Свернуть личное"), KBtn(text="⚙️ Управление")],
          [shift_btn, KBtn(text="🎛 Дежурство")],
          [KBtn(text="🍔 Запросить обед"), KBtn(text="🚕 Такси")],
          [KBtn(text="🧾 Прочие расходы"), KBtn(text="💰 Мой баланс")],
          [KBtn(text="💳 Реквизиты")],
      ]
    else:
      kb = [
          [KBtn(text="⚙️ Управление"), KBtn(text="⏱ Смены онлайн")],
          [KBtn(text="👤 Личное меню")],
      ]
    return RMarkup(keyboard=kb, resize_keyboard=True)

  kb = [
      [shift_btn, KBtn(text="🎛 Дежурство")],
      [KBtn(text="🍔 Запросить обед"), KBtn(text="🚕 Такси")],
      [KBtn(text="🧾 Прочие расходы"), KBtn(text="💰 Мой баланс")],
      [KBtn(text="💳 Реквизиты")],
  ]
  return RMarkup(keyboard=kb, resize_keyboard=True)


async def broadcast_decision_to_admins(
    msg_refs: list,
    decision_line: str,
    actor_id: int,
    actor_name: str,
    summary_title: str,
):
  for chat_id, msg_id in (msg_refs or []):
    try:
      await bot.edit_message_reply_markup(chat_id=chat_id, message_id=msg_id, reply_markup=None)
    except Exception:
      pass

  for aid in ENV_ADMIN_IDS:
    if aid == actor_id:
      continue
    try:
      await bot.send_message(
          aid,
          f"📢 <b>Решение по запросу:</b> {h(summary_title)}\n"
          f"• Статус: <b>{h(decision_line)}</b>\n"
          f"• Принял решение: <b>{h(actor_name)}</b>",
          parse_mode="HTML",
      )
    except Exception:
      pass


def date_picker_kb(action: str) -> IMarkup:
  now = now_astana()
  d0 = now.strftime("%d.%m.%Y")
  d_prev = (now - timedelta(days=1)).strftime("%d.%m.%Y")
  return IMarkup(inline_keyboard=[
      [IBtn(text=f"📍 Сегодня ({d0})", callback_data=f"pdate|{action}|{d0}")],
      [IBtn(text=f"⏪ Вчера ({d_prev[:5]})", callback_data=f"pdate|{action}|{d_prev}")],
      [IBtn(text="🗓 Календарь", callback_data=f"cal|{action}|{now.year}|{now.month}")],
      [IBtn(text="❌ Отмена", callback_data="cancel_fsm_action")],
  ])


def month_grid_kb(action: str, year: int, month: int) -> IMarkup:
  kb = [[IBtn(text=f"🗓 {MONTHS_RU[month]} {year}", callback_data="noop")]]
  kb.append([IBtn(text=d, callback_data="noop") for d in ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]])
  today = now_astana().date()
  for week in calendar.monthcalendar(year, month):
    row = []
    for day in week:
      if day == 0:
        row.append(IBtn(text=" ", callback_data="noop"))
      else:
        ds = f"{day:02d}.{month:02d}.{year}"
        lbl = f"•{day}•" if (year, month, day) == (today.year, today.month, today.day) else str(day)
        row.append(IBtn(text=lbl, callback_data=f"pdate|{action}|{ds}"))
    kb.append(row)
  py, pm = (year - 1, 12) if month == 1 else (year, month - 1)
  ny, nm = (year + 1, 1) if month == 12 else (year, month + 1)
  kb.append([
      IBtn(text="⬅️", callback_data=f"cal|{action}|{py}|{pm}"),
      IBtn(text="🔙 Быстрые даты", callback_data=f"qdate|{action}"),
      IBtn(text="➡️", callback_data=f"cal|{action}|{ny}|{nm}"),
  ])
  kb.append([IBtn(text="❌ Отмена", callback_data="cancel_fsm_action")])
  return IMarkup(inline_keyboard=kb)


@dp.callback_query(F.data == "noop")
async def cb_noop(c: types.CallbackQuery):
  await c.answer()


@dp.callback_query(F.data.startswith("cal|"))
async def cb_cal_nav(c: types.CallbackQuery):
  await c.answer()
  _, act, y, m = c.data.split("|")
  await c.message.edit_reply_markup(reply_markup=month_grid_kb(act, int(y), int(m)))


@dp.callback_query(F.data.startswith("qdate|"))
async def cb_qdate_nav(c: types.CallbackQuery):
  await c.answer()
  _, act = c.data.split("|")
  await c.message.edit_reply_markup(reply_markup=date_picker_kb(act))


# =====================================================================
# 6. СБРОС FSM, ГЛАВНАЯ СТРАНИЦА УПРАВЛЕНИЯ И РАЗВОРОТ ЛИЧНОГО МЕНЮ
# =====================================================================


@dp.message(Command("cancel"))
@dp.message(StateFilter("*"), F.text.in_(NAV_BTNS))
async def cancel_active_fsm_on_nav(m: types.Message, state: FSMContext):
  await state.clear()
  waiting_reqs.discard(m.from_user.id)
  if m.text in NAV_BTNS:
    if m.text == "⚙️ Управление":
      await cmd_panel(m)
    elif m.text == "⚡ Быстрый расход":
      await msg_quick_expense_direct(m, state)
    elif m.text == "💸 Взаиморасчеты":
      await msg_paylist_direct(m)
    elif m.text == "⏱ Смены онлайн":
      await msg_shifts_direct(m)
    elif m.text == "➕ Пополнить кассу":
      await msg_topup_direct(m, state)
    elif m.text == "📊 Отчёт за период":
      await msg_report_menu(m)
    elif m.text == "👤 Личное меню":
      await msg_expand_personal(m)
    elif m.text == "🔽 Свернуть личное":
      await msg_collapse_personal(m)
    elif m.text == "⏱ Моя смена":
      await msg_shift(m)
    elif m.text == "🔴 Завершить смену":
      await msg_end_shift_direct(m)
    elif m.text == "🎛 Дежурство":
      await msg_duty_menu(m)
    elif m.text == "🍔 Запросить обед":
      await msg_meal_request(m)
    elif m.text == "🚕 Такси":
      await msg_taxi_prompt(m)
    elif m.text == "🧾 Прочие расходы":
      await msg_other_expenses_prompt(m)
    elif m.text == "💰 Мой баланс":
      await msg_balance(m)
    elif m.text == "💳 Реквизиты":
      await msg_reqs(m)
    return
  await m.answer("🔄 <b>Действие отменено.</b>", reply_markup=main_kb(m.from_user.id), parse_mode="HTML")


@dp.callback_query(F.data == "cancel_fsm_action")
async def cb_cancel_fsm_action(c: types.CallbackQuery, state: FSMContext):
  await c.answer("Отменено")
  await state.clear()
  waiting_reqs.discard(c.from_user.id)
  await c.message.edit_text("❌ <b>Действие отменено.</b>", parse_mode="HTML")


@dp.message(CommandStart())
async def cmd_start(m: types.Message, state: FSMContext):
  await state.clear()
  waiting_reqs.discard(m.from_user.id)
  uid = m.from_user.id
  name = await get_emp(m.from_user)
  cur_period = get_pay_period(now_astana())

  if is_staff_lead(uid):
    staff_personal_expanded.discard(uid)
    await render_control_panel(m, uid, send_reply_kb=True)
    return

  await m.answer(
      f"👋 <b>Привет, {h(name)}!</b>\n━━━━━━━━━━━━━━\n"
      f"🕒 Время Астаны: <b>{now_astana().strftime('%H:%M')}</b>\n"
      f"📅 Расчетный период: <b>{h(cur_period)}</b>\n\n"
      f"<blockquote>Отправляйте фото чеков (можно сразу несколько), скриншоты доставки и такси, PDF-чеки или отмечайте смены и дежурства.</blockquote>\n"
      f"{PAYMENT_NOTICE_HTML}",
      reply_markup=main_kb(uid), parse_mode="HTML",
  )


@dp.message(F.text == "👤 Личное меню")
async def msg_expand_personal(m: types.Message):
  uid = m.from_user.id
  if not is_staff_lead(uid):
    return
  staff_personal_expanded.add(uid)
  name = await get_emp(m.from_user)
  kb = IMarkup(inline_keyboard=[[IBtn(text="🔽 Свернуть личное", callback_data="personal_collapse")]])
  await m.answer(
      f"👤 <b>Личный режим — {h(name)}</b>\n"
      f"<i>Сейчас все добавленные вами чеки, дежурства (пультовые), обеды и смены записываются в ваш личный баланс.</i>\n"
      f"<i>Чтобы вернуться в Кассу управления, нажмите «🔽 Свернуть личное».</i>",
      reply_markup=main_kb(uid),
      parse_mode="HTML",
  )
  await m.answer("📌 Быстрый возврат в Управление:", reply_markup=kb, parse_mode="HTML")


@dp.message(F.text == "🔽 Свернуть личное")
async def msg_collapse_personal(m: types.Message):
  uid = m.from_user.id
  staff_personal_expanded.discard(uid)
  if is_staff_lead(uid):
    await render_control_panel(m, uid, send_reply_kb=True)
  else:
    await m.answer("✅ Главное меню обновлено.", reply_markup=main_kb(uid))


@dp.callback_query(F.data == "personal_collapse")
async def cb_personal_collapse(c: types.CallbackQuery):
  await c.answer("Личное меню свёрнуто")
  uid = c.from_user.id
  staff_personal_expanded.discard(uid)
  try:
    await c.message.delete()
  except Exception:
    pass
  if is_staff_lead(uid):
    await render_control_panel(c.message, uid, send_reply_kb=True)


async def grant_management_by_password(m: types.Message):
  uid = m.from_user.id
  staff_personal_expanded.discard(uid)
  if is_admin(uid):
    await render_control_panel(m, uid, send_reply_kb=True)
    return
  password_managers.add(uid)
  managers.add(uid)
  await m.answer(
      "🔓 <b>Доступ к управлению (контроль смен команды) активирован!</b>\n"
      "<i>Доступ к финансам и кассе открыт только для ID, прописанных в .env.</i>",
      reply_markup=main_kb(uid), parse_mode="HTML",
  )
  await render_control_panel(m, uid, send_reply_kb=True)


@dp.message(Command("disa2026"))
async def cmd_disa2026_shortcut(m: types.Message):
  await grant_management_by_password(m)


@dp.message(Command("login"))
async def cmd_login(m: types.Message):
  parts = m.text.split(maxsplit=1)
  if len(parts) > 1 and parts[1].strip() == ADMIN_PASSWORD:
    await grant_management_by_password(m)
  else:
    await m.answer("⚠️ Неверный пароль доступа к управлению.")


@dp.message(Command("manager"))
async def cmd_manager(m: types.Message):
  parts = m.text.split(maxsplit=1)
  if len(parts) > 1 and parts[1].strip() in (MANAGER_PASSWORD, ADMIN_PASSWORD):
    await grant_management_by_password(m)


@dp.message(F.text == "💰 Мой баланс")
async def msg_balance(m: types.Message):
  wait = await m.answer("⏳ Загружаю ваш личный баланс...")
  uid = m.from_user.id
  name = await get_emp(m.from_user)
  cur_period = get_pay_period(now_astana())

  def _load():
    _, debt_items = get_debts_sync(name, uid)
    hrs_val, sh_cnt = get_worked_hours_sync(name, uid, cur_period)
    return debt_items, hrs_val, sh_cnt

  items, hrs, shifts_cnt = await asyncio.to_thread(_load)

  total = sum(x["amount"] for x in items)
  taxi_sum = sum(x["amount"] for x in items if x["cat"] == "Такси" and x["amount"] > 0 and x["period"] == cur_period)
  meals_sum = sum(x["amount"] for x in items if x["cat"] == "Обеденные" and x["amount"] > 0 and x["period"] == cur_period)
  duty_items = [x for x in items if x["cat"] == "Прочие расходы" and x["amount"] > 0 and x["period"] == cur_period and is_duty_operation(x["comment"])]
  duty_sum = sum(x["amount"] for x in duty_items)
  other_sum = sum(x["amount"] for x in items if x["cat"] == "Прочие расходы" and x["amount"] > 0 and x["period"] == cur_period and not is_duty_operation(x["comment"]))
  advance_sum = sum(abs(x["amount"]) for x in items if x["amount"] < 0)

  if total > 0.01:
    status = f"💵 <b>Личный баланс к выплате: {fmt_kzt(total)}</b>"
  elif total < -0.01:
    status = f"🟢 <b>Аванс / подотчётный остаток: +{fmt_kzt(abs(total))}</b>"
  else:
    status = "✨ <b>Все расчёты закрыты (0 ₸)</b>"

  adv_line = f"\n💳 <i>Выдано авансом / подотчёт: {fmt_kzt(advance_sum)}</i>" if advance_sum > 0 else ""

  await wait.edit_text(
      f"👤 <b>Личный баланс: {h(name)}</b>\n"
      f"📅 Период: <b>{h(cur_period)}</b>\n"
      f"⏱ Смен: <b>{shifts_cnt}</b> | Отработано за период: <b>{hrs:.2f} ч.</b>\n━━━━━━━━━━━━━━\n"
      f"{status}{adv_line}\n\n"
      f"📊 <b>Накоплено за текущий период:</b>\n"
      f"• 🎛 Дежурства и пультовые ({len(duty_items)} вых.): <b>{fmt_kzt(duty_sum)}</b>\n"
      f"• 🚕 Такси: <b>{fmt_kzt(taxi_sum)}</b>\n"
      f"• 🍔 Обеды: <b>{fmt_kzt(meals_sum)}</b>\n"
      f"• 🧾 Прочие расходы: <b>{fmt_kzt(other_sum)}</b>\n\n"
      f"{PAYMENT_NOTICE_HTML}",
      parse_mode="HTML",
  )


@dp.message(F.text == "💳 Реквизиты")
async def msg_reqs(m: types.Message):
  name = await get_emp(m.from_user)
  uid_str = str(m.from_user.id)

  def read_req():
    with sheets_lock:
      rows = spreadsheet.worksheet("Выплаты команде").get_all_values()[1:]
    for r in rows:
      r_cid = str(r[11]).strip() if len(r) > 11 else ""
      if len(r) >= 3 and ((r_cid and r_cid == uid_str) or r[0].strip().lower() == name.lower()):
        return r[2].strip().lstrip("'") if r[2].strip() not in ["-", ""] else "Не указаны"
    return "Не указаны"

  reqs = await asyncio.to_thread(read_req)
  kb = IMarkup(inline_keyboard=[[IBtn(text="✏️ Изменить реквизиты", callback_data="edit_reqs")]])
  await m.answer(
      f"💳 <b>Реквизиты для выплат</b>\n━━━━━━━━━━━━━━\n👤 <b>{h(name)}</b>\n<blockquote><code>{h(reqs)}</code></blockquote>\n"
      f"{PAYMENT_NOTICE_HTML}",
      reply_markup=kb, parse_mode="HTML",
  )


@dp.callback_query(F.data == "edit_reqs")
async def cb_edit_reqs(c: types.CallbackQuery):
  await c.answer()
  waiting_reqs.add(c.from_user.id)
  kb = IMarkup(inline_keyboard=[[IBtn(text="❌ Отмена", callback_data="cancel_fsm_action")]])
  await c.message.edit_text("📝 <b>Отправьте номер Kaspi / ИИН одним сообщением:</b>", reply_markup=kb, parse_mode="HTML")


# =====================================================================
# 7. СМЕНЫ: КАЖДЫЕ 6 Ч. ОБЕД (5 Ч. НА ПОДТВЕРЖДЕНИЕ) И ЗАВЕРШЕНИЕ ПО ВРЕМЕНИ
# =====================================================================


async def finish_shift(
    uid: int, end_dt: datetime, auto: bool = False,
    closed_by: str = None,
) -> str | None:
  shift = active_shifts.pop(uid, None)
  if not shift:
    return None
  dur = max(timedelta(0), end_dt - shift["start"])
  hours_float = dur.total_seconds() / 3600.0
  h_int, m_int = int(dur.total_seconds() // 3600), int((dur.total_seconds() % 3600) // 60)

  status = "Автозакрытие" if auto else (f"Завершена ({closed_by})" if closed_by else "Завершена")
  await asyncio.to_thread(log_shift_end_sync, shift["id"], end_dt, hours_float, auto, status, shift)

  fed_on_site = bool(shift.get("fed_on_site", False))
  already_credited_blocks = int(shift.get("meals_credited", 0))
  completed_blocks = int(hours_float // SHIFT_INTERVAL_H)

  extra_blocks = 0
  if not auto and not fed_on_site and completed_blocks > already_credited_blocks:
    extra_blocks = completed_blocks - already_credited_blocks
    for b in range(already_credited_blocks + 1, completed_blocks + 1):
      milestone_h = b * SHIFT_INTERVAL_H
      await asyncio.to_thread(
          add_operation_sync,
          shift["date"], "Обеденные", MEAL_AMOUNT, shift["emp"],
          f"Обеденные ({milestone_h} ч. смены, {shift['id']}, {shift['comment']})", "К возмещению",
          chat_id=uid,
      )
    shift["meals_credited"] = completed_blocks

  total_blocks = int(shift.get("meals_credited", 0))
  meal_lines = []
  if extra_blocks > 0:
    meal_lines.append(f"🍔 <b>Обеденные начислены: +{fmt_kzt(extra_blocks * MEAL_AMOUNT)}!</b>")
  if total_blocks > 0:
    meal_lines.append(f"🍽 <b>Всего обеденных за смену: {fmt_kzt(total_blocks * MEAL_AMOUNT)}</b> ({total_blocks} × 6 ч.)")
  if fed_on_site:
    meal_lines.append("🍽 <i>Питание было организовано на площадке — доп. обеденные не начислялись.</i>")
  if auto:
    meal_lines.append("ℹ️ <i>Продление не подтверждено в течение 5 ч. — обеденные за последний период не начислены.</i>")

  meal_info = ("\n" + "\n".join(meal_lines)) if meal_lines else ""
  title = "⏰ <b>Смена закрыта автоматически (не продлена в течение 5 ч.)</b>" if auto else "🔴 <b>Смена завершена и записана в табель!</b>"
  return (
      f"{title}\n━━━━━━━━━━━━━━\n"
      f"📅 Дата старта: <b>{h(shift['date'])}</b>\n"
      f"📝 Площадка: <i>{h(shift['comment'])}</i>\n"
      f"🕒 Время: {shift['start'].strftime('%H:%M')} ➔ {end_dt.strftime('%H:%M')}\n"
      f"⏱ Отработано: <b>{h_int} ч. {m_int} мин. ({hours_float:.2f} ч.)</b>"
      f"{meal_info}"
  )


async def shift_timer_loop():
  while True:
    try:
      now = now_astana()
      for uid, s in list(active_shifts.items()):
        if s.get("waiting"):
          if now >= s["prompt_at"] + timedelta(hours=SHIFT_TIMEOUT_H):
            txt = await finish_shift(uid, end_dt=s["prompt_at"], auto=True)
            if txt:
              try:
                await bot.send_message(uid, txt, reply_markup=main_kb(uid), parse_mode="HTML")
              except Exception:
                pass
        elif now >= s["next_check"]:
          s["waiting"] = True
          s["prompt_at"] = s["next_check"]
          block_num = int(s.get("meals_credited", 0)) + 1
          milestone_h = block_num * SHIFT_INTERVAL_H
          deadline_str = (s["prompt_at"] + timedelta(hours=SHIFT_TIMEOUT_H)).strftime("%H:%M")

          kb = IMarkup(inline_keyboard=[
              [IBtn(text=f"🟢 Продолжаю работать (+{SHIFT_INTERVAL_H} ч)", callback_data="shift_extend")],
              [IBtn(text="🔴 Завершить смену", callback_data="shift_end_inline")],
          ])
          meal_hint = (
              "<i>Питание было на площадке — смена продлится без начисления обеденных.</i>"
              if s.get("fed_on_site")
              else f"чтобы начислились обеденные ({fmt_kzt(MEAL_AMOUNT)}).\n<i>При непродлении в течение 5 часов смена закроется автоматически без начисления обеденных.</i>"
          )
          try:
            await bot.send_message(
                uid,
                f"⏰ <b>Прошло {milestone_h} ч. смены!</b>\n━━━━━━━━━━━━━━\n"
                f"📅 Дата: <b>{h(s['date'])}</b>\n📝 Площадка: {h(s['comment'])}\n\n"
                f"Подтвердите продление смены в течение <b>{SHIFT_TIMEOUT_H} часов</b> (до <b>{deadline_str}</b>), "
                f"{meal_hint}",
                reply_markup=kb, parse_mode="HTML",
            )
          except Exception:
            pass
    except Exception as e:
      print(f"Shift timer error: {e}")
    await asyncio.sleep(60)


async def period_report_scheduler_loop():
  while True:
    try:
      now = now_astana()
      last_day = calendar.monthrange(now.year, now.month)[1]

      if now.hour >= 18 and now.day in (14, last_day - 1):
        cur_period = get_pay_period(now)
        flag = f"rem_{cur_period}"
        if await asyncio.to_thread(check_and_mark_scheduler_flag_sync, flag):
          await send_period_reports_to_all(cur_period, is_final=False)

      if now.hour >= 10 and now.day in (1, 16):
        prev_period = get_previous_pay_period(now)
        flag = f"rep_{prev_period}"
        if await asyncio.to_thread(check_and_mark_scheduler_flag_sync, flag):
          await asyncio.to_thread(sync_roles_and_formulas)
          await send_period_reports_to_all(prev_period, is_final=True)
    except Exception as e:
      print(f"Period report scheduler error: {e}")
    await asyncio.sleep(60)


@dp.message(F.text == "🔴 Завершить смену")
async def msg_end_shift_direct(m: types.Message):
  uid = m.from_user.id
  if uid not in active_shifts:
    return await m.answer("У вас нет активной смены.", reply_markup=main_kb(uid))
  s = active_shifts[uid]
  now = now_astana()
  kb = IMarkup(inline_keyboard=[
      [IBtn(text=f"🔴 Завершить сейчас ({now.strftime('%H:%M')})", callback_data="shift_end_inline")],
      [IBtn(text="🕒 Завершить по времени (забыл закрыть)", callback_data="shift_end_by_time")],
  ])
  await m.answer(
      f"🔴 <b>Завершение смены ({h(s['date'])}, старт {s['start'].strftime('%H:%M')})</b>\n"
      f"Выберите способ закрытия:",
      reply_markup=kb, parse_mode="HTML",
  )


@dp.callback_query(F.data == "shift_end_inline")
async def cb_shift_end_inline(c: types.CallbackQuery):
  await c.answer()
  uid = c.from_user.id
  txt = await finish_shift(uid, end_dt=now_astana(), auto=False)
  await c.message.edit_text(txt or "Смена уже завершена.", parse_mode="HTML")
  await bot.send_message(uid, "✅ <b>Смена закрыта.</b>", reply_markup=main_kb(uid), parse_mode="HTML")


@dp.callback_query(F.data == "shift_end_by_time")
async def cb_shift_end_by_time(c: types.CallbackQuery, state: FSMContext):
  await c.answer()
  uid = c.from_user.id
  s = active_shifts.get(uid)
  if not s:
    return await c.message.edit_text("⚠️ Активная смена не найдена.")
  await state.set_state(Form.end_by_time)
  kb = IMarkup(inline_keyboard=[[IBtn(text="❌ Отмена", callback_data="cancel_fsm_action")]])
  await c.message.edit_text(
      f"🕒 <b>Завершение смены по фактическому времени</b>\n━━━━━━━━━━━━━━\n"
      f"📅 Дата старта: <b>{h(s['date'])}</b> | Старт: <b>{s['start'].strftime('%H:%M')}</b>\n\n"
      f"Введите время, во сколько вы фактически закончили работу:\n"
      f"<blockquote>Пример: <code>19:00</code> или <code>до 19</code></blockquote>",
      reply_markup=kb, parse_mode="HTML",
  )


@dp.message(Form.end_by_time, F.text)
async def process_end_by_time(m: types.Message, state: FSMContext):
  uid = m.from_user.id
  s = active_shifts.get(uid)
  if not s:
    await state.clear()
    return await m.answer("⚠️ Активная смена уже закрыта.", reply_markup=main_kb(uid))

  start_dt = s["start"]
  end_dt = parse_single_time(m.text, start_dt.date())
  if not end_dt:
    return await m.answer("⚠️ Укажите время в формате <code>19:00</code> или <code>19</code>:", parse_mode="HTML")

  if end_dt == start_dt:
    return await m.answer("⚠️ Время окончания не может совпадать со временем старта:", parse_mode="HTML")

  if end_dt < start_dt:
    end_dt += timedelta(days=1)

  now = now_astana()
  if end_dt > now + timedelta(minutes=5):
    return await m.answer(
        f"⚠️ Время окончания (<b>{end_dt.strftime('%d.%m %H:%M')}</b>) не может быть в будущем!\n"
        "Введите фактическое время окончания:",
        parse_mode="HTML",
    )

  await state.clear()
  shift_snapshot = active_shifts.pop(uid)
  dur = max(timedelta(0), end_dt - start_dt)
  hours_float = dur.total_seconds() / 3600.0

  if is_admin(uid):
    active_shifts[uid] = shift_snapshot
    txt = await finish_shift(uid, end_dt=end_dt, auto=False)
    return await m.answer(txt, reply_markup=main_kb(uid), parse_mode="HTML")

  rid = f"SE-{random.randint(1000, 9999)}"
  msg_refs = []
  pending_shifts[rid] = {
      "uid": uid,
      "type": "end_by_time",
      "shift": shift_snapshot,
      "end": end_dt,
      "emp": shift_snapshot["emp"],
      "date": shift_snapshot["date"],
      "comment": shift_snapshot["comment"],
      "msg_refs": msg_refs,
  }

  kb = IMarkup(inline_keyboard=[[
      IBtn(text="✅ Одобрить время закрытия", callback_data=f"s_appr_end|{rid}"),
      IBtn(text="❌ Отклонить", callback_data=f"s_rej|{rid}"),
  ]])
  for lid in ENV_ADMIN_IDS | managers:
    try:
      sent = await bot.send_message(
          lid,
          f"🕒 <b>Запрос завершения смены по времени</b>\n━━━━━━━━━━━━━━\n"
          f"👤 Сотрудник: <b>{h(shift_snapshot['emp'])}</b>\n"
          f"📅 Дата: <b>{h(shift_snapshot['date'])}</b>\n"
          f"⏱ Интервал: <b>{start_dt.strftime('%H:%M')} ➔ {end_dt.strftime('%H:%M')}</b> ({hours_float:.2f} ч.)\n"
          f"📝 Площадка: <i>{h(shift_snapshot['comment'])}</i>",
          reply_markup=kb, parse_mode="HTML",
      )
      msg_refs.append((lid, sent.message_id))
    except Exception:
      pass

  await m.answer(
      f"⏳ <b>Запрос на закрытие смены в {end_dt.strftime('%H:%M')} ({hours_float:.2f} ч.) отправлен на согласование!</b>",
      reply_markup=main_kb(uid), parse_mode="HTML",
  )


@dp.message(F.text == "⏱ Моя смена")
async def msg_shift(m: types.Message):
  uid = m.from_user.id
  if uid not in active_shifts:
    kb = IMarkup(inline_keyboard=[
        [IBtn(text="🟢 Начать смену прямо сейчас", callback_data="smode|now")],
        [IBtn(text="🕒 Начать смену (задним числом)", callback_data="smode|retro")],
        [IBtn(text="✅ Внести полностью отработанную смену", callback_data="smode|retro_full")],
    ])
    await m.answer("⏱ <b>Учет рабочего времени</b>\nУ вас нет активной смены. Выберите действие:", reply_markup=kb, parse_mode="HTML")
  else:
    s = active_shifts[uid]
    dur = now_astana() - s["start"]
    hr, mn = int(dur.total_seconds() // 3600), int((dur.total_seconds() % 3600) // 60)
    btns = [
        [IBtn(text="🔴 Завершить смену сейчас", callback_data="shift_end_inline")],
        [IBtn(text="🕒 Завершить по времени (забыл закрыть)", callback_data="shift_end_by_time")],
    ]
    if s.get("waiting"):
      btns.insert(0, [IBtn(text=f"🟢 Продлить смену (+{SHIFT_INTERVAL_H} ч)", callback_data="shift_extend")])
    credited_cnt = int(s.get("meals_credited", 0))
    meal_status = f" (🍔 <i>Обедов начислено: {credited_cnt}</i>)" if credited_cnt > 0 else ""
    fed_status = "\n🍽 <i>Питание организовано на площадке (без доп. обедных)</i>" if s.get("fed_on_site") else ""
    await m.answer(
        f"🟢 <b>Смена активна ({h(s['id'])})</b>{meal_status}\n━━━━━━━━━━━━━━\n"
        f"📅 Дата: <b>{h(s['date'])}</b>\n"
        f"📝 Площадка: <i>{h(s['comment'])}</i>\n"
        f"🕒 Старт: <b>{s['start'].strftime('%H:%M')}</b> (в работе: {hr} ч. {mn} мин.)\n"
        f"⏰ Следующая отметка 6 ч.: {s['next_check'].strftime('%H:%M')}{fed_status}",
        reply_markup=IMarkup(inline_keyboard=btns), parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("smode|"))
async def cb_smode(c: types.CallbackQuery, state: FSMContext):
  await c.answer()
  mode = c.data.split("|")[1]

  if mode == "now":
    if c.from_user.id in active_shifts:
      return await c.message.edit_text("⚠️ У вас уже есть активная смена.", parse_mode="HTML")
    today_str = now_astana().strftime("%d.%m.%Y")
    await state.update_data(date=today_str)
    await state.set_state(Form.shift_comment)
    kb = IMarkup(inline_keyboard=[[IBtn(text="❌ Отмена", callback_data="cancel_fsm_action")]])
    await c.message.edit_text(
        f"🟢 <b>Старт смены: Сегодня ({today_str})</b>\n\n"
        f"📝 <b>Напишите короткий комментарий (площадка / задача):</b>\n"
        f"<blockquote>Например: <code>Склад погрузка</code> или <code>Концертный зал</code></blockquote>",
        reply_markup=kb, parse_mode="HTML",
    )
  elif mode == "retro_full":
    await c.message.edit_text("📅 <b>Выберите дату завершенной смены:</b>", reply_markup=date_picker_kb("s_retro_full"), parse_mode="HTML")
  else:
    await c.message.edit_text("📅 <b>Выберите дату, когда началась смена:</b>", reply_markup=date_picker_kb("s_retro"), parse_mode="HTML")


@dp.callback_query(F.data == "shift_extend")
async def cb_shift_extend(c: types.CallbackQuery):
  uid = c.from_user.id
  lock = shift_extend_locks.setdefault(uid, asyncio.Lock())
  if lock.locked():
    return await c.answer("Обрабатываю...", show_alert=False)

  async with lock:
    s = active_shifts.get(uid)
    if not s:
      return await c.answer("Смена уже закрыта", show_alert=True)
    if not s.get("waiting"):
      return await c.answer("Смена уже продлена!", show_alert=True)

    now = now_astana()
    base_point = s.get("prompt_at") or now
    if now >= base_point + timedelta(hours=SHIFT_TIMEOUT_H):
      txt = await finish_shift(uid, end_dt=base_point, auto=True)
      return await c.message.edit_text(txt or "Время на продление (5 ч.) истекло, смена закрыта.", parse_mode="HTML")

    await c.answer(f"Продлено на {SHIFT_INTERVAL_H} часов!")
    s["waiting"] = False

    already_credited = int(s.get("meals_credited", 0))
    elapsed_h = max(0.0, (now - s["start"]).total_seconds() / 3600.0)
    target_blocks = max(already_credited + 1, int(elapsed_h // SHIFT_INTERVAL_H))
    newly_credited = target_blocks - already_credited

    if s.get("fed_on_site"):
      next_milestone = s["start"] + timedelta(hours=(target_blocks + 1) * SHIFT_INTERVAL_H)
      s["next_check"] = next_milestone if next_milestone > now else now + timedelta(hours=SHIFT_INTERVAL_H)
      return await c.message.edit_text(
          f"✅ <b>Смена продлена (+{SHIFT_INTERVAL_H} ч.)!</b>\n━━━━━━━━━━━━━━\n"
          f"🍽 <i>Питание организовано на площадке — обеденные 2 500 ₸ не начисляются.</i>\n"
          f"⏰ Следующая проверка в <b>{s['next_check'].strftime('%H:%M')}</b>.",
          parse_mode="HTML",
      )

    s["meals_credited"] = target_blocks
    next_milestone = s["start"] + timedelta(hours=(target_blocks + 1) * SHIFT_INTERVAL_H)
    s["next_check"] = next_milestone if next_milestone > now else now + timedelta(hours=SHIFT_INTERVAL_H)

    for b in range(already_credited + 1, target_blocks + 1):
      milestone_h = b * SHIFT_INTERVAL_H
      await asyncio.to_thread(
          add_operation_sync,
          s["date"], "Обеденные", MEAL_AMOUNT, s["emp"],
          f"Обеденные ({milestone_h} ч. смены, {s['id']}, {s['comment']})", "К возмещению",
          chat_id=uid,
      )

    credited_sum = newly_credited * MEAL_AMOUNT
    total_milestone_h = target_blocks * SHIFT_INTERVAL_H
    await c.message.edit_text(
        f"✅ <b>Смена продлена (+{SHIFT_INTERVAL_H} ч.)!</b>\n━━━━━━━━━━━━━━\n"
        f"🍔 <b>Обеденные начислены: +{fmt_kzt(credited_sum)}</b> (за {total_milestone_h} ч. смены)\n"
        f"⏰ Следующая проверка в <b>{s['next_check'].strftime('%H:%M')}</b>.",
        parse_mode="HTML",
    )


@dp.message(Form.shift_comment, F.text)
async def process_shift_comment(m: types.Message, state: FSMContext):
  data = await state.get_data()
  await state.clear()
  if "date" not in data:
    return await m.answer("⚠️ Сессия ввода устарела. Нажмите «⏱ Моя смена» заново.", reply_markup=main_kb(m.from_user.id))
  if m.from_user.id in active_shifts:
    return await m.answer("⚠️ У вас уже есть активная смена.", reply_markup=main_kb(m.from_user.id))

  now = now_astana()
  nxt = now + timedelta(hours=SHIFT_INTERVAL_H)
  emp = await get_emp(m.from_user)
  shift_id = f"SH-{random.randint(10000, 99999)}"
  comment = m.text.strip()

  active_shifts[m.from_user.id] = {
      "id": shift_id, "date": data["date"], "start": now, "emp": emp,
      "comment": comment, "next_check": nxt, "waiting": False, "prompt_at": None,
      "meals_credited": 0, "fed_on_site": False, "uid": m.from_user.id,
  }
  await asyncio.to_thread(log_shift_start_sync, shift_id, data["date"], emp, now, comment, m.from_user.id)

  await m.answer(
      f"🟢 <b>Смена начата и внесена в таблицу!</b>\n━━━━━━━━━━━━━━\n"
      f"📅 Дата: <b>{h(data['date'])}</b>\n📝 Площадка: <i>{h(comment)}</i>\n"
      f"🕒 Старт: <b>{now.strftime('%H:%M')}</b> (через 6 ч., в {nxt.strftime('%H:%M')}, придёт запрос продления и начисления обеденных)",
      reply_markup=main_kb(m.from_user.id), parse_mode="HTML",
  )


# --- СТАРТ СМЕНЫ ЗАДНИМ ЧИСЛОМ ---
@dp.message(Form.retro_time, F.text)
async def process_retro_time(m: types.Message, state: FSMContext):
  data = await state.get_data()
  date_str = data.get("date", now_astana().strftime("%d.%m.%Y"))
  text = m.text.strip().lower()

  try:
    base_date = datetime.strptime(date_str, "%d.%m.%Y").date()
  except ValueError:
    base_date = now_astana().date()

  now = now_astana()
  target = parse_single_time(text, base_date)

  if not target and "назад" in text:
    nums = re.findall(r"\d+", text)
    if nums:
      target = now - timedelta(hours=int(nums[0]))
      date_str = target.strftime("%d.%m.%Y")

  if not target:
    return await m.answer(
        "⚠️ <b>Не удалось распознать время.</b>\n"
        "Укажите время начала смены в формате <code>06:00</code> или <code>с 6</code>:", parse_mode="HTML"
    )

  if target > now:
    return await m.answer(
        f"⚠️ Время начала (<b>{target.strftime('%d.%m.%Y %H:%M')}</b>) не может быть в будущем!\n"
        "Введите фактическое время начала:", parse_mode="HTML"
    )

  await state.update_data(date=date_str, retro_iso=target.isoformat())
  await state.set_state(Form.retro_comment)
  kb = IMarkup(inline_keyboard=[[IBtn(text="❌ Отмена", callback_data="cancel_fsm_action")]])
  await m.answer(
      f"🕒 Время старта: <b>{target.strftime('%d.%m.%Y в %H:%M')}</b>\n\n"
      f"📝 <b>Напишите короткий комментарий к смене (площадка / задача):</b>",
      reply_markup=kb, parse_mode="HTML",
  )


@dp.message(Form.retro_comment, F.text)
async def process_retro_comment(m: types.Message, state: FSMContext):
  data = await state.get_data()
  await state.clear()
  if "retro_iso" not in data or "date" not in data:
    return await m.answer("⚠️ Сессия ввода устарела. Начните заново через «⏱ Моя смена».", reply_markup=main_kb(m.from_user.id))

  target = datetime.fromisoformat(data["retro_iso"])
  date_str = data["date"]
  comment = m.text.strip()
  rid = f"SR-{random.randint(1000, 9999)}"
  emp = await get_emp(m.from_user)

  msg_refs = []
  pending_shifts[rid] = {
      "uid": m.from_user.id, "type": "start",
      "date": date_str, "start": target,
      "emp": emp, "comment": comment,
      "msg_refs": msg_refs,
  }

  kb = IMarkup(inline_keyboard=[[
      IBtn(text="✅ Одобрить", callback_data=f"s_appr|{rid}"),
      IBtn(text="❌ Отклонить", callback_data=f"s_rej|{rid}"),
  ]])
  for lid in ENV_ADMIN_IDS | managers:
    try:
      sent = await bot.send_message(
          lid,
          f"⚠️ <b>Запрос старта смены (задним числом)</b>\n━━━━━━━━━━━━━━\n"
          f"👤 Сотрудник: <b>{h(emp)}</b>\n📅 Дата: <b>{h(date_str)}</b>\n"
          f"🕒 Фактический старт: <b>{target.strftime('%H:%M')}</b>\n"
          f"📝 Площадка: <i>{h(comment)}</i>",
          reply_markup=kb, parse_mode="HTML",
      )
      msg_refs.append((lid, sent.message_id))
    except Exception:
      pass

  await m.answer(
      f"⏳ Запрос на начало смены с <b>{target.strftime('%d.%m.%Y в %H:%M')}</b> ({h(comment)}) отправлен на согласование.",
      reply_markup=main_kb(m.from_user.id), parse_mode="HTML",
  )


# --- ПОЛНАЯ ЗАВЕРШЕННАЯ СМЕНА ЗАДНИМ ЧИСЛОМ ---
@dp.message(Form.retro_full_time, F.text)
async def process_retro_full_time(m: types.Message, state: FSMContext):
  data = await state.get_data()
  date_str = data.get("date", now_astana().strftime("%d.%m.%Y"))

  try:
    base_date = datetime.strptime(date_str, "%d.%m.%Y").date()
  except ValueError:
    base_date = now_astana().date()

  start_dt, end_dt = parse_time_range(m.text, base_date)
  if not start_dt or not end_dt:
    return await m.answer(
        "⚠️ <b>Укажите корректный интервал времени (начало и конец, не совпадающие).</b>\n"
        "Пример: <code>с 6 до 19</code>, <code>06:00 - 19:00</code> или ночная <code>22:00 - 04:00</code>:",
        parse_mode="HTML",
    )

  now = now_astana()
  if end_dt > now + timedelta(minutes=5):
    return await m.answer(
        f"⚠️ Время окончания смены (<b>{end_dt.strftime('%d.%m %H:%M')}</b>) не может быть в будущем!\n"
        "Введите фактическое время отработанной смены:",
        parse_mode="HTML",
    )

  await state.update_data(date=date_str, start_iso=start_dt.isoformat(), end_iso=end_dt.isoformat())
  await state.set_state(Form.retro_full_comment)
  kb = IMarkup(inline_keyboard=[[IBtn(text="❌ Отмена", callback_data="cancel_fsm_action")]])

  dur = max(timedelta(0), end_dt - start_dt)
  hours_float = dur.total_seconds() / 3600.0
  blocks = int(hours_float // SHIFT_INTERVAL_H)
  overnight_tag = " (переход через ночь)" if end_dt.date() > start_dt.date() else ""
  meal_hint = f"\n🍔 <i>Будут начислены обеденные: {fmt_kzt(blocks * MEAL_AMOUNT)} ({blocks} × 6 ч.)</i>" if blocks > 0 else ""

  await m.answer(
      f"🕒 Время: <b>{start_dt.strftime('%H:%M')} до {end_dt.strftime('%H:%M')}</b>{overnight_tag} ({hours_float:.2f} ч.){meal_hint}\n\n"
      f"📝 <b>Напишите комментарий к этой смене (площадка / задача):</b>",
      reply_markup=kb, parse_mode="HTML",
  )


@dp.message(Form.retro_full_comment, F.text)
async def process_retro_full_comment(m: types.Message, state: FSMContext):
  data = await state.get_data()
  await state.clear()
  if "start_iso" not in data or "end_iso" not in data or "date" not in data:
    return await m.answer("⚠️ Сессия ввода устарела. Начните заново через «⏱ Моя смена».", reply_markup=main_kb(m.from_user.id))

  start_dt = datetime.fromisoformat(data["start_iso"])
  end_dt = datetime.fromisoformat(data["end_iso"])
  date_str = data["date"]
  comment = m.text.strip()
  rid = f"SRF-{random.randint(1000, 9999)}"
  emp = await get_emp(m.from_user)

  msg_refs = []
  pending_shifts[rid] = {
      "uid": m.from_user.id, "type": "full",
      "date": date_str, "start": start_dt, "end": end_dt,
      "emp": emp, "comment": comment,
      "msg_refs": msg_refs,
  }

  dur = max(timedelta(0), end_dt - start_dt)
  hours_float = dur.total_seconds() / 3600.0
  blocks = int(hours_float // SHIFT_INTERVAL_H)
  meal_hint = f"\n🍔 <i>Обеденные: {fmt_kzt(blocks * MEAL_AMOUNT)} ({blocks} × 6 ч.)</i>" if blocks > 0 else ""

  for lid in ENV_ADMIN_IDS | managers:
    rows_kb = [[
        IBtn(text="✅ Одобрить смену", callback_data=f"s_appr_full|{rid}"),
        IBtn(text="❌ Отклонить", callback_data=f"s_rej|{rid}"),
    ]]
    if is_admin(lid) and blocks > 0:
      rows_kb.insert(1, [IBtn(text="🍽 Одобрить (без обедных — кормили)", callback_data=f"s_appr_full_nomeal|{rid}")])
    kb = IMarkup(inline_keyboard=rows_kb)
    try:
      sent = await bot.send_message(
          lid,
          f"⚠️ <b>Запрос ПОЛНОЙ смены (задним числом)</b>\n━━━━━━━━━━━━━━\n"
          f"👤 Сотрудник: <b>{h(emp)}</b>\n📅 Дата: <b>{h(date_str)}</b>\n"
          f"🕒 Время: <b>{start_dt.strftime('%H:%M')} до {end_dt.strftime('%H:%M')}</b> ({hours_float:.2f} ч.)\n"
          f"📝 Площадка: <i>{h(comment)}</i>{meal_hint}",
          reply_markup=kb, parse_mode="HTML",
      )
      msg_refs.append((lid, sent.message_id))
    except Exception:
      pass

  await m.answer(
      f"⏳ Запрос на смену <b>{start_dt.strftime('%H:%M')} до {end_dt.strftime('%H:%M')}</b> ({h(date_str)}) отправлен на согласование.",
      reply_markup=main_kb(m.from_user.id), parse_mode="HTML",
  )


# --- ОБРАБОТЧИКИ ОДОБРЕНИЯ / ОТКЛОНЕНИЯ СМЕН ---
@dp.callback_query(F.data.startswith(("s_appr|", "s_appr_full|", "s_appr_full_nomeal|", "s_appr_end|", "s_rej|")))
async def cb_retro_decision(c: types.CallbackQuery):
  if not is_staff_lead(c.from_user.id):
    return await c.answer("Только для Управляющих!", show_alert=True)

  action_parts = c.data.split("|")
  act, rid = action_parts[0], action_parts[1]

  if act == "s_appr_full_nomeal" and not is_admin(c.from_user.id):
    return await c.answer("Доступно только Главному Администратору (ADMIN_IDS)!", show_alert=True)

  await c.answer()
  req = pending_shifts.pop(rid, None)
  if not req:
    return await c.message.edit_text("Запрос уже обработан.")

  actor_name = c.from_user.full_name or "Администратор"
  msg_refs = req.get("msg_refs", [])

  if act == "s_appr":
    start_time = req["start"]
    now = now_astana()
    shift_id = f"SH-{random.randint(10000, 99999)}"

    elapsed_h = max(0, (now - start_time).total_seconds()) / 3600.0
    need_confirm = elapsed_h >= SHIFT_INTERVAL_H
    next_check = (now + timedelta(hours=SHIFT_INTERVAL_H)) if need_confirm else (start_time + timedelta(hours=SHIFT_INTERVAL_H))

    active_shifts[req["uid"]] = {
        "id": shift_id, "date": req["date"], "start": start_time, "emp": req["emp"],
        "comment": req["comment"], "next_check": next_check,
        "waiting": need_confirm, "prompt_at": (now if need_confirm else None),
        "meals_credited": 0,
        "fed_on_site": False,
        "uid": req["uid"],
    }
    await asyncio.to_thread(log_shift_start_sync, shift_id, req["date"], req["emp"], start_time, req["comment"], req["uid"])

    decision_txt = f"✅ Одобрено ({actor_name})"
    await c.message.edit_text(
        f"{h(decision_txt)}\n👤 Сотрудник: <b>{h(req['emp'])}</b> | Старт: {h(req['date'])} {start_time.strftime('%H:%M')}",
        parse_mode="HTML",
    )
    await broadcast_decision_to_admins(
        msg_refs, decision_txt, c.from_user.id, actor_name,
        f"Старт смены — {req['emp']} ({req['date']} {start_time.strftime('%H:%M')})",
    )
    try:
      await bot.send_message(
          req["uid"],
          f"✅ <b>Старт смены задним числом одобрен ({h(actor_name)})!</b>\n📅 {h(req['date'])} в {start_time.strftime('%H:%M')}",
          reply_markup=main_kb(req["uid"]), parse_mode="HTML",
      )
      if need_confirm:
        deadline_str = (now + timedelta(hours=SHIFT_TIMEOUT_H)).strftime("%H:%M")
        kb_ext = IMarkup(inline_keyboard=[
            [IBtn(text=f"🟢 Продолжаю работать (+{SHIFT_INTERVAL_H} ч)", callback_data="shift_extend")],
            [IBtn(text="🔴 Завершить смену", callback_data="shift_end_inline")],
        ])
        await bot.send_message(
            req["uid"],
            f"⏰ <b>С момента старта прошло {elapsed_h:.2f} ч.!</b>\n"
            f"Подтвердите продление смены в течение <b>{SHIFT_TIMEOUT_H} часов</b> (до <b>{deadline_str}</b>), "
            f"чтобы начислились обеденные ({fmt_kzt(MEAL_AMOUNT)}).\n"
            f"<i>При непродлении в течение 5 часов смена закроется автоматически без начисления обеденных.</i>",
            reply_markup=kb_ext, parse_mode="HTML",
        )
    except Exception:
      pass

  elif act in ("s_appr_full", "s_appr_full_nomeal"):
    skip_meals = (act == "s_appr_full_nomeal")
    shift_id = f"SH-{random.randint(10000, 99999)}"
    await asyncio.to_thread(log_full_completed_shift_sync, shift_id, req["date"], req["emp"], req["start"], req["end"], req["comment"], req["uid"])

    dur = max(timedelta(0), req["end"] - req["start"])
    hrs = dur.total_seconds() / 3600.0
    blocks = int(hrs // SHIFT_INTERVAL_H)

    meal_addon = ""
    if skip_meals:
      meal_addon = " (без обедных — питание на площадке)"
    elif blocks > 0:
      for b in range(1, blocks + 1):
        milestone_h = b * SHIFT_INTERVAL_H
        await asyncio.to_thread(
            add_operation_sync,
            req["date"], "Обеденные", MEAL_AMOUNT, req["emp"],
            f"Обеденные ({milestone_h} ч. смены, {shift_id}, {req['comment']})", "К возмещению",
            chat_id=req["uid"],
        )
      meal_addon = f" и начислены обеденные: {fmt_kzt(blocks * MEAL_AMOUNT)} ({blocks} × 6 ч.)"

    decision_txt = f"✅ Одобрено ({actor_name})"
    await c.message.edit_text(
        f"{h(decision_txt)}\n👤 Полная смена <b>{h(req['emp'])}</b> ({req['start'].strftime('%H:%M')} до {req['end'].strftime('%H:%M')}, {hrs:.2f} ч.) зачислена в табель{h(meal_addon)}!",
        parse_mode="HTML",
    )
    await broadcast_decision_to_admins(
        msg_refs, decision_txt, c.from_user.id, actor_name,
        f"Полная смена — {req['emp']} ({req['date']}, {hrs:.2f} ч.{meal_addon})",
    )
    try:
      user_meal_line = (
          "\n🍽 <i>Питание было организовано на площадке — доп. обеденные не начислялись.</i>"
          if skip_meals
          else (f"\n🍔 <b>Обеденные начислены: +{fmt_kzt(blocks * MEAL_AMOUNT)}</b>" if meal_addon else "")
      )
      await bot.send_message(
          req["uid"],
          f"✅ <b>Ваша завершенная смена одобрена ({h(actor_name)})!</b>\n"
          f"📅 {h(req['date'])} ({req['start'].strftime('%H:%M')} до {req['end'].strftime('%H:%M')}, {hrs:.2f} ч.)\n"
          f"⏱ Часы добавлены в табель{user_meal_line}",
          reply_markup=main_kb(req["uid"]), parse_mode="HTML",
      )
    except Exception:
      pass

  elif act == "s_appr_end":
    shift_snapshot = req["shift"]
    end_dt = req["end"]
    active_shifts[req["uid"]] = shift_snapshot
    dur = max(timedelta(0), end_dt - shift_snapshot["start"])
    hrs = dur.total_seconds() / 3600.0
    txt = await finish_shift(
        req["uid"], end_dt=end_dt, auto=False,
        closed_by=actor_name,
    )

    decision_txt = f"✅ Одобрено закрытие по времени ({actor_name})"
    await c.message.edit_text(
        f"{h(decision_txt)}\n👤 Сотрудник: <b>{h(req['emp'])}</b> | До {end_dt.strftime('%H:%M')} ({hrs:.2f} ч.)",
        parse_mode="HTML",
    )
    await broadcast_decision_to_admins(
        msg_refs, decision_txt, c.from_user.id, actor_name,
        f"Закрытие смены по времени — {req['emp']} (до {end_dt.strftime('%H:%M')}, {hrs:.2f} ч.)",
    )
    try:
      await bot.send_message(
          req["uid"],
          f"✅ <b>Закрытие смены по времени одобрено ({h(actor_name)})!</b>\n\n{txt}",
          reply_markup=main_kb(req["uid"]), parse_mode="HTML",
      )
    except Exception:
      pass

  else:
    if req.get("type") == "end_by_time" and req.get("shift") and req["uid"] not in active_shifts:
      active_shifts[req["uid"]] = req["shift"]

    decision_txt = f"❌ Отклонено ({actor_name})"
    await c.message.edit_text(
        f"{h(decision_txt)}\n👤 Запрос сотрудника <b>{h(req['emp'])}</b> ({h(req['date'])}) отклонен.",
        parse_mode="HTML",
    )
    await broadcast_decision_to_admins(
        msg_refs, decision_txt, c.from_user.id, actor_name,
        f"Запрос по смене — {req['emp']} ({req['date']})",
    )
    try:
      await bot.send_message(
          req["uid"],
          f"❌ <b>Ваш запрос по смене ({h(req['date'])}) отклонен ({h(actor_name)}).</b>",
          reply_markup=main_kb(req["uid"]),
          parse_mode="HTML",
      )
    except Exception:
      pass


# =====================================================================
# 8. ВКЛАДКА «ДЕЖУРСТВО» (КАЖДЫЙ ВИДИТ ТОЛЬКО СВОИ СТАВКИ И БАЛАНС)
# =====================================================================


@dp.message(F.text == "🎛 Дежурство")
async def msg_duty_menu(m: types.Message):
  uid = m.from_user.id
  emp = await get_emp(m.from_user)
  if not duty_rates_cache:
    await asyncio.to_thread(load_duty_rates_sync)

  cur_period = get_pay_period(now_astana())
  (_, items) = await asyncio.to_thread(get_debts_sync, emp, uid)
  duty_items = [x for x in items if x["cat"] == "Прочие расходы" and x["amount"] > 0 and x["period"] == cur_period and is_duty_operation(x["comment"])]
  duty_accrued = sum(x["amount"] for x in duty_items)

  kb = []
  for code, role_name in DUTY_ROLES:
    my_rate = get_employee_duty_rate(uid, emp, role_name)
    btn_lbl = f"🔹 {role_name} — {fmt_kzt(my_rate)}" if my_rate > 0 else f"🔹 {role_name}"
    kb.append([IBtn(text=btn_lbl, callback_data=f"duty_role|{code}")])
  kb.append([IBtn(text="❌ Отмена", callback_data="cancel_fsm_action")])

  await m.answer(
      f"🎛 <b>Дежурство и смены по ролям</b>\n━━━━━━━━━━━━━━\n"
      f"👤 Сотрудник: <b>{h(emp)}</b>\n"
      f"💰 Накоплено по ставкам дежурств за период: <b>{fmt_kzt(duty_accrued)}</b> ({len(duty_items)} вых.)\n\n"
      f"Выберите тип выхода (показаны ваши персональные ставки):",
      reply_markup=IMarkup(inline_keyboard=kb),
      parse_mode="HTML",
  )


@dp.callback_query(F.data.startswith("duty_role|"))
async def cb_duty_role_selected(c: types.CallbackQuery, state: FSMContext):
  await c.answer()
  uid = c.from_user.id
  code = c.data.split("|")[1]
  role_name = DUTY_CODE_TO_NAME.get(code, "Дежурство")
  emp = await get_emp(c.from_user)
  if not duty_rates_cache:
    await asyncio.to_thread(load_duty_rates_sync)
  cur_rate = get_employee_duty_rate(uid, emp, role_name)

  await state.update_data(duty_role=role_name, duty_rate=cur_rate)
  rate_hint = f" (ваша ставка: <b>{fmt_kzt(cur_rate)}</b>)" if cur_rate > 0 else ""
  await c.message.edit_text(
      f"🎛 <b>{h(role_name)}</b>{rate_hint}\n\n"
      f"📅 <b>Выберите дату работы:</b>",
      reply_markup=date_picker_kb("duty"),
      parse_mode="HTML",
  )


@dp.message(Form.duty_comment, F.text)
async def process_duty_comment(m: types.Message, state: FSMContext):
  data = await state.get_data()
  await state.clear()
  if "duty_role" not in data or "date" not in data:
    return await m.answer("⚠️ Сессия ввода устарела. Нажмите «🎛 Дежурство» заново.", reply_markup=main_kb(m.from_user.id))

  uid = m.from_user.id
  role_name = data["duty_role"]
  rate = float(data.get("duty_rate", 0.0) or 0.0)
  date_str = data["date"]
  comment = m.text.strip()
  emp = await get_emp(m.from_user)
  did = f"DT-{random.randint(1000, 9999)}"
  msg_refs = []

  pending_duties[did] = {
      "uid": uid,
      "emp": emp,
      "role": role_name,
      "rate": rate,
      "date": date_str,
      "comment": comment,
      "msg_refs": msg_refs,
  }

  admin_btns = []
  if rate > 0:
    admin_btns.append([IBtn(text=f"✅ Одобрить ({fmt_kzt(rate)})", callback_data=f"duty_ok|{did}")])
  admin_btns.append([IBtn(text="✏️ Изменить / указать сумму и одобрить", callback_data=f"duty_edit|{did}")])
  admin_btns.append([IBtn(text="❌ Отклонить", callback_data=f"duty_no|{did}")])
  kb = IMarkup(inline_keyboard=admin_btns)

  rate_line = f"💵 Сумма по ставке: <b>{fmt_kzt(rate)}</b>\n" if rate > 0 else "💵 Сумма по ставке: <i>не задана (укажите при одобрении)</i>\n"
  for aid in ENV_ADMIN_IDS:
    try:
      sent = await bot.send_message(
          aid,
          f"🎛 <b>Запрос начисления: {h(role_name)}</b>\n━━━━━━━━━━━━━━\n"
          f"👤 Сотрудник: <b>{h(emp)}</b>\n"
          f"📅 Дата: <b>{h(date_str)}</b>\n"
          f"{rate_line}"
          f"📝 Площадка / проект: <i>{h(comment)}</i>\n\n"
          f"<i>При одобрении сумма добавится в личный баланс сотрудника.</i>",
          reply_markup=kb,
          parse_mode="HTML",
      )
      msg_refs.append((aid, sent.message_id))
    except Exception:
      pass

  user_rate_txt = f" ({fmt_kzt(rate)})" if rate > 0 else ""
  await m.answer(
      f"⏳ <b>Запрос «{h(role_name)}»{user_rate_txt} за {h(date_str)} отправлен на одобрение!</b>",
      reply_markup=main_kb(uid),
      parse_mode="HTML",
  )


@dp.callback_query(F.data.startswith(("duty_ok|", "duty_edit|", "duty_no|")))
async def cb_duty_decision(c: types.CallbackQuery, state: FSMContext):
  if not is_admin(c.from_user.id):
    return await c.answer("Доступ к финансам только у Главного Администратора (ADMIN_IDS)!", show_alert=True)
  await c.answer()

  act, did = c.data.split("|")
  req = pending_duties.get(did)
  if not req:
    return await c.message.edit_text("Запрос уже обработан.")

  actor_name = c.from_user.full_name or "Администратор"

  if act == "duty_edit":
    await state.update_data(edit_duty_id=did)
    await state.set_state(Form.duty_edit_rate)
    kb = IMarkup(inline_keyboard=[[IBtn(text="❌ Отмена", callback_data="cancel_fsm_action")]])
    return await c.message.answer(
        f"✏️ <b>Сумма начисления: {h(req['role'])} — {h(req['emp'])}</b>\n"
        f"Текущая ставка: <code>{fmt_kzt(req['rate'])}</code>\n\n"
        f"Введите сумму числом (например, <code>50000</code> или <code>50 000т</code> — она зачислится в личный баланс и <b>сохранится для {h(req['emp'])} на будущие добавления</b>):",
        reply_markup=kb,
        parse_mode="HTML",
    )

  if act == "duty_ok" and req["rate"] <= 0:
    return await c.message.answer("⚠️ Ставка не задана. Нажмите «✏️ Изменить / указать сумму и одобрить».")

  pending_duties.pop(did, None)
  msg_refs = req.get("msg_refs", [])

  if act == "duty_ok":
    await asyncio.to_thread(
        add_operation_sync,
        req["date"], "Прочие расходы", req["rate"], req["emp"],
        f"{req['role']}: {req['comment']} (Одобрил: {actor_name})",
        "К возмещению", None, None, req["uid"],
    )

    decision_txt = f"✅ Одобрено ({fmt_kzt(req['rate'])}) — {actor_name}"
    await c.message.edit_text(
        f"{h(decision_txt)}\n👤 {h(req['emp'])} | {h(req['role'])} ({h(req['date'])})\n📋 Добавлено в личный баланс.",
        parse_mode="HTML",
    )
    await broadcast_decision_to_admins(
        msg_refs, decision_txt, c.from_user.id, actor_name,
        f"{req['role']} — {req['emp']} ({req['date']})",
    )
    try:
      await bot.send_message(
          req["uid"],
          f"✅ <b>Запрос «{h(req['role'])}» ({fmt_kzt(req['rate'])}) за {h(req['date'])} одобрен ({h(actor_name)}) и добавлен в ваш личный баланс!</b>",
          parse_mode="HTML",
      )
    except Exception:
      pass

  else:
    decision_txt = f"❌ Отклонено ({actor_name})"
    await c.message.edit_text(
        f"{h(decision_txt)}\n👤 {h(req['emp'])} | {h(req['role'])} ({h(req['date'])})",
        parse_mode="HTML",
    )
    await broadcast_decision_to_admins(
        msg_refs, decision_txt, c.from_user.id, actor_name,
        f"{req['role']} — {req['emp']} ({req['date']})",
    )
    try:
      await bot.send_message(
          req["uid"],
          f"❌ <b>Запрос «{h(req['role'])}» за {h(req['date'])} отклонен ({h(actor_name)}).</b>",
          parse_mode="HTML",
      )
    except Exception:
      pass


@dp.message(Form.duty_edit_rate, F.text)
async def process_duty_edit_rate(m: types.Message, state: FSMContext):
  if not is_admin(m.from_user.id):
    return await state.clear()
  new_rate = parse_kzt(m.text)
  if new_rate <= 0:
    return await m.answer("⚠️ Введите корректную сумму больше 0 (например, <code>50000</code>):", parse_mode="HTML")

  data = await state.get_data()
  did = data.get("edit_duty_id")
  await state.clear()

  req = pending_duties.pop(did, None)
  if not req:
    return await m.answer("⚠️ Этот запрос уже был обработан.")

  actor_name = m.from_user.full_name or "Администратор"

  await asyncio.to_thread(save_employee_duty_rate_sync, req["uid"], req["emp"], req["role"], new_rate)
  await asyncio.to_thread(
      add_operation_sync,
      req["date"], "Прочие расходы", new_rate, req["emp"],
      f"{req['role']}: {req['comment']} (Ставка {fmt_kzt(new_rate)}, одобрил: {actor_name})",
      "К возмещению", None, None, req["uid"],
  )

  decision_txt = f"✅ Одобрено с новой ставкой {fmt_kzt(new_rate)} ({actor_name})"
  await broadcast_decision_to_admins(
      req.get("msg_refs", []), decision_txt, m.from_user.id, actor_name,
      f"{req['role']} — {req['emp']} ({req['date']})",
  )

  await m.answer(
      f"✅ <b>Одобрено с суммой: {fmt_kzt(new_rate)}!</b>\n━━━━━━━━━━━━━━\n"
      f"👤 Сотрудник: <b>{h(req['emp'])}</b>\n"
      f"🎛 Роль: <b>{h(req['role'])}</b>\n"
      f"💾 <i>Ставка сохранена для {h(req['emp'])} на будущие добавления.</i>",
      parse_mode="HTML",
  )
  try:
    await bot.send_message(
        req["uid"],
        f"✅ <b>Запрос «{h(req['role'])}» ({fmt_kzt(new_rate)}) за {h(req['date'])} одобрен ({h(actor_name)}) и добавлен в ваш личный баланс!</b>",
        parse_mode="HTML",
    )
  except Exception:
    pass


# =====================================================================
# 9. ЗАЯВИТЕЛЬНЫЙ ОБЕД
# =====================================================================


@dp.message(F.text == "🍔 Запросить обед")
async def msg_meal_request(m: types.Message):
  await m.answer(
      "🍔 <b>Запрос на обеденные</b>\n"
      "<i>(Во время смены обеденные начисляются автоматически каждые 6 ч. при подтверждении продления в течение 5 ч.).</i>\n\n"
      "Выберите дату смены:",
      reply_markup=date_picker_kb("req_meal"), parse_mode="HTML",
  )


@dp.message(Form.meal_comment, F.text)
async def process_meal_comment(m: types.Message, state: FSMContext):
  data = await state.get_data()
  await state.clear()
  if "date" not in data:
    return await m.answer("⚠️ Сессия ввода устарела. Нажмите «🍔 Запросить обед» заново.", reply_markup=main_kb(m.from_user.id))

  uid = m.from_user.id
  emp = await get_emp(m.from_user)

  mid = f"ML-{random.randint(1000, 9999)}"
  msg_refs = []
  pending_meal_requests[mid] = {
      "uid": uid, "date": data["date"], "emp": emp, "comment": m.text.strip(),
      "msg_refs": msg_refs,
  }

  kb = IMarkup(inline_keyboard=[[
      IBtn(text=f"✅ Одобрить ({fmt_kzt(MEAL_AMOUNT)})", callback_data=f"ml_ok|{mid}"),
      IBtn(text="❌ Отклонить", callback_data=f"ml_no|{mid}"),
  ]])
  for aid in ENV_ADMIN_IDS:
    try:
      sent = await bot.send_message(
          aid,
          f"🍔 <b>Запрос на обеденные ({fmt_kzt(MEAL_AMOUNT)})</b>\n━━━━━━━━━━━━━━\n"
          f"👤 Сотрудник: <b>{h(emp)}</b>\n📅 Дата: <b>{h(data['date'])}</b>\n"
          f"📝 Примечание: <i>{h(m.text.strip())}</i>\n\nОдобрить (добавится в личный баланс сотрудника)?",
          reply_markup=kb, parse_mode="HTML",
      )
      msg_refs.append((aid, sent.message_id))
    except Exception:
      pass
  await m.answer(f"⏳ <b>Запрос отправлен Администратору!</b>\n📅 Дата: {h(data['date'])}", parse_mode="HTML")


@dp.callback_query(F.data.startswith(("ml_ok|", "ml_no|")))
async def cb_meal_decision(c: types.CallbackQuery):
  if not is_admin(c.from_user.id):
    return await c.answer("Доступ к финансам только у Главного Администратора (ADMIN_IDS)!", show_alert=True)
  await c.answer()
  act, mid = c.data.split("|")
  req = pending_meal_requests.pop(mid, None)
  if not req:
    return await c.message.edit_text("Запрос на обед уже обработан.")

  approver = c.from_user.full_name or "Администратор"
  if act == "ml_ok":
    await asyncio.to_thread(
        add_operation_sync,
        req["date"], "Обеденные", MEAL_AMOUNT, req["emp"],
        f"{req['comment']} (Одобрил: {approver})", "К возмещению",
        chat_id=req["uid"],
    )
    decision_txt = f"✅ Одобрено ({approver})"
    await c.message.edit_text(
        f"✅ Обед для <b>{h(req['emp'])}</b> ({fmt_kzt(MEAL_AMOUNT)}) одобрен ({h(approver)}) и добавлен в личный баланс!",
        parse_mode="HTML",
    )
    await broadcast_decision_to_admins(
        req.get("msg_refs", []), decision_txt, c.from_user.id, approver,
        f"Обеденные — {req['emp']} ({req['date']})",
    )
    try:
      await bot.send_message(
          req["uid"],
          f"✅ <b>Ваш запрос на обеденные ({fmt_kzt(MEAL_AMOUNT)}) за {h(req['date'])} одобрен и добавлен в баланс!</b>",
          parse_mode="HTML",
      )
    except Exception:
      pass
  else:
    decision_txt = f"❌ Отклонено ({approver})"
    await c.message.edit_text(f"❌ Запрос обеда для <b>{h(req['emp'])}</b> отклонен ({h(approver)}).", parse_mode="HTML")
    await broadcast_decision_to_admins(
        req.get("msg_refs", []), decision_txt, c.from_user.id, approver,
        f"Обеденные — {req['emp']} ({req['date']})",
    )
    try:
      await bot.send_message(req["uid"], f"❌ Запрос на обеденные за {h(req['date'])} отклонен.", parse_mode="HTML")
    except Exception:
      pass


# =====================================================================
# 10. ТАКСИ, ДОСТАВКА И ЧЕКИ (КАССА УПРАВЛЕНИЯ VS ЛИЧНЫЙ БАЛАНС)
# =====================================================================


@dp.message(F.text == "🚕 Такси")
async def msg_taxi_prompt(m: types.Message):
  await m.answer(
      "🚕 <b>Учет поездок на такси</b>\n━━━━━━━━━━━━━━\n"
      "Отправьте скриншот поездки из истории заказов (можно сразу несколько скриншотов за один раз, где видны <b>дата, время и сумма</b>).\n"
      "<blockquote>🌙 Ночной тариф (22:00–06:59) — автоодобрение.\n"
      "☀️ Дневной тариф (07:00–21:59) — через согласование с Администратором.</blockquote>",
      parse_mode="HTML",
  )


@dp.message(F.text == "🧾 Прочие расходы")
async def msg_other_expenses_prompt(m: types.Message):
  await m.answer(
      "🧾 <b>Прочие расходы и доставка</b>\n━━━━━━━━━━━━━━\n"
      "Отправьте фото чека, скриншот доставки (Яндекс Доставка, inDrive, Wolt, Glovo, СДЭК и др.) или PDF-чек файлом. Бот распознает все позиции.",
      parse_mode="HTML",
  )


async def scan_single_media_items(
    media_obj: types.PhotoSize | types.Document,
    uid: int,
    emp: str,
    is_doc: bool = False,
) -> tuple[list[dict], list[str]]:
  errors = []
  mime_type = "image/jpeg"
  ext = "jpg"

  if is_doc:
    mime_type = (media_obj.mime_type or "application/pdf").strip().lower()
    if mime_type == "application/pdf":
      ext = "pdf"
    elif "png" in mime_type:
      ext = "png"
    elif "webp" in mime_type:
      ext = "webp"
    else:
      mime_type = "image/jpeg"
      ext = "jpg"

  try:
    raw_bytes = (
        await download_document_bytes(media_obj)
        if is_doc
        else await download_photo_bytes(media_obj)
    )
  except TelegramNetworkError:
    return [], ["⚠️ Сервер Telegram не ответил вовремя при загрузке одного из файлов."]
  except TelegramBadRequest as e:
    return [], [f"⚠️ Не удалось загрузить файл из Telegram (возможно, файл больше 20 МБ): {h(str(e))}"]
  except Exception as e:
    return [], [f"⚠️ Ошибка загрузки файла: {h(str(e))}"]

  file_hash = hashlib.md5(raw_bytes).hexdigest()
  media_part = genai_types.Part.from_bytes(data=raw_bytes, mime_type=mime_type)

  prompt = (
      "Распознай данные кассового чека, электронного чека/скриншота доставки или скриншота поездки такси. "
      "ПРАВИЛА РАСПОЗНАВАНИЯ: "
      "1. ДОСТАВКА И КУРЬЕРЫ (Яндекс Доставка, inDrive Курьер/Доставка, Wolt, Glovo, Kaspi Доставка, СДЭК, Казпочта, Пони Экспресс, Яндекс Еда и др.): "
      "это ВСЕГДА категория \"Прочие расходы\" (НЕ \"Такси\"!). Ищи итоговую сумму по словам «Стоимость доставки», «Доставка», «Оплачено», «Оплачено картой», «Итого», «К оплате» или как основную крупную сумму заказа в тенге. В description напиши «Доставка: Откуда - Куда» или суть заказа. "
      "2. ПАССАЖИРСКОЕ ТАКСИ (Яндекс Go такси, inDrive пассажирский, Uber): категория \"Такси\". "
      "3. ВРЕМЯ И ДАТА: "
      "- КАТЕГОРИЧЕСКИ ИГНОРИРУЙ часы и дату в верхней системной строке состояния телефона (status bar рядом с иконками сети, Wi-Fi и заряда батареи) — это время скриншота, а не заказа! "
      "- Для пассажирского такси бери дату и время ТОЛЬКО из самой карточки заказа или блока «Детали поездки». Если внутри карточки такси время не указано, верни для receipt_time пустую строку \"\". "
      "- Для доставки и кассовых чеков (Kaspi и др.) бери дату и время из текста чека/карточки заказа, если они там есть (если не указаны — верни пустую строку \"\"). "
      "4. Если на фото/в документе несколько отдельных чеков или разные категории расходов, верни их отдельными элементами в массиве items. "
      "Верни ТОЛЬКО валидный JSON без лишнего текста: "
      '{"items": [{"amount": число_суммы_без_пробелов, "merchant": "название сервиса или продавца (например, Яндекс Доставка, Kaspi, Яндекс Go)", '
      '"category": "Такси" или "Прочие расходы", "description": "кратко маршрут или суть (2-7 слов)", '
      '"receipt_date": "дата из карточки заказа/чека в формате ДД.ММ.ГГГГ или пустая строка", '
      '"receipt_time": "время ТОЛЬКО из карточки заказа/чека в формате ЧЧ:ММ (БЕЗ времени телефона!) или пустая строка", '
      '"fiscal_id": "номер чека, ФП, трек-номер или номер заказа, если есть, иначе пустая строка"}]}'
  )

  data = await ask_gemini(
      [media_part, prompt],
      raw_bytes=(raw_bytes if mime_type.startswith("image/") else None),
      prompt_str=prompt,
      mime_type=mime_type,
  )
  if not data:
    err_detail = f" ({h(last_gemini_error)})" if last_gemini_error else ""
    return [], [f"⚠️ Не удалось распознать чек/документ{err_detail}."]

  raw_items = data.get("items")
  if not isinstance(raw_items, list) or not raw_items:
    if data.get("amount"):
      raw_items = [data]
    else:
      return [], ["⚠️ Не удалось распознать сумму на одном из чеков."]

  valid_items = []
  drive_url = None

  delivery_keywords = (
      "доставк", "курьер", "delivery", "glovo", "wolt",
      "сдэк", "cdek", "яндекс еда", "yandex eats", "лавка",
      "посылк", "отправлен", "грузоперевоз",
  )
  taxi_keywords = ("такси", "taxi", "яндекс go", "yandex go", "яндекс такси", "indrive", "uber")

  for idx, item in enumerate(raw_items):
    amt = parse_kzt(item.get("amount", 0))
    if amt <= 0:
      continue
    merch = str(item.get("merchant", "Чек")).strip()
    cat = str(item.get("category", "Прочие расходы")).strip()
    desc = str(item.get("description", "")).strip()
    receipt_date = str(item.get("receipt_date", "")).strip()
    raw_time = str(item.get("receipt_time", "")).strip()
    fiscal_id = str(item.get("fiscal_id", "")).strip()

    time_match = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", raw_time)
    receipt_time = f"{int(time_match.group(1)):02d}:{time_match.group(2)}" if time_match else ""

    text_blob = f"{cat} {merch} {desc}".lower()
    is_delivery = any(w in text_blob for w in delivery_keywords)

    if is_delivery:
      is_taxi = False
      final_category = "Прочие расходы"
      if desc and "доставк" not in desc.lower():
        desc = f"Доставка: {desc}"
    else:
      is_taxi = (cat == "Такси") or any(w in text_blob for w in taxi_keywords)
      final_category = "Такси" if is_taxi else "Прочие расходы"

    if is_taxi and not receipt_time:
      errors.append(
          f"⚠️ <b>Такси ({h(merch)}): не указано время поездки!</b>\n"
          f"Откройте в приложении <i>История поездок ➔ Детали поездки</i> и отправьте скриншот, где видно время."
      )
      continue

    item_hash = file_hash if len(raw_items) == 1 else f"{file_hash}_{idx + 1}"
    dup_check = await asyncio.to_thread(
        check_duplicate_receipt_sync, item_hash, amt, merch, fiscal_id, receipt_date, receipt_time
    )
    if dup_check.get("is_duplicate") and dup_check.get("is_credited"):
      errors.append(
          f"❌ <b>Дубликат ({h(merch)}):</b> уже зачислен ранее "
          f"(<code>{h(dup_check.get('tx_id'))}</code> от {h(dup_check.get('date'))}, статус: {h(dup_check.get('status'))})."
      )
      continue

    if drive_url is None:
      fname = f"check_{uid}_{now_astana().strftime('%d%m_%H%M%S')}_{random.randint(10,99)}.{ext}"
      drive_url = await asyncio.to_thread(upload_to_drive_sync, raw_bytes, fname, mime_type)

    night_taxi = is_night_ride(receipt_time) if is_taxi else False
    valid_items.append({
        "amount": amt,
        "merchant": merch,
        "category": final_category,
        "desc": desc,
        "emp": emp,
        "link": drive_url,
        "file_id": media_obj.file_id,
        "is_doc": is_doc,
        "file_hash": item_hash,
        "receipt_date": receipt_date,
        "receipt_time": receipt_time,
        "fiscal_id": fiscal_id,
        "is_night": night_taxi,
    })

  return valid_items, errors


async def finalize_media_batch(messages: list[types.Message]):
  first_msg = messages[0]
  uid = first_msg.from_user.id
  emp = await get_emp(first_msg.from_user)
  as_personal = is_personal_mode(uid)

  count = len(messages)
  wait_txt = f"🔍 <b>Сканирую {count} чек(а/ов)...</b>" if count > 1 else "🔍 <b>Сканирую чек...</b>"
  wait = await first_msg.answer(wait_txt, parse_mode="HTML")

  all_valid = []
  all_errors = []

  for msg in messages:
    if msg.photo:
      v_items, errs = await scan_single_media_items(msg.photo[-1], uid, emp, is_doc=False)
    elif msg.document:
      v_items, errs = await scan_single_media_items(msg.document, uid, emp, is_doc=True)
    else:
      continue
    all_valid.extend(v_items)
    all_errors.extend(errs)

  if not all_valid:
    err_body = "\n\n".join(all_errors) if all_errors else "⚠️ Не удалось распознать позиции на фото/в документе."
    return await wait.edit_text(err_body, parse_mode="HTML")

  batch_id = f"B{random.randint(10000, 99999)}"
  pending_receipt_batches[batch_id] = {
      "uid": uid,
      "emp": emp,
      "items": all_valid,
      "as_personal": as_personal,
  }

  total_amt = sum(x["amount"] for x in all_valid)
  lines = []
  for i, it in enumerate(all_valid, start=1):
    dt_str = f"{it['receipt_date']} {it['receipt_time']}".strip()
    dt_tag = f" [{h(dt_str)}]" if dt_str else ""
    taxi_tag = ""
    if it["category"] == "Такси" and not is_admin(uid):
      taxi_tag = " 🌙" if it["is_night"] else " ☀️(согл.)"
    lines.append(
        f"{i}. <b>{fmt_kzt(it['amount'])}</b> — {h(it['category'])} "
        f"({h(it['merchant'])}: {h(it['desc'])}){dt_tag}{taxi_tag}"
    )

  err_footer = ("\n\n⚠️ <b>Пропущено:</b>\n" + "\n".join(all_errors)) if all_errors else ""
  target_hint = (
      "👤 <i>Режим: сохранится в ваш личный баланс</i>"
      if (is_admin(uid) and as_personal)
      else ("💼 <i>Режим: спишется с Кассы управляющего</i>" if is_admin(uid) else "")
  )

  await wait.edit_text(
      f"🧾 <b>Распознано позиций: {len(all_valid)} на сумму {fmt_kzt(total_amt)}</b>\n"
      f"{target_hint}\n━━━━━━━━━━━━━━\n"
      + "\n".join(lines)
      + err_footer
      + "\n\n📅 <b>Выберите дату расхода для таблицы:</b>",
      reply_markup=date_picker_kb(f"chk_{batch_id}"),
      parse_mode="HTML",
  )


async def flush_media_group(mg_id: str):
  await asyncio.sleep(1.5)
  msgs = media_group_buffers.pop(mg_id, [])
  media_group_tasks.pop(mg_id, None)
  if msgs:
    await finalize_media_batch(msgs)


# --- ХЕНДЛЕРЫ ФОТО/PDF В РЕЖИМЕ БЫСТРОГО РАСХОДА (ДОЛЖНЫ СТОЯТЬ ВЫШЕ ОБЩИХ!) ---
@dp.message(Form.fast_expense, F.photo)
async def process_fast_expense_photo(m: types.Message, state: FSMContext):
  waiting_reqs.discard(m.from_user.id)
  if not is_admin(m.from_user.id):
    return await state.clear()
  d = await state.get_data()
  exp_date = d.get("date", now_astana().strftime("%d.%m.%Y"))
  await state.clear()
  wait = await m.answer("🔍 <b>Сканирую чек кассы и сохраняю в папку «Чеки»...</b>", parse_mode="HTML")

  photo = m.photo[-1]
  try:
    img_bytes = await download_photo_bytes(photo)
  except TelegramNetworkError:
    return await wait.edit_text(
        "⚠️ <b>Сервер Telegram не ответил вовремя при загрузке фото.</b>\n"
        "Пожалуйста, повторите операцию расхода кассы.",
        parse_mode="HTML",
    )
  except Exception as e:
    return await wait.edit_text(f"⚠️ <b>Не удалось загрузить фото:</b> {h(str(e))}", parse_mode="HTML")

  fname = f"admin_check_{m.from_user.id}_{now_astana().strftime('%d%m_%H%M%S')}.jpg"
  drive_url = await asyncio.to_thread(upload_to_drive_sync, img_bytes, fname, "image/jpeg")

  image_part = genai_types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg")

  caption = m.caption or ""
  prompt_addon = f' Учти комментарий: "{caption}".' if caption else ""
  prompt = (
      "Изучи чек или скриншот доставки (или несколько чеков/позиций на фото)." + prompt_addon +
      " Если на фото несколько отдельных чеков или несколько разных категорий расходов, верни их в списке items. "
      "Если один чек — верни один элемент в items. Верни ТОЛЬКО JSON: "
      '{"items": [{"amount": число, "category": "Такси" | "Оборудование и расходники" | "Питание" | "Прочее", '
      '"desc": "продавец/служба доставки и суть (2-6 слов)"}]}'
  )

  res = await ask_gemini([image_part, prompt], raw_bytes=img_bytes, prompt_str=prompt, mime_type="image/jpeg")
  raw_items = res.get("items") if isinstance(res, dict) else None
  if not isinstance(raw_items, list) or not raw_items:
    raw_items = [res] if (isinstance(res, dict) and res.get("amount")) else [{"amount": 0, "category": "Прочее", "desc": caption or "Чек управляющего"}]

  total_amt = 0.0
  lines = []
  for it in raw_items:
    amt = parse_kzt(it.get("amount", 0))
    cat = it.get("category", "Прочее")
    if cat not in ("Такси", "Оборудование и расходники", "Питание", "Прочее"):
      cat = "Прочее"
    desc = str(it.get("desc", caption or "Чек управляющего"))
    total_amt += amt
    lines.append(f"• <b>-{fmt_kzt(amt)}</b> — {h(cat)} (<i>{h(desc)}</i>)")
    await asyncio.to_thread(
        add_admin_cash_entry_sync,
        exp_date, "Расход по чеку", cat, 0.0, amt, desc, drive_url,
    )

  cash = await asyncio.to_thread(get_admin_cash_summary_sync)
  bal_icon = "🟢" if cash["balance"] >= 0 else "🔴"
  await wait.edit_text(
      f"✅ <b>Расход кассы по чеку записан!</b>\n━━━━━━━━━━━━━━\n"
      f"📅 Дата: <b>{h(exp_date)}</b> | 💵 Итого списано: <b>-{fmt_kzt(total_amt)}</b>\n"
      + "\n".join(lines)
      + f"\n\n💼 <b>Касса управляющего:</b>\n"
      f"• Пополнено всего: <code>+{fmt_kzt(cash['income'])}</code>\n"
      f"• Потрачено всего: <code>-{fmt_kzt(cash['expense'])}</code>\n"
      f"• Актуальный остаток: {bal_icon} <b>{fmt_kzt(cash['balance'])}</b>\n"
      f"📁 <i>Чек сохранен на Диске и прикреплен в лист «Касса управляющего».</i>",
      reply_markup=IMarkup(inline_keyboard=[[IBtn(text="⬅️ В управление", callback_data="adm_back")]]),
      parse_mode="HTML",
  )


@dp.message(Form.fast_expense, F.document)
async def process_fast_expense_doc(m: types.Message, state: FSMContext):
  waiting_reqs.discard(m.from_user.id)
  if not is_admin(m.from_user.id):
    return await state.clear()
  doc = m.document
  mime = (doc.mime_type or "").lower()
  if not (mime == "application/pdf" or mime.startswith("image/")):
    return await m.answer("⚠️ Поддерживаются только фото или PDF-чеки.")

  d = await state.get_data()
  exp_date = d.get("date", now_astana().strftime("%d.%m.%Y"))
  await state.clear()
  wait = await m.answer("🔍 <b>Сканирую файл чека кассы и сохраняю на Диск...</b>", parse_mode="HTML")

  ext = "pdf" if mime == "application/pdf" else ("png" if "png" in mime else "jpg")
  try:
    raw_bytes = await download_document_bytes(doc)
  except TelegramNetworkError:
    return await wait.edit_text("⚠️ <b>Сервер Telegram не ответил вовремя при загрузке файла.</b>", parse_mode="HTML")
  except Exception as e:
    return await wait.edit_text(f"⚠️ <b>Не удалось загрузить файл:</b> {h(str(e))}", parse_mode="HTML")

  fname = f"admin_check_{m.from_user.id}_{now_astana().strftime('%d%m_%H%M%S')}.{ext}"
  drive_url = await asyncio.to_thread(upload_to_drive_sync, raw_bytes, fname, mime)
  media_part = genai_types.Part.from_bytes(data=raw_bytes, mime_type=mime)

  caption = m.caption or ""
  prompt_addon = f' Учти комментарий: "{caption}".' if caption else ""
  prompt = (
      "Изучи чек или документ доставки." + prompt_addon +
      " Если в файле несколько чеков/позиций, верни их в списке items. Верни ТОЛЬКО JSON: "
      '{"items": [{"amount": число, "category": "Такси" | "Оборудование и расходники" | "Питание" | "Прочее", '
      '"desc": "продавец/служба доставки и суть (2-6 слов)"}]}'
  )

  res = await ask_gemini(
      [media_part, prompt],
      raw_bytes=(raw_bytes if mime.startswith("image/") else None),
      prompt_str=prompt,
      mime_type=mime,
  )
  raw_items = res.get("items") if isinstance(res, dict) else None
  if not isinstance(raw_items, list) or not raw_items:
    raw_items = [res] if (isinstance(res, dict) and res.get("amount")) else [{"amount": 0, "category": "Прочее", "desc": caption or "Чек управляющего"}]

  total_amt = 0.0
  lines = []
  for it in raw_items:
    amt = parse_kzt(it.get("amount", 0))
    cat = it.get("category", "Прочее")
    if cat not in ("Такси", "Оборудование и расходники", "Питание", "Прочее"):
      cat = "Прочее"
    desc = str(it.get("desc", caption or "Чек управляющего"))
    total_amt += amt
    lines.append(f"• <b>-{fmt_kzt(amt)}</b> — {h(cat)} (<i>{h(desc)}</i>)")
    await asyncio.to_thread(
        add_admin_cash_entry_sync,
        exp_date, "Расход по чеку", cat, 0.0, amt, desc, drive_url,
    )

  cash = await asyncio.to_thread(get_admin_cash_summary_sync)
  bal_icon = "🟢" if cash["balance"] >= 0 else "🔴"
  await wait.edit_text(
      f"✅ <b>Расход кассы по файлу записан!</b>\n━━━━━━━━━━━━━━\n"
      f"📅 Дата: <b>{h(exp_date)}</b> | 💵 Итого списано: <b>-{fmt_kzt(total_amt)}</b>\n"
      + "\n".join(lines)
      + f"\n\n💼 <b>Касса управляющего:</b>\n"
      f"• Пополнено всего: <code>+{fmt_kzt(cash['income'])}</code>\n"
      f"• Потрачено всего: <code>-{fmt_kzt(cash['expense'])}</code>\n"
      f"• Актуальный остаток: {bal_icon} <b>{fmt_kzt(cash['balance'])}</b>",
      reply_markup=IMarkup(inline_keyboard=[[IBtn(text="⬅️ В управление", callback_data="adm_back")]]),
      parse_mode="HTML",
  )


@dp.message(F.photo)
async def handle_receipt_photo(m: types.Message, state: FSMContext):
  waiting_reqs.discard(m.from_user.id)
  await state.clear()

  if m.media_group_id:
    mg_id = str(m.media_group_id)
    media_group_buffers.setdefault(mg_id, []).append(m)
    if mg_id not in media_group_tasks:
      media_group_tasks[mg_id] = asyncio.create_task(flush_media_group(mg_id))
    return

  await finalize_media_batch([m])


@dp.message(F.document)
async def handle_receipt_document(m: types.Message, state: FSMContext):
  doc = m.document
  mime = (doc.mime_type or "").lower()
  if not (mime == "application/pdf" or mime.startswith("image/")):
    return

  waiting_reqs.discard(m.from_user.id)
  await state.clear()

  if m.media_group_id:
    mg_id = str(m.media_group_id)
    media_group_buffers.setdefault(mg_id, []).append(m)
    if mg_id not in media_group_tasks:
      media_group_tasks[mg_id] = asyncio.create_task(flush_media_group(mg_id))
    return

  await finalize_media_batch([m])


async def send_admin_media_card(chat_id: int, rec: dict, caption: str, reply_markup: IMarkup):
  try:
    if rec.get("file_id") and rec.get("is_doc"):
      await bot.send_document(chat_id, document=rec["file_id"], caption=caption, reply_markup=reply_markup, parse_mode="HTML")
    elif rec.get("file_id"):
      await bot.send_photo(chat_id, photo=rec["file_id"], caption=caption, reply_markup=reply_markup, parse_mode="HTML")
    else:
      await bot.send_message(chat_id, caption, reply_markup=reply_markup, parse_mode="HTML")
  except Exception as e:
    print(f"Send admin media card error: {e}")


@dp.callback_query(F.data.startswith("pdate|"))
async def cb_universal_date_picked(c: types.CallbackQuery, state: FSMContext):
  await c.answer()
  _, act, label = c.data.split("|")
  uid = c.from_user.id
  waiting_reqs.discard(uid)

  if act == "req_meal":
    await state.update_data(date=label)
    await state.set_state(Form.meal_comment)
    kb = IMarkup(inline_keyboard=[[IBtn(text="❌ Отмена", callback_data="cancel_fsm_action")]])
    await c.message.edit_text(
        f"📅 Дата: <b>{h(label)}</b>\n\n📝 <b>Напишите комментарий к запросу:</b>",
        reply_markup=kb, parse_mode="HTML",
    )

  elif act == "duty":
    d = await state.get_data()
    if "duty_role" not in d:
      return await c.message.edit_text("⚠️ Сессия выбора устарела. Нажмите «🎛 Дежурство» заново.", parse_mode="HTML")
    await state.update_data(date=label)
    await state.set_state(Form.duty_comment)
    rate_val = float(d.get("duty_rate", 0) or 0)
    rate_hint = f" (ваша ставка: <b>{fmt_kzt(rate_val)}</b>)" if rate_val > 0 else ""
    kb = IMarkup(inline_keyboard=[[IBtn(text="❌ Отмена", callback_data="cancel_fsm_action")]])
    await c.message.edit_text(
        f"🎛 <b>{h(d.get('duty_role'))}</b>{rate_hint} | Дата: <b>{h(label)}</b>\n\n"
        f"📝 <b>Напишите название площадки / мероприятия:</b>",
        reply_markup=kb, parse_mode="HTML",
    )

  elif act == "s_retro":
    await state.update_data(date=label)
    await state.set_state(Form.retro_time)
    kb = IMarkup(inline_keyboard=[[IBtn(text="❌ Отмена", callback_data="cancel_fsm_action")]])
    await c.message.edit_text(
        f"📅 Дата: <b>{h(label)}</b>\n\n🕒 <b>Во сколько фактически началась смена?</b>\n"
        f"<blockquote>Пример: <code>15:28</code>, <code>15 28</code> или <code>с 6</code></blockquote>",
        reply_markup=kb, parse_mode="HTML",
    )

  elif act == "s_retro_full":
    await state.update_data(date=label)
    await state.set_state(Form.retro_full_time)
    kb = IMarkup(inline_keyboard=[[IBtn(text="❌ Отмена", callback_data="cancel_fsm_action")]])
    await c.message.edit_text(
        f"📅 Дата: <b>{h(label)}</b>\n\n🕒 <b>Введите время начала и окончания смены:</b>\n"
        f"<blockquote>Например: <code>с 6 до 19</code>, <code>06:00 - 19:00</code> или ночная <code>22:00 - 04:00</code></blockquote>",
        reply_markup=kb, parse_mode="HTML",
    )

  elif act.startswith("chk_"):
    batch_id = act.split("_", 1)[1]
    batch = pending_receipt_batches.pop(batch_id, None)
    if not batch:
      return await c.message.edit_text("⚠️ Данные чеков устарели или уже обработаны.")

    items = batch["items"]
    total_saved = sum(x["amount"] for x in items)
    as_personal = bool(batch.get("as_personal", True))

    if is_admin(uid) and not as_personal:
      lines = []
      for rec in items:
        c_cat = "Такси" if rec["category"] == "Такси" else "Прочее"
        dt_str = f"{rec.get('receipt_date', '')} {rec.get('receipt_time', '')}".strip()
        dt_tag = f" [{dt_str}]" if dt_str else ""
        desc_txt = f"{rec['merchant']}: {rec['desc']}{dt_tag}"
        await asyncio.to_thread(
            add_admin_cash_entry_sync,
            label, "Расход по чеку", c_cat, 0.0, rec["amount"], desc_txt, rec.get("link"),
        )
        lines.append(f"• <b>-{fmt_kzt(rec['amount'])}</b> — {h(c_cat)} (<i>{h(rec['merchant'])}</i>)")

      cash = await asyncio.to_thread(get_admin_cash_summary_sync)
      bal_icon = "🟢" if cash["balance"] >= 0 else "🔴"
      return await c.message.edit_text(
          f"✅ <b>Расход списан с «Кассы управляющего»!</b>\n━━━━━━━━━━━━━━\n"
          f"📅 Дата: <b>{h(label)}</b> | 💵 Итого: <b>-{fmt_kzt(total_saved)}</b>\n"
          + "\n".join(lines)
          + f"\n\n💼 <b>Касса управляющего:</b>\n"
          f"• Пополнено всего: <code>+{fmt_kzt(cash['income'])}</code>\n"
          f"• Потрачено всего: <code>-{fmt_kzt(cash['expense'])}</code>\n"
          f"• Актуальный остаток: {bal_icon} <b>{fmt_kzt(cash['balance'])}</b>",
          parse_mode="HTML",
      )

    credited_count = 0
    approval_count = 0

    for rec in items:
      is_taxi = rec["category"] == "Такси"
      is_night = rec.get("is_night", is_night_ride(rec.get("receipt_time", "")))

      meta_parts = []
      dt_str = f"{rec.get('receipt_date', '')} {rec.get('receipt_time', '')}".strip()
      if dt_str:
        meta_parts.append(dt_str)
      if rec.get("fiscal_id"):
        meta_parts.append(f"Чек №{rec['fiscal_id']}")
      meta_suffix = f" [{', '.join(meta_parts)}]" if meta_parts else ""

      drive_html = f'\n📎 <a href="{h(rec["link"])}">Открыть оригинал на Диске</a>' if rec.get("link") else ""
      dt_card_line = f"\n🕒 Время: <code>{h(dt_str)}</code>" if dt_str else ""

      tx_id = f"TX-{random.randint(10000, 99999)}"

      if is_taxi and not is_night and not is_admin(uid):
        approval_count += 1
        full_comment = f"{rec['merchant']}: {rec['desc']} (Дневное такси){meta_suffix}"
        await asyncio.to_thread(
            add_operation_sync,
            label, "Такси", rec["amount"], rec["emp"],
            full_comment, "На согласовании", rec["link"], tx_id, uid, rec.get("file_hash", ""),
        )
        kb = IMarkup(inline_keyboard=[[
            IBtn(text="✅ Одобрить (в баланс)", callback_data=f"tx_ok|{tx_id}"),
            IBtn(text="❌ Отклонить", callback_data=f"tx_no|{tx_id}"),
        ]])
        caption = (
            f"🚕 <b>Дневное такси на согласовании</b> (<code>{tx_id}</code>)\n━━━━━━━━━━━━━━\n"
            f"👤 Сотрудник: <b>{h(rec['emp'])}</b>\n"
            f"💵 Сумма: <b>{fmt_kzt(rec['amount'])}</b>\n"
            f"📝 Детали: <i>{h(rec['merchant'])} — {h(rec['desc'])}</i>\n"
            f"📅 Дата в табель: <b>{h(label)}</b>{dt_card_line}{drive_html}"
        )
        for aid in ENV_ADMIN_IDS:
          await send_admin_media_card(aid, rec, caption, kb)
      else:
        credited_count += 1
        full_comment = f"{rec['merchant']}: {rec['desc']}{meta_suffix}"
        await asyncio.to_thread(
            add_operation_sync,
            label, rec["category"], rec["amount"], rec["emp"],
            full_comment, "К возмещению", rec["link"],
            tx_id, uid, rec.get("file_hash", ""),
        )
        admin_caption = (
            f"🧾 <b>Новый чек добавлен в личный баланс</b> (<code>{tx_id}</code>)\n━━━━━━━━━━━━━━\n"
            f"👤 Сотрудник: <b>{h(rec['emp'])}</b>\n"
            f"📂 Категория: <b>{h(rec['category'])}</b>\n"
            f"💵 Сумма: <b>{fmt_kzt(rec['amount'])}</b>\n"
            f"📝 Позиции: <i>{h(rec['merchant'])} — {h(rec['desc'])}</i>\n"
            f"📅 Дата в табель: <b>{h(label)}</b>{dt_card_line}{drive_html}"
        )
        cancel_kb = IMarkup(inline_keyboard=[[IBtn(text="❌ Отклонить / аннулировать чек", callback_data=f"tx_no|{tx_id}")]])
        for aid in ENV_ADMIN_IDS:
          if aid == uid:
            continue
          await send_admin_media_card(aid, rec, admin_caption, cancel_kb)

    summary_lines = [
        f"✅ <b>Обработано позиций: {len(items)} на общую сумму {fmt_kzt(total_saved)}</b>",
        f"📅 Дата: <b>{h(label)}</b> | 👤 {h(batch['emp'])}",
    ]
    if credited_count:
      summary_lines.append(f"• Добавлено в ваш личный баланс к выплате: <b>{credited_count}</b>")
    if approval_count:
      summary_lines.append(f"• Отправлено на согласование (дневное такси): <b>{approval_count}</b>")

    await c.message.edit_text("\n".join(summary_lines), parse_mode="HTML")

  elif act == "fastexp":
    if not is_admin(uid):
      return await c.message.edit_text("⛔️ Доступ к финансам только у Главного Администратора (ADMIN_IDS).")
    await state.update_data(date=label)
    await state.set_state(Form.fast_expense)
    kb = IMarkup(inline_keyboard=[[IBtn(text="❌ Отмена", callback_data="cancel_fsm_action")]])
    await c.message.edit_text(
        f"📅 Дата расхода кассы: <b>{h(label)}</b>\n\n"
        f"✍️ Напишите трату(ы) <b>просто текстом</b> (можно списком с новой строки)\n"
        f"📸 ИЛИ отправьте <b>ФОТО / PDF чека</b>:\n"
        f"<blockquote>Пример:\n<code>25000 субаренда микрофонов\n6000 батарейки</code></blockquote>",
        reply_markup=kb, parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith(("tx_ok|", "tx_no|")))
async def cb_taxi_decision(c: types.CallbackQuery):
  if not is_admin(c.from_user.id):
    return await c.answer("Доступ к финансам только у Главного Администратора (ADMIN_IDS)!", show_alert=True)
  act, tx_id = c.data.split("|")
  new_st = "К возмещению" if act == "tx_ok" else "Отклонено"

  def upd():
    with sheets_lock:
      ws = spreadsheet.worksheet("Операции")
      for idx, r in enumerate(ws.get_all_values()[1:], start=2):
        if r and r[0].strip() == tx_id:
          if r[8].strip() == new_st:
            return "ALREADY"
          ws.update_cell(idx, 9, new_st)
          return {
              "emp": r[3].strip(),
              "amount": row_total_kzt(r),
              "date": r[1].strip(),
              "cid": str(r[10]).strip() if len(r) > 10 else "",
          }
    return None

  op_info = await asyncio.to_thread(upd)
  if op_info == "ALREADY":
    await c.answer("Уже обработано", show_alert=False)
    try:
      await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
      pass
    return

  await c.answer()
  icon = "✅ Одобрено (добавлено в баланс)" if act == "tx_ok" else "❌ Отклонено"
  approver = c.from_user.full_name or "Администратор"

  base_text = c.message.caption or c.message.text or f"Операция {tx_id}"
  updated_text = f"{h(base_text)}\n\n━━━━━━━━━━━━━━\n{icon} ({h(approver)}) — статус: <b>{new_st}</b>"

  if c.message.photo or c.message.document:
    await c.message.edit_caption(caption=updated_text, parse_mode="HTML")
  else:
    await c.message.edit_text(text=updated_text, parse_mode="HTML")

  if op_info:
    emp_name = op_info["emp"]
    amt_str = fmt_kzt(op_info["amount"])
    await broadcast_decision_to_admins(
        [], f"{icon}", c.from_user.id, approver,
        f"Чек / Такси {tx_id} — {emp_name} ({amt_str})",
    )
    emp_cid = op_info["cid"] if op_info["cid"].isdigit() else await asyncio.to_thread(get_chat_id_by_emp_sync, emp_name)
    if str(emp_cid).isdigit():
      user_msg = (
          f"✅ <b>Ваша поездка/чек ({amt_str}) от {h(op_info['date'])} одобрена ({h(approver)}) и добавлена в ваш баланс!</b>"
          if act == "tx_ok"
          else f"❌ <b>Ваша поездка/чек ({amt_str}) от {h(op_info['date'])} отклонена ({h(approver)}).</b>"
      )
      try:
        await bot.send_message(int(emp_cid), user_msg, parse_mode="HTML")
      except Exception:
        pass


# =====================================================================
# 11. ГЛАВНАЯ ПАНЕЛЬ УПРАВЛЕНИЯ, БЫСТРЫЙ РАСХОД, ОТЧЁТЫ И ВЫПЛАТЫ С КАССЫ
# =====================================================================


async def render_control_panel(target, uid: int, send_reply_kb: bool = False):
  cur_period = get_pay_period(now_astana())

  if is_admin(uid):
    def _load_admin_panel():
      with sheets_lock:
        return get_all_team_members_sync(), get_admin_cash_summary_sync()

    team_members, cash = await asyncio.to_thread(_load_admin_panel)
    tot_debt = sum(bal for _, bal, _ in team_members if bal > 0)
    c_bal = cash["balance"]
    bal_icon = "🟢" if c_bal >= 0 else "🔴"

    header = (
        f"⚙️ <b>Управление (Главный Администратор)</b>\n━━━━━━━━━━━━━━\n"
        f"📅 Период: <b>{h(cur_period)}</b>\n\n"
        f"💼 <b>Касса управляющего:</b>\n"
        f"• Текущий остаток: {bal_icon} <b>{fmt_kzt(c_bal)}</b>\n"
        f"• Пополнено: <code>+{fmt_kzt(cash['income'])}</code> | Потрачено: <code>-{fmt_kzt(cash['expense'])}</code>\n\n"
        f"👥 <b>Баланс команды:</b>\n"
        f"• Собрано к оплате команде: <b>{fmt_kzt(tot_debt)}</b>\n"
        f"• Активных смен сейчас: <b>{len(active_shifts)}</b>\n\n"
        f"<i>Отправьте фото/PDF чека или напишите расход текстом (например: <code>25000 микрофоны</code>) — он спишется с Кассы управляющего. "
        f"Для личных трат и пультовых нажмите «👤 Личное меню».</i>"
    )
    btns = [
        [IBtn(text="⚡ Внести трату текстом / чеком (Сегодня)", callback_data="adm_quick_today")],
        [
            IBtn(text="➕ Пополнить кассу", callback_data="adm_topup"),
            IBtn(text="📅 Расход за дату", callback_data="adm_fast"),
        ],
        [IBtn(text=f"💸 Взаиморасчеты с командой ({len(team_members)})", callback_data="adm_paylist")],
        [
            IBtn(text=f"⏱ Смены онлайн ({len(active_shifts)})", callback_data="adm_shifts"),
            IBtn(text="📊 Отчёт за период", callback_data="adm_report_menu"),
        ],
        [IBtn(text="👥 Роли команды", callback_data="adm_roles"), IBtn(text="🔄 Формулы", callback_data="adm_fix")],
    ]
  else:
    header = (
        f"⚙️ <b>Управление (Контроль смен команды)</b>\n━━━━━━━━━━━━━━\n"
        f"📅 Текущий период: <b>{h(cur_period)}</b>\n"
        f"🟢 Активных смен сейчас: <b>{len(active_shifts)}</b>"
    )
    btns = [
        [IBtn(text=f"⏱ Смены онлайн ({len(active_shifts)})", callback_data="adm_shifts")],
    ]

  kb = IMarkup(inline_keyboard=btns)
  if isinstance(target, types.Message):
    if send_reply_kb:
      await target.answer("🎛 <b>Режим управления активен</b>", reply_markup=main_kb(uid), parse_mode="HTML")
    await target.answer(header, reply_markup=kb, parse_mode="HTML")
  else:
    await target.message.edit_text(header, reply_markup=kb, parse_mode="HTML")


@dp.message(F.text == "⚙️ Управление")
@dp.message(Command("admin"))
async def cmd_panel(m: types.Message):
  if not is_staff_lead(m.from_user.id):
    return await m.answer("⛔️ Нет прав доступа.", parse_mode="HTML")
  staff_personal_expanded.discard(m.from_user.id)
  await render_control_panel(m, m.from_user.id, send_reply_kb=True)


@dp.message(F.text == "📊 Отчёт за период")
async def msg_report_menu(m: types.Message):
  if not is_admin(m.from_user.id):
    return await m.answer("⛔️ Доступ к сводным отчётам только у Главного Администратора (ADMIN_IDS).")
  now = now_astana()
  cur_p = get_pay_period(now)
  prev_p = get_previous_pay_period(now)
  kb = IMarkup(inline_keyboard=[
      [IBtn(text=f"📊 Текущий период: {cur_p}", callback_data="rep_view|cur")],
      [IBtn(text=f"📋 Прошлый период: {prev_p}", callback_data="rep_view|prev")],
      [IBtn(text="📨 Разослать отчёт всем сотрудникам (текущий)", callback_data="rep_send|cur")],
      [IBtn(text="📨 Разослать отчёт всем сотрудникам (прошлый)", callback_data="rep_send|prev")],
      [IBtn(text="⬅️ Назад в управление", callback_data="adm_back")],
  ])
  await m.answer(
      "📊 <b>Формирование отчётов по расчётным периодам</b>\n"
      "<i>Автоматическая рассылка работает 14-го/перед концом месяца в 18:00 (напоминание) "
      "и 1-го/16-го числа в 10:00 (итоговый отчёт).</i>",
      reply_markup=kb,
      parse_mode="HTML",
  )


@dp.callback_query(F.data == "adm_report_menu")
async def cb_adm_report_menu(c: types.CallbackQuery):
  if not is_admin(c.from_user.id):
    return await c.answer("Доступно только Главному Администратору!", show_alert=True)
  await c.answer()
  now = now_astana()
  cur_p = get_pay_period(now)
  prev_p = get_previous_pay_period(now)
  kb = IMarkup(inline_keyboard=[
      [IBtn(text=f"📊 Текущий период: {cur_p}", callback_data="rep_view|cur")],
      [IBtn(text=f"📋 Прошлый период: {prev_p}", callback_data="rep_view|prev")],
      [IBtn(text="📨 Разослать отчёт команде (текущий)", callback_data="rep_send|cur")],
      [IBtn(text="📨 Разослать отчёт команде (прошлый)", callback_data="rep_send|prev")],
      [IBtn(text="⬅️ Назад в управление", callback_data="adm_back")],
  ])
  await c.message.edit_text(
      "📊 <b>Формирование отчётов по расчётным периодам</b>\n"
      "<i>Автоматическая рассылка работает 14-го/перед концом месяца в 18:00 (напоминание) "
      "и 1-го/16-го числа в 10:00 (итоговый отчёт).</i>",
      reply_markup=kb,
      parse_mode="HTML",
  )


@dp.callback_query(F.data.startswith("rep_view|"))
async def cb_rep_view(c: types.CallbackQuery):
  if not is_admin(c.from_user.id):
    return await c.answer("Доступно только Главному Администратору!", show_alert=True)
  await c.answer("Формирую отчёт...")
  which = c.data.split("|")[1]
  now = now_astana()
  target_p = get_pay_period(now) if which == "cur" else get_previous_pay_period(now)
  report_txt, payable_list = await asyncio.to_thread(build_admin_period_report_sync, target_p)
  kb = []
  for emp, bal in payable_list[:12]:
    kb.append([IBtn(text=f"💸 Оплатить: {emp} ({fmt_kzt(bal)})", callback_data=f"pay|{emp[:20]}")])
  kb.append([IBtn(text="⬅️ Назад к отчётам", callback_data="adm_report_menu")])
  await c.message.edit_text(report_txt, reply_markup=IMarkup(inline_keyboard=kb), parse_mode="HTML")


@dp.callback_query(F.data.startswith("rep_send|"))
async def cb_rep_send(c: types.CallbackQuery):
  if not is_admin(c.from_user.id):
    return await c.answer("Доступно только Главному Администратору!", show_alert=True)
  await c.answer("Запускаю рассылку отчётов...")
  which = c.data.split("|")[1]
  now = now_astana()
  target_p = get_pay_period(now) if which == "cur" else get_previous_pay_period(now)
  await send_period_reports_to_all(target_p, is_final=True)
  await c.message.answer(f"✅ Персональные отчёты за период <b>{h(target_p)}</b> отправлены всем сотрудникам!", parse_mode="HTML")


@dp.message(F.text == "⚡ Быстрый расход")
async def msg_quick_expense_direct(m: types.Message, state: FSMContext):
  if not is_admin(m.from_user.id):
    return await m.answer("⛔️ Доступ к финансам только у Главного Администратора (ADMIN_IDS).")
  today_str = now_astana().strftime("%d.%m.%Y")
  await state.update_data(date=today_str)
  await state.set_state(Form.fast_expense)
  kb = IMarkup(inline_keyboard=[
      [IBtn(text="📅 Выбрать другую дату", callback_data="adm_fast")],
      [IBtn(text="⬅️ В управление", callback_data="adm_back")],
  ])
  await m.answer(
      f"⚡ <b>Внести трату вручную (Касса управляющего, {today_str})</b>\n━━━━━━━━━━━━━━\n"
      f"✍️ Напишите расход(ы) <b>просто текстом</b> (можно списком с новой строки)\n"
      f"📸 ИЛИ отправьте <b>ФОТО / PDF чека</b>:\n"
      f"<blockquote>Пример:\n<code>25000 субаренда микрофонов\n6000 батарейки</code></blockquote>",
      reply_markup=kb, parse_mode="HTML",
  )


@dp.message(F.text == "➕ Пополнить кассу")
async def msg_topup_direct(m: types.Message, state: FSMContext):
  if not is_admin(m.from_user.id):
    return await m.answer("⛔️ Доступ к финансам только у Главного Администратора (ADMIN_IDS).")
  await state.set_state(Form.admin_topup)
  kb = IMarkup(inline_keyboard=[[IBtn(text="❌ Отмена", callback_data="cancel_fsm_action")]])
  await m.answer(
      "➕ <b>Пополнение баланса управляющего</b>\n━━━━━━━━━━━━━━\n"
      "Напишите сумму пополнения и комментарий (по желанию):\n"
      "<blockquote>Например: <code>200000 на текущие расходы</code> или просто <code>150000</code></blockquote>",
      reply_markup=kb, parse_mode="HTML",
  )


@dp.message(F.text == "💸 Взаиморасчеты")
async def msg_paylist_direct(m: types.Message):
  if not is_admin(m.from_user.id):
    return await m.answer("⛔️ Доступ к финансам только у Главного Администратора (ADMIN_IDS).")
  await send_paylist_message(m)


@dp.message(F.text == "⏱ Смены онлайн")
async def msg_shifts_direct(m: types.Message):
  if not is_staff_lead(m.from_user.id):
    return await m.answer("⛔️ Нет доступа.")
  await send_shifts_message(m, viewer_uid=m.from_user.id)


@dp.callback_query(F.data == "adm_quick_today")
async def cb_adm_quick_today(c: types.CallbackQuery, state: FSMContext):
  if not is_admin(c.from_user.id):
    return await c.answer("Доступ к финансам только у Главного Администратора (ADMIN_IDS)!", show_alert=True)
  await c.answer()
  today_str = now_astana().strftime("%d.%m.%Y")
  await state.update_data(date=today_str)
  await state.set_state(Form.fast_expense)
  kb = IMarkup(inline_keyboard=[
      [IBtn(text="📅 Выбрать другую дату", callback_data="adm_fast")],
      [IBtn(text="⬅️ Назад в управление", callback_data="adm_back")],
  ])
  await c.message.edit_text(
      f"⚡ <b>Внести трату вручную (Касса управляющего, {today_str})</b>\n━━━━━━━━━━━━━━\n"
      f"✍️ Напишите расход(ы) <b>просто текстом</b> (можно списком с новой строки)\n"
      f"📸 ИЛИ отправьте <b>ФОТО / PDF чека</b>:\n"
      f"<blockquote>Пример:\n<code>25000 субаренда микрофонов\n6000 батарейки</code></blockquote>",
      reply_markup=kb, parse_mode="HTML",
  )


@dp.callback_query(F.data == "adm_back")
async def cb_adm_back(c: types.CallbackQuery, state: FSMContext):
  await c.answer()
  await state.clear()
  await render_control_panel(c, c.from_user.id)


@dp.callback_query(F.data == "adm_fix")
async def cb_adm_fix(c: types.CallbackQuery):
  if not is_admin(c.from_user.id):
    return await c.answer("Доступно только Главному Администратору (ADMIN_IDS)!", show_alert=True)
  await c.answer("Синхронизирую формулы...")
  await asyncio.to_thread(sync_roles_and_formulas)
  await c.message.answer("✅ Формулы, роли, ставки дежурств и расчетные периоды обновлены!")


# --- ПРОСМОТР, ОТМЕТКА «НАКОРМИЛИ» (ТОЛЬКО ГЛАВНЫЙ АДМИН) И ЗАВЕРШЕНИЕ СМЕН ОНЛАЙН ---
async def send_shifts_message(target, viewer_uid: int):
  viewer_is_admin = is_admin(viewer_uid)
  if not active_shifts:
    txt = "⏱ <b>Сейчас никто не находится на смене.</b>"
    kb = [[IBtn(text="⬅️ Назад в управление", callback_data="adm_back")]]
  else:
    now = now_astana()
    lines = []
    kb = []
    for s_uid, s in list(active_shifts.items()):
      dur = now - s["start"]
      hr, mn = int(dur.total_seconds() // 3600), int((dur.total_seconds() % 3600) // 60)
      w = " ⚠️ <i>(ждём ответ)</i>" if s.get("waiting") else ""
      credited_cnt = int(s.get("meals_credited", 0))
      m_icon = f" 🍔×{credited_cnt}" if credited_cnt > 0 else ""
      fed_icon = " 🍽<i>(накормлен)</i>" if s.get("fed_on_site") else ""
      lines.append(
          f"• <b>{h(s['emp'])}</b> ({h(s['date'])}){m_icon}{fed_icon}\n"
          f"  📝 {h(s['comment'])}\n"
          f"  🕒 с {s['start'].strftime('%H:%M')} ({hr} ч. {mn} мин.){w}"
      )
      row_btns = [IBtn(text=f"🔴 Завершить: {s['emp'][:14]}", callback_data=f"adm_end_shift|{s_uid}")]
      if viewer_is_admin and not s.get("fed_on_site"):
        row_btns.append(IBtn(text="🍽 Накормили", callback_data=f"adm_fed_shift|{s_uid}"))
      kb.append(row_btns)

    if viewer_is_admin and any(not s.get("fed_on_site") for s in active_shifts.values()):
      kb.append([IBtn(text="🍽 Накормили ВСЕХ (без обедных 2 500 ₸)", callback_data="adm_fed_all_shifts")])
    if len(active_shifts) > 1:
      kb.append([IBtn(text="🛑 Завершить ВСЕ смены сразу", callback_data="adm_end_all_shifts")])
    kb.append([IBtn(text="⬅️ Назад в управление", callback_data="adm_back")])

    admin_hint = (
        "\n<i>«🍽 Накормили» отключает начисление 2 500 ₸ за текущую смену, если команду покормили на площадке.</i>"
        if viewer_is_admin else ""
    )
    txt = (
        f"⏱ <b>Смены команды прямо сейчас ({len(active_shifts)}):</b>\n━━━━━━━━━━━━━━\n"
        + "\n\n".join(lines)
        + f"\n{admin_hint}"
    )
  markup = IMarkup(inline_keyboard=kb)
  if isinstance(target, types.Message):
    await target.answer(txt, reply_markup=markup, parse_mode="HTML")
  else:
    await target.message.edit_text(txt, reply_markup=markup, parse_mode="HTML")


@dp.callback_query(F.data == "adm_shifts")
async def cb_adm_shifts(c: types.CallbackQuery):
  if not is_staff_lead(c.from_user.id):
    return await c.answer("Нет доступа!", show_alert=True)
  await c.answer()
  await send_shifts_message(c, viewer_uid=c.from_user.id)


@dp.callback_query(F.data.startswith("adm_fed_shift|"))
async def cb_adm_fed_single_shift(c: types.CallbackQuery):
  if not is_admin(c.from_user.id):
    return await c.answer("Доступно только Главному Администратору (ADMIN_IDS)!", show_alert=True)
  target_uid = int(c.data.split("|")[1])
  admin_name = c.from_user.full_name or "Администратор"

  s = active_shifts.get(target_uid)
  if not s:
    return await c.answer("Смена сотрудника уже закрыта!", show_alert=True)

  s["fed_on_site"] = True
  await c.answer(f"🍽 Отмечено: {s['emp']} накормлен(а), обеденные 2 500 ₸ не начислятся.", show_alert=True)
  try:
    await bot.send_message(
        target_uid,
        f"🍽 <b>Питание организовано на площадке ({h(admin_name)}).</b>\n"
        f"<i>Дополнительные обеденные (2 500 ₸) за текущую смену начисляться не будут.</i>",
        parse_mode="HTML",
    )
  except Exception:
    pass
  await send_shifts_message(c, viewer_uid=c.from_user.id)


@dp.callback_query(F.data == "adm_fed_all_shifts")
async def cb_adm_fed_all_shifts(c: types.CallbackQuery):
  if not is_admin(c.from_user.id):
    return await c.answer("Доступно только Главному Администратору (ADMIN_IDS)!", show_alert=True)
  admin_name = c.from_user.full_name or "Администратор"

  marked = 0
  for target_uid, s in list(active_shifts.items()):
    if not s.get("fed_on_site"):
      s["fed_on_site"] = True
      marked += 1
      try:
        await bot.send_message(
            target_uid,
            f"🍽 <b>Питание организовано на площадке ({h(admin_name)}).</b>\n"
            f"<i>Дополнительные обеденные (2 500 ₸) за текущую смену начисляться не будут.</i>",
            parse_mode="HTML",
        )
      except Exception:
        pass

  await c.answer(f"🍽 Отмечено для {marked} смен(ы): без обедных 2 500 ₸.", show_alert=True)
  await send_shifts_message(c, viewer_uid=c.from_user.id)


@dp.callback_query(F.data.startswith("adm_end_shift|"))
async def cb_adm_end_single_shift(c: types.CallbackQuery):
  if not is_staff_lead(c.from_user.id):
    return await c.answer("Нет доступа!", show_alert=True)
  target_uid = int(c.data.split("|")[1])
  manager_name = c.from_user.full_name or "Управляющий"

  s = active_shifts.get(target_uid)
  if not s:
    return await c.answer("Смена сотрудника уже закрыта!", show_alert=True)

  emp_name = s["emp"]
  txt = await finish_shift(target_uid, end_dt=now_astana(), auto=False, closed_by=manager_name)

  try:
    await bot.send_message(
        target_uid,
        f"🔴 <b>Ваша смена была завершена управляющим ({h(manager_name)})!</b>\n\n{txt}",
        reply_markup=main_kb(target_uid),
        parse_mode="HTML",
    )
  except Exception:
    pass

  await c.answer(f"Смена {emp_name} завершена!")
  await send_shifts_message(c, viewer_uid=c.from_user.id)


@dp.callback_query(F.data == "adm_end_all_shifts")
async def cb_adm_end_all_shifts(c: types.CallbackQuery):
  if not is_staff_lead(c.from_user.id):
    return await c.answer("Нет доступа!", show_alert=True)
  manager_name = c.from_user.full_name or "Управляющий"

  uids = list(active_shifts.keys())
  for target_uid in uids:
    s = active_shifts.get(target_uid)
    if s:
      txt = await finish_shift(target_uid, end_dt=now_astana(), auto=False, closed_by=manager_name)
      try:
        await bot.send_message(
            target_uid,
            f"🔴 <b>Ваша смена была завершена управляющим ({h(manager_name)})!</b>\n\n{txt}",
            reply_markup=main_kb(target_uid),
            parse_mode="HTML",
        )
      except Exception:
        pass

  await c.answer("Все активные смены завершены!")
  await send_shifts_message(c, viewer_uid=c.from_user.id)


# --- ПОПОЛНЕНИЕ БАЛАНСА КАССЫ ---
@dp.callback_query(F.data == "adm_topup")
async def cb_adm_topup(c: types.CallbackQuery, state: FSMContext):
  if not is_admin(c.from_user.id):
    return await c.answer("Доступ к финансам только у Главного Администратора (ADMIN_IDS)!", show_alert=True)
  await c.answer()
  await state.set_state(Form.admin_topup)
  kb = IMarkup(inline_keyboard=[[IBtn(text="❌ Отмена", callback_data="cancel_fsm_action")]])
  await c.message.edit_text(
      "➕ <b>Пополнение баланса управляющего</b>\n━━━━━━━━━━━━━━\n"
      "Напишите сумму пополнения и комментарий (по желанию):\n"
      "<blockquote>Например: <code>200000 на текущие расходы</code> или просто <code>150000</code></blockquote>",
      reply_markup=kb, parse_mode="HTML",
  )


@dp.message(Form.admin_topup, F.text)
async def process_admin_topup(m: types.Message, state: FSMContext):
  if not is_admin(m.from_user.id):
    return await state.clear()

  amt, comment = extract_leading_amount_and_note(m.text, default_note="Пополнение рабочей кассы")
  if amt <= 0:
    return await m.answer("⚠️ Укажите сумму числом (например: <code>150000 пополнение кассы</code>):", parse_mode="HTML")

  await state.clear()
  today_str = now_astana().strftime("%d.%m.%Y")
  await asyncio.to_thread(
      add_admin_cash_entry_sync,
      today_str, "Пополнение баланса", "Пополнение", amt, 0.0, comment, None,
  )
  cash = await asyncio.to_thread(get_admin_cash_summary_sync)
  bal_icon = "🟢" if cash["balance"] >= 0 else "🔴"

  await m.answer(
      f"✅ <b>Баланс управляющего пополнен!</b>\n━━━━━━━━━━━━━━\n"
      f"➕ Сумма: <b>+{fmt_kzt(amt)}</b>\n"
      f"📝 Примечание: <i>{h(comment)}</i>\n\n"
      f"💼 <b>Касса управляющего:</b>\n"
      f"• Пополнено всего: <code>+{fmt_kzt(cash['income'])}</code>\n"
      f"• Потрачено всего: <code>-{fmt_kzt(cash['expense'])}</code>\n"
      f"• Актуальный остаток: {bal_icon} <b>{fmt_kzt(cash['balance'])}</b>",
      reply_markup=IMarkup(inline_keyboard=[[IBtn(text="⬅️ В управление", callback_data="adm_back")]]),
      parse_mode="HTML",
  )


# --- РАСХОД КАССЫ УПРАВЛЯЮЩЕГО (БЫСТРЫЙ РАСХОД ТЕКСТОМ) ---
@dp.callback_query(F.data == "adm_fast")
async def cb_adm_fast(c: types.CallbackQuery):
  if not is_admin(c.from_user.id):
    return await c.answer("Доступ к финансам только у Главного Администратора (ADMIN_IDS)!", show_alert=True)
  await c.answer()
  await c.message.edit_text("📸 <b>Выберите дату расхода кассы:</b>", reply_markup=date_picker_kb("fastexp"), parse_mode="HTML")


def classify_text_expense_fallback(raw_text: str) -> list[dict]:
  results = []
  for line in raw_text.splitlines():
    line = line.strip()
    if not line:
      continue
    amt, note = extract_leading_amount_and_note(line, default_note="Расход вручную")
    if amt <= 0:
      continue
    low = note.lower()
    if any(w in low for w in ("такси", "яндекс", "indrive", "доставк", "газел", "транспорт")):
      cat = "Такси"
    elif any(w in low for w in ("обед", "еда", "питани", "кафе", "вода", "чай", "кормил")):
      cat = "Питание"
    elif any(w in low for w in ("субаренд", "микрофон", "пульт", "свет", "звук", "батарей", "тейп", "кабел", "оборудован", "склад")):
      cat = "Оборудование и расходники"
    else:
      cat = "Прочее"
    results.append({"amount": amt, "category": cat, "desc": note})
  return results


async def record_admin_text_expenses(m: types.Message, exp_date: str, raw_text: str):
  wait = await m.answer("⏳ Записываю расход(ы) в кассу управляющего...")

  prompt = (
      f'Разбери один или несколько расходов из текста: "{raw_text}". '
      'Верни ТОЛЬКО JSON: {"items": [{"amount": число, '
      '"category": "Такси" | "Оборудование и расходники" | "Питание" | "Прочее", "desc": "суть"}]}'
  )
  res = await ask_gemini([prompt], prompt_str=prompt)
  raw_items = res.get("items") if isinstance(res, dict) else None
  if not isinstance(raw_items, list) or not raw_items:
    raw_items = [res] if (isinstance(res, dict) and parse_kzt(res.get("amount", 0)) > 0) else classify_text_expense_fallback(raw_text)

  valid_entries = []
  for it in (raw_items or []):
    amt = parse_kzt(it.get("amount", 0))
    if amt <= 0:
      continue
    cat = it.get("category", "Прочее")
    if cat not in ("Такси", "Оборудование и расходники", "Питание", "Прочее"):
      cat = "Прочее"
    desc = str(it.get("desc", "")).strip() or raw_text
    valid_entries.append((amt, cat, desc))

  if not valid_entries:
    return await wait.edit_text(
        "⚠️ Не удалось распознать сумму расхода.\n"
        "Укажите сумму числом и описание, например: <code>25000 субаренда микрофонов</code>",
        parse_mode="HTML",
    )

  total_amt = 0.0
  lines = []
  for amt, cat, desc in valid_entries:
    total_amt += amt
    lines.append(f"• <b>-{fmt_kzt(amt)}</b> — {h(cat)} (<i>{h(desc)}</i>)")
    await asyncio.to_thread(
        add_admin_cash_entry_sync,
        exp_date, "Расход без чека", cat, 0.0, amt, desc, None,
    )

  cash = await asyncio.to_thread(get_admin_cash_summary_sync)
  bal_icon = "🟢" if cash["balance"] >= 0 else "🔴"
  await wait.edit_text(
      f"✅ <b>Расход списан с кассы управляющего!</b>\n━━━━━━━━━━━━━━\n"
      f"📅 Дата: <b>{h(exp_date)}</b> | 💵 Итого списано: <b>-{fmt_kzt(total_amt)}</b>\n"
      + "\n".join(lines)
      + f"\n\n💼 <b>Касса управляющего:</b>\n"
      f"• Пополнено всего: <code>+{fmt_kzt(cash['income'])}</code>\n"
      f"• Потрачено всего: <code>-{fmt_kzt(cash['expense'])}</code>\n"
      f"• Актуальный остаток: {bal_icon} <b>{fmt_kzt(cash['balance'])}</b>",
      reply_markup=IMarkup(inline_keyboard=[[IBtn(text="⬅️ В управление", callback_data="adm_back")]]),
      parse_mode="HTML",
  )


@dp.message(Form.fast_expense, F.text)
async def process_fast_expense(m: types.Message, state: FSMContext):
  if not is_admin(m.from_user.id):
    return await state.clear()
  d = await state.get_data()
  exp_date = d.get("date", now_astana().strftime("%d.%m.%Y"))
  await state.clear()
  await record_admin_text_expenses(m, exp_date, m.text)


# --- РОЛИ КОМАНДЫ (НАЗНАЧЕНИЕ И СНЯТИЕ УПРАВЛЯЮЩЕГО) ---
@dp.callback_query(F.data == "adm_roles")
async def cb_adm_roles(c: types.CallbackQuery):
  if not is_admin(c.from_user.id):
    return await c.answer("Доступно только Главному Администратору (ADMIN_IDS)!", show_alert=True)
  await c.answer()

  def _load_pay_rows():
    with sheets_lock:
      return spreadsheet.worksheet("Выплаты команде").get_all_values()[1:]

  rows = await asyncio.to_thread(_load_pay_rows)
  kb = []
  mgr_list = []
  for r in rows:
    if r and r[0].strip():
      name = r[0].strip()
      role = r[1].strip() if len(r) > 1 else "Команда"
      is_mgr = any(w in role.lower() for w in ["управл", "менедж", "manager"])
      if is_mgr:
        mgr_list.append(name)
        btn_txt = f"⭐️ {name} — Снять управляющего"
      else:
        btn_txt = f"👤 {name} — Назначить управляющим"
      kb.append([IBtn(text=btn_txt, callback_data=f"trole|{name[:20]}")])
  kb.append([IBtn(text="⬅️ Назад", callback_data="adm_back")])

  cur_mgrs_txt = f"Текущие управляющие: <b>{h(', '.join(mgr_list))}</b>" if mgr_list else "Назначенных управляющих пока нет."
  await c.message.edit_text(
      f"👥 <b>Назначение и снятие Управляющих</b>\n━━━━━━━━━━━━━━\n"
      f"{cur_mgrs_txt}\n"
      f"<i>Управляющий видит смены онлайн и может одобрять/закрывать смены, без доступа к финансам и кассе.</i>\n\n"
      f"Нажмите на сотрудника, чтобы назначить или снять роль:",
      reply_markup=IMarkup(inline_keyboard=kb),
      parse_mode="HTML",
  )


@dp.callback_query(F.data.startswith("trole|"))
async def cb_toggle_role(c: types.CallbackQuery):
  if not is_admin(c.from_user.id):
    return await c.answer("Доступно только Главному Администратору (ADMIN_IDS)!", show_alert=True)
  prefix = c.data.split("|", 1)[1]

  def toggle():
    with sheets_lock:
      ws = spreadsheet.worksheet("Выплаты команде")
      changed_emp = None
      new_role = None
      emp_cid = ""
      for idx, r in enumerate(ws.get_all_values()[1:], start=2):
        if r and r[0].strip()[:20] == prefix:
          changed_emp = r[0].strip()
          cur = r[1].strip().lower() if len(r) > 1 else ""
          is_currently_mgr = any(w in cur for w in ["управл", "менедж", "manager"])
          new_role = "Команда" if is_currently_mgr else "Управляющий"
          ws.update_cell(idx, 2, new_role)
          emp_cid = str(r[11]).strip() if len(r) > 11 else ""
          if not emp_cid:
            emp_cid = get_chat_id_by_emp_sync(changed_emp)
          break
      sync_roles_and_formulas()
      return changed_emp, new_role, emp_cid

  changed_emp, new_role, emp_cid = await asyncio.to_thread(toggle)
  if changed_emp:
    status_alert = (
        f"✅ {changed_emp} назначен Управляющим"
        if new_role == "Управляющий"
        else f"🔽 С {changed_emp} снята роль Управляющего"
    )
    await c.answer(status_alert, show_alert=True)

    if str(emp_cid).isdigit():
      uid_target = int(emp_cid)
      if new_role == "Управляющий":
        managers.add(uid_target)
        try:
          await bot.send_message(
              uid_target,
              "⭐️ <b>Вам назначена роль Управляющего!</b>\n"
              "Теперь вам доступно меню «⚙️ Управление» для контроля и согласования смен команды.",
              reply_markup=main_kb(uid_target),
              parse_mode="HTML",
          )
        except Exception:
          pass
      else:
        password_managers.discard(uid_target)
        managers.discard(uid_target)
        staff_personal_expanded.discard(uid_target)
        try:
          await bot.send_message(
              uid_target,
              "ℹ️ <b>Роль Управляющего снята.</b>\n"
              "Ваше меню переведено в режим сотрудника.",
              reply_markup=main_kb(uid_target),
              parse_mode="HTML",
          )
        except Exception:
          pass
  else:
    await c.answer("Сотрудник не найден")

  await cb_adm_roles(c)


# --- ВЗАИМОРАСЧЕТЫ С КОМАНДОЙ (ОПЛАТА И АВАНСЫ С КАССЫ УПРАВЛЯЮЩЕГО) ---
async def send_paylist_message(target):
  team = await asyncio.to_thread(get_all_team_members_sync)
  cur_period = get_pay_period(now_astana())

  kb = []
  lines = []

  for emp, bal, hrs in team:
    h_str = f" | ⏱ {hrs:.2f} ч." if hrs > 0 else ""
    if bal > 0:
      status_txt = f"🔴 <b>{h(emp)}</b>: <b>{fmt_kzt(bal)}</b> (к оплате){h_str}"
      btn_txt = f"💸 Оплатить: {emp} ({fmt_kzt(bal)})"
    elif bal < 0:
      status_txt = f"🟢 <b>{h(emp)}</b>: <b>+{fmt_kzt(abs(bal))}</b> (аванс / подотчет){h_str}"
      btn_txt = f"➕ Аванс: {emp}"
    else:
      status_txt = f"⚪️ <b>{h(emp)}</b>: <b>0 ₸</b>{h_str}"
      btn_txt = f"➕ Аванс: {emp}"

    lines.append(status_txt)
    kb.append([IBtn(text=btn_txt, callback_data=f"pay|{emp[:20]}")])

  kb.append([IBtn(text="⬅️ Назад в управление", callback_data="adm_back")])
  body = "\n".join(lines) if lines else "Сотрудники в таблице не найдены."
  txt = (
      f"💸 <b>Взаиморасчеты со всеми сотрудниками</b>\n"
      f"📅 Текущий период: <b>{h(cur_period)}</b>\n━━━━━━━━━━━━━━\n"
      f"{body}\n\n<i>Нажмите на сотрудника, чтобы увидеть детализацию по категориям, оплатить долг или выдать аванс (спишется с кассы управляющего):</i>\n"
      f"{PAYMENT_NOTICE_HTML}"
  )
  markup = IMarkup(inline_keyboard=kb)
  if isinstance(target, types.Message):
    await target.answer(txt, reply_markup=markup, parse_mode="HTML")
  else:
    await target.message.edit_text(txt, reply_markup=markup, parse_mode="HTML")


@dp.callback_query(F.data == "adm_paylist")
async def cb_adm_paylist(c: types.CallbackQuery):
  if not is_admin(c.from_user.id):
    return await c.answer("Доступ к финансам только у Главного Администратора (ADMIN_IDS)!", show_alert=True)
  await c.answer()
  await send_paylist_message(c)


@dp.callback_query(F.data.startswith("pay|"))
async def cb_pay_prep(c: types.CallbackQuery):
  if not is_admin(c.from_user.id):
    return await c.answer("Доступ к финансам только у Главного Администратора (ADMIN_IDS)!", show_alert=True)
  await c.answer()
  prefix = c.data.split("|", 1)[1]
  team = await asyncio.to_thread(get_all_team_members_sync)
  emp = next((k for k, _, _ in team if k[:20] == prefix), prefix)
  bal = next((v for k, v, _ in team if k == emp), 0.0)
  hrs = next((hr for k, _, hr in team if k == emp), 0.0)

  def get_req_and_cid():
    with sheets_lock:
      rows = spreadsheet.worksheet("Выплаты команде").get_all_values()[1:]
    for r in rows:
      if len(r) >= 3 and r[0].strip() == emp:
        req_str = r[2].strip().lstrip("'") if r[2].strip() not in ("", "-") else "Не указаны"
        cid_str = str(r[11]).strip() if len(r) > 11 else ""
        return req_str, cid_str
    return "Не указаны", ""

  reqs, emp_cid = await asyncio.to_thread(get_req_and_cid)
  _, unpaid_items = await asyncio.to_thread(get_debts_sync, emp, emp_cid or None)

  duty_sum, duty_cnt = 0.0, 0
  taxi_sum = 0.0
  meal_sum = 0.0
  other_sum = 0.0
  adv_sum = 0.0

  for it in unpaid_items:
    amt = float(it.get("amount", 0))
    if amt < 0:
      adv_sum += abs(amt)
      continue
    if it["cat"] == "Такси":
      taxi_sum += amt
    elif it["cat"] == "Обеденные":
      meal_sum += amt
    else:
      if is_duty_operation(it.get("comment", "")):
        duty_sum += amt
        duty_cnt += 1
      else:
        other_sum += amt

  breakdown_lines = []
  if duty_sum > 0:
    breakdown_lines.append(f"• 🎛 Дежурства и пультовые ({duty_cnt} вых.): <b>{fmt_kzt(duty_sum)}</b>")
  if taxi_sum > 0:
    breakdown_lines.append(f"• 🚕 Такси: <b>{fmt_kzt(taxi_sum)}</b>")
  if meal_sum > 0:
    breakdown_lines.append(f"• 🍔 Обеденные: <b>{fmt_kzt(meal_sum)}</b>")
  if other_sum > 0:
    breakdown_lines.append(f"• 🧾 Прочие расходы: <b>{fmt_kzt(other_sum)}</b>")
  if adv_sum > 0:
    breakdown_lines.append(f"• 🟢 Выданный аванс (учтён): <b>-{fmt_kzt(adv_sum)}</b>")

  breakdown_block = (
      "\n\n📊 <b>Детализация к выплате (по категориям):</b>\n" + "\n".join(breakdown_lines)
      if breakdown_lines else ""
  )

  pid = f"P{random.randint(10000, 99999)}"
  pending_payouts[pid] = {"emp": emp, "debt": bal}

  btns = []
  if bal > 0:
    btns.append([IBtn(text=f"✅ Оплатить ровно ({fmt_kzt(bal)})", callback_data=f"pay_exact|{pid}")])
    btns.append([IBtn(text="✏️ Оплатить другую сумму (частично / с авансом)", callback_data=f"pay_custom|{pid}")])

  btns.append([IBtn(text="🟢 ➕ Выдать аванс (в подотчет)", callback_data=f"give_advance|{pid}")])
  btns.append([IBtn(text="⬅️ Назад к списку", callback_data="adm_paylist")])

  bal_info = (
      f"💵 <b>Общий долг к оплате:</b> <code>{fmt_kzt(bal)}</code>"
      if bal > 0
      else (f"🟢 <b>Аванс / подотчетный остаток:</b> <code>+{fmt_kzt(abs(bal))}</code>" if bal < 0 else "⚪️ <b>Баланс нулевой (0 ₸)</b>")
  )

  await c.message.edit_text(
      f"👤 <b>Карточка сотрудника: {h(emp)}</b>\n━━━━━━━━━━━━━━\n"
      f"{bal_info}\n"
      f"⏱ <b>Отработано за период:</b> {hrs:.2f} ч."
      f"{breakdown_block}\n\n"
      f"📋 <b>Реквизиты Kaspi:</b>\n<blockquote><code>{h(reqs)}</code></blockquote>\n"
      f"<i>Оплата и выдача авансов списываются с «Кассы управляющего»:</i>",
      reply_markup=IMarkup(inline_keyboard=btns),
      parse_mode="HTML",
  )


@dp.callback_query(F.data.startswith("give_advance|"))
async def cb_give_advance_start(c: types.CallbackQuery, state: FSMContext):
  if not is_admin(c.from_user.id):
    return await c.answer("Доступ к финансам только у Главного Администратора (ADMIN_IDS)!", show_alert=True)
  pid = c.data.split("|", 1)[1]
  p_info = pending_payouts.get(pid)
  if not p_info:
    return await c.answer("Карточка устарела, откройте список заново.", show_alert=True)
  await c.answer()
  await state.update_data(payout_id=pid, emp=p_info["emp"])
  await state.set_state(Form.advance_amount)
  kb = IMarkup(inline_keyboard=[[IBtn(text="❌ Отмена", callback_data="cancel_fsm_action")]])
  await c.message.edit_text(
      f"➕ <b>Выдача аванса (в подотчет): {h(p_info['emp'])}</b>\n━━━━━━━━━━━━━━\n"
      f"Введите сумму аванса числом (например: <code>50000</code> или <code>50 000т</code>):\n\n"
      f"<i>Сумма спишется с «Кассы управляющего» и зачислится на авансовый баланс сотрудника.</i>",
      reply_markup=kb, parse_mode="HTML",
  )


@dp.message(Form.advance_amount, F.text)
async def process_advance_amount(m: types.Message, state: FSMContext):
  if not is_admin(m.from_user.id):
    return await state.clear()
  advance_val = parse_kzt(m.text)
  if advance_val <= 0:
    return await m.answer("⚠️ Сумма аванса должна быть больше 0 (например, <code>50000</code>):", parse_mode="HTML")

  d = await state.get_data()
  emp = d.get("emp")
  pid = d.get("payout_id")
  await state.clear()
  if pid:
    pending_payouts.pop(pid, None)
  if not emp:
    return await m.answer("⚠️ Сессия выдачи аванса устарела. Откройте «💸 Взаиморасчеты» заново.")

  now_str = now_astana().strftime("%d.%m.%Y")
  cid = await asyncio.to_thread(get_chat_id_by_emp_sync, emp)
  issuer = m.from_user.full_name or "Администратор"

  await asyncio.to_thread(
      add_operation_sync,
      now_str, "Прочие расходы", -advance_val, emp,
      f"Аванс / подотчет (выдал: {issuer})",
      "К возмещению", None, None, cid,
  )
  await asyncio.to_thread(
      add_admin_cash_entry_sync,
      now_str, "Выдача подотчета", "Выплаты команде", 0.0, advance_val,
      f"Аванс сотруднику: {emp}", None,
  )
  cash = await asyncio.to_thread(get_admin_cash_summary_sync)
  bal_icon = "🟢" if cash["balance"] >= 0 else "🔴"

  await m.answer(
      f"✅ <b>Аванс выдан!</b>\n━━━━━━━━━━━━━━\n"
      f"👤 Сотрудник: <b>{h(emp)}</b>\n"
      f"🟢 Авансовый баланс: <b>+{fmt_kzt(advance_val)}</b>\n"
      f"💼 Списано с кассы управляющего: <b>-{fmt_kzt(advance_val)}</b>\n"
      f"• Актуальный остаток кассы: {bal_icon} <b>{fmt_kzt(cash['balance'])}</b>",
      reply_markup=IMarkup(inline_keyboard=[[IBtn(text="⬅️ В управление", callback_data="adm_back")]]),
      parse_mode="HTML",
  )


def settle_payout_sync(emp: str, paid: float) -> float:
  with sheets_lock:
    ws = spreadsheet.worksheet("Операции")
    emp_cid = get_chat_id_by_emp_sync(emp)
    today_str = now_astana().strftime("%d.%m.%Y")

    batch_updates = []
    actual_debt = 0.0
    for idx, r in enumerate(ws.get_all_values()[1:], start=2):
      if len(r) >= 9 and "к возмещению" in r[8].lower():
        row_who = r[3].strip().lower()
        row_cid = str(r[10]).strip() if len(r) > 10 else ""
        if (emp_cid and row_cid == emp_cid) or (row_who == emp.strip().lower()):
          actual_debt += row_total_kzt(r)
          batch_updates.append({"range": f"I{idx}", "values": [["Выплачено"]]})

    if batch_updates:
      ws.batch_update(batch_updates, value_input_option="USER_ENTERED")

    diff = paid - actual_debt
    if abs(diff) > 0.01:
      amt = -diff if diff > 0 else abs(diff)
      note = (
          f"Аванс / переплата (оплачено {fmt_kzt(paid)} при балансе {fmt_kzt(actual_debt)})"
          if diff > 0 else f"Остаток к оплате (переведено {fmt_kzt(paid)} из {fmt_kzt(actual_debt)})"
      )
      add_operation_sync(today_str, "Прочие расходы", amt, emp, note, "К возмещению", chat_id=emp_cid)

    if paid > 0:
      add_admin_cash_entry_sync(
          today_str, "Выплата сотруднику", "Выплаты команде", 0.0, paid,
          f"Оплата сотруднику: {emp}", None,
      )
    return actual_debt


@dp.callback_query(F.data.startswith("pay_exact|"))
async def cb_pay_exact(c: types.CallbackQuery):
  if not is_admin(c.from_user.id):
    return await c.answer("Доступ к финансам только у Главного Администратора (ADMIN_IDS)!", show_alert=True)
  pid = c.data.split("|", 1)[1]
  p_info = pending_payouts.pop(pid, None)
  if not p_info:
    return await c.answer("Эта карточка выплаты уже проведена или устарела.", show_alert=True)
  await c.answer("Провожу оплату с кассы...")

  emp = p_info["emp"]
  paid = p_info["debt"]
  actual_debt = await asyncio.to_thread(settle_payout_sync, emp, paid)
  cash = await asyncio.to_thread(get_admin_cash_summary_sync)
  bal_icon = "🟢" if cash["balance"] >= 0 else "🔴"
  diff = paid - actual_debt
  extra = ""
  if diff > 0.01:
    extra = f"\n🟢 Переплата в аванс: <b>+{fmt_kzt(diff)}</b>"
  elif diff < -0.01:
    extra = f"\n⚠️ Остаток долга (поступили новые начисления): <b>{fmt_kzt(abs(diff))}</b>"

  await c.message.edit_text(
      f"✅ <b>Оплачено: {h(emp)} — {fmt_kzt(paid)}!</b>{extra}\n"
      f"💼 Списано с кассы управляющего: <b>-{fmt_kzt(paid)}</b>\n"
      f"• Актуальный остаток кассы: {bal_icon} <b>{fmt_kzt(cash['balance'])}</b>",
      reply_markup=IMarkup(inline_keyboard=[[IBtn(text="⬅️ В управление", callback_data="adm_back")]]),
      parse_mode="HTML",
  )


@dp.callback_query(F.data.startswith("pay_custom|"))
async def cb_pay_custom(c: types.CallbackQuery, state: FSMContext):
  if not is_admin(c.from_user.id):
    return await c.answer("Доступ к финансам только у Главного Администратора (ADMIN_IDS)!", show_alert=True)
  pid = c.data.split("|", 1)[1]
  p_info = pending_payouts.get(pid)
  if not p_info:
    return await c.answer("Карточка устарела, откройте список заново.", show_alert=True)
  await c.answer()
  await state.update_data(payout_id=pid, emp=p_info["emp"], debt=p_info["debt"])
  await state.set_state(Form.custom_payout)
  kb = IMarkup(inline_keyboard=[[IBtn(text="❌ Отмена", callback_data="cancel_fsm_action")]])
  await c.message.edit_text(
      f"👤 <b>{h(p_info['emp'])}</b> (накопленный баланс: {fmt_kzt(p_info['debt'])})\n\n"
      f"💸 <b>Введите фактически оплаченную сумму:</b>\n"
      f"<blockquote>Вся оплаченная сумма спишется с «Кассы управляющего» (переплата пойдёт в аванс сотрудника).</blockquote>",
      reply_markup=kb, parse_mode="HTML",
  )


@dp.message(Form.custom_payout, F.text)
async def process_custom_pay(m: types.Message, state: FSMContext):
  if not is_admin(m.from_user.id):
    return await state.clear()
  paid = parse_kzt(m.text)
  if paid <= 0:
    return await m.answer("⚠️ Введите корректную сумму больше 0:")

  d = await state.get_data()
  emp = d.get("emp")
  pid = d.get("payout_id")
  await state.clear()
  if pid:
    pending_payouts.pop(pid, None)
  if not emp:
    return await m.answer("⚠️ Сессия оплаты устарела. Откройте «💸 Взаиморасчеты» заново.")

  actual_debt = await asyncio.to_thread(settle_payout_sync, emp, paid)
  cash = await asyncio.to_thread(get_admin_cash_summary_sync)
  bal_icon = "🟢" if cash["balance"] >= 0 else "🔴"
  diff = paid - actual_debt
  extra = (
      f"\n🟢 В аванс сотрудника: <b>+{fmt_kzt(diff)}</b>"
      if diff > 0.01
      else (f"\n⚠️ Остаток к оплате: <b>{fmt_kzt(abs(diff))}</b>" if diff < -0.01 else "")
  )
  await m.answer(
      f"✅ <b>Оплата проведена!</b>\n👤 {h(emp)} | Оплачено: <b>{fmt_kzt(paid)}</b>{extra}\n"
      f"💼 Списано с кассы управляющего: <b>-{fmt_kzt(paid)}</b>\n"
      f"• Актуальный остаток кассы: {bal_icon} <b>{fmt_kzt(cash['balance'])}</b>",
      reply_markup=IMarkup(inline_keyboard=[[IBtn(text="⬅️ В управление", callback_data="adm_back")]]),
      parse_mode="HTML",
  )


# --- ОБЩИЙ ПЕРЕХВАТ ТЕКСТА: РЕКВИЗИТЫ И ПРЯМОЙ ВВОД ТРАТ АДМИНОМ ---
@dp.message(StateFilter(None), F.text & ~F.text.startswith("/") & ~F.text.in_(NAV_BTNS))
async def catch_unhandled_text(m: types.Message):
  uid = m.from_user.id

  if uid in waiting_reqs:
    waiting_reqs.discard(uid)
    name = await get_emp(m.from_user)
    uid_str = str(uid)
    req_txt = m.text.strip()

    def save_req():
      with sheets_lock:
        ws = spreadsheet.worksheet("Выплаты команде")
        rows = ws.get_all_values()[1:]
        target_idx = None
        for idx, r in enumerate(rows, start=2):
          r_cid = str(r[11]).strip() if len(r) > 11 else ""
          if r_cid and r_cid == uid_str:
            target_idx = idx
            break
        if target_idx is None:
          for idx, r in enumerate(rows, start=2):
            if r and r[0].strip().lower() == name.lower():
              target_idx = idx
              break
        if target_idx is not None:
          ws.update(f"C{target_idx}", [[req_txt]], value_input_option="RAW")

    await asyncio.to_thread(save_req)
    return await m.answer(
        f"✅ <b>Реквизиты сохранены!</b>\n<blockquote><code>{h(req_txt)}</code></blockquote>",
        parse_mode="HTML",
    )

  if is_admin(uid) and not is_personal_mode(uid):
    amt, _ = extract_leading_amount_and_note(m.text.splitlines()[0])
    if amt > 0:
      today_str = now_astana().strftime("%d.%m.%Y")
      await record_admin_text_expenses(m, today_str, m.text)


# =====================================================================
# 12. ТОЧКА ВХОДА И ЗАПУСК
# =====================================================================


async def main():
  app = web.Application()
  app.router.add_get("/", lambda r: web.Response(text="Bot is running!"))
  runner = web.AppRunner(app)
  await runner.setup()
  port = int(os.getenv("PORT") or 8080)
  await web.TCPSite(runner, "0.0.0.0", port).start()

  try:
    await bot.delete_webhook(drop_pending_updates=True)
  except Exception as e:
    print(f"Webhook drop warning: {e}")

  await asyncio.to_thread(sync_roles_and_formulas)
  await restore_active_shifts_async()
  shift_task = asyncio.create_task(shift_timer_loop())
  report_task = asyncio.create_task(period_report_scheduler_loop())
  try:
    await dp.start_polling(bot, polling_timeout=20)
  finally:
    shift_task.cancel()
    report_task.cancel()
    await runner.cleanup()
    await bot.session.close()


if __name__ == "__main__":
  asyncio.run(main())