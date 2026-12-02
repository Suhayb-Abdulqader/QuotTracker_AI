"""QuotTracker FastAPI application."""

import io
import json
import logging
import os
import re
import secrets
import tempfile
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal

import openpyxl
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.middleware.sessions import SessionMiddleware


BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

import auth
import db
from ai_helper import (
    AIServiceError,
    SAR_PER_USD,
    answer_search,
    extract_from_document,
    extract_text_from_pdf,
)
from sync import run_sync


logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper())
logger = logging.getLogger("quottracker")

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_REQUEST_BYTES = MAX_UPLOAD_BYTES + 1024 * 1024
ALLOWED_UPLOAD_TYPES = {".xlsx", ".xls", ".csv", ".pdf"}
ALLOWED_HOSTS_SETTING = os.getenv("ALLOWED_HOSTS", "")
DEFAULT_ALLOWED_HOSTS = ["localhost", "127.0.0.1", "testserver"]
EXAMPLE_ALLOWED_HOSTS = {
    "quottracker.example.com",
    "example.com",
    "*.example.com",
    "replace-with-a-public-hostname",
}
configured_hosts = [
    host.strip()
    for host in ALLOWED_HOSTS_SETTING.split(",")
    if host.strip()
]
if auth.APP_ENV != "production" and configured_hosts:
    configured_hosts = [
        host for host in configured_hosts
        if host.lower() not in EXAMPLE_ALLOWED_HOSTS
        and not host.lower().startswith("replace-with-")
    ]
ALLOWED_HOSTS = configured_hosts or (
    DEFAULT_ALLOWED_HOSTS if auth.APP_ENV != "production" else []
)
if auth.APP_ENV == "production" and (
    not ALLOWED_HOSTS_SETTING.strip()
    or not ALLOWED_HOSTS
    or "*" in ALLOWED_HOSTS
    or "testserver" in ALLOWED_HOSTS
):
    raise RuntimeError("Set ALLOWED_HOSTS to explicit public hostnames in production.")

@asynccontextmanager
async def lifespan(application: FastAPI):
    db.init_db()
    application.state.database_ready = True
    try:
        yield
    finally:
        application.state.database_ready = False


app = FastAPI(
    title="QuotTracker",
    version="3.1",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)
app.mount(
    "/static",
    StaticFiles(directory=BASE_DIR / "static"),
    name="static",
)
app.add_middleware(
    SessionMiddleware,
    secret_key=auth.SESSION_SECRET,
    session_cookie=(
        "__Host-quottracker_session" if auth.COOKIE_SECURE else "quottracker_session"
    ),
    max_age=auth.SESSION_MAX_AGE,
    same_site="strict",
    https_only=auth.COOKIE_SECURE,
)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = None
    if request.url.path == "/api/upload" and request.method == "POST":
        length = request.headers.get("content-length")
        if length:
            try:
                too_large = int(length) > MAX_REQUEST_BYTES
            except ValueError:
                response = JSONResponse(
                    status_code=400, content={"detail": "Invalid Content-Length."}
                )
            else:
                if too_large:
                    response = JSONResponse(
                        status_code=413,
                        content={"detail": "Upload request is too large."},
                    )
    if response is None:
        response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "font-src 'self' data:; "
        f"script-src 'self' 'nonce-{getattr(request.state, 'csp_nonce', '')}'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "object-src 'none'; base-uri 'self'; form-action 'self'; "
        "frame-ancestors 'none'"
    )
    if auth.COOKIE_SECURE:
        response.headers["Strict-Transport-Security"] = (
            "max-age=31536000; includeSubDomains"
        )
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


def authenticated() -> Depends:
    return Depends(auth.require_authenticated)


def csrf_protected() -> Depends:
    return Depends(auth.require_csrf)


class LoginBody(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=1024)


class RequestStatusUpdate(BaseModel):
    request_no: str = Field(min_length=1, max_length=128)
    status: Literal["Pending", "Approved", "Missing"]


