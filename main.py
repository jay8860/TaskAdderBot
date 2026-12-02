import os
import logging
import asyncio
import re
import json
import requests
import datetime
import difflib
import base64
from io import BytesIO
from urllib.parse import urlsplit, urlunsplit
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationBuilder, ContextTypes, CommandHandler, MessageHandler, CallbackQueryHandler, filters
import google.generativeai as genai
from PIL import Image
from drive_uploader import upload_to_drive

# Load environment variables
load_dotenv()

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL_RAW = (os.getenv("GEMINI_MODEL") or os.getenv("GEMINI_MODEL_NAME") or "").strip()

DEPRECATED_GEMINI_MODEL_REPLACEMENTS = {
    "gemini-2.0-flash": "gemini-2.5-flash",
    "gemini-2.0-flash-001": "gemini-2.5-flash",
    "gemini-2.0-flash-lite": "gemini-2.5-flash-lite",
    "gemini-2.0-flash-lite-001": "gemini-2.5-flash-lite",
    "gemini-1.5-flash": "gemini-2.5-flash",
    "gemini-1.5-pro": "gemini-2.5-pro",
}


def _ensure_trailing_slash(url: str) -> str:
    return (url or "").rstrip("/") + "/"


def _derive_api_base(raw_url: str) -> str:
    default_base = "http://localhost:8000/api"
    text = (raw_url or "").strip()
    if not text:
        return default_base

    # Accept API base, tasks URL, or app base.
    parts = urlsplit(text)
    if not parts.scheme or not parts.netloc:
        return default_base

    path = (parts.path or "").rstrip("/")
    if path.endswith("/api/tasks"):
        path = path[:-6]  # drop "/tasks"
    elif not path.endswith("/api"):
        api_idx = path.find("/api")
        if api_idx >= 0:
            path = path[:api_idx + 4]
        else:
            path = f"{path}/api" if path else "/api"

    return urlunsplit((parts.scheme, parts.netloc, path, "", "")).rstrip("/")


_raw_api_url = os.getenv("API_URL", "").strip()
API_BASE_URL = _derive_api_base(_raw_api_url)
TASKS_API_URL = _ensure_trailing_slash(os.getenv("TASKS_API_URL", f"{API_BASE_URL}/tasks"))
EMPLOYEES_API_URL = _ensure_trailing_slash(os.getenv("EMPLOYEES_API_URL", f"{API_BASE_URL}/employees"))
FIELD_VISIT_NOTES_API_URL = os.getenv("FIELD_VISIT_NOTES_API_URL", f"{API_BASE_URL}/field-visits/planning-notes")
API_URL = TASKS_API_URL  # backward-compatible alias used throughout the file

BOT_USERNAME = os.getenv("BOT_USERNAME", "user")
BOT_PASSWORD = os.getenv("BOT_PASSWORD", "user123")
_AUTH_STATE = {"token": None}


def _login_for_token() -> str | None:
    """Log in to the dashboard API and cache the bearer token.

    The dashboard backend now requires a valid Authorization header on every
    /api/* call (added when the dashboard was rebuilt). This bot previously
    called the API anonymously, which is why task creation started failing
    with 401 Unauthorized. Logging in here restores that access.
    """
    try:
        resp = requests.post(
            f"{API_BASE_URL}/auth/login",
            json={"username": BOT_USERNAME, "password": BOT_PASSWORD},
            timeout=12,
        )
        if resp.status_code == 200:
            token = (resp.json() or {}).get("access_token")
            if token:
                _AUTH_STATE["token"] = token
                logging.info(f"Dashboard auth: logged in as '{BOT_USERNAME}'")
                return token
        logging.error(f"Dashboard login failed ({resp.status_code}): {resp.text}")
    except Exception as exc:
        logging.error(f"Dashboard login error: {exc}")
    return None


def _auth_headers() -> dict:
    token = _AUTH_STATE.get("token") or _login_for_token()
    return {"Authorization": f"Bearer {token}"} if token else {}


def api_request(method: str, url: str, **kwargs):
    """requests.<method> wrapper that attaches the dashboard bearer token and
    transparently re-authenticates once if the cached token is missing/expired."""
    headers = dict(kwargs.pop("headers", None) or {})
    headers.update(_auth_headers())
    resp = requests.request(method, url, headers=headers, **kwargs)
    if resp.status_code == 401:
        _AUTH_STATE["token"] = None
        headers.update(_auth_headers())
        resp = requests.request(method, url, headers=headers, **kwargs)
    return resp


def _tasks_image_upload_url(task_id: int) -> str:
    return f"{API_BASE_URL}/tasks/{task_id}/image"


def _tasks_list_url() -> str:
    # Prefer the explicit tasks endpoint when available.
    raw = (TASKS_API_URL or "").strip()
    if raw:
        # FastAPI route is mounted at /api/tasks/ (trailing slash). Without it,
        # some deployments may serve a static HTML page at /api/tasks.
        url = raw.rstrip("/")
        if not url.endswith("/"):
            url = url + "/"
        return url
    # Fallback: use canonical tasks endpoint (expected under /api/tasks).
    return f"{API_BASE_URL}/tasks/".rstrip("/") + "/"


def _short_task_line(task: dict) -> str:
    tn = (task.get("task_number") or "").strip()
    desc = _normalize_text_spaces(task.get("description") or "").strip()
    # Telegram can handle long messages; keep descriptions mostly intact.
    # Hard cap to avoid hitting message limits on very long tasks.
    if len(desc) > 320:
        desc = desc[:317].rstrip() + "..."
    if tn and desc:
        return f"- {tn}: {desc}"
    if desc:
        return f"- {desc}"
    if tn:
        return f"- {tn}"
    return "- (unnamed task)"


def _build_pending_tasks_message(person_label: str, tasks: list[dict]) -> str:
    rows = [t for t in (tasks or []) if isinstance(t, dict)]
    if not rows:
        return f"✅ No pending tasks found for {person_label}."

    # Keep it brief and organic.
    max_items = 12
    lines = [f"Pending tasks for {person_label}:"]
    for t in rows[:max_items]:
        lines.append(_short_task_line(t))
    remaining = len(rows) - max_items
    if remaining > 0:
        lines.append(f"...and {remaining} more.")
    return "\n".join(lines)


def _task_lookup_by_number(task_number: str) -> tuple[int | None, dict | None]:
    raw = _normalize_text_spaces(task_number or "")
    if not raw:
        return None, None

    # Accept flexible inputs:
    # "DMC-001", "DMC 001", "dmc001", "dmc-1"
    lookup = raw
    m = re.search(r"\b([A-Za-z]{2,8})\s*[- ]?\s*(\d{1,6})\b", raw)
    if m:
        prefix = m.group(1).upper()
        num = str(int(m.group(2)))  # strips leading zeros safely
        lookup = f"{prefix}-{num.zfill(3)}"
    if not lookup:
        return None, None
    try:
        params = {"search": lookup, "t": str(int(datetime.datetime.now().timestamp()))}
        resp = api_request("GET", _tasks_list_url(), params=params, timeout=12)
        if resp.status_code != 200:
            return None, None
        try:
            payload = resp.json() if resp.content else []
        except Exception:
            return None, None
        tasks = payload if isinstance(payload, list) else []
        exact = [t for t in tasks if str(t.get("task_number") or "").strip().lower() == lookup.lower()]
        chosen = exact[0] if exact else (tasks[0] if len(tasks) == 1 else None)
        if not chosen or not chosen.get("id"):
            return None, None
        return int(chosen["id"]), chosen
    except Exception:
        return None, None


async def handle_complete_command(update: Update, raw: str) -> None:
    text = _normalize_text_spaces(raw or "")
    if not text:
        await update.message.reply_text("Type: complete <task-id> (e.g. complete DMC-001)")
        return

    task_db_id, task_obj = _task_lookup_by_number(text)
    if not task_db_id:
        await update.message.reply_text(f"⚠️ Could not find task: {text}")
        return

    today_iso = datetime.date.today().strftime("%Y-%m-%d")
    try:
        put_url = f"{API_URL}{task_db_id}"
        resp = api_request(
            "PUT",
            put_url,
            json={"status": "Completed", "completion_date": today_iso},
            timeout=12,
        )
        if resp.status_code != 200:
            await update.message.reply_text(f"❌ Complete failed ({resp.status_code}): {resp.text}")
            return
    except Exception as exc:
        await update.message.reply_text(f"❌ Complete error: {exc}")
        return

    tn = (task_obj.get("task_number") or text).strip()
    desc = _normalize_text_spaces(task_obj.get("description") or "").strip()
    if len(desc) > 140:
        desc = desc[:137].rstrip() + "..."
    msg = f"✅ Completed {tn}."
    if desc:
        msg += f"\n{desc}"
    await update.message.reply_text(msg)


async def handle_check_command(update: Update, query_text: str) -> None:
    raw = _normalize_text_spaces(query_text)
    if not raw:
        await update.message.reply_text("Type: check <name/designation>")
        return

    officers = fetch_raw_officers()
    display, emp_id = resolve_employee_assignment_from_free_text(officers, raw)
    person_label = display or raw

    try:
        params = {
            "agency": person_label,
            "status": "Pending,Overdue",
            "sort_by": "deadline_date",
            "sort_dir": "asc",
            "t": str(int(datetime.datetime.now().timestamp())),
        }
        url = _tasks_list_url()
        resp = api_request("GET", url, params=params, timeout=12)
        if resp.status_code != 200:
            await update.message.reply_text(f"⚠️ Couldn't fetch tasks ({resp.status_code}).")
            return
        if not resp.content:
            tasks = []
        else:
            try:
                tasks = resp.json()
            except Exception:
                # Common in prod when upstream returns HTML/auth page despite 200
                body = (resp.text or "").strip()
                snippet = body[:160].replace("\n", " ")
                await update.message.reply_text(f"⚠️ Task fetch error (url={url}): invalid JSON response. Body: {snippet!r}")
                return
    except Exception as exc:
        await update.message.reply_text(f"⚠️ Task fetch error: {exc}")
        return

    await update.message.reply_text(_build_pending_tasks_message(person_label, tasks))

# Configure Logging
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
# httpx logs full request URLs at INFO, which includes the Telegram bot token
# (https://api.telegram.org/bot<TOKEN>/...). Keep these libraries quiet.
for _noisy in ("httpx", "httpcore", "telegram", "telegram.ext", "urllib3", "google", "grpc"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

# Configure Gemini
genai.configure(api_key=GEMINI_API_KEY)


def _normalize_gemini_model_name(raw_name: str) -> str:
    text = (raw_name or "").strip()
    if not text:
        return ""

    lowered = text.lower().strip()
    if lowered.startswith("models/"):
        lowered = lowered[len("models/"):]
    lowered = lowered.replace("_", "-").replace(" ", "-")
    lowered = re.sub(r"-+", "-", lowered).strip("-")

    aliases = {
        "gemini-2-5-flash": "gemini-2.5-flash",
        "gemini-2-5-flash-lite": "gemini-2.5-flash-lite",
        "gemini-2-5-pro": "gemini-2.5-pro",
        "gemini-1-5-flash": "gemini-1.5-flash",
        "gemini-1-5-pro": "gemini-1.5-pro",
        "gemini-2-0-flash": "gemini-2.0-flash",
        "gemini-2-0-flash-lite": "gemini-2.0-flash-lite",
        "2-5-flash": "gemini-2.5-flash",
        "2-5-flash-lite": "gemini-2.5-flash-lite",
        "2-5-pro": "gemini-2.5-pro",
        "2-0-flash": "gemini-2.0-flash",
        "2-0-flash-lite": "gemini-2.0-flash-lite",
    }
    if lowered in aliases:
        lowered = aliases[lowered]

    replacement = DEPRECATED_GEMINI_MODEL_REPLACEMENTS.get(lowered)
    if replacement:
        logging.warning(f"Replacing deprecated Gemini model '{lowered}' with '{replacement}'")
        return replacement

    if "2.5" in lowered and "flash" in lowered:
        if "lite" in lowered:
            return "gemini-2.5-flash-lite"
        return "gemini-2.5-flash"
    if "2.5" in lowered and "pro" in lowered:
        return "gemini-2.5-pro"
    if "2.0" in lowered and "flash" in lowered:
        if "lite" in lowered:
            return "gemini-2.5-flash-lite"
        return "gemini-2.5-flash"
    if "1.5" in lowered and "flash" in lowered:
        return "gemini-2.5-flash"
    if "1.5" in lowered and "pro" in lowered:
        return "gemini-2.5-pro"

    return lowered


def _build_gemini_models():
    candidates = [
        GEMINI_MODEL_RAW,
        os.getenv("GEMINI_MODEL_NAME", ""),
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
        "gemini-2.5-pro",
    ]
    unique = []
    for raw in candidates:
        normalized = _normalize_gemini_model_name(raw)
        if normalized and normalized not in unique:
            unique.append(normalized)

    models = []
    for name in unique:
        try:
            models.append((name, genai.GenerativeModel(name)))
        except Exception as exc:
            logging.warning(f"Gemini model init failed for '{name}': {exc}")

    if not models:
        # Last-resort hard fallback so bot still runs.
        fallback = "gemini-2.5-flash"
        models.append((fallback, genai.GenerativeModel(fallback)))
    return models


GEMINI_MODELS = _build_gemini_models()


def generate_with_gemini(contents):
    last_error = None
    for model_name, model_obj in GEMINI_MODELS:
        try:
            logging.info(f"Gemini generate_content with model={model_name}")
            return model_obj.generate_content(contents)
        except Exception as exc:
            last_error = exc
            logging.warning(f"Gemini call failed for model={model_name}: {exc}")
            continue
    raise last_error if last_error else RuntimeError("Gemini generation failed")

# --- DYNAMIC CONFIGURATION ---
def fetch_raw_officers():
    try:
        logging.info(f"Fetching officers from {EMPLOYEES_API_URL}")
        response = api_request("GET", EMPLOYEES_API_URL, timeout=8)
        if response.status_code == 200:
            payload = response.json()
            if isinstance(payload, list):
                return payload
            if isinstance(payload, dict):
                for key in ("items", "results", "data", "employees"):
                    value = payload.get(key)
                    if isinstance(value, list):
                        return value
                logging.warning(f"Employees API returned dict payload, not list: keys={list(payload.keys())}")
                return []
            logging.warning(f"Employees API returned unsupported payload type: {type(payload)}")
            return []
        logging.warning(f"Employees fetch failed with status={response.status_code}: {response.text}")
    except Exception as e:
        logging.error(f"Failed to fetch employees: {e}")
    return []

def get_officer_prompt_list(officers):
    mapping = []
    if not officers:
        return ["Me", "Others"]
    for e in officers:
        if not isinstance(e, dict):
            continue
        name = e.get('name', '').strip()
        disp = (e.get('display_username') or e.get('display_name') or "").strip()
        if name and disp:
             # FORMAT: Casual Name -> Official Display Name
             mapping.append(f"{name} -> {disp}")
        elif disp:
             mapping.append(disp)
    return mapping


def _officer_display_value(officer: dict) -> str:
    if not isinstance(officer, dict):
        return ""
    return (officer.get('display_username') or officer.get('display_name') or "").strip()


def normalize_to_display_name(officers, assigned_name):
    """
    Strictly maps any incoming name (casual or display) back to the official Display Name.
    Example: 'Ramlal Korram' -> 'Steno' (if mapped)
    """
    if not assigned_name:
        return "Steno" # Default
        
    target = assigned_name.lower().strip()
    
    # 1. Check if it's already a Display Name (Direct Match)
    for e in officers:
        if not isinstance(e, dict):
            continue
        disp = (e.get('display_username') or e.get('display_name') or "").strip()
        if disp.lower() == target:
            return disp
            
    # 2. Check if it's a Casual Name (Mapping Match)
    for e in officers:
        if not isinstance(e, dict):
            continue
        name = e.get('name', '').strip()
        if name.lower() == target:
            return e.get('display_username') or e.get('display_name') or name
            
    # 3. Fuzzy/Token Match (Handle "Dmf Aditya" vs "Aditya DMF")
    target_tokens = set(target.split())
    for e in officers:
        if not isinstance(e, dict):
            continue
        # Check Display Name Tokens
        disp = (e.get('display_username') or e.get('display_name') or "").strip()
        disp_tokens = set(disp.lower().split())
        if target_tokens == disp_tokens:
            return disp

        # Check Name Tokens
        name = e.get('name', '').strip()
        name_tokens = set(name.lower().split())
        if target_tokens == name_tokens:
            return e.get('display_username') or e.get('display_name') or name

    # 4. Partial Match (Relaxed - if user says "Aditya" and we have "Aditya DMF")
    # Only if target matches a significant part of the name
    if len(target) > 3:
        for e in officers:
             if not isinstance(e, dict):
                 continue
             disp = (e.get('display_username') or e.get('display_name') or "").strip()
             if target in disp.lower():
                 return disp
             
             name = e.get('name', '').strip()
             if target in name.lower():
                 return e.get('display_username') or e.get('display_name') or name

    return assigned_name # Fallback to original if no match found


def resolve_employee_assignment(officers, assigned_name):
    """
    Returns (assigned_agency_display, assigned_employee_id)
    """
    display_name = normalize_to_display_name(officers, assigned_name)
    target = (display_name or "").strip().lower()
    if not target:
        return "", None

    for e in officers:
        if not isinstance(e, dict):
            continue
        disp = _officer_display_value(e).lower()
        name = (e.get('name') or "").strip().lower()
        if target == disp or target == name:
            return _officer_display_value(e) or display_name, e.get('id')

    return display_name, None


def resolve_employee_assignment_from_free_text(officers: list, raw_text: str):
    """
    More forgiving resolver for edits like "DPO Tanuja" or "Assign to Tanuja".
    Returns (assigned_agency_display, assigned_employee_id)
    """
    text = _normalize_text_spaces(raw_text or "")
    if not text:
        return "", None

    # First try existing strict resolver.
    disp, emp_id = resolve_employee_assignment(officers, text)
    if emp_id:
        return disp, emp_id

    target_tokens = [t for t in re.split(r"[^a-z0-9]+", text.lower()) if t]
    if not target_tokens:
        return disp, emp_id

    best = None
    best_score = 0
    for off in officers or []:
        if not isinstance(off, dict) or not off.get("id"):
            continue
        blob = _designation_blob(off)
        score = 0
        for tok in target_tokens:
            if tok in blob:
                score += 1
        if score > best_score:
            best = off
            best_score = score

    if best and best_score >= 1:
        return (_officer_display_value(best) or text), best.get("id")

    return disp, emp_id


# NOTE: Devanagari connectors use whitespace delimiters instead of \b because
# combining marks (e.g. the vowel sign in "तथा") are not \w in Python's re.
_ASSIGNEE_SPLIT_RE = re.compile(
    r"\s*(?:\b(?:and|aur)\b|[&,])\s*|\s+(?:और|तथा|एवं)\s+",
    flags=re.IGNORECASE,
)


def split_assignees(raw_text: str) -> list[str]:
    """
    Split an assignee string like "Dharam and Anurag DPM and Nakul" on
    connectors ("and", "&", "aur", "और", "तथा", "एवं", commas) into N names.
    Returns a single-element list (the original text) when there is no
    connector, and [] for empty input. Callers must validate parts beyond the
    first against the employee list before adopting the split (see
    _expand_assignee_text) so designations containing "and"-like words don't
    get mangled.
    """
    text = _normalize_text_spaces(raw_text or "")
    if not text:
        return []
    parts = [p.strip() for p in _ASSIGNEE_SPLIT_RE.split(text) if p and p.strip()]
    return parts if parts else [text]


def _expand_assignee_text(raw_officers: list, raw_text: str) -> list[str]:
    """
    Guarded split: adopt a multi-way split only if EVERY part beyond the first
    resolves to a real employee id. Otherwise return the original text as one
    candidate, preserving the old two-assignee caution (e.g. "Dharam and
    Anurag DPM" stays whole if "Anurag DPM" is not a real employee).
    """
    text = _normalize_text_spaces(raw_text or "")
    if not text:
        return []
    parts = split_assignees(text)
    if len(parts) <= 1:
        return [text]
    for extra in parts[1:]:
        _, probe_id = resolve_employee_assignment_from_free_text(raw_officers, extra)
        if not probe_id:
            return [text]
    return parts


def _normalize_text_for_match(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


def _designation_blob(officer: dict) -> str:
    disp = _officer_display_value(officer) or ""
    name = (officer.get("name") or "").strip()
    return _normalize_text_for_match(f"{disp} {name}")


def infer_employee_by_topic(officers: list, task_text: str) -> tuple[str | None, int | None]:
    """
    Deterministic topic->designation routing to avoid defaulting to Steno.
    Returns (display_username, employee_id)
    """
    text = _normalize_text_for_match(task_text)
    if not text or not officers:
        return None, None

    # Rules: (topic keywords) -> (designation keywords to match in officer display/name)
    rules = [
        (["borewell", "handpump", "hand pump", "water", "pipeline", "piped", "jal", "tap", "drinking water", "p h e", "phe"], ["phe"]),
        (["solar", "panel", "creda", "inverter", "street light", "streetlight"], ["creda", "solar"]),
        (["electric", "electricity", "transformer", "pole", "meter", "power"], ["cseb", "electric", "power", "creda"]),
        (["road", "bridge", "culvert", "pothole", "pmgsy", "pwd"], ["pmgsy", "pwd", "road"]),
        (["school", "teacher", "attendance", "education", "deo", "adso"], ["deo", "education", "adso"]),
        (["anganwadi", "icds", "nutrition", "wcd", "women", "child"], ["wcd", "icds"]),
        (["health", "hospital", "phc", "chc", "doctor", "medicine"], ["health", "cmho", "bmo"]),
        (["ration", "pds", "food", "supply", "fair price"], ["food", "civil supplies", "pds"]),
        (["police", "fir", "law and order"], ["police"]),
    ]

    def score_officer(off: dict, want: list[str]) -> int:
        blob = _designation_blob(off)
        score = 0
        for kw in want:
            if kw in blob:
                score += 2
        return score

    for topics, want_designation in rules:
        if any(t in text for t in topics):
            best = None
            best_score = 0
            for off in officers:
                if not isinstance(off, dict) or not off.get("id"):
                    continue
                s = score_officer(off, want_designation)
                if s > best_score:
                    best = off
                    best_score = s
            if best and best_score > 0:
                disp = _officer_display_value(best)
                return (disp or None), best.get("id")

    return None, None


def normalize_priority(value: str) -> str:
    text = (value or "").strip().lower()
    if text in {"critical", "p0"}:
        return "Critical"
    if text in {"high", "urgent", "p1"}:
        return "High"
    if text in {"low", "p3"}:
        return "Low"
    return "Normal"


def _extract_field_visit_note(text: str) -> str:
    raw = (text or "").strip()
    if not raw:
        return ""
    if re.match(r"^(fv)\b[:\-\s]*", raw, flags=re.IGNORECASE):
        return re.sub(r"^(fv)\b[:\-\s]*", "", raw, flags=re.IGNORECASE).strip()
    if re.match(r"^(field[\s_-]*visit)\b[:\-\s]*", raw, flags=re.IGNORECASE):
        return re.sub(r"^(field[\s_-]*visit)\b[:\-\s]*", "", raw, flags=re.IGNORECASE).strip()
    return ""


def append_to_field_visit_notepad(note_line: str) -> tuple[bool, str]:
    line = (note_line or "").strip()
    if not line:
        return False, "No field visit note text found."

    try:
        current_resp = api_request("GET", FIELD_VISIT_NOTES_API_URL, timeout=12)
        current_note = ""
        current_home_base = "Collectorate, Dantewada"
        if current_resp.status_code == 200:
            payload = current_resp.json() or {}
            current_note = (payload.get("note_text") or "").strip()
            current_home_base = (payload.get("home_base") or current_home_base).strip() or current_home_base

        existing_lines = [ln.strip() for ln in current_note.splitlines() if ln.strip()]
        if not any(ln.lower() == line.lower() for ln in existing_lines):
            existing_lines.append(line)
        updated_note = "\n".join(existing_lines)

        save_resp = api_request(
            "PUT",
            FIELD_VISIT_NOTES_API_URL,
            json={"note_text": updated_note, "home_base": current_home_base},
            timeout=12,
        )
        if save_resp.status_code in (200, 201):
            return True, "Saved to Field Visit Planning Notepad."
        return False, f"Notepad save failed ({save_resp.status_code}): {save_resp.text}"
    except Exception as exc:
        logging.error(f"Field visit notepad save error: {exc}")
        return False, str(exc)


def _extract_task_identifiers_from_message(message_text: str) -> tuple[str | None, str | None]:
    text = (message_text or "").replace("*", "")
    legacy_ref = None
    task_number = None
    db_id = None

    ref_match = re.search(r"(?:Ref|Task Ref)\s*:?\s*#?(\d+)", text, flags=re.IGNORECASE)
    if ref_match:
        legacy_ref = ref_match.group(1).strip()

    db_match = re.search(r"(?:DB\s*ID|DBID|Database\s*ID)\s*:?\s*#?(\d+)", text, flags=re.IGNORECASE)
    if db_match:
        db_id = db_match.group(1).strip()

    id_match = re.search(r"Task ID\s*:?\s*([A-Za-z0-9._-]+)", text, flags=re.IGNORECASE)
    if id_match:
        task_number = id_match.group(1).strip()

    # Fallback: match common dashboard task_number patterns like ABC-001
    if not task_number:
        tn_match = re.search(r"\b([A-Z]{2,8}-\d{2,6})\b", text)
        if tn_match:
            task_number = tn_match.group(1).strip()

    # Prefer DB id when present.
    if db_id and str(db_id).isdigit():
        return db_id, task_number
    return legacy_ref, task_number


def _resolve_task_db_id(legacy_ref: str | None, task_number: str | None) -> tuple[int | None, str | None]:
    if legacy_ref and str(legacy_ref).isdigit():
        return int(legacy_ref), task_number

    lookup = (task_number or "").strip()
    if not lookup:
        return None, task_number

    try:
        resp = api_request("GET", API_URL, params={"search": lookup}, timeout=12)
        if resp.status_code != 200:
            logging.error(f"Task lookup failed ({resp.status_code}): {resp.text}")
            return None, task_number

        try:
            payload = resp.json()
        except Exception as exc:
            logging.error(f"Task lookup JSON parse failed ({resp.status_code}): {exc} body={resp.text[:200]!r}")
            return None, task_number
        tasks = payload if isinstance(payload, list) else []
        if not tasks:
            return None, task_number

        exact = [
            t for t in tasks
            if str(t.get("task_number") or "").strip().lower() == lookup.lower()
        ]
        chosen = exact[0] if exact else (tasks[0] if len(tasks) == 1 else None)
        if not chosen or not chosen.get("id"):
            return None, task_number

        return int(chosen["id"]), (chosen.get("task_number") or task_number)
    except Exception as exc:
        logging.error(f"Task lookup exception for Task ID '{lookup}': {exc}")
        return None, task_number


def _normalize_text_spaces(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip()).strip()


def _parse_date_text_to_iso(value: str) -> str | None:
    text = _normalize_text_spaces(value).rstrip(".,;:")
    if not text:
        return None

    # Common explicit formats first.
    formats = [
        "%Y-%m-%d",
        "%d-%m-%Y",
        "%d/%m/%Y",
        "%d.%m.%Y",
        "%d %b %Y",
        "%d %B %Y",
    ]
    for fmt in formats:
        try:
            return datetime.datetime.strptime(text, fmt).date().strftime("%Y-%m-%d")
        except Exception:
            pass

    # dd/mm or dd-mm without year -> current year.
    m = re.match(r"^(\d{1,2})[/-](\d{1,2})$", text)
    if m:
        day = int(m.group(1))
        month = int(m.group(2))
        try:
            d = datetime.date(datetime.date.today().year, month, day)
            return d.strftime("%Y-%m-%d")
        except Exception:
            return None

    # Numeric with optional year.
    m2 = re.match(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})$", text)
    if m2:
        day = int(m2.group(1))
        month = int(m2.group(2))
        year = int(m2.group(3))
        if year < 100:
            year += 2000
        try:
            d = datetime.date(year, month, day)
            return d.strftime("%Y-%m-%d")
        except Exception:
            return None

    return None


_MONTH_NAME_TO_NUM = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}