class RequestDetailsUpdate(BaseModel):
    request_no: str = Field(min_length=1, max_length=128)
    vendor: str | None = Field(default=None, max_length=256)
    vendor_po: str | None = Field(default=None, max_length=200)
    amount: float | None = Field(default=None, ge=0)
    category: str | None = Field(default=None, max_length=256)


@app.get("/", response_class=HTMLResponse)
def serve_frontend(request: Request):
    nonce = secrets.token_urlsafe(18)
    request.state.csp_nonce = nonce
    html = (BASE_DIR / "static" / "index.html").read_text(encoding="utf-8")
    html = html.replace("__CSP_NONCE__", nonce)
    return HTMLResponse(
        html,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/auth/status")
def auth_status(request: Request):
    if not request.session.get("authenticated"):
        return {"authenticated": False}
    username = request.session.get("username")
    if not isinstance(username, str) or not username:
        request.session.clear()
        return {"authenticated": False}
    token = request.session.get("csrf_token")
    if not token:
        token = auth.new_csrf_token()
        request.session["csrf_token"] = token
    return {
        "authenticated": True,
        "username": username,
        "csrf_token": token,
    }


@app.post("/api/auth/login")
def login(body: LoginBody, request: Request):
    if not auth.credentials_match(body.username, body.password):
        raise HTTPException(status_code=401, detail="Invalid username or password.")

    request.session.clear()
    request.session["authenticated"] = True
    request.session["username"] = body.username
    request.session["csrf_token"] = auth.new_csrf_token()
    return {
        "authenticated": True,
        "username": body.username,
        "csrf_token": request.session["csrf_token"],
    }


@app.post("/api/auth/logout", dependencies=[authenticated(), csrf_protected()])
def logout(request: Request):
    request.session.clear()
    return {"authenticated": False}


@app.get("/api/health", include_in_schema=False)
def health(request: Request):
    if not getattr(request.app.state, "database_ready", False):
        raise HTTPException(status_code=503, detail="Database is not ready.")
    conn = db.get_db()
    try:
        conn.execute("SELECT 1")
    finally:
        conn.close()
    return {"status": "ok"}


@app.get("/api/stats", dependencies=[authenticated()])
def stats(owner: str = Depends(auth.require_authenticated)):
    conn = db.get_db()
    try:
        requests = db.get_all_requests(conn, owner)
        tracker = db.get_all_tracker(conn, owner)
        month_start = datetime.now().replace(day=1).strftime("%Y-%m-%d")
        synced = db.count_audit_actions_since(
            conn, month_start, ("INSERT", "UPDATE"), owner
        )
    finally:
        conn.close()

    tracker_nos = {row["request_no"] for row in tracker}
    missing = sum(1 for row in requests if row["request_no"] not in tracker_nos)
    incomplete = sum(
        1 for row in tracker if not row.get("vendor_po") or row.get("amount") is None
    )
    total_value = sum(float(row.get("amount") or 0) for row in tracker)
    return {
        "open_requests": len(requests),
        "need_attention": missing + incomplete,
        "synced_this_month": synced,
        "estimated_value": total_value,
    }


@app.get("/api/activity", dependencies=[authenticated()])
def activity(
    month: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    owner: str = Depends(auth.require_authenticated),
):
    today = date.today()
    if month is None:
        year, month_number = today.year, today.month
    else:
        if not re.fullmatch(r"\d{4}-\d{2}", month):
            raise HTTPException(status_code=422, detail="Month must use YYYY-MM format.")
        year, month_number = map(int, month.split("-"))
        if year < 1 or month_number < 1 or month_number > 12:
            raise HTTPException(status_code=422, detail="Month must be a valid calendar month.")

    first_day = date(year, month_number, 1)
    if first_day.month == 12:
        next_month = date(first_day.year + 1, 1, 1)
    else:
        next_month = date(first_day.year, first_day.month + 1, 1)
    day_count = (next_month - first_day).days
    month_days = [
        first_day + timedelta(days=offset)
        for offset in range(day_count)
    ]
    conn = db.get_db()
    try:
        counts = db.get_activity_counts(
            conn,
            f"{first_day.isoformat()}T00:00:00",
            f"{next_month.isoformat()}T00:00:00",
            owner,
        )
        events = db.get_activity_events(
            conn,
            f"{first_day.isoformat()}T00:00:00",
            f"{next_month.isoformat()}T00:00:00",
            owner,
        )
    finally:
        conn.close()

    events_by_day: dict[str, list[dict]] = {}
    field_labels = {
        "door_name": "Request",
        "door name": "Request",
        "request_no": "Request number",
        "quotation_no": "Quotation number",
        "quotation no": "Quotation number",
        "vendor_po": "Vendor PO",
        "vendor po": "Vendor PO",
        "brand": "Vendor",
        "vendor": "Vendor",
        "amount": "Amount",
        "amount_sar": "Amount (SAR)",
        "amount_usd": "Amount (USD)",
        "category": "Category",
        "status": "Status",
        "element": "Element",
        "request_date": "Request date",
        "installation_date": "Installation date",
        "sharepoint_folder": "SharePoint folder",
    }

    def field_label(key: str) -> str:
        return field_labels.get(key.casefold(), key.replace("_", " ").capitalize())

    def display_value(value) -> str:
        if value is None or value == "":
            return "(empty)"
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False)
        return str(value)

    for event in events:
        try:
            values = json.loads(event["new_values"] or "{}")
        except (TypeError, ValueError):
            values = {}
        if not isinstance(values, (dict, list)):
            values = {}
        try:
            old_values = json.loads(event["old_values"] or "{}")
        except (TypeError, ValueError):
            old_values = {}
        if not isinstance(old_values, dict):
            old_values = {}
        table_name = event["table_name"]
        action = event["action"]
        changes = []
        if action == "INSERT":
            description = (
                "Added quotation details"
                if table_name == "quote_items"
                else "Added request"
            )
            if isinstance(values, list):
                for item_index, item in enumerate(values, start=1):
                    if not isinstance(item, dict):
                        continue
                    for key, value in item.items():
                        if value is not None and value != "":
                            changes.append({
                                "field": f"Line item {item_index} · {field_label(key)}",
                                "old_value": None,
                                "new_value": display_value(value),
                            })
            else:
                for key, value in values.items():
                    if key not in {"Request No", "request_no"} and value not in (None, ""):
                        changes.append({
                            "field": field_label(key),
                            "old_value": None,
                            "new_value": display_value(value),
                        })
        else:
            description = "Updated request"
            for key, new_value in (values.items() if isinstance(values, dict) else []):
                if key == "updated_at":
                    continue
                old_value = old_values.get(key)
                if key not in old_values:
                    old_key = next(
                        (
                            candidate
                            for candidate in old_values
                            if field_label(candidate) == field_label(key)
                        ),
                        None,
                    )
                    if old_key is not None:
                        old_value = old_values[old_key]
                if old_value != new_value:
                    changes.append({
                        "field": field_label(key),
                        "old_value": display_value(old_value),
                        "new_value": display_value(new_value),
                    })
        title = event["request_no"] or "Untitled request"
        if isinstance(values, dict):
            title = (
                values.get("Door Name")
                or values.get("door_name")
                or values.get("element")
                or title
            )
        elif isinstance(values, list) and values and isinstance(values[0], dict):
            title = values[0].get("element") or title
        events_by_day.setdefault(event["created_at"][:10], []).append({
            "request_no": event["request_no"],
            "title": str(title),
            "description": description,
            "source": _display_source(event["source"] or "sync"),
            "time": event["created_at"][11:16],
            "action": action,
            "changes": changes,
        })

    return [
        {
            "date": current_day.isoformat(),
            "day": current_day.strftime("%a"),
            "count": counts.get(current_day.isoformat(), 0),
            "events": events_by_day.get(current_day.isoformat(), []),
        }
        for current_day in month_days
    ]