_WEEKDAY_NAME_TO_NUM = {
    "monday": 0, "mon": 0, "tuesday": 1, "tue": 1, "tues": 1,
    "wednesday": 2, "wed": 2, "thursday": 3, "thu": 3, "thurs": 3,
    "friday": 4, "fri": 4, "saturday": 5, "sat": 5, "sunday": 6, "sun": 6,
}


def _resolve_event_date_text(value: str, today: "datetime.date | None" = None) -> str | None:
    """Resolve a date expression (already-ISO, or free text like '28th of July',
    'July 28', '28 July 2026') into an ISO YYYY-MM-DD string. Assumes the
    current year when no year is given, rolling over to next year only if
    that would place the date clearly in the past (keeps near-term meeting
    scheduling predictable)."""
    text = _normalize_text_spaces(value or "")
    if not text:
        return None

    today = today or datetime.date.today()

    lowered_text = text.lower().rstrip(".,;:")
    relative_day_map = {
        "today": 0,
        "tonight": 0,
        "tomorrow": 1,
        "tmrw": 1,
        "tmr": 1,
        "day after tomorrow": 2,
    }
    if lowered_text in relative_day_map:
        return (today + datetime.timedelta(days=relative_day_map[lowered_text])).strftime("%Y-%m-%d")

    weekday_pattern = "|".join(sorted(_WEEKDAY_NAME_TO_NUM.keys(), key=len, reverse=True))
    weekday_match = re.match(r"^(next\s+|this\s+|coming\s+)?(" + weekday_pattern + r")$", lowered_text)
    if weekday_match:
        modifier = (weekday_match.group(1) or "").strip()
        target_weekday = _WEEKDAY_NAME_TO_NUM[weekday_match.group(2)]
        days_ahead = (target_weekday - today.weekday()) % 7
        if modifier == "next" and days_ahead == 0:
            days_ahead = 7
        return (today + datetime.timedelta(days=days_ahead)).strftime("%Y-%m-%d")

    iso_match = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", text)
    if iso_match:
        try:
            y, m, d = int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3))
            return datetime.date(y, m, d).strftime("%Y-%m-%d")
        except Exception:
            pass

    generic = _parse_date_text_to_iso(text)
    if generic:
        return generic

    # "28th of July", "28 July", "July 28th", optionally with an explicit year.
    cleaned = re.sub(r"\b(\d+)(st|nd|rd|th)\b", r"\1", text, flags=re.IGNORECASE)
    cleaned = cleaned.replace(" of ", " ")

    m = re.match(r"^(\d{1,2})\s+([A-Za-z]+)(?:\s+(\d{4}))?$", cleaned, flags=re.IGNORECASE)
    if m:
        day, month_name, year = m.group(1), m.group(2), m.group(3)
    else:
        m = re.match(r"^([A-Za-z]+)\s+(\d{1,2})(?:\s+(\d{4}))?$", cleaned, flags=re.IGNORECASE)
        if not m:
            return None
        month_name, day, year = m.group(1), m.group(2), m.group(3)

    month_num = _MONTH_NAME_TO_NUM.get(month_name.lower())
    if not month_num:
        return None
    try:
        day_num = int(day)
        year_num = int(year) if year else today.year
        candidate = datetime.date(year_num, month_num, day_num)
        if not year and (today - candidate).days > 210:
            # Assuming the current year would put this far in the past —
            # the user almost certainly means next year.
            candidate = datetime.date(year_num + 1, month_num, day_num)
        return candidate.strftime("%Y-%m-%d")
    except Exception:
        return None


def _parse_time_to_24h(value: str) -> str | None:
    """Normalize a time expression ('5 PM', '5:00 PM', '17:00', '5pm') into
    24-hour 'HH:MM'. Returns None if it can't be parsed."""
    text = _normalize_text_spaces(value or "").upper().replace(".", "")
    if not text:
        return None

    m24 = re.match(r"^(\d{1,2}):(\d{2})$", text)
    if m24:
        h, mnt = int(m24.group(1)), int(m24.group(2))
        if 0 <= h <= 23 and 0 <= mnt <= 59:
            return f"{h:02d}:{mnt:02d}"

    m = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*(AM|PM)$", text)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2)) if m.group(2) else 0
    meridiem = m.group(3)
    if hour == 12:
        hour = 0
    if meridiem == "PM":
        hour += 12
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return f"{hour:02d}:{minute:02d}"


_VAGUE_TIME_PERIOD_TO_HOUR = {
    "morning": 10,
    "afternoon": 14,
    "evening": 17,
    "night": 19,
    "tonight": 19,
    "noon": 12,
    "midday": 12,
    "midnight": 0,
}


def _approx_hour_from_time_text(value: str) -> int | None:
    """Best-effort extraction of an approximate hour (0-23) from a time
    expression, used only for scoring/tie-breaking when matching events —
    handles exact times ('5 PM', '17:00') as well as vague periods of day
    ('morning', 'afternoon', 'around 5 PM')."""
    text = _normalize_text_spaces(value or "").lower()
    if not text:
        return None

    exact = _parse_time_to_24h(text)
    if exact:
        try:
            return int(exact.split(":")[0])
        except Exception:
            pass

    m = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", text, flags=re.IGNORECASE)
    if m:
        parsed = _parse_time_to_24h(m.group(0))
        if parsed:
            try:
                return int(parsed.split(":")[0])
            except Exception:
                pass

    for period, hour in _VAGUE_TIME_PERIOD_TO_HOUR.items():
        if period in text:
            return hour

    return None


def _duration_minutes_between(start_hhmm: str, end_hhmm: str | None, default_minutes: int = 60) -> int:
    """Minutes between two HH:MM 24-hour times. Falls back to default_minutes
    when end is missing, unparseable, or would produce a non-positive /
    overnight span (per spec: treat overnight as invalid -> default)."""
    if not end_hhmm or not start_hhmm:
        return default_minutes
    try:
        sh, sm = [int(x) for x in start_hhmm.split(":")]
        eh, em = [int(x) for x in end_hhmm.split(":")]
        delta = (eh * 60 + em) - (sh * 60 + sm)
        if delta <= 0:
            return default_minutes
        return delta
    except Exception:
        return default_minutes


def _deterministic_reply_intent(user_text: str) -> dict | None:
    text = _normalize_text_spaces(user_text)
    lowered = text.lower()
    if not text:
        return None

    if re.search(r"\b(delete|remove|cancel)\b", lowered) and not re.search(r"\bdon't\b|\bdo not\b", lowered):
        return {"action": "DELETE"}

    fields: dict = {}

    # Assignment updates
    assign_patterns = [
        r"change\s+assigned\s+to\s+(.+)$",
        r"assign(?:ed)?\s+(?:it|this|task)?\s*to\s+(.+)$",
        r"allocate\s+(?:it|this|task)?\s*to\s+(.+)$",
    ]
    for pat in assign_patterns:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            candidate = _normalize_text_spaces(m.group(1)).rstrip(".,;:")
            if candidate:
                fields["assigned_agency"] = candidate
            break

    # Deadline updates
    extend_match = re.search(r"extend\s+(?:deadline\s+)?by\s+(\d+)\s+day", lowered, flags=re.IGNORECASE)
    if extend_match:
        delta_days = int(extend_match.group(1))
        fields["deadline_date"] = (datetime.date.today() + datetime.timedelta(days=delta_days)).strftime("%Y-%m-%d")
    else:
        deadline_patterns = [
            r"(?:deadline|due(?:\s+date)?)\s*(?:to|as)?\s*[:\-]?\s*(.+)$",
            r"\bby\s+(\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?)$",
        ]
        for pat in deadline_patterns:
            m = re.search(pat, text, flags=re.IGNORECASE)
            if m:
                parsed = _parse_date_text_to_iso(m.group(1))
                if parsed:
                    fields["deadline_date"] = parsed
                    break

    # Task name / description updates
    name_patterns = [
        r"chang(?:e|ed)\s+(?:the\s+)?task\s+name\s+to\s+(.+)$",
        r"rename\s+(?:the\s+)?task\s+to\s+(.+)$",
        r"rename\s+to\s+(.+)$",
        r"chang(?:e|ed)\s+name\s+to\s+(.+)$",
        r"set\s+task\s+name\s+as\s+(.+)$",
    ]
    for pat in name_patterns:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            new_name = _normalize_text_spaces(m.group(1)).rstrip(".,;:")
            if new_name:
                fields["description"] = new_name
            break

    # Generic fallback phrase if clearly intended as task rename.
    if not fields.get("description") and not fields.get("assigned_agency") and not fields.get("deadline_date"):
        m = re.search(r"^chang(?:e|ed)\s+to\s+(.+)$", text, flags=re.IGNORECASE)
        if m:
            new_name = _normalize_text_spaces(m.group(1)).rstrip(".,;:")
            if new_name:
                fields["description"] = new_name

    if fields:
        return {"action": "UPDATE", "fields": fields}
    return None

# --- CORE LOGIC ---

def _resize_image_to_png(src_path: str, max_size: int = 1400) -> str | None:
    try:
        img = Image.open(src_path)
        img = img.convert("RGB")
        img.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
        out_path = f"{src_path}.png"
        img.save(out_path, format="PNG", optimize=True)
        return out_path
    except Exception as exc:
        logging.warning(f"Image resize failed: {exc}")
        return None


def _upload_task_image(task_id: int, image_path: str) -> str | None:
    try:
        url = _tasks_image_upload_url(task_id)
        with open(image_path, "rb") as f:
            res = api_request("POST", url, files={"image": f}, timeout=20)
        if res.status_code == 200:
            payload = res.json() or {}
            return payload.get("image_url") or None
        logging.warning(f"Task image upload failed ({res.status_code}): {res.text}")
        return None
    except Exception as exc:
        logging.warning(f"Task image upload exception: {exc}")
        return None


async def process_task_creation(update: Update, task_data: dict, officers_list: list, suppress_error: bool = False, local_image_path: str | None = None):
    """Helper to push task to API and handle notification flow."""
    try:
        # Display hint only — not part of the API schema, so pop before POSTing.
        secondary_display_hint = task_data.pop('secondary_assigned_agency', None)
        response = api_request("POST", API_URL, json=task_data, timeout=12)

        if response.status_code == 200 or response.status_code == 201:
            created_task = response.json()
            task_id = created_task.get("id")

            # Preferred: server-provided ordered "assignees" list (N-assignee API).
            assignee_names = []
            for a in created_task.get('assignees') or []:
                if isinstance(a, dict):
                    n = a.get('display_username') or a.get('name')
                    if n:
                        assignee_names.append(n)
            if not assignee_names:
                # Fallback for older responses without "assignees".
                assigned_to = created_task.get('assigned_employee_name') or created_task.get('assigned_agency')
                if assigned_to:
                    assignee_names.append(assigned_to)
                secondary_assigned = (
                    created_task.get('secondary_assigned_employee_display_username')
                    or created_task.get('secondary_assigned_employee_name')
                    or (secondary_display_hint if task_data.get('secondary_assigned_employee_id') else None)
                )
                if secondary_assigned:
                    assignee_names.append(secondary_assigned)

            if len(assignee_names) > 1:
                assigned_block = "👤 **Assigned:**\n" + "\n".join(
                    f"{i}. {name}" for i, name in enumerate(assignee_names, 1)
                )
            else:
                assigned_block = f"👤 **Assigned:** {assignee_names[0] if assignee_names else 'Unassigned'}"
            task_name = (created_task.get('description') or task_data.get('description') or '').strip() or 'No description'

            reply = (
                f"✅ **Task Created!**\n\n"
                f"🆔 **Task ID:** {created_task.get('task_number')}\n"
                f"🗄️ **DB ID:** {created_task.get('id')}\n"
                f"📝 **Task Name:** {task_name}\n"
                f"{assigned_block}\n"
                f"📅 **Deadline:** {created_task.get('deadline_date') or 'No Deadline'}"
            )

            if local_image_path and task_id:
                resized = _resize_image_to_png(local_image_path, max_size=1400)
                if resized:
                    uploaded_url = _upload_task_image(int(task_id), resized)
                    try:
                        os.remove(resized)
                    except Exception:
                        pass
                    if uploaded_url:
                        reply += "\n🖼️ **Image:** Saved to dashboard"

            await update.message.reply_text(reply, parse_mode='Markdown')
            
            # --- NOTIFICATION LOGIC ---
            # (Skipped real notification for concise bot logic, simulated via callback below)
            return True
        else:
            if not suppress_error:
                await update.message.reply_text(f"⚠️ Failed to create task via API.\nStatus: {response.status_code}\nError: {response.text}")
            return False

    except Exception as e:
         logging.error(f"API Push Error: {e}")
         if not suppress_error:
             await update.message.reply_text(f"❌ Error saving task: {str(e)}")
         return False