@app.get("/api/attention", dependencies=[authenticated()])
def attention(owner: str = Depends(auth.require_authenticated)):
    conn = db.get_db()
    try:
        requests = db.get_all_requests(conn, owner)
        tracker = db.get_all_tracker(conn, owner)
    finally:
        conn.close()

    tracker_nos = {row["request_no"] for row in tracker}
    missing_po = sum(1 for row in tracker if not row.get("vendor_po"))
    not_in_tracker = sum(
        1 for row in requests if row["request_no"] not in tracker_nos
    )
    total = missing_po + not_in_tracker
    items = []
    if total:
        items.append({
            "type": "missing_po",
            "title": f"{total} request{'s' if total != 1 else ''} need attention",
            "description": "Requests are missing a vendor PO or tracker entry.",
            "count": total,
        })
    return {"items": items, "total": total}


@app.get("/api/requests", dependencies=[authenticated()])
def requests_list(
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    search: str = Query(default="", max_length=200),
    owner: str = Depends(auth.require_authenticated),
):
    conn = db.get_db()
    try:
        tracker = db.get_all_tracker(conn, owner)
        requests = db.get_all_requests(conn, owner)
        logs = db.get_audit_log(conn, limit=5000, owner=owner)
    finally:
        conn.close()

    log_map: dict[str, dict] = {}
    for log in logs:
        request_no = log.get("request_no")
        if request_no and request_no not in log_map:
            log_map[request_no] = log

    combined = []
    tracker_nos = {row["request_no"] for row in tracker}
    for row in tracker:
        request_no = row.get("request_no", "")
        log = log_map.get(request_no, {})
        raw_updated = log.get("created_at") or row.get("updated_at", "")
        combined.append({
            **row,
            "vendor": row.get("brand") or "—",
            "status_editable": True,
            "updated": _format_updated(raw_updated),
            "source": _display_source(log.get("source", "sync")),
            "_sort_updated": raw_updated,
        })
    for row in requests:
        if row["request_no"] not in tracker_nos:
            raw_updated = row.get("updated_at") or ""
            combined.append({
                **row,
                "vendor": row.get("brand") or "—",
                "status_editable": False,
                "updated": _format_updated(raw_updated),
                "amount": None,
                "status": "Missing",
                "source": _display_source(row.get("source", "sheet")),
                "_sort_updated": raw_updated,
            })

    if search:
        query = search.casefold()
        combined = [
            row for row in combined
            if any(query in str(value).casefold() for key, value in row.items()
                   if value and not key.startswith("_"))
        ]
    combined.sort(
        key=lambda row: (
            row.get("status") != "Missing",
            row.get("_sort_updated", ""),
        )
    )
    total = len(combined)
    page = combined[offset:offset + limit]
    for row in page:
        row.pop("_sort_updated", None)
    return {"total": total, "items": page}