async def handle_core_logic(update: Update, prompt_input: str, is_voice: bool = False, file_path: str = None, attachment_data: str = None, local_image_path: str = None):
    """Unified logic for voice and text processing."""
    today_str = datetime.date.today().strftime("%Y-%m-%d")
    year_str = datetime.date.today().year
    raw_officers = fetch_raw_officers()
    valid_officers_prompt = get_officer_prompt_list(raw_officers)

    inline_fv_note = _extract_field_visit_note(prompt_input or "")
    if inline_fv_note:
        ok, msg = append_to_field_visit_notepad(inline_fv_note)
        if ok:
            await update.message.reply_text(
                f"✅ Field Visit note added.\n\nSaved line:\n- {inline_fv_note}"
            )
        else:
            await update.message.reply_text(f"⚠️ Failed to save Field Visit note: {msg}")
        return
    
    # 1. Intent Detection & Translation Prompt
    intent_prompt = "You are a smart Task Assistant. Today is " + today_str + " (Year " + str(year_str) + ").\n\n"
    intent_prompt += "VALID OFFICERS LIST:\n" + json.dumps(valid_officers_prompt) + "\n\n"
    intent_prompt += """INSTRUCTIONS:
    1. Detect INTENT:
       - IF input starts with 'Search' or 'Query' (case-insensitive) -> Intent is "QUERY".
       - OTHERWISE -> Intent is "CREATE".
       - STRICT RULE: Do not guess Query intent. If the keyword is missing, assume it is a Task Creation.
    2. TRANSLATION & CLARITY: 
       - If input is Hindi, translate to professional English BUT PRESERVE specific names, places, and technical terms (Hinglish) if they are Proper Nouns. 
       - Do not distort names (e.g., 'Darshan' -> 'Legis'). Keep them exact.
       - If input is English, clear it up to be a concise task description.
    3. FOR "CREATE": Extract details into a JSON list.
       - "description": The ACTUAL task content. 
         * CRITICAL: Must be a full sentence. 
         * NEVER return generic labels like "Task 1". 
       - CONSOLIDATION RULE: When a single letter/document/image raises multiple distinct asks that concern the SAME location, school, Gram Panchayat, beneficiary, or subject AND would go to the SAME assigned officer/department, combine them into ONE task with a single combined description joined naturally (e.g. "Request for levelling of the ground + library + toilet in Government Primary and Secondary School Dodki, including associated labor work."). Only create SEPARATE tasks when the asks concern a different location/subject, clearly belong to a different department/officer, or are otherwise unrelated issues. Use judgement — don't over-split a letter that is really one composite request.
       - "assigned_agencies": a JSON list of "Official Display Name" values from the list (part AFTER '->'), in the ORDER the people are mentioned.
         * If the user mentions MULTIPLE people for the same task (names joined by connectors like "and", "&", "aur", "और", "तथा", "एवं", or commas), put EACH person's Official Display Name as a SEPARATE list item, preserving the order mentioned. There is no limit on how many.
         * If only ONE person is mentioned, return a list with that single Official Display Name.
         * Use ["Steno"] if unclear or no match found.
         * NEVER join multiple names into one string.
         * ASSIGNMENT OVERRIDE: If the user's own caption/note/voice instruction (as opposed to the document/photo content itself) explicitly names who to assign this to (e.g. "assign to Tanuja", "give this to DEO", "isko Ramesh ko de do"), ALWAYS use that name instead of whatever the document's content or letterhead would otherwise suggest. Only infer the assignee from the document's own subject-matter when the user's caption/note does not specify anyone.
       - "deadline_date": YYYY-MM-DD.
       - "priority": "High" ONLY if user says "Urgent" or "High Priority". Otherwise "Normal".
    4. FOR "QUERY": Extract search parameters into a JSON object.
       - "search_query": The user's question translated into English.

    Return ONLY JSON:
    {
      "intent": "CREATE" | "QUERY",
      "data": [...] or {"search_query": "..."}
    }
    """
    
    try:
        if is_voice and file_path:
             logging.info(f"Uploading {file_path} to Gemini...")
             
             # Determine MIME type for Gemini
             mime_type = "audio/ogg"
             if file_path.lower().endswith(('.jpg', '.jpeg', '.png', '.webp')):
                 if file_path.lower().endswith(".png"):
                     mime_type = "image/png"
                 elif file_path.lower().endswith(".webp"):
                     mime_type = "image/webp"
                 else:
                     mime_type = "image/jpeg"
             elif file_path.lower().endswith('.pdf'):
                 mime_type = "application/pdf"
                 
             myfile = genai.upload_file(file_path, mime_type=mime_type)
             caption_text = (prompt_input or "").strip()
             prompt_for_file = intent_prompt
             if caption_text and mime_type != "audio/ogg":
                 # For photo/document uploads, the caption is a separate note from
                 # the user (not part of the letter itself) — most often it carries
                 # an explicit assignment instruction or extra context. Surface it
                 # clearly so the ASSIGNMENT OVERRIDE rule above can actually apply;
                 # previously this caption was silently dropped and never reached
                 # the model at all.
                 prompt_for_file += (
                     "\n\nUSER'S OWN CAPTION SENT ALONGSIDE THIS FILE (this is NOT part of the "
                     "document/photo itself — it is the user's separate instruction, e.g. who to "
                     "assign this to, or extra context). Apply the ASSIGNMENT OVERRIDE rule above "
                     "if it names an assignee:\n\"" + caption_text + "\""
                 )
             result = generate_with_gemini([myfile, prompt_for_file])
        else:
             result = generate_with_gemini("Analyze this command: \"" + prompt_input + "\"\n\n" + intent_prompt)
             
        response_text = result.text.strip()
        if response_text.startswith("```json"): response_text = response_text[7:-3].strip()
        elif response_text.startswith("```"): response_text = response_text[3:-3].strip()
        
        classification = json.loads(response_text)
        intent = classification.get("intent")
        data = classification.get("data")
        
        logging.info(f"Detected Intent: {intent}")

        if intent == "CREATE":
            task_list = data if isinstance(data, list) else [data]
            if not task_list:
                await update.message.reply_text("⚠️ I couldn't understand any tasks from that.")
                return

            await update.message.reply_text(f"🔍 Found {len(task_list)} task(s). Processing...")
            for i, task_data in enumerate(task_list):
                task_desc = task_data.get('description', f'Task {i+1}')
                extracted_note = _extract_field_visit_note(task_desc)
                if extracted_note:
                    ok, msg = append_to_field_visit_notepad(extracted_note)
                    if ok:
                        await update.message.reply_text(
                            f"✅ Field Visit note added from task line:\n- {extracted_note}"
                        )
                    else:
                        await update.message.reply_text(f"⚠️ Failed to save Field Visit note: {msg}")
                    continue
                
                # Attachment Injection (URL)
                if attachment_data:
                    task_data['attachment_data'] = attachment_data

                # Use Description AS the Task ID (Column 2)
                success = False
                original_desc = task_desc
                
                # Pre-processing fields — collect assignee candidates (N assignees supported).
                raw_candidates = []
                agencies_field = task_data.pop('assigned_agencies', None)
                if isinstance(agencies_field, str):
                    agencies_field = [agencies_field]
                if isinstance(agencies_field, list):
                    raw_candidates.extend(str(a).strip() for a in agencies_field if a and str(a).strip())
                # Backward safety: merge legacy fields if the model still returns them.
                for legacy in (task_data.get('assigned_agency'), task_data.pop('secondary_assigned_agency', None)):
                    if legacy and str(legacy).strip():
                        val = str(legacy).strip()
                        if val.lower() not in {c.lower() for c in raw_candidates}:
                            raw_candidates.append(val)

                # Deterministic fallback: names may still arrive joined in one string
                # (e.g. "Dharam and Anurag DPM and Nakul"). Split on connectors and
                # adopt the split only if every extra part resolves to a real employee.
                candidates = []
                for cand in raw_candidates:
                    candidates.extend(_expand_assignee_text(raw_officers, cand))

                primary_raw = candidates[0] if candidates else None
                assigned_agency, assigned_employee_id = resolve_employee_assignment(raw_officers, primary_raw)
                if not assigned_employee_id:
                    inferred_disp, inferred_id = infer_employee_by_topic(raw_officers, task_desc or "")
                    if inferred_id:
                        assigned_agency = inferred_disp or assigned_agency
                        assigned_employee_id = inferred_id
                task_data['assigned_agency'] = assigned_agency or primary_raw
                task_data['assigned_employee_id'] = assigned_employee_id

                # Additional assignees (unlimited, ordered, deduped)
                assignee_ids = [assigned_employee_id] if assigned_employee_id else []
                extra_display_hints = []
                for extra in candidates[1:]:
                    extra_display, extra_id = resolve_employee_assignment_from_free_text(raw_officers, extra)
                    if extra_id and extra_id not in assignee_ids:
                        assignee_ids.append(extra_id)
                        extra_display_hints.append(extra_display or extra)
                if len(assignee_ids) >= 2:
                    # Legacy compat; the server also derives these from assigned_employee_ids.
                    task_data['secondary_assigned_employee_id'] = assignee_ids[1]
                    # Display hint only; popped before POST in process_task_creation.
                    task_data['secondary_assigned_agency'] = extra_display_hints[0]
                if assignee_ids:
                    task_data['assigned_employee_ids'] = assignee_ids
                task_data['priority'] = normalize_priority(task_data.get('priority'))
                task_data['source'] = "VoiceBot"
                task_data['allocated_date'] = today_str
                
                # Deadline Logic
                d1 = datetime.datetime.strptime(today_str, "%Y-%m-%d").date()
                if task_data.get('deadline_date'):
                    try:
                        d2 = datetime.datetime.strptime(task_data['deadline_date'], "%Y-%m-%d").date()
                        task_data['time_given'] = str((d2 - d1).days)
                    except: task_data['time_given'] = "7"
                else:
                    task_data['time_given'] = "7"
                    task_data['deadline_date'] = (d1 + datetime.timedelta(days=7)).strftime("%Y-%m-%d")

                # Retry loop (network/API retry, not duplicate name retry)
                for attempt in range(1, 6): # Try up to 5 times
                    task_data.pop('task_number', None)  # Let dashboard auto-generate Task #
                    task_data['description'] = original_desc  # Dictated text should appear in Task/Description
                    
                    show_error = (attempt == 5)
                    if await process_task_creation(update, task_data, raw_officers, suppress_error=not show_error, local_image_path=local_image_path):
                        success = True
                        break
                    # If failed, loop continues
                
                if not success:
                    logging.warning(f"Failed to create task after retries: {original_desc}")
                
                await asyncio.sleep(0.5)

        elif intent == "QUERY":
            await update.message.reply_text("🔎 Searching database...")
            # Fetch all tasks for context
            resp = api_request("GET", API_URL, timeout=12)
            if resp.status_code == 200:
                all_tasks = resp.json()
                context_tasks = all_tasks[-100:] 
                context_json = json.dumps([{ 'task': t['task_number'], 'assigned': t['assigned_agency'], 'status': t['status'], 'deadline': t['deadline_date'] } for t in context_tasks])
                
                query_prompt = "User Question: \"" + str(data.get('search_query', prompt_input)) + "\"\n\n"
                query_prompt += "REAL-TIME TASK DATA (CONTEXT):\n" + context_json + "\n\n"
                query_prompt += """INSTRUCTION:
                Answer the user's question based ONLY on the provided context. 
                Be concise and helpful. Use plain text only. Do not use Markdown or HTML formatting.
                """
                answer = generate_with_gemini(query_prompt)
                answer_text = (getattr(answer, "text", None) or "").strip()
                if not answer_text:
                    answer_text = "No matching tasks found."
                await update.message.reply_text(answer_text)
            else:
                await update.message.reply_text("❌ Failed to fetch task data for search.")

    except Exception as e:
        logging.error(f"Logic Error: {e}")
        await update.message.reply_text(f"❌ Error: {str(e)}")

# --- HANDLERS ---

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🎙️ **Voice-to-Action Bot Active**")

async def voice_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.message.from_user.id
    await update.message.reply_text("🎧 Listening and processing...")
    file_path = f"temp_voice_{user_id}_{int(datetime.datetime.now().timestamp())}.ogg"
    try:
        voice_file = await update.message.voice.get_file()
        await voice_file.download_to_drive(file_path)
        await handle_core_logic(update, "", is_voice=True, file_path=file_path)
    except Exception as e:
        await update.message.reply_text(f"❌ Voice Error: {e}")
    finally:
        if file_path and os.path.exists(file_path): os.remove(file_path)

async def document_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.message.from_user.id
    await update.message.reply_text("📄 Analyzing document...")
    
    try:
        file_obj = None
        file_ext = ""
        mime_type = "application/pdf"
        
        if update.message.photo:
            file_obj = await update.message.photo[-1].get_file()
            file_ext = ".jpg"
            mime_type = "image/jpeg"
        elif update.message.document:
            file_obj = await update.message.document.get_file()
            name = (update.message.document.file_name or "").strip()
            doc_mime = (update.message.document.mime_type or "").strip().lower()
            lower_name = name.lower()
            if lower_name.endswith('.pdf') or doc_mime == "application/pdf":
                file_ext = ".pdf"
                mime_type = "application/pdf"
            elif doc_mime.startswith("image/"):
                # Preserve real image type where possible.
                if lower_name.endswith(".png") or doc_mime == "image/png":
                    file_ext = ".png"
                    mime_type = "image/png"
                elif lower_name.endswith(".webp") or doc_mime == "image/webp":
                    file_ext = ".webp"
                    mime_type = "image/webp"
                elif lower_name.endswith(".jpeg") or doc_mime == "image/jpeg":
                    file_ext = ".jpeg"
                    mime_type = "image/jpeg"
                else:
                    file_ext = ".jpg"
                    mime_type = "image/jpeg"
            else:
                # Default to jpg for unknown docs that are still images on Telegram.
                file_ext = ".jpg"
                mime_type = "image/jpeg"

        if not file_obj:
            await update.message.reply_text("❌ Unsupported file type.")
            return

        file_path = f"temp_doc_{user_id}_{int(datetime.datetime.now().timestamp())}{file_ext}"
        await file_obj.download_to_drive(file_path)
        
        attachment_data = None
        local_image_path = None
        if mime_type.startswith("image/"):
            local_image_path = file_path
        else:
            # Optional: keep Drive upload for PDFs as a fallback reference.
            await update.message.reply_text("☁️ Uploading to Drive...")
            original_name = f"Task_Doc_{user_id}_{int(datetime.datetime.now().timestamp())}{file_ext}"
            drive_link = upload_to_drive(file_path, original_name, mime_type)
            if drive_link:
                attachment_data = drive_link
                await update.message.reply_text(f"✅ Uploaded: [Link]({drive_link})", parse_mode='Markdown')
            else:
                await update.message.reply_text("⚠️ Drive Upload Failed. Task will be created without attachment.")

        caption = update.message.caption or ""
        await handle_core_logic(update, caption, is_voice=True, file_path=file_path, attachment_data=attachment_data, local_image_path=local_image_path)
        
    except Exception as e:
        await update.message.reply_text(f"❌ File Error: {e}")
    finally:
        if 'file_path' in locals() and os.path.exists(file_path): os.remove(file_path)

_NEW_EVENT_TRIGGER_RE = re.compile(r"^new\s+event\b\s*[-:.,]*\s*", flags=re.IGNORECASE)


def _format_event_confirmation_line(idx: int, ev: dict, total: int) -> str:
    date_disp = ev.get("date", "") or ""
    try:
        d = datetime.datetime.strptime(date_disp, "%Y-%m-%d").date()
        date_disp = d.strftime("%d %b")
    except Exception:
        pass

    start = ev.get("time_slot", "") or ""
    end_disp = "?"
    try:
        sh, sm = [int(x) for x in start.split(":")]
        total_min = sh * 60 + sm + int(ev.get("duration_minutes") or 60)
        eh, em = divmod(total_min % (24 * 60), 60)
        end_disp = f"{eh:02d}:{em:02d}"
    except Exception:
        pass

    title = ev.get("title") or "Meeting"
    prefix = f"{idx}. " if total > 1 else ""
    return f"{prefix}{title} — {date_disp}, {start}–{end_disp}"


async def handle_new_event_command(update: Update, text_after_trigger: str) -> None:
    """Parses one or more meetings out of free text (via Gemini) and creates
    them as Confirmed events on the dashboard Planner (/planner/). Apple
    Calendar sync is already handled downstream via the dashboard's ICS feed
    — this function's only job is to POST correctly-shaped events."""
    raw = _normalize_text_spaces(text_after_trigger or "")
    if not raw:
        await update.message.reply_text(
            "Type: New event - <describe one or more meetings>, e.g. "
            "\"New event - schedule a meeting from 5 PM to 6:30 PM on 28th of July, called Education Review meeting\""
        )
        return

    today = datetime.date.today()
    today_str = today.strftime("%Y-%m-%d")
    year_str = today.year

    prompt = (
        "You are a smart scheduling assistant. Today is " + today_str + " (Year " + str(year_str) + ").\n\n"
        "Extract every distinct meeting/event mentioned in the user's message below into a JSON list.\n"
        "For EACH event, return an object with:\n"
        "  \"title\": short event title/name. If no explicit name is given, invent a short reasonable one "
        "(e.g. \"Meeting with Education Department\").\n"
        "  \"date\": the event's date, resolved to \"YYYY-MM-DD\" using today's date/year above for any "
        "relative or partial date phrase (e.g. \"28th of July\" -> the correct ISO date this year, "
        "or next year only if that date has clearly already passed this year).\n"
        "  \"start_time\": the start time in 24-hour \"HH:MM\" format.\n"
        "  \"end_time\": the end time in 24-hour \"HH:MM\" format, or null if no end time was mentioned.\n"
        "  \"venue\": a venue/location string if one is clearly mentioned, else null.\n"
        "  \"attendees\": a short string describing who the meeting is with (e.g. \"Education Department\"), "
        "else null. Do not invent attendees if none are mentioned.\n\n"
        "User's message:\n\"" + raw + "\"\n\n"
        "Return ONLY a JSON list, e.g.:\n"
        "[{\"title\": \"...\", \"date\": \"YYYY-MM-DD\", \"start_time\": \"HH:MM\", \"end_time\": \"HH:MM\" or null, "
        "\"venue\": null, \"attendees\": \"...\"}]"
    )

    try:
        result = generate_with_gemini(prompt)
        response_text = (getattr(result, "text", None) or "").strip()
        if response_text.startswith("```json"):
            response_text = response_text[7:-3].strip()
        elif response_text.startswith("```"):
            response_text = response_text[3:-3].strip()
        parsed = json.loads(response_text)
    except Exception as exc:
        logging.error(f"New event parse error: {exc}")
        await update.message.reply_text(f"❌ Couldn't understand that event request: {exc}")
        return

    events_raw = parsed if isinstance(parsed, list) else [parsed]
    events_raw = [e for e in events_raw if isinstance(e, dict)]
    if not events_raw:
        await update.message.reply_text("⚠️ I couldn't find any events to schedule in that message.")
        return

    prepared = []
    for e in events_raw:
        date_iso = _resolve_event_date_text(e.get("date") or "", today=today) or today_str
        start_24 = _parse_time_to_24h(e.get("start_time") or "") or "10:00"
        end_24 = _parse_time_to_24h(e.get("end_time") or "") if e.get("end_time") else None
        duration = _duration_minutes_between(start_24, end_24, default_minutes=60)

        venue = (e.get("venue") or "").strip() or None
        attendees = (e.get("attendees") or "").strip() or None

        title = (e.get("title") or "").strip()
        if not title:
            hint = attendees or venue
            title = f"Meeting with {hint}" if hint else "Meeting"

        prepared.append({
            "title": title,
            "date": date_iso,
            "time_slot": start_24,
            "duration_minutes": duration,
            "event_type": "meeting",
            "status": "Confirmed",
            "venue": venue,
            "attendees": attendees,
        })

    planner_url = f"{API_BASE_URL}/planner/"
    created_lines = []
    failed_lines = []
    for i, ev in enumerate(prepared, 1):
        payload = {k: v for k, v in ev.items() if v is not None}
        try:
            resp = api_request("POST", planner_url, json=payload, timeout=12)
            if resp.status_code in (200, 201):
                created_lines.append(_format_event_confirmation_line(i, ev, len(prepared)))
            else:
                body = (resp.text or "")[:120]
                failed_lines.append(f"{i}. {ev.get('title')} — failed ({resp.status_code}: {body})")
        except Exception as exc:
            failed_lines.append(f"{i}. {ev.get('title')} — error: {exc}")

    parts = []
    if created_lines:
        header = "✅ **Event scheduled**" if len(created_lines) == 1 else f"✅ **{len(created_lines)} event(s) scheduled**"
        parts.append(header + "\n" + "\n".join(created_lines))
    if failed_lines:
        parts.append("⚠️ **Failed to schedule:**\n" + "\n".join(failed_lines))
    if not parts:
        parts.append("❌ No events could be scheduled.")

    await update.message.reply_text("\n\n".join(parts), parse_mode='Markdown')