@app.patch(
    "/api/request-status",
    dependencies=[authenticated(), csrf_protected()],
)
def update_request_status(
    body: RequestStatusUpdate,
    owner: str = Depends(auth.require_authenticated),
):
    conn = db.get_db()
    try:
        if not db.get_tracker_row(conn, body.request_no, owner):
            raise HTTPException(status_code=404, detail="Tracker record not found.")
        db.update_tracker_row(
            conn, body.request_no, {"Status": body.status}, source="manual",
            owner=owner,
        )
        conn.commit()
        return {"request_no": body.request_no, "status": body.status}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@app.patch(
    "/api/request",
    dependencies=[authenticated(), csrf_protected()],
)
def update_request_details(
    body: RequestDetailsUpdate,
    owner: str = Depends(auth.require_authenticated),
):
    updates = body.model_dump(exclude={"request_no"}, exclude_unset=True)
    if not updates:
        raise HTTPException(
            status_code=422,
            detail="Provide a vendor name, amount, or both.",
        )
    if "vendor" in updates:
        updates["Brand"] = (updates.pop("vendor") or "").strip() or None
    if "vendor_po" in updates:
        updates["Vendor PO"] = (updates.pop("vendor_po") or "").strip() or None
    if "amount" in updates:
        updates["Amount"] = updates.pop("amount")
    if "category" in updates:
        updates["Category"] = (updates.pop("category") or "").strip() or None

    conn = db.get_db()
    try:
        if not db.get_tracker_row(conn, body.request_no, owner):
            raise HTTPException(status_code=404, detail="Tracker record not found.")
        db.update_tracker_row(
            conn, body.request_no, updates, source="manual", owner=owner
        )
        conn.commit()
        row = db.get_tracker_row(conn, body.request_no, owner)
        return {
            "request_no": body.request_no,
            "vendor": row["brand"],
            "vendor_po": row["vendor_po"],
            "amount": row["amount"],
            "category": row["category"],
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _format_updated(raw: str) -> str:
    try:
        stamp = datetime.fromisoformat(raw[:19])
    except (TypeError, ValueError):
        return (raw or "")[:10]
    today = datetime.now().date()
    if stamp.date() == today:
        return f"Today, {stamp.strftime('%H:%M')}"
    if stamp.date() == today - timedelta(days=1):
        return "Yesterday"
    return stamp.strftime("%b %d, %Y")


def _display_source(source: str) -> str:
    return {"pdf": "PDF", "email": "Email", "manual": "Manual"}.get(
        source, "Sheet"
    )


@app.get("/api/requests/{request_no}", dependencies=[authenticated()])
def request_detail(
    request_no: str,
    owner: str = Depends(auth.require_authenticated),
):
    conn = db.get_db()
    try:
        row = db.get_tracker_row(conn, request_no, owner)
        logs = db.get_audit_log(conn, request_no=request_no, owner=owner)
    finally:
        conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Request not found")
    return {"request": row, "audit_log": logs}


@app.post(
    "/api/upload",
    dependencies=[authenticated(), csrf_protected()],
)
async def upload_file(
    file: UploadFile = File(...),
    owner: str = Depends(auth.require_authenticated),
):
    filename = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1][:200]
    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED_UPLOAD_TYPES:
        raise HTTPException(
            status_code=400,
            detail="Unsupported file type. Use .xlsx, .xls, .csv, or .pdf.",
        )

    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as temp:
            temp_path = temp.name
            total_bytes = 0
            while chunk := await file.read(64 * 1024):
                total_bytes += len(chunk)
                if total_bytes > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail="File is too large. The limit is 10 MB.",
                    )
                temp.write(chunk)

        if total_bytes == 0:
            raise HTTPException(status_code=400, detail="The uploaded file is empty.")

        if suffix == ".pdf":
            try:
                text = extract_text_from_pdf(temp_path)
                if not text.strip():
                    raise HTTPException(
                        status_code=422,
                        detail="This PDF contains no extractable text. OCR is not available.",
                    )
                extracted = extract_from_document(text, filename)
            except AIServiceError as exc:
                logger.warning("AI document extraction failed: %s", exc)
                raise HTTPException(
                    status_code=503,
                    detail="AI document extraction is unavailable. No data was saved.",
                ) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            request_no = extracted.get("vendor_po") or extracted.get("quotation_no")
            if not request_no:
                raise HTTPException(
                    status_code=422,
                    detail="The document must contain a quotation number or vendor PO.",
                )
            request_no = request_no.strip()
            if len(request_no) > 128:
                raise HTTPException(
                    status_code=422,
                    detail="The extracted quotation/PO identifier is too long.",
                )

            request_row = {
                "request_no": request_no,
                "door_name": extracted.get("door_name") or filename,
                "quotation_no": extracted.get("quotation_no"),
                "vendor_po": extracted.get("vendor_po"),
                "brand": extracted.get("brand"),
                "request_date": extracted.get("request_date"),
                "installation_date": extracted.get("installation_date"),
            }
            tracker_row = {
                "Request No": request_no,
                "Door Name": request_row["door_name"],
                "Quotation No": request_row["quotation_no"],
                "Vendor PO": request_row["vendor_po"],
                "Brand": request_row["brand"],
                "Category": extracted.get("category"),
                "Request Date": request_row["request_date"],
                "Installation Date": request_row["installation_date"],
                "Amount": extracted.get("amount"),
                "Status": "Pending",
            }
            quote_items = extracted.get("line_items") or [{
                "element": None,
                "category": extracted.get("category"),
                "brand": extracted.get("brand"),
                "amount_sar": extracted.get("amount_sar"),
                "amount_usd": extracted.get("amount_usd"),
            }]
            for item in quote_items:
                item.setdefault("category", extracted.get("category"))
                item.setdefault("brand", extracted.get("brand"))
            conn = db.get_db()
            try:
                if db.get_tracker_row(conn, request_no, owner):
                    raise HTTPException(
                        status_code=409,
                        detail="A tracker record with this quotation/PO already exists.",
                    )
                db.upsert_request(conn, request_row, source="pdf", owner=owner)
                if not db.insert_tracker_row(
                    conn, tracker_row, source="pdf", owner=owner
                ):
                    raise HTTPException(
                        status_code=409, detail="The record already exists."
                    )
                db.insert_quote_items(
                    conn, request_no, quote_items, source="pdf", owner=owner
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
            return {
                "success": True,
                "type": "pdf",
                "message": f"PDF processed; extracted {len(extracted)} fields.",
                "extracted": extracted,
            }

        try:
            result = run_sync(temp_path, owner=owner)
        except (ValueError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Uploaded sheet processing failed")
            raise HTTPException(
                status_code=500,
                detail="The uploaded sheet could not be processed.",
            ) from exc
        return {"success": True, "type": "sheet", **result}
    finally:
        await file.close()
        if temp_path:
            try:
                os.unlink(temp_path)
            except FileNotFoundError:
                pass


@app.get("/api/search", dependencies=[authenticated()])
def ai_search(
    q: str = Query(min_length=1, max_length=500),
    owner: str = Depends(auth.require_authenticated),
):
    if not q.strip():
        raise HTTPException(status_code=400, detail="Query cannot be empty.")
    conn = db.get_db()
    try:
        records = db.get_all_tracker(conn, owner)
    finally:
        conn.close()
    if len(records) > 100:
        raise HTTPException(
            status_code=413,
            detail="AI Search is limited to 100 records at a time.",
        )
    try:
        result = answer_search(q, records)
    except AIServiceError as exc:
        logger.warning("AI search failed: %s", exc)
        raise HTTPException(
            status_code=503,
            detail="AI search is unavailable. Please try again later.",
        ) from exc
    return {"query": q, "result": result}


@app.get("/api/export", dependencies=[authenticated()])
def export(owner: str = Depends(auth.require_authenticated)):
    conn = db.get_db()
    try:
        rows = db.get_all_tracker(conn, owner)
        items_by_request = db.get_quote_items_by_request(conn, owner)
    finally:
        conn.close()

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Tracker"
    sheet.append([
        "Request No", "Door Name", "Element", "Amount USD", "Amount SAR",
        "Category", "Brand",
    ])
    for column, width in {
        "A": 18,
        "B": 32,
        "C": 30,
        "D": 18,
        "E": 20,
        "F": 20,
        "G": 24,
    }.items():
        sheet.column_dimensions[column].width = width
    for row in rows:
        quote_items = items_by_request.get(row["request_no"]) or [{
            "element": None,
            "category": None,
            "brand": row.get("brand"),
            "amount_sar": row.get("amount"),
            "amount_usd": (
                round(float(row["amount"]) / SAR_PER_USD, 2)
                if row.get("amount") is not None
                else None
            ),
        }]
        for item in quote_items:
            values = [
                row.get("request_no"),
                row.get("door_name"),
                item.get("element"),
                item.get("amount_usd"),
                item.get("amount_sar"),
                item.get("category") or row.get("category"),
                item.get("brand") or row.get("brand"),
            ]
            sheet.append([_safe_spreadsheet_value(value) for value in values])
            sheet.cell(sheet.max_row, 4).number_format = '$#,##0.00'
            sheet.cell(sheet.max_row, 5).number_format = '"SAR" #,##0.00'

    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)
    return StreamingResponse(
        output,
        media_type=(
            "application/vnd.openxmlformats-officedocument."
            "spreadsheetml.sheet"
        ),
        headers={"Content-Disposition": 'attachment; filename="tracker_export.xlsx"'},
    )


def _safe_spreadsheet_value(value):
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value