_DELETE_EVENT_TRIGGER_RE = re.compile(r"^delete\s+event\b\s*[-:.,]*\s*", flags=re.IGNORECASE)


def _title_similarity_score(keyword: str, title: str) -> float:
    """Forgiving title similarity in [0, 1]: blends SequenceMatcher ratio with
    token overlap, and gives a strong bonus for clean substring matches (e.g.
    "health meeting" vs "Health review meeting")."""
    kw = (keyword or "").strip().lower()
    ttl = (title or "").strip().lower()
    if not kw or not ttl:
        return 0.0

    ratio = difflib.SequenceMatcher(None, kw, ttl).ratio()
    kw_tokens = set(re.findall(r"[a-z0-9]+", kw))
    ttl_tokens = set(re.findall(r"[a-z0-9]+", ttl))
    overlap = (len(kw_tokens & ttl_tokens) / len(kw_tokens)) if kw_tokens else 0.0

    score = (0.55 * ratio) + (0.45 * overlap)
    if kw in ttl or ttl in kw:
        score = max(score, 0.9)
    return min(score, 1.0)


def _score_delete_event_candidate(event: dict, keyword: str, resolved_date: str | None, approx_hour: int | None) -> dict:
    """Scores a single Planner event as a candidate for a fuzzy delete-event
    request. Title similarity is the primary signal; an exact date match (when
    a date was given) is a strong secondary signal; time-of-day proximity is
    only a minor tie-breaker."""
    title_score = _title_similarity_score(keyword, event.get("title") or "")

    date_score = 0.0
    event_date = event.get("date") or ""
    if resolved_date:
        if event_date == resolved_date:
            date_score = 1.0
        else:
            try:
                d1 = datetime.datetime.strptime(event_date, "%Y-%m-%d").date()
                d2 = datetime.datetime.strptime(resolved_date, "%Y-%m-%d").date()
                date_score = 0.3 if abs((d1 - d2).days) <= 1 else 0.0
            except Exception:
                date_score = 0.0

    time_score = 0.0
    if approx_hour is not None:
        try:
            event_hour = int(str(event.get("time_slot") or "").split(":")[0])
            diff = min(abs(event_hour - approx_hour), 24 - abs(event_hour - approx_hour))
            time_score = max(0.0, 1.0 - (diff / 12.0))
        except Exception:
            time_score = 0.0

    title_weight = 0.55
    date_weight = 0.30 if resolved_date else 0.0
    time_weight = 0.15 if approx_hour is not None else 0.0
    used_weight = title_weight + date_weight + time_weight or 1.0
    total_score = (
        (title_score * title_weight) + (date_score * date_weight) + (time_score * time_weight)
    ) / used_weight

    return {
        "event": event,
        "total_score": total_score,
        "title_score": title_score,
        "date_score": date_score,
        "time_score": time_score,
    }


def _rank_delete_event_candidates(events: list, keyword: str, resolved_date: str | None, approx_hour: int | None) -> list:
    scored = [
        _score_delete_event_candidate(e, keyword, resolved_date, approx_hour)
        for e in (events or []) if isinstance(e, dict)
    ]
    scored.sort(key=lambda s: s["total_score"], reverse=True)
    return scored


def _format_delete_candidate_line(idx: int, scored: dict) -> str:
    ev = scored["event"]
    date_disp = ev.get("date") or ""
    try:
        d = datetime.datetime.strptime(date_disp, "%Y-%m-%d").date()
        date_disp = d.strftime("%d %b %Y")
    except Exception:
        pass
    time_disp = ev.get("time_slot") or "?"
    title = ev.get("title") or "(untitled)"
    return f"{idx}. {title} — {date_disp} at {time_disp}"


async def handle_delete_event_command(update: Update, text_after_trigger: str) -> None:
    """Fuzzy-matches a Planner event described approximately in free text
    (title/keyword + rough date + rough time-of-day) and deletes it via the
    dashboard API. Apple Calendar-synced events (is_locked=true) are surfaced
    as not deletable rather than force-deleted. When multiple candidates are
    similarly plausible, asks the user to be more specific instead of
    guess-deleting."""
    raw = _normalize_text_spaces(text_after_trigger or "")
    if not raw:
        await update.message.reply_text(
            "Type: Delete event - <describe the event>, e.g. "
            "\"Delete event - Education Review meeting on 28th July around 5 PM\""
        )
        return

    today = datetime.date.today()
    today_str = today.strftime("%Y-%m-%d")
    year_str = today.year

    prompt = (
        "You are a smart scheduling assistant. Today is " + today_str + " (Year " + str(year_str) + ").\n\n"
        "The user wants to DELETE a Planner event that they describe approximately, not by exact ID.\n"
        "From their message below, extract:\n"
        "  \"keyword\": the event title/topic to search for (e.g. \"Education Review meeting\").\n"
        "  \"date_text\": the raw date phrase mentioned (e.g. \"28th July\", \"tomorrow\", \"next Monday\"), "
        "or null if no date was mentioned. Do NOT resolve it yourself — return the phrase as-is.\n"
        "  \"time_text\": the raw approximate time phrase mentioned (e.g. \"around 5 PM\", \"afternoon\", "
        "\"morning\"), or null if no time was mentioned.\n\n"
        "User's message:\n\"" + raw + "\"\n\n"
        "Return ONLY a JSON object, e.g.:\n"
        "{\"keyword\": \"...\", \"date_text\": \"...\" or null, \"time_text\": \"...\" or null}"
    )

    try:
        result = generate_with_gemini(prompt)
        response_text = (getattr(result, "text", None) or "").strip()
        if response_text.startswith("```json"):
            response_text = response_text[7:-3].strip()
        elif response_text.startswith("```"):
            response_text = response_text[3:-3].strip()
        parsed = json.loads(response_text)
    except Exception as exc:
        logging.error(f"Delete event parse error: {exc}")
        await update.message.reply_text(f"❌ Couldn't understand that delete request: {exc}")
        return

    if not isinstance(parsed, dict):
        await update.message.reply_text("⚠️ I couldn't understand which event to delete from that message.")
        return

    keyword = (parsed.get("keyword") or "").strip() or raw
    date_text = (parsed.get("date_text") or "").strip()
    time_text = (parsed.get("time_text") or "").strip()

    resolved_date = _resolve_event_date_text(date_text, today=today) if date_text else None
    approx_hour = _approx_hour_from_time_text(time_text) if time_text else None

    if resolved_date:
        try:
            center = datetime.datetime.strptime(resolved_date, "%Y-%m-%d").date()
        except Exception:
            center = today
        start_date = (center - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
        end_date = (center + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    else:
        start_date = today_str
        end_date = (today + datetime.timedelta(days=30)).strftime("%Y-%m-%d")

    planner_url = f"{API_BASE_URL}/planner/"
    try:
        resp = api_request("GET", planner_url, params={"start_date": start_date, "end_date": end_date}, timeout=12)
        if resp.status_code != 200:
            await update.message.reply_text(
                f"❌ Couldn't fetch events to search ({resp.status_code}: {(resp.text or '')[:120]})."
            )
            return
        events = resp.json()
        if not isinstance(events, list):
            events = []
    except Exception as exc:
        logging.error(f"Delete event fetch error: {exc}")
        await update.message.reply_text(f"❌ Error fetching events: {exc}")
        return

    if not events:
        await update.message.reply_text(
            "⚠️ No matching event found — I couldn't find any events in that date range. "
            "Try checking the date and re-typing, e.g. \"Delete event - <title> on <date>\"."
        )
        return

    ranked = _rank_delete_event_candidates(events, keyword, resolved_date, approx_hour)
    relevant = [
        s for s in ranked
        if s["title_score"] >= 0.2 or (resolved_date and s["date_score"] >= 1.0 and s["title_score"] >= 0.1)
    ]

    if not relevant:
        await update.message.reply_text(
            "⚠️ No matching event found for that description. Please check the date/title and try again."
        )
        return

    best = relevant[0]
    second = relevant[1] if len(relevant) > 1 else None
    is_clear_best = (
        second is None
        or (best["total_score"] - second["total_score"] >= 0.15 and best["total_score"] >= 0.45)
    )

    if not is_clear_best:
        lines = [_format_delete_candidate_line(i, s) for i, s in enumerate(relevant[:4], 1)]
        await update.message.reply_text(
            "🤔 I found multiple possible matches and don't want to guess wrong:\n"
            + "\n".join(lines)
            + "\n\nPlease reply with a more specific description (e.g. include the exact date) "
            "so I can delete the right one."
        )
        return

    event = best["event"]
    title = event.get("title") or "(untitled)"
    date_disp = event.get("date") or ""
    try:
        d = datetime.datetime.strptime(date_disp, "%Y-%m-%d").date()
        date_disp = d.strftime("%d %b %Y")
    except Exception:
        pass
    time_disp = event.get("time_slot") or "?"

    if event.get("is_locked"):
        await update.message.reply_text(
            f"🔒 \"{title}\" on {date_disp} at {time_disp} was synced in from Apple Calendar, "
            "so it's read-only and can't be deleted from here."
        )
        return

    event_id = event.get("id")
    if not event_id:
        await update.message.reply_text("❌ Found a matching event but it has no ID — can't delete it.")
        return

    try:
        del_resp = api_request("DELETE", f"{API_BASE_URL}/planner/{event_id}", timeout=12)
        if del_resp.status_code == 200:
            await update.message.reply_text(
                f"🗑️ **Event deleted**\n\"{title}\" — {date_disp} at {time_disp}", parse_mode='Markdown'
            )
        elif del_resp.status_code == 404:
            await update.message.reply_text("⚠️ That event was already gone (not found).")
        elif del_resp.status_code == 400:
            try:
                detail = (del_resp.json() or {}).get("detail") or ""
            except Exception:
                detail = del_resp.text or ""
            await update.message.reply_text(f"🔒 Can't delete \"{title}\": {detail or 'read-only event'}.")
        else:
            await update.message.reply_text(
                f"❌ Delete failed ({del_resp.status_code}: {(del_resp.text or '')[:150]})."
            )
    except Exception as exc:
        logging.error(f"Delete event error: {exc}")
        await update.message.reply_text(f"❌ Error deleting event: {exc}")


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Treat replies as edits when the replied-to message contains a task identifier,
    # even if the reply target is not the bot (users often reply to their own message bubble).
    if update.message.reply_to_message:
        replied_text = (
            update.message.reply_to_message.text
            or update.message.reply_to_message.caption
            or ""
        )
        legacy_ref, task_number = _extract_task_identifiers_from_message(replied_text)
        if legacy_ref or task_number:
            await handle_reply_logic(update, context)
            return

    raw_text = update.message.text or ""
    normalized = _normalize_text_spaces(raw_text)
    new_event_match = _NEW_EVENT_TRIGGER_RE.match(normalized)
    if new_event_match:
        await handle_new_event_command(update, normalized[new_event_match.end():])
        return
    delete_event_match = _DELETE_EVENT_TRIGGER_RE.match(normalized)
    if delete_event_match:
        await handle_delete_event_command(update, normalized[delete_event_match.end():])
        return
    if normalized.lower().startswith("check "):
        await handle_check_command(update, normalized[6:])
        return
    if normalized.lower().startswith("complete "):
        await handle_complete_command(update, normalized[9:])
        return

    await update.message.reply_text("✍️ Processing...")
    await handle_core_logic(update, raw_text)

async def handle_reply_logic(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles replies to bot messages for Edit/Delete."""
    user_text = update.message.text or ""
    original_text = (
        (update.message.reply_to_message.text if update.message.reply_to_message else None)
        or (update.message.reply_to_message.caption if update.message.reply_to_message else None)
        or ""
    )
    
    # 1. Extract Task identity (new format Task ID, old format Ref).
    legacy_ref, task_number = _extract_task_identifiers_from_message(original_text)
    task_db_id, resolved_task_number = _resolve_task_db_id(legacy_ref, task_number)
    if not task_db_id:
        await update.message.reply_text(
            "⚠️ I can't identify this task from the replied message. "
            "Reply to a recent bot confirmation that includes Task ID."
        )
        return

    task_display_id = resolved_task_number or (f"Ref #{legacy_ref}" if legacy_ref else f"DB #{task_db_id}")
    
    # 2. First try deterministic parser for common commands.
    intent = _deterministic_reply_intent(user_text)

    # 3. Fallback to Gemini for complex instructions.
    prompt = f"""
    The user is replying to a Task Confirmation for Task ID "{task_display_id}" (DB id {task_db_id}).
    User's Reply: "{user_text}"
    
    Determine if they want to DELETE the task or UPDATE it.
    
    INSTRUCTIONS:
    - If "delete", "remove", "cancel", return JSON: {{ "action": "DELETE" }}
    - If "change date", "assign to X", "fix typo", "rename to Y", return JSON: {{ "action": "UPDATE", "fields": {{ ... }} }}
      * IMPORTANT: If the user provides a new Title, Name, or Content, map it to "description" (Task Name column).
      * Map comment-like additions to "steno_comment".
      * Map to "assigned_agency" if user mentions a person/role. If the user mentions MULTIPLE people (joined by "and", "&", "aur", "और", "तथा", "एवं", or commas), instead put ALL their names, in order, in "assigned_agencies" as a JSON list of strings.
      * Map to "deadline_date" (YYYY-MM-DD) if user mentions a date.
      * If user says "Change to: X", assume X is the new Task Name ("description").
      
    Return ONLY valid JSON.
    """
    
    try:
        if not intent:
            result = generate_with_gemini(prompt)
            response_text = result.text.strip()
            if response_text.startswith("```json"): response_text = response_text[7:-3].strip()
            elif response_text.startswith("```"): response_text = response_text[3:-3].strip()
            try:
                intent = json.loads(response_text)
            except Exception:
                # Occasionally the model returns a little prose around JSON. Try to salvage the first JSON object.
                m = re.search(r"\{[\s\S]*\}", response_text)
                if not m:
                    raise
                intent = json.loads(m.group(0))
        action = intent.get("action")
        
        if action == "DELETE":
            # Call Delete API
            del_url = f"{API_URL}{task_db_id}" # e.g. .../tasks/123
            resp = api_request("DELETE", del_url, timeout=12)
            if resp.status_code == 200:
                await update.message.reply_text(f"🗑️ **Task {task_display_id} Deleted.**")
            else:
                await update.message.reply_text(f"❌ Delete Failed: {resp.text}")
                
        elif action == "UPDATE":
            updates = intent.get("fields", {})
            if not updates:
                await update.message.reply_text("⚠️ No changes detected.")
                return
                
            # Normalize Assigned Agency if present (N assignees supported)
            extra_display_names = []
            agencies_field = updates.pop("assigned_agencies", None)
            if "assigned_agency" in updates or agencies_field:
                raw_officers = fetch_raw_officers()
                raw_candidates = []
                if isinstance(agencies_field, str):
                    agencies_field = [agencies_field]
                if isinstance(agencies_field, list):
                    raw_candidates.extend(str(a).strip() for a in agencies_field if a and str(a).strip())
                for legacy in (updates.get("assigned_agency"), updates.pop("secondary_assigned_agency", None)):
                    if legacy and str(legacy).strip():
                        val = str(legacy).strip()
                        if val.lower() not in {c.lower() for c in raw_candidates}:
                            raw_candidates.append(val)

                # Support "assign to Dharam and Anurag and Nakul" — split on
                # connectors, keep the split only if the extra parts resolve.
                candidates = []
                for cand in raw_candidates:
                    candidates.extend(_expand_assignee_text(raw_officers, cand))

                primary_text = candidates[0] if candidates else ""
                assigned_agency, assigned_employee_id = resolve_employee_assignment_from_free_text(raw_officers, primary_text)
                if not assigned_employee_id:
                    inferred_disp, inferred_id = infer_employee_by_topic(raw_officers, updates.get("description") or "")
                    if inferred_id:
                        assigned_agency = inferred_disp or assigned_agency
                        assigned_employee_id = inferred_id
                updates["assigned_agency"] = assigned_agency
                updates["assigned_employee_id"] = assigned_employee_id

                assignee_ids = [assigned_employee_id] if assigned_employee_id else []
                for extra in candidates[1:]:
                    extra_display, extra_id = resolve_employee_assignment_from_free_text(raw_officers, extra)
                    if extra_id and extra_id not in assignee_ids:
                        assignee_ids.append(extra_id)
                        extra_display_names.append(extra_display or extra)
                if len(assignee_ids) >= 2:
                    updates["secondary_assigned_employee_id"] = assignee_ids[1]
                if assignee_ids:
                    updates["assigned_employee_ids"] = assignee_ids

            # Call Update API (PUT)
            put_url = f"{API_URL}{task_db_id}"
            resp = api_request("PUT", put_url, json=updates, timeout=12)
            
            if resp.status_code == 200:
                # Do not depend on JSON bodies (some deployments return empty/HTML on success).
                # Prefer echoing the user's requested changes.
                new_name = (updates.get("description") or "").strip()
                new_agency = (updates.get("assigned_agency") or "").strip()
                new_deadline = (updates.get("deadline_date") or "").strip()

                lines = [f"📝 **Task {task_display_id} Updated!**"]
                if new_name:
                    lines.append(f"📌 **Task Name:** {new_name}")
                if new_agency and extra_display_names:
                    all_names = [new_agency] + extra_display_names
                    lines.append(
                        "👤 **Assigned:**\n" + "\n".join(f"{i}. {n}" for i, n in enumerate(all_names, 1))
                    )
                elif new_agency:
                    lines.append(f"👤 **Assigned:** {new_agency}")
                if new_deadline:
                    lines.append(f"📅 **Deadline:** {new_deadline}")
                await update.message.reply_text("\n".join(lines))
            else:
                await update.message.reply_text(f"❌ Update Failed ({resp.status_code}): {resp.text}")
                
        else:
            await update.message.reply_text("❓ I didn't understand that modification.")
            
    except Exception as e:
        logging.exception(f"Reply Error: {e}")
        await update.message.reply_text(f"❌ Failed to process update: {e}")


async def notification_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data == "notify_send":
        await query.edit_message_text(text=f"{query.message.text}\n\n✅ Sent!")
    elif query.data == "notify_cancel":
        await query.edit_message_text(text=f"{query.message.text}\n\n❌ Cancelled.")

def main():
    if not TOKEN:
        print("Error: TELEGRAM_BOT_TOKEN not found in .env")
        return

    logging.info(f"API base URL: {API_BASE_URL}")
    logging.info(f"Tasks API URL: {API_URL}")
    logging.info(f"Employees API URL: {EMPLOYEES_API_URL}")
    logging.info(f"Gemini model candidates: {[name for name, _ in GEMINI_MODELS]}")

    application = ApplicationBuilder().token(TOKEN).build()
    
    application.add_handler(CommandHandler("start", start))
    application.add_handler(MessageHandler(filters.VOICE, voice_handler))
    application.add_handler(MessageHandler(filters.PHOTO | filters.Document.PDF | filters.Document.IMAGE, document_handler))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
    application.add_handler(CallbackQueryHandler(notification_callback))
    
    print("Voice & Text Bot Started...")
    application.run_polling()

if __name__ == '__main__':
    main()
