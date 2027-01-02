from .env_check import get_required_env, validate_startup_env

validate_startup_env()

import uuid
import asyncio
import os
import json
import hmac
import logging
import re
from fastapi import FastAPI, UploadFile, File, Depends, HTTPException, Form, BackgroundTasks, Request, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware
import hashlib
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer
from .database import engine, get_db, AsyncSessionLocal
from contextlib import asynccontextmanager
from .services.orchestrator import (
    process_transaction,
    merchant_star_cache,
    get_cached_historical_merchants,
    invalidate_mapping_caches,
    invalidate_merchant_star_cache,
)
from .services.gemini import get_gemini_model
from .services.monarch import (
    get_monarch_client,
    get_latest_credentials,
    _get_accounts_cached,
    get_cashflow_summary_cached,
)
from .services.net_worth_service import format_utc_iso
from .models import MerchantMapping, Category, FireSettings, Transaction, Log, FailedTransaction, Merchant, SpendingReport, NetWorthReport, InvestmentAccountsReport, ensure_report_sync_columns
from sqlalchemy.future import select
from sqlalchemy import delete, func, or_
from pydantic import BaseModel
from typing import Optional, Any, List
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

DEMO_DEFAULTS = {
    "current_age": 45,
    "retirement_age": 65,
    "annual_contribution": 30000,
    "annual_retirement_spending": 80000,
    "risk_tolerance": "moderate",
    "inflation_rate": 0.03,
    "final_age": 85,
    "social_security_enabled": False,
    "social_security_pia": 0,
    "social_security_fra": 67,
    "social_security_birth_month": 1,
    "social_security_birth_year": 1981,
    "social_security_withdrawal_month": 1,
    "social_security_withdrawal_year": 2048,
    "effective_tax_rate": 0.0,
    "pre_medicare_healthcare": 0,
    "post_75_spend_change": 0.0,
    "ss_stop_work_adjust": False,
    "tax_regime": "us_federal",
    "barista_annual_income": 0,
    "barista_until_age": 65,
    "withdrawal_strategy": "fixed",
    "guardrail_cut_pct": 0.15,
    "return_model": "normal",
    "glidepath_enabled": False,
    "custom_return": 0.07,
    "custom_volatility": 0.14,
    "cashflow_events": [],
    "ss_spouse_enabled": False,
    "ss_spouse_pia": 0,
    "ss_spouse_fra": 67,
    "ss_spouse_birth_month": 1,
    "ss_spouse_birth_year": 1981,
    "ss_spouse_withdrawal_month": 1,
    "ss_spouse_withdrawal_year": 2048,
    "ss_spouse_stop_work_adjust": False,
}


def _ensure_fire_settings_columns(sync_conn):
    from sqlalchemy import inspect, text as sql_text

    inspector = inspect(sync_conn)
    if "fire_settings" not in inspector.get_table_names():
        return
    existing = {col["name"] for col in inspector.get_columns("fire_settings")}
    migrations = [
        ("effective_tax_rate", "FLOAT DEFAULT 0.0"),
        ("pre_medicare_healthcare", "INTEGER DEFAULT 0"),
        ("post_75_spend_change", "FLOAT DEFAULT 0.0"),
        ("ss_stop_work_adjust", "BOOLEAN DEFAULT FALSE"),
        ("tax_regime", "VARCHAR DEFAULT 'us_federal'"),
        ("barista_annual_income", "INTEGER DEFAULT 0"),
        ("barista_until_age", "INTEGER DEFAULT 65"),
        ("withdrawal_strategy", "VARCHAR DEFAULT 'fixed'"),
        ("guardrail_cut_pct", "FLOAT DEFAULT 0.15"),
        ("return_model", "VARCHAR DEFAULT 'normal'"),
        ("glidepath_enabled", "BOOLEAN DEFAULT FALSE"),
        ("custom_return", "FLOAT DEFAULT 0.07"),
        ("custom_volatility", "FLOAT DEFAULT 0.14"),
        ("cashflow_events", "JSON"),
        ("ss_spouse_enabled", "BOOLEAN DEFAULT FALSE"),
        ("ss_spouse_pia", "INTEGER DEFAULT 0"),
        ("ss_spouse_fra", "INTEGER DEFAULT 67"),
        ("ss_spouse_birth_month", "INTEGER DEFAULT 1"),
        ("ss_spouse_birth_year", "INTEGER DEFAULT 1981"),
        ("ss_spouse_withdrawal_month", "INTEGER DEFAULT 1"),
        ("ss_spouse_withdrawal_year", "INTEGER DEFAULT 2048"),
        ("ss_spouse_stop_work_adjust", "BOOLEAN DEFAULT FALSE"),
    ]
    for col_name, ddl in migrations:
        if col_name not in existing:
            sync_conn.execute(sql_text(f"ALTER TABLE fire_settings ADD COLUMN {col_name} {ddl}"))


_ensure_report_sync_columns = ensure_report_sync_columns


@asynccontextmanager
async def lifespan(app: FastAPI):
    validate_startup_env()

    try:
        get_gemini_model()
    except RuntimeError as e:
        print(f"❌ LIFESPAN: {e}")
        raise

    print("📦 LIFESPAN: Checking database connection (this might take a moment if connecting remotely)...")
    try:
        from sqlalchemy import text
        from .models import Base
        async with engine.begin() as conn:
            await conn.execute(text("SELECT 1"))
            await conn.run_sync(Base.metadata.create_all)
            await conn.run_sync(_ensure_fire_settings_columns)
            await conn.run_sync(_ensure_report_sync_columns)
        print("✅ LIFESPAN: Database connected.")
    except Exception as e:
        print(f"❌ LIFESPAN: Database connection failed: {e}")
        # We might want to re-raise or continue depending on severity, but for diagnosis, printing is key.
        raise e
    print("✨ LIFESPAN: Startup complete.")
    yield

app = FastAPI(lifespan=lifespan)

# --- Security Configuration (Ghost Cookie) ---
UNLOCK_SECRET = os.environ.get("UNLOCK_SECRET")
DEVICE_TOKEN_COOKIE = "device_token"
# Use PBKDF2 with a static salt to securely derive a deterministic cookie value
if UNLOCK_SECRET:
    COOKIE_VALUE = hashlib.pbkdf2_hmac("sha256", UNLOCK_SECRET.encode(), b"monarch_bridge_ghost_cookie_salt_v1", 100000).hex()
else:
    COOKIE_VALUE = None

GHOST_404_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>404 - Not Found</title>
    <style>
        :root {
            --bg-color: #f8fafc;
            --card-bg: #ffffff;
            --text-main: #1e293b;
            --text-muted: #64748b;
            --border: #e2e8f0;
            --input-bg: #ffffff;
        }
        @media (prefers-color-scheme: dark) {
            :root {
                --bg-color: #0f172a;
                --card-bg: #1e293b;
                --text-main: #f1f5f9;
                --text-muted: #94a3b8;
                --border: #334155;
                --input-bg: #0f172a;
            }
        }
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
            background-color: var(--bg-color);
            color: var(--text-main);
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
            padding: 1.5rem;
        }
        .card {
            max-width: 520px;
            width: 100%;
            text-align: center;
            background: var(--card-bg);
            border: 1px solid var(--border);
            border-radius: 1.25rem;
            padding: 2.25rem 2rem;
            box-shadow: 0 10px 25px -5px rgba(0, 0, 0, 0.05), 0 8px 10px -6px rgba(0, 0, 0, 0.03);
        }
        .whale-img {
            width: 100%;
            max-height: 320px;
            object-fit: cover;
            border-radius: 0.875rem;
            margin-bottom: 1.75rem;
            box-shadow: 0 4px 12px rgba(0, 0, 0, 0.06);
            cursor: pointer;
            -webkit-tap-highlight-color: transparent;
            user-select: none;
            -webkit-user-select: none;
            transition: transform 0.15s ease;
        }
        .whale-img:active {
            transform: scale(0.97);
        }
        .bounce {
            animation: gentle-wobble 0.3s ease;
        }
        @keyframes gentle-wobble {
            0% { transform: scale(1); }
            50% { transform: scale(0.96) rotate(-1deg); }
            100% { transform: scale(1); }
        }
        h1 {
            font-size: 1.75rem;
            font-weight: 700;
            letter-spacing: -0.02em;
            margin-bottom: 0.5rem;
        }
        p {
            font-size: 1rem;
            color: var(--text-muted);
            line-height: 1.5;
        }
        @media (max-width: 480px) {
            body { padding: 1rem 0.75rem; }
            .card { padding: 1.5rem 1rem; border-radius: 1rem; }
            .whale-img { max-height: 220px; margin-bottom: 1.25rem; }
            h1 { font-size: 1.4rem; }
            p { font-size: 0.925rem; }
        }
        .secret-form {
            display: none;
            margin-top: 1.25rem;
            width: 100%;
            max-width: 280px;
            margin-left: auto;
            margin-right: auto;
            animation: fadeIn 0.3s ease-out;
        }
        @keyframes fadeIn {
            from { opacity: 0; transform: translateY(-8px); }
            to { opacity: 1; transform: translateY(0); }
        }
        .input-row {
            display: flex;
            gap: 0.5rem;
            justify-content: center;
            align-items: center;
            width: 100%;
        }
        .secret-input {
            width: 150px;
            max-width: 160px;
            min-width: 0;
            padding: 0.6rem 0.65rem;
            font-size: 16px;
            border: 1px solid var(--border);
            border-radius: 0.5rem;
            background: var(--input-bg);
            color: var(--text-main);
            outline: none;
            text-align: center;
            letter-spacing: 0.04em;
            transition: border-color 0.15s ease, box-shadow 0.15s ease;
        }
        .secret-input:focus {
            border-color: #3b82f6;
            box-shadow: 0 0 0 3px rgba(59, 130, 246, 0.2);
        }
        .secret-input.shake {
            animation: shake 0.4s ease-in-out;
            border-color: #ef4444 !important;
        }
        @keyframes shake {
            0%, 100% { transform: translateX(0); }
            20%, 60% { transform: translateX(-6px); }
            40%, 80% { transform: translateX(6px); }
        }
        .unlock-btn {
            padding: 0.6rem 0.9rem;
            font-size: 0.95rem;
            font-weight: 600;
            color: #ffffff;
            background: #2563eb;
            border: none;
            border-radius: 0.5rem;
            cursor: pointer;
            transition: background 0.15s ease, transform 0.05s ease;
            white-space: nowrap;
            flex-shrink: 0;
        }
        .unlock-btn:hover {
            background: #1d4ed8;
        }
        .unlock-btn:active {
            transform: scale(0.98);
        }
        .unlock-btn:disabled {
            opacity: 0.6;
            cursor: not-allowed;
        }
        .error-msg {
            display: none;
            color: #ef4444;
            font-size: 0.85rem;
            margin-top: 0.5rem;
            text-align: center;
        }
    </style>
</head>
<body>
    <div class="card">
        <img src="/fail-whale.jpg" alt="Fail Whale" class="whale-img" id="whaleImg" onclick="handleWhaleClick()">
        <h1>404 &mdash; Page Not Found</h1>
        <p>The page you are looking for is currently taking flight or resting at sea.</p>
        <form id="secretForm" class="secret-form" onsubmit="handleSecretSubmit(event)">
            <div class="input-row">
                <input type="text" id="secretInput" class="secret-input" placeholder="Secret code" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false" required>
                <button type="submit" id="unlockBtn" class="unlock-btn">Unlock</button>
            </div>
            <div id="errorMsg" class="error-msg"></div>
        </form>
    </div>
    <script>
        let tapCount = 0;
        let resetTimer = null;
        const TARGET_TAPS = 7;

        function handleWhaleClick() {
            tapCount++;
            clearTimeout(resetTimer);
            resetTimer = setTimeout(() => { tapCount = 0; }, 4000);

            const img = document.getElementById('whaleImg');
            img.classList.remove('bounce');
            void img.offsetWidth;
            img.classList.add('bounce');

            if (tapCount >= TARGET_TAPS) {
                tapCount = 0;
                const form = document.getElementById('secretForm');
                form.style.display = 'block';
                const input = document.getElementById('secretInput');
                input.focus();
                form.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
                if ('vibrate' in navigator) {
                    try { navigator.vibrate(50); } catch (e) {}
                }
            }
        }

        async function handleSecretSubmit(e) {
            e.preventDefault();
            const input = document.getElementById('secretInput');
            const btn = document.getElementById('unlockBtn');
            const errorMsg = document.getElementById('errorMsg');
            const secret = input.value.trim();
            if (!secret) return;

            btn.disabled = true;
            btn.textContent = '...';
            errorMsg.style.display = 'none';

            try {
                const res = await fetch('/s?s=' + encodeURIComponent(secret), {
                    credentials: 'same-origin'
                });
                if (res.ok) {
                    btn.textContent = '✓ Unlocked';
                    btn.style.backgroundColor = '#16a34a';
                    window.location.replace('/');
                } else {
                    btn.disabled = false;
                    btn.textContent = 'Unlock';
                    errorMsg.textContent = 'Incorrect code. Please try again.';
                    errorMsg.style.display = 'block';
                    input.classList.add('shake');
                    setTimeout(() => input.classList.remove('shake'), 450);
                    input.select();
                }
            } catch (err) {
                window.location.href = '/s?s=' + encodeURIComponent(secret);
            }
        }
    </script>
</body>
</html>"""

class GhostSecurityMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        # Default state
        request.state.is_authenticated = False

        # Check for cookie if secret is configured
        if UNLOCK_SECRET:
            token = request.cookies.get(DEVICE_TOKEN_COOKIE)
            if token:
                if hmac.compare_digest(token, COOKIE_VALUE):
                    request.state.is_authenticated = True
                    return await call_next(request)

        # --- Unauthenticated access rules ---

        # Allow activation endpoint
        if request.url.path == "/s":
            return await call_next(request)
            
        # Allow static assets (manifest, Service Worker, icons) to support PWA installation.
        if request.url.path in ["/manifest.json", "/sw.js", "/favicon.ico"]:
            response = await call_next(request)
            if request.url.path == "/sw.js":
                response.headers["Cache-Control"] = "no-cache, must-revalidate"
            return response

        if not request.url.path.startswith("/api/") and request.url.path.endswith((".png", ".jpg", ".jpeg", ".webp", ".svg", ".css", ".js", ".gif")):
             return await call_next(request)

        # Allow FIRE dashboard demo access
        if request.url.path == "/fire" or request.url.path.startswith("/api/fire"):
            return await call_next(request)

        
        # If no secret is configured, block protected routes
        if not UNLOCK_SECRET:
            return Response(status_code=401, content="Unauthorized - Security not configured on server")

        # GHOST MODE: Return 404 Not Found if unauthorized
        if request.url.path.startswith("/api/"):
            return Response(status_code=404, content="Not Found")
        return HTMLResponse(status_code=404, content=GHOST_404_HTML)

app.add_middleware(GhostSecurityMiddleware)
app.add_middleware(GZipMiddleware, minimum_size=1000)

_STATIC_HTML_CACHE = {}

def _read_static_html(path: str) -> str:
    """Read and cache static HTML files in memory, invalidating automatically if file mtime changes."""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = None
    cached = _STATIC_HTML_CACHE.get(path)
    if cached and cached[0] == mtime:
        return cached[1]
    import pathlib
    content = pathlib.Path(path).read_text(encoding="utf-8")
    _STATIC_HTML_CACHE[path] = (mtime, content)
    return content


# Single source of truth for the shared app footer: the <footer class="app-footer"> block in index.html.
# Other pages contain the APP_FOOTER_PLACEHOLDER comment, which is swapped for that block at serve time,
# so the footer (including the BUILD_ID) only ever needs to be edited in index.html.
APP_FOOTER_PLACEHOLDER = "<!-- APP_FOOTER -->"
_APP_FOOTER_SOURCE = "bridge_app/static/index.html"
_APP_FOOTER_RE = re.compile(r'<footer class="app-footer">.*?</footer>', re.DOTALL)


def _get_shared_footer() -> str:
    """Extract the canonical footer markup from index.html (re-read automatically when the file changes)."""
    match = _APP_FOOTER_RE.search(_read_static_html(_APP_FOOTER_SOURCE))
    return match.group(0) if match else ""


def _inject_shared_footer(html: str) -> str:
    """Replace the footer placeholder in a page with the canonical footer from index.html."""
    return html.replace(APP_FOOTER_PLACEHOLDER, _get_shared_footer())

@app.get("/s")
async def activate(request: Request, s: str):
    """
    Sets the Ghost Cookie to unlock the device.
    Usage: /s?s=YOUR_SECRET
    """
    if not UNLOCK_SECRET:
        return Response(status_code=500, content="Security not configured on server.")
        
    if not hmac.compare_digest(s, UNLOCK_SECRET):
        # Fake a 404 if secret is wrong to prevent guessing
        return HTMLResponse(status_code=404, content=GHOST_404_HTML)
    
    html_content = """
    <html>
        <head>
            <meta charset="utf-8">
            <meta name="viewport" content="width=device-width, initial-scale=1">
            <link rel="manifest" href="/manifest.json">
            <link rel="icon" type="image/png" href="/logo-v2.png">
            <link rel="apple-touch-icon" href="/logo-v2.png">
            <style>
                body { font-family: sans-serif; text-align: center; padding: 2rem; background: #f0fdf4; color: #166534; }
                .card { background: white; padding: 2rem; border-radius: 1rem; box-shadow: 0 4px 6px -1px rgba(0,0,0,0.1); }
            </style>
        </head>
        <body>
            <div class="card">
                <h1>🔓 Device Activated</h1>
                <p>You have successfully unlocked access to the bridge.</p>
                <p>You can now close this window and use the app.</p>
                <a href="/" style="display:inline-block; margin-top:1rem; padding:0.5rem 1rem; background:#166534; color:white; text-decoration:none; border-radius:0.5rem;">Go to App</a>
            </div>
        </body>
    </html>
    """
    
    is_secure = request.url.scheme == "https"

    response = HTMLResponse(content=html_content)
    response.set_cookie(
        key=DEVICE_TOKEN_COOKIE,
        value=COOKIE_VALUE,
        max_age=60*60*24*365*10, # 10 years
        httponly=True,
        samesite="lax",
        secure=is_secure
    )
    return response

from cachetools import TTLCache

# Simple in-memory job store
# Structure: { job_id: { "status": "processing" | "completed" | "failed", "result": dict, "error": str, "inputs": dict, "failed_tx_id": int } }
jobs = {}

def _cleanup_old_jobs(max_jobs: int = 200):
    """Prune oldest completed/failed jobs when job count exceeds max_jobs to bound memory usage."""
    if len(jobs) <= max_jobs:
        return
    removable = [
        jid for jid, j in jobs.items()
        if isinstance(j, dict) and j.get("status") in ("completed", "failed")
    ]
    excess = len(jobs) - max_jobs
    for jid in removable[:excess]:
        jobs.pop(jid, None)

# Batch processing store (multi-receipt uploads)
# Structure: { batch_id: { "created_at": datetime, "status": str, "total": int, "items": [...] } }
batch_store = {}

def _cleanup_old_batches(max_age_minutes: int = 30):
    """Prune batch entries older than max_age_minutes to prevent unbounded memory growth."""
    cutoff = datetime.now() - timedelta(minutes=max_age_minutes)
    expired = [bid for bid, b in batch_store.items() if b.get("created_at", datetime.now()) < cutoff]
    for bid in expired:
        # Drop image bytes from items before deleting to free memory sooner
        del batch_store[bid]
    if expired:
        print(f"🧹 Cleaned up {len(expired)} expired batch(es)")

def sanitize_failed_transaction_data(data: Optional[dict]) -> Optional[dict]:
    """
    Ensure failed transaction data stores the original unconverted amount and currency.
    If ForEx conversion had already occurred (original_amount / original_currency present),
    revert 'amount' and 'currency' to the original values and strip conversion artifacts.
    """
    if not data or not isinstance(data, dict):
        return data
    clean = dict(data)
    if "original_amount" in clean and clean.get("original_currency"):
        clean["amount"] = clean.pop("original_amount")
        clean["currency"] = clean.pop("original_currency")
        clean.pop("exchange_rate", None)
    return clean

async def process_background_job(job_id: str, content: bytes, user_currency: str = None, manual_data: dict = None, force_override: bool = False):
    """
    Background task to process the transaction using a fresh DB session.
    """
    print(f"Starting background job {job_id}")
    _cleanup_old_jobs()
    
    jobs[job_id] = {"status": "processing", "step": "Initializing...", "progress": 0}
    
    async def progress_callback(step_msg, percent=None):
        jobs[job_id]["step"] = step_msg
        if percent is not None:
            jobs[job_id]["progress"] = percent

    try:
        max_retries = 3
        for attempt in range(max_retries):
            try:
                if attempt > 0:
                    print(f"Job {job_id}: Attempt {attempt+1}...")
                
                async with AsyncSessionLocal() as db:
                    if manual_data:
                         from .services.orchestrator import process_manual_transaction
                         result = await process_manual_transaction(manual_data, db, progress_callback=progress_callback, force_override=force_override)
                    else:
                         result = await process_transaction(content, db, progress_callback=progress_callback, user_currency=user_currency, force_override=force_override)
                    
                    merchant_name = None
                    target_dict = None
                    if isinstance(result, dict):
                        if "merchant" in result:
                            merchant_name = result.get("merchant")
                            target_dict = result
                        elif "data" in result and isinstance(result["data"], dict) and "merchant" in result["data"]:
                            merchant_name = result["data"].get("merchant")
                            target_dict = result["data"]
                    
                    if merchant_name and target_dict is not None and "is_starred" not in target_dict:
                        m_key = merchant_name.strip().lower()
                        if m_key in merchant_star_cache:
                            target_dict["is_starred"] = merchant_star_cache[m_key]
                        else:
                            m_stmt = select(Merchant.is_starred).where(func.lower(Merchant.name) == m_key)
                            m_res = await db.execute(m_stmt)
                            is_starred_val = m_res.scalar_one_or_none()
                            is_starred = bool(is_starred_val) if is_starred_val is not None else False
                            target_dict["is_starred"] = is_starred
                            merchant_star_cache[m_key] = is_starred
                
                # Success
                jobs[job_id] = {
                    "status": "completed", 
                    "result": result, 
                    "progress": 100,
                    # Store inputs for potential retry/force submit
                    "inputs": {
                        "content": content,
                        "user_currency": user_currency,
                        "manual_data": manual_data
                    }
                }
                print(f"Job {job_id} completed successfully")
                return # Exit function on success
                
            except Exception as e:
                # Check for DB connection errors
                error_str = str(e)
                is_db_error = "InterfaceError" in str(type(e).__name__) or "connection is closed" in error_str
                
                if is_db_error and attempt < max_retries - 1:
                    print(f"⚠️ DB Connection Error (Attempt {attempt+1}): {e}")
                    print("Turning the database snooze button... 💤⏰")
                    
                    # Update UI to inform user
                    jobs[job_id]["step"] = "Waking up database... 🥱"
                    await asyncio.sleep(2) # Wait for DB to wake up
                    continue
                else:
                    # Not a DB error or out of retries, raise to outer handler
                    raise e
                    
    except Exception as e:
        import traceback
        error_details = traceback.format_exc()
        print(f"❌ Job {job_id} FAILED:\n{error_details}")
        
        # User-friendly error mapping
        err_msg = str(e)
        if "Connection" in err_msg or "timeout" in err_msg.lower():
            display_error = "Database connection timed out. Please try again later."
        elif "GEMINI_API_KEY" in err_msg:
            display_error = "Server configuration error: Gemini API Key missing."
        elif "GEMINI_MODEL" in err_msg:
            display_error = "Server configuration error: Gemini Model missing."
        elif "Monarch" in err_msg:
            display_error = f"Monarch Error: {err_msg}"
        elif "Currency" in err_msg:
            display_error = f"Currency Error: {err_msg}"
        else:
            display_error = f"I hit a snag: {err_msg}"

        # Save to FailedTransaction in DB
        failed_tx_id = None
        clean_manual_data = sanitize_failed_transaction_data(manual_data)
        try:
            img_hash = None
            if content:
                img_hash = hashlib.sha256(content).hexdigest()
            elif clean_manual_data:
                data_string = json.dumps(clean_manual_data, sort_keys=True)
                img_hash = "manual_" + hashlib.sha256(data_string.encode()).hexdigest()

            parsed_data = sanitize_failed_transaction_data(getattr(e, "parsed_data", None))
            async with AsyncSessionLocal() as db:
                failed_tx = FailedTransaction(
                    source_type="manual" if clean_manual_data else "receipt",
                    image_hash=img_hash,
                    raw_content=content if content else None,
                    user_currency=user_currency,
                    parsed_data=parsed_data,
                    manual_data=clean_manual_data,
                    error_message=display_error,
                    retry_count=0
                )
                db.add(failed_tx)
                await db.commit()
                await db.refresh(failed_tx)
                failed_tx_id = failed_tx.id
                print(f"💾 Saved failed transaction ID {failed_tx_id} to database.")
        except Exception as save_err:
            print(f"⚠️ Error saving failed transaction to database: {save_err}")

        jobs[job_id] = {
            "status": "failed", 
            "error": display_error, 
            "failed_tx_id": failed_tx_id,
            "progress": 0,
            "inputs": {
                "content": content,
                "user_currency": user_currency,
                "manual_data": clean_manual_data,
                "failed_tx_id": failed_tx_id
            }
        }

@app.get("/health")
async def health():
    return {"status": "ok"}

@app.post("/upload")
async def upload_receipt(
    file: UploadFile = File(...),
    currency: str = Form(None),
    db: AsyncSession = Depends(get_db)
):
    content = await file.read()
    try:
        result = await process_transaction(content, db, user_currency=currency)
        return {"status": "success", "data": result}
    except Exception as e:
        print(f"Error processing transaction in /upload: {e}")
        try:
            img_hash = hashlib.sha256(content).hexdigest()
            parsed_data = sanitize_failed_transaction_data(getattr(e, "parsed_data", None))
            failed_tx = FailedTransaction(
                source_type="receipt",
                image_hash=img_hash,
                raw_content=content,
                user_currency=currency,
                parsed_data=parsed_data,
                error_message=str(e),
                retry_count=0
            )
            db.add(failed_tx)
            await db.commit()
        except Exception as save_err:
            print(f"⚠️ Error saving failed transaction in /upload: {save_err}")

        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=500, detail="Internal Server Error")

@app.get("/job/{job_id}")
async def get_job_status(job_id: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    
    # Exclude inputs (bytes) to avoid JSON serialization errors
    return {k: v for k, v in job.items() if k != "inputs"}

@app.post("/job/{job_id}/retry")
async def retry_job(job_id: str, force: bool = False, background_tasks: BackgroundTasks = None):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
        
    inputs = job.get("inputs")
    if not inputs:
        raise HTTPException(status_code=400, detail="Cannot retry this job (inputs not saved)")
        
    print(f"Retrying job {job_id} with force={force}")

    # Clean up previous failed_tx if one was created
    failed_tx_id = inputs.get("failed_tx_id")
    if failed_tx_id:
        try:
            async with AsyncSessionLocal() as db:
                failed_tx = await db.get(FailedTransaction, failed_tx_id)
                if failed_tx:
                    await db.delete(failed_tx)
                    await db.commit()
                    print(f"Cleaned up previous failed_tx {failed_tx_id} for retry.")
        except Exception:
            logger.exception("Error cleaning up failed_tx before retry")
    
    # Reset job status
    jobs[job_id]["status"] = "processing"
    jobs[job_id]["progress"] = 0
    jobs[job_id]["step"] = "Retrying..."
    
    # Restart background task
    background_tasks.add_task(
        process_background_job, 
        job_id, 
        inputs.get("content"), 
        inputs.get("user_currency"), 
        inputs.get("manual_data"),
        force_override=force
    )
    
    return {"status": "ok"}


# ──────────────────────────────────────────────────────────────
# Batch Upload: Multi-Receipt Processing
# ──────────────────────────────────────────────────────────────

async def _process_batch_item(batch_id: str, item_index: int, content: bytes, currency: str, semaphore: asyncio.Semaphore, mm_client=None, batch_cache=None):
    """Process a single receipt within a batch, respecting the concurrency semaphore."""
    async with semaphore:
        item = batch_store[batch_id]["items"][item_index]
        item["status"] = "processing"
        item["step"] = "Starting..."
        item["progress"] = 0

        async def progress_callback(step_msg, percent=None):
            item["step"] = step_msg
            if percent is not None:
                item["progress"] = percent

        try:
            async with AsyncSessionLocal() as db:
                result = await process_transaction(
                    content, db,
                    progress_callback=progress_callback,
                    user_currency=currency,
                    mm_client=mm_client
                )

            # Classify result
            if isinstance(result, dict) and result.get("status") == "duplicate":
                item["status"] = "finalizing_duplicate"
                item["progress"] = 99
                item["step"] = "Duplicate detected (Finalizing...)"
                item["result"] = result
            else:
                item["status"] = "finalizing_completed"
                item["progress"] = 99
                item["step"] = "Synced to Monarch (Finalizing...)"
                item["result"] = result

        except Exception as e:
            import traceback
            print(f"❌ Batch {batch_id} item {item_index} FAILED:\n{traceback.format_exc()}")

            err_msg = str(e)
            if hasattr(e, "detail"):
                err_msg = e.detail

            # Save to FailedTransaction so it's never lost
            failed_tx_id = None
            try:
                img_hash = hashlib.sha256(content).hexdigest()
                parsed_data = sanitize_failed_transaction_data(getattr(e, "parsed_data", None))
                async with AsyncSessionLocal() as db:
                    failed_tx = FailedTransaction(
                        source_type="receipt",
                        image_hash=img_hash,
                        raw_content=content,
                        user_currency=currency,
                        parsed_data=parsed_data,
                        error_message=err_msg,
                        retry_count=0
                    )
                    db.add(failed_tx)
                    await db.commit()
                    await db.refresh(failed_tx)
                    failed_tx_id = failed_tx.id
            except Exception as save_err:
                print(f"⚠️ Error saving batch failed tx: {save_err}")

            item["status"] = "failed"
            item["progress"] = 100
            item["error"] = err_msg
            item["failed_tx_id"] = failed_tx_id


async def process_batch_background(batch_id: str, items_data: list, currency: str):
    """
    Process all items in a batch with controlled concurrency.
    Pre-authenticates Monarch client once and shares it across workers.
    """
    print(f"🚀 Starting batch {batch_id} with {len(items_data)} items")
    semaphore = asyncio.Semaphore(2)

    # Pre-authenticate Monarch client once for the entire batch
    mm_client = None
    try:
        async with AsyncSessionLocal() as db:
            creds = await get_latest_credentials(db)
            if creds:
                mm_client = await get_monarch_client(db, creds.id)
                print(f"✅ Batch {batch_id}: Pre-authenticated Monarch client")
    except Exception as e:
        print(f"⚠️ Batch {batch_id}: Could not pre-auth Monarch client ({e}), will auth per-item")

    # Shared cache across batch items to avoid hitting DB for duplicated merchants
    batch_cache = {}

    # Dispatch all items concurrently (semaphore limits actual parallelism)
    tasks = []
    for i, (content, _filename) in enumerate(items_data):
        tasks.append(
            _process_batch_item(batch_id, i, content, currency, semaphore, mm_client, batch_cache)
        )

    await asyncio.gather(*tasks, return_exceptions=True)

    # Resolve starred merchants in bulk to prevent N+1 queries
    items = batch_store[batch_id]["items"]
    merchants_to_fetch = set()
    for item in items:
        if item["status"] in ("finalizing_completed", "finalizing_duplicate"):
            res = item.get("result")
            if isinstance(res, dict):
                target = res.get("data") if "data" in res else res
                m = target.get("merchant") if isinstance(target, dict) else None
                if m:
                    m_key = m.strip().lower()
                    if m_key not in merchant_star_cache and m_key not in batch_cache:
                        merchants_to_fetch.add(m_key)

    if merchants_to_fetch:
        try:
            async with AsyncSessionLocal() as db:
                m_stmt = select(Merchant.name, Merchant.is_starred).where(func.lower(Merchant.name).in_(merchants_to_fetch))
                m_res = await db.execute(m_stmt)
                for m_name, m_starred in m_res.all():
                    m_key = m_name.strip().lower()
                    batch_cache[m_key] = m_starred
        except Exception as e:
            print(f"⚠️ Batch {batch_id}: Error fetching merchant starred status: {e}")

    # Finalize items and apply starred status
    for item in items:
        if item["status"] in ("finalizing_completed", "finalizing_duplicate"):
            res = item.get("result")
            if isinstance(res, dict):
                target = res.get("data") if "data" in res else res
                m = target.get("merchant") if isinstance(target, dict) else None
                if m:
                    m_key = m.strip().lower()
                    is_starred = batch_cache.get(m_key)
                    if is_starred is None:
                        is_starred = merchant_star_cache.get(m_key, False)
                    target["is_starred"] = is_starred
                    merchant_star_cache[m_key] = is_starred
                    batch_cache[m_key] = is_starred

            # Transition from finalizing to final status
            if item["status"] == "finalizing_duplicate":
                item["status"] = "duplicate"
                item["progress"] = 100
                item["step"] = "Duplicate detected"
            else:
                item["status"] = "completed"
                item["progress"] = 100
                item["step"] = "Synced to Monarch"

    # Determine overall batch status
    all_done = all(it["status"] in ("completed", "duplicate", "failed") for it in items)
    if all_done:
        failed_count = sum(1 for it in items if it["status"] == "failed")
        if failed_count == len(items):
            batch_store[batch_id]["status"] = "failed"
        elif failed_count > 0:
            batch_store[batch_id]["status"] = "completed_with_errors"
        else:
            batch_store[batch_id]["status"] = "completed"

    print(f"✅ Batch {batch_id} finished: {batch_store[batch_id]['status']}")



@app.post("/batch/upload")
async def batch_upload(
    background_tasks: BackgroundTasks,
    files: List[UploadFile] = File(...),
    currency: str = Form(None),
):
    """
    Upload multiple receipt images for batch processing.
    Returns a batch_id that can be polled via GET /batch/{batch_id}.
    """
    _cleanup_old_batches()

    if not files:
        raise HTTPException(status_code=400, detail="No files provided")

    if len(files) > 20:
        raise HTTPException(status_code=400, detail="Maximum 20 receipts per batch")

    batch_id = str(uuid.uuid4())

    # Read all file contents immediately before the response closes
    items_data = []
    for f in files:
        content = await f.read()
        items_data.append((content, f.filename or f"receipt_{len(items_data)+1}"))

    batch_store[batch_id] = {
        "created_at": datetime.now(),
        "status": "processing",
        "total": len(items_data),
        "currency": currency,
        "items": [
            {
                "index": i,
                "filename": fn,
                "status": "queued",
                "progress": 0,
                "step": "Queued",
            }
            for i, (_content, fn) in enumerate(items_data)
        ]
    }

    # Start background processing
    background_tasks.add_task(process_batch_background, batch_id, items_data, currency)

    return {"batch_id": batch_id, "total": len(items_data), "status": "processing"}


@app.get("/batch/{batch_id}")
async def get_batch_status(batch_id: str):
    """
    Poll batch processing status. Returns per-item progress.
    """
    batch = batch_store.get(batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")

    completed = sum(1 for it in batch["items"] if it["status"] == "completed")
    failed = sum(1 for it in batch["items"] if it["status"] == "failed")
    duplicates = sum(1 for it in batch["items"] if it["status"] == "duplicate")

    return {
        "batch_id": batch_id,
        "status": batch["status"],
        "total": batch["total"],
        "completed": completed,
        "failed": failed,
        "duplicates": duplicates,
        "items": [
            {k: v for k, v in item.items() if k != "content"}
            for item in batch["items"]
        ]
    }


async def _retry_batch_failed_background(batch_id: str, indices_to_retry: List[int]):
    """Background worker to retry failed items in a batch using their stored FailedTransaction records."""
    batch = batch_store.get(batch_id)
    if not batch:
        return

    semaphore = asyncio.Semaphore(2)
    mm_client = None
    try:
        async with AsyncSessionLocal() as db:
            creds = await get_latest_credentials(db)
            if creds:
                mm_client = await get_monarch_client(db, creds.id)
    except Exception as e:
        print(f"⚠️ Batch retry {batch_id}: Could not pre-auth Monarch client ({e}), will auth per-item")

    from .services.orchestrator import process_manual_transaction, process_parsed_transaction

    async def _retry_one(item_idx: int):
        async with semaphore:
            item = batch["items"][item_idx]
            failed_tx_id = item.get("failed_tx_id")
            if not failed_tx_id:
                item["status"] = "failed"
                item["error"] = "Missing failed transaction record"
                item["progress"] = 100
                return

            item["status"] = "processing"
            item["step"] = "Retrying..."
            item["progress"] = 10

            async def progress_callback(step_msg, percent=None):
                item["step"] = step_msg
                if percent is not None:
                    item["progress"] = percent

            try:
                async with AsyncSessionLocal() as db:
                    tx = await db.get(FailedTransaction, failed_tx_id)
                    if not tx:
                        raise ValueError("Failed transaction record no longer exists")

                    if tx.parsed_data:
                        retry_data = sanitize_failed_transaction_data(dict(tx.parsed_data))
                        img_hash = tx.image_hash or f"retry_{tx.id}_{uuid.uuid4().hex[:6]}"
                        result = await process_parsed_transaction(
                            data=retry_data,
                            image_hash=img_hash,
                            db=db,
                            progress_callback=progress_callback,
                            user_currency_override=retry_data.get("currency") or tx.user_currency,
                            force_override=True,
                            mm_client=mm_client,
                        )
                    elif tx.source_type == "manual" and tx.manual_data:
                        retry_data = sanitize_failed_transaction_data(dict(tx.manual_data))
                        result = await process_manual_transaction(
                            manual_data=retry_data,
                            db=db,
                            progress_callback=progress_callback,
                            force_override=True,
                            mm_client=mm_client,
                        )
                    elif tx.raw_content:
                        result = await process_transaction(
                            content=tx.raw_content,
                            db=db,
                            progress_callback=progress_callback,
                            user_currency=tx.user_currency,
                            force_override=True,
                            mm_client=mm_client,
                        )
                    else:
                        raise ValueError("No transaction data or image content found to retry")

                    await db.delete(tx)
                    await db.commit()

                item["status"] = "completed"
                item["progress"] = 100
                item["step"] = "Synced to Monarch"
                item["result"] = result
                item.pop("failed_tx_id", None)
            except Exception as e:
                err_msg = getattr(e, "detail", str(e))
                try:
                    async with AsyncSessionLocal() as db:
                        tx = await db.get(FailedTransaction, failed_tx_id)
                        if tx:
                            tx.retry_count = (tx.retry_count or 0) + 1
                            tx.error_message = str(err_msg)
                            await db.commit()
                except Exception:
                    pass
                item["status"] = "failed"
                item["progress"] = 100
                item["error"] = str(err_msg)

    await asyncio.gather(*[_retry_one(idx) for idx in indices_to_retry], return_exceptions=True)

    items = batch["items"]
    all_done = all(it["status"] in ("completed", "duplicate", "failed") for it in items)
    if all_done:
        failed_count = sum(1 for it in items if it["status"] == "failed")
        if failed_count == len(items):
            batch["status"] = "failed"
        elif failed_count > 0:
            batch["status"] = "completed_with_errors"
        else:
            batch["status"] = "completed"


@app.post("/batch/{batch_id}/retry-failed")
async def batch_retry_failed(batch_id: str, background_tasks: BackgroundTasks):
    """
    Retry all failed items in a batch.
    """
    batch = batch_store.get(batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")

    failed_items = [it for it in batch["items"] if it["status"] == "failed"]
    if not failed_items:
        return {"status": "ok", "message": "No failed items to retry"}

    # For retries, we rely on FailedTransaction records since we don't keep image bytes in batch_store
    indices_to_retry = []
    for item in failed_items:
        failed_tx_id = item.get("failed_tx_id")
        if failed_tx_id:
            item["status"] = "queued"
            item["step"] = "Retrying..."
            item["progress"] = 0
            if "error" in item:
                del item["error"]
            indices_to_retry.append(item["index"])

    retried = len(indices_to_retry)
    if retried > 0:
        batch["status"] = "processing"
        background_tasks.add_task(_retry_batch_failed_background, batch_id, indices_to_retry)

    return {"status": "ok", "retried": retried}


@app.post("/batch/{batch_id}/item/{item_index}/force")
async def batch_item_force(batch_id: str, item_index: int, db: AsyncSession = Depends(get_db)):
    """
    Force submit a duplicate item in a batch to Monarch Money.
    """
    batch = batch_store.get(batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")
    if item_index >= len(batch["items"]):
        raise HTTPException(status_code=404, detail="Item not found")

    item = batch["items"][item_index]
    dup_data = item.get("result", {}).get("data", {})
    if not dup_data:
        raise HTTPException(status_code=400, detail="No transaction data to force submit")

    from .services.orchestrator import process_parsed_transaction
    img_hash = f"forced_{batch_id}_{item_index}_{uuid.uuid4().hex[:6]}"

    result = await process_parsed_transaction(
        data=dict(dup_data),
        image_hash=img_hash,
        db=db,
        user_currency_override=batch.get("currency"),
        force_override=True
    )

    item["status"] = "completed"
    item["result"] = result
    item["step"] = "Synced to Monarch (Forced)"
    item["progress"] = 100

    return {"status": "ok", "result": result}



LOADING_HTML = """
<html>
    <head>
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <link rel="manifest" href="/manifest.json">
        <link rel="icon" type="image/png" href="/logo-v2.png">
        <link rel="apple-touch-icon" href="/logo-v2.png">
        <title>💶 Monarch Money Bridge</title>
        <link rel="preconnect" href="https://fonts.googleapis.com">
        <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
        <link href="https://fonts.googleapis.com/css2?family=Sriracha&display=swap" rel="stylesheet">
        <script src="https://cdn.jsdelivr.net/npm/canvas-confetti@1.6.0/dist/confetti.browser.min.js"></script>
        <style>
            * { box-sizing: border-box; }
            body { 
                font-family: 'Sriracha', cursive;  
                padding: 2rem; 
                text-align: center; 
                background-color: #064e3b;
                background: radial-gradient(circle at 20% 20%, rgba(52, 211, 153, 0.25) 0%, transparent 40%), radial-gradient(circle at 80% 80%, rgba(16, 185, 129, 0.2) 0%, transparent 40%), linear-gradient(135deg, #064e3b 0%, #065f46 25%, #047857 50%, #059669 75%, #10b981 100%);
                background-attachment: fixed;
                min-height: 100vh;
                min-height: 100dvh;
                display: flex;
                flex-direction: column;
                align-items: center;
                justify-content: center;
                margin: 0;
                color: #333;
            }
            .card { 
                background: linear-gradient(135deg, #fcc5a7 0%, #fcc5a7 100%);
                padding: 2.5rem;
                border-radius: 20px;
                box-shadow: 0 10px 25px rgba(0,0,0,0.2);
                max-width: 500px;
                width: 100%;
                backdrop-filter: blur(10px);
                display: none; /* Hidden by default */
                flex-direction: column;
                align-items: center;
                position: relative;
            }
            #resultCard {
                background: linear-gradient(135deg, #fce4dc 0%, #f7c9bc 100%);
                padding: 1.75rem;
                border-radius: 20px;
                box-shadow: 0 10px 30px rgba(0,0,0,0.3);
                max-width: 440px;
                width: 95%;
                box-sizing: border-box;
                margin: auto;
            }
            .deep-link-menu {
                position: absolute;
                top: 20px;
                right: 20px;
                z-index: 50;
            }

            /* Hamburger Button */
            .hamburger-btn {
                background: rgba(255, 255, 255, 0.25);
                border: 1px solid rgba(255, 255, 255, 0.15);
                cursor: pointer;
                display: flex;
                flex-direction: column;
                justify-content: center;
                align-items: center;
                gap: 5px;
                width: 42px;
                height: 42px;
                border-radius: 50%;
                transition: all 0.3s cubic-bezier(0.4, 0, 0.2, 1);
                position: relative;
                z-index: 100;
                padding: 0;
                box-sizing: border-box;
                box-shadow: 0 4px 12px rgba(0, 0, 0, 0.05);
            }

            .hamburger-btn:hover {
                background: rgba(255, 255, 255, 0.45);
                transform: scale(1.05);
                box-shadow: 0 6px 16px rgba(0, 0, 0, 0.1);
            }

            .hamburger-btn:active {
                transform: scale(0.95);
            }

            .hamburger-bar {
                display: block;
                width: 20px;
                height: 2px;
                background-color: #d35400;
                border-radius: 2px;
                transition: all 0.3s cubic-bezier(0.4, 0, 0.2, 1);
            }

            /* Animate Hamburger to X */
            .hamburger-btn.open .hamburger-bar:nth-child(1) {
                transform: translateY(7px) rotate(45deg);
                background-color: #059669;
            }

            .hamburger-btn.open .hamburger-bar:nth-child(2) {
                opacity: 0;
                transform: scale(0);
            }

            .hamburger-btn.open .hamburger-bar:nth-child(3) {
                transform: translateY(-7px) rotate(-45deg);
                background-color: #059669;
            }

            .deep-link-dropdown {
                display: none;
                position: absolute;
                right: 0;
                top: calc(100% + 8px);
                background: rgba(255, 255, 255, 0.95);
                backdrop-filter: blur(10px);
                -webkit-backdrop-filter: blur(10px);
                border-radius: 16px;
                box-shadow: 0 10px 30px rgba(0, 0, 0, 0.15);
                width: 200px;
                overflow: hidden;
                flex-direction: column;
                text-align: left;
                border: 1px solid rgba(255, 255, 255, 0.2);
                z-index: 99;
            }

            .deep-link-item {
                padding: 12px 18px;
                text-decoration: none;
                color: #333;
                display: flex;
                align-items: center;
                gap: 10px;
                font-size: 0.95rem;
                transition: all 0.25s ease;
            }

            .menu-divider {
                height: 1.5px;
                background-color: rgba(5, 150, 105, 0.25);
                margin: 6px 12px;
                border: none;
                border-radius: 1px;
            }

            .deep-link-item:hover {
                background: #ecfdf5;
                color: #059669;
                padding-left: 24px;
            }

            /* History Table Styles (Flex-based list) */
            .history-list {
                width: 100%;
                margin-top: 1rem;
            }
            .history-header {
                display: flex;
                justify-content: space-between;
                font-weight: bold;
                color: #d35400;
                border-bottom: 2px solid #fcc5a7;
                padding: 12px 8px;
                font-size: 0.9rem;
            }
            .history-header-merchant { flex: 2; text-align: left; }
            .history-header-amount { flex: 1; text-align: right; margin-right: 12px; }
            .history-header-date { flex: 1; text-align: center; max-width: 90px; }
            .history-header-action {
                display: none;
                width: 28px;
                margin-left: 10px;
                flex-shrink: 0;
            }

            .history-row-wrapper {
                position: relative;
                overflow: visible;
                width: 100%;
                transition: transform 0.15s ease-out;
                box-sizing: border-box;
                background: transparent;
                border-bottom: 1px solid #fcc5a7;
            }
            .history-row-wrapper:last-child {
                border-bottom: none;
            }
            .history-row-delete-btn {
                position: absolute;
                right: -80px;
                top: 0;
                bottom: 0;
                width: 80px;
                background: linear-gradient(135deg, #ef4444 0%, #b91c1c 100%);
                color: white;
                display: flex;
                align-items: center;
                justify-content: center;
                font-weight: bold;
                font-size: 0.85rem;
                cursor: pointer;
                box-sizing: border-box;
            }

            .history-row-content {
                width: 100%;
                display: flex;
                justify-content: space-between;
                align-items: center;
                padding: 12px 8px;
                background: transparent;
                box-sizing: border-box;
                font-size: 0.9rem;
            }

            .history-desktop-delete-btn {
                display: none;
                background: rgba(239, 68, 68, 0.12);
                color: #dc2626;
                border: 1px solid rgba(239, 68, 68, 0.3);
                border-radius: 6px;
                padding: 4px 6px;
                cursor: pointer;
                line-height: 1;
                align-items: center;
                justify-content: center;
                transition: all 0.15s ease;
                margin-left: 10px;
                flex-shrink: 0;
                width: 28px;
                height: 28px;
                box-sizing: border-box;
            }

            .history-desktop-delete-btn:hover {
                background: #ef4444;
                color: #ffffff;
                border-color: #dc2626;
                transform: scale(1.08);
            }
            
            @media (hover: hover) {
                .history-row-wrapper:hover {
                    background: rgba(255, 255, 255, 0.15);
                }
            }

            @media (min-width: 601px), (hover: hover) and (pointer: fine) {
                .history-header-action {
                    display: block;
                }
                .history-desktop-delete-btn {
                    display: inline-flex;
                }
            }

            .history-row-wrapper.swiped {
                transform: translateX(-80px);
            }

            .amount-green {
                color: #16a34a;
                font-weight: bold;
            }

            .amount-red {
                color: #dc2626;
                font-weight: bold;
            }
            .title { font-weight: bold; font-size: 1.5rem; margin-top: 0; margin-bottom: 1rem; color: #047857; }
            .btn { 
                background: linear-gradient(135deg, #10b981 0%, #059669 50%, #047857 100%); 
                color: #fff; 
                padding: 0.8rem 2rem; 
                border-radius: 50px; 
                text-decoration: none; 
                display: inline-block; 
                margin-top: 1.5rem; 
                cursor: pointer; 
                border: none;
                font-size: 1rem;
                font-weight: bold;
                box-shadow: 0 4px 15px rgba(5, 150, 105, 0.35);
                transition: transform 0.2s, box-shadow 0.2s;
                font-family: inherit;
            }
            #resultCard .btn {
                font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
            }
            .btn:hover { transform: translateY(-2px); box-shadow: 0 6px 20px rgba(5, 150, 105, 0.45); }
            .detail-row { display: flex; justify-content: space-between; align-items: center; margin: 0.25rem auto; border-bottom: 1px solid #eee; padding-bottom: 0.25rem; width: 100%; gap: 1rem; }
            .label { color: #666; }
            .value { font-weight: 600; text-align: right; }

            /* Editable date pill */
            .date-pill {
                font-weight: 600;
                color: #059669;
                cursor: pointer;
                border-bottom: 2px dashed #059669;
                padding-bottom: 1px;
                display: inline-flex;
                align-items: center;
                gap: 4px;
                transition: color 0.2s, border-color 0.2s;
                user-select: none;
            }
            .date-pill:hover { color: #047857; border-color: #047857; }
            .date-pill.updating { opacity: 0.5; pointer-events: none; }
            
            /* Editable category pill */
            .category-pill {
                font-weight: 600;
                color: #059669;
                cursor: pointer;
                border-bottom: 2px dashed #059669;
                padding-bottom: 1px;
                display: inline-flex;
                align-items: center;
                gap: 4px;
                transition: color 0.2s, border-color 0.2s;
                user-select: none;
            }
            .category-pill:hover { color: #047857; border-color: #047857; }
            .category-pill.updating { opacity: 0.5; pointer-events: none; }

            #datePicker {
                position: absolute;
                opacity: 0;
                pointer-events: none;
                width: 0;
                height: 0;
            }
            
            /* Mobile Optimizations */
            @media (max-width: 480px) {
                body {
                    padding: 1rem;
                }
            }
            
            /* Loading Animation */
            #loadingOverlay {
                display: flex; 
                position: fixed; 
                top: 0; left: 0; 
                width: 100%; height: 100%; 
                z-index: 1000; 
                justify-content: center; 
                align-items: center; 
                flex-direction: column;
            }
            .bouncer { font-size: 4rem; animation: bounce 1s infinite alternate; }
            #loadingTitle { color: #fff; margin-top: 20px; font-size: 1rem; }
            #loadingOverlay p { color: #ddd; }
            
            @keyframes bounce {
                from { transform: translateY(0); }
                to { transform: translateY(-20px) rotate(5deg); }
            }
            
            /* Error State */
            .error-text { color: #e53e3e; font-weight: bold; font-size: 1.5rem; }
            /* Progress Bar */
            .progress-container {
                width: 100%;
                background-color: #e0e7ff;
                border-radius: 9999px;
                height: 8px;
                margin-bottom: 20px;
                overflow: hidden;
                max-width: 300px;
            }
            .progress-bar {
                height: 100%;
                background-color: #4f46e5;
                width: 0%;
                transition: width 0.5s ease-out;
                border-radius: 9999px;
            }
            
            @keyframes spin {
                from { transform: rotate(0deg); }
                to { transform: rotate(360deg); }
            }

            .spinning-emoji {
                display: inline-block;
                animation: spin 2s linear infinite;
                font-size: 30px;
                margin-left: 10px;
                vertical-align: middle;
            }

            #detailsContainer {
                background: rgba(255, 255, 255, 0.75);
                border-radius: 12px;
                padding: 0.75rem 1rem;
                width: 100%;
                margin-top: 0;
                margin-bottom: 1rem;
                box-sizing: border-box;
                text-align: left;
                border: none;
                box-shadow: none;
            }

            #resultCard .title {
                font-size: 1.3rem;
                font-weight: bold;
                color: #4a4a4a;
                margin-top: 0;
                margin-bottom: 1rem;
                text-align: center;
                font-family: 'Sriracha', cursive;
            }

            #resultCard .detail-row {
                display: flex;
                justify-content: space-between;
                align-items: center;
                border-bottom: 1px solid #eee;
                padding: 6px 0;
                margin: 0;
                width: 100%;
                gap: 0.5rem;
            }

            #resultCard .detail-row:last-child {
                border-bottom: none;
            }

            #resultCard .label {
                color: #666;
                font-size: 0.9rem;
            }

            #resultCard .value {
                font-weight: 600;
                text-align: right;
                color: #1f2937;
            }

            /* Toast Notification */
            .toast {
                visibility: hidden;
                min-width: 250px;
                background-color: #333;
                color: #fff;
                text-align: center;
                border-radius: 8px;
                padding: 12px;
                position: fixed;
                z-index: 3500;
                left: 50%;
                bottom: 30px;
                transform: translateX(-50%);
                font-size: 0.95rem;
                box-shadow: 0 4px 12px rgba(0,0,0,0.3);
                opacity: 0;
                transition: opacity 0.3s, bottom 0.3s;
            }

            .toast.show {
                visibility: visible;
                opacity: 1;
                bottom: 50px;
            }
            
            .toast.success { background-color: #be185d; }
            .toast.error { background-color: #9f1239; }

            /* Failed Transactions Styles */
            .failed-badge {
                background: #ef4444;
                color: white;
                border-radius: 999px;
                font-size: 0.75rem;
                padding: 2px 7px;
                font-weight: bold;
                margin-left: 5px;
            }
            .failed-item-card {
                background: rgba(255, 255, 255, 0.92);
                border: 1px solid rgba(239, 68, 68, 0.25);
                border-radius: 12px;
                padding: 12px 14px;
                margin-bottom: 10px;
                box-shadow: 0 2px 6px rgba(0, 0, 0, 0.05);
                transition: all 0.2s ease;
                text-align: left;
            }
            .failed-item-card:hover {
                background: #ffffff;
                box-shadow: 0 4px 10px rgba(0, 0, 0, 0.08);
            }
            .failed-item-header {
                display: flex;
                justify-content: space-between;
                align-items: center;
                margin-bottom: 4px;
            }
            .failed-item-merchant {
                font-weight: bold;
                color: #1f2937;
                font-size: 0.95rem;
                display: flex;
                align-items: center;
                gap: 6px;
            }
            .failed-item-amount {
                font-weight: bold;
                color: #b91c1c;
                font-size: 0.95rem;
            }
            .failed-error-banner {
                background: #fee2e2;
                color: #991b1b;
                border-radius: 6px;
                padding: 6px 10px;
                font-size: 0.78rem;
                margin: 6px 0;
                line-height: 1.3;
                word-break: break-word;
            }
            .failed-item-actions {
                display: flex;
                justify-content: space-between;
                align-items: center;
                margin-top: 8px;
            }
            .failed-meta {
                font-size: 0.75rem;
                color: #6b7280;
            }
            .failed-btn-group {
                display: flex;
                gap: 6px;
            }
            .btn-failed-retry {
                background: #4f46e5;
                color: white;
                border: none;
                padding: 4px 10px;
                border-radius: 6px;
                font-size: 0.8rem;
                cursor: pointer;
                font-weight: bold;
                transition: background 0.15s;
            }
            .btn-failed-retry:hover { background: #4338ca; }
            .btn-failed-edit {
                background: #f3f4f6;
                color: #374151;
                border: 1px solid #d1d5db;
                padding: 4px 8px;
                border-radius: 6px;
                font-size: 0.8rem;
                cursor: pointer;
            }
            .btn-failed-edit:hover { background: #e5e7eb; }
            .btn-failed-del {
                background: #fee2e2;
                color: #991b1b;
                border: 1px solid #fecaca;
                padding: 4px 8px;
                border-radius: 6px;
                font-size: 0.8rem;
                cursor: pointer;
            }
            .btn-failed-del:hover { background: #fca5a5; }
        </style>
    </head>
    <body>
        <!-- Loading State (Visible initially) -->
        <div id="loadingOverlay">
            <img src="/elf.gif" alt="Dancing Elf" style="height: 120px; margin-bottom: 20px;">
            
            <!-- Progress Bar -->
            <div class="progress-container" id="progressContainer">
                <div class="progress-bar" id="progressBar"></div>
            </div>
            <h4 id="loadingTitle">Our AI Elves are hard at work! <span class="spinning-emoji">🧙‍♂️</span></h4>
            <p id="loadingSubtitle">Our AI elves are reading your receipt! 🧙‍♂️</p>
        </div>
        
        <!-- Success/duplicate/Error Card (Hidden initially) -->
        <div id="resultCard" class="card">
            <!-- Deep Link & Nav Menu -->
            <div class="deep-link-menu">
                <button class="hamburger-btn" id="deepLinkTrigger" title="Menu" aria-label="Toggle Menu">
                    <span class="hamburger-bar"></span>
                    <span class="hamburger-bar"></span>
                    <span class="hamburger-bar"></span>
                </button>
                <div class="deep-link-dropdown" id="deepLinkDropdown">
                    <a href="#" id="historyLogLink" class="deep-link-item">
                        <span style="font-size: 1.1rem; display: inline-block; width: 20px; text-align: center;">📜</span>
                        <span>History Log</span>
                    </a>
                    <a href="#" id="manageStarredLink" class="deep-link-item" onclick="openManageStarredModal(event)">
                        <span style="font-size: 1.1rem; display: inline-block; width: 20px; text-align: center;">⭐</span>
                        <span>Starred Merchants</span>
                    </a>
                    <a href="#" id="failedTxnsLink" class="deep-link-item" onclick="openFailedModal(event)">
                        <span style="font-size: 1.1rem; display: inline-block; width: 20px; text-align: center;">⚠️</span>
                        <span style="flex: 1;">Failed Txns</span>
                        <span id="failedBadge" style="display:none; background:#ef4444; color:white; border-radius:999px; font-size:0.75rem; padding:2px 7px; font-weight:bold; margin-left:5px;">0</span>
                    </a>
                    <div class="menu-divider"></div>
                    <a href="/spending" class="deep-link-item">
                        <span style="font-size: 1.1rem; display: inline-block; width: 20px; text-align: center;">📊</span>
                        <span>Spending</span>
                    </a>
                    <a href="/fire" class="deep-link-item">
                        <span style="font-size: 1.1rem; display: inline-block; width: 20px; text-align: center;">🔥</span>
                        <span>FIRE Dashboard</span>
                    </a>
                    <a href="intent://transactions?isPending=true#Intent;scheme=monarchmoney;package=com.monarchmoney.mobile;S.browser_fallback_url=https%3A%2F%2Fapp.monarch.com%2Ftransactions%3FisPending%3Dtrue;end"
                        target="_blank" class="deep-link-item">
                        <span style="font-size: 1.1rem; display: inline-block; width: 20px; text-align: center;">⏳</span>
                        <span>Pending Txns</span>
                    </a>
                    <div class="menu-divider"></div>
                    <a href="#" id="updateAppLink" class="deep-link-item">
                        <span style="font-size: 1.1rem; display: inline-block; width: 20px; text-align: center;">🔄</span>
                        <span>Update App</span>
                    </a>
                </div>
            </div>
            <div id="cardIcon" style="font-size: 2.8rem; margin-bottom: 0.2rem; text-align: center;">🎉</div>
            <p id="cardTitle" class="title">Transaction Processed</p>
            
            <div id="detailsContainer">
                <div class="detail-row">
                    <span class="label">Merchant</span>
                    <div style="display: flex; align-items: center; gap: 8px; justify-content: flex-end;">
                        <button id="starMerchantBtn" onclick="toggleProcessedMerchantStar()" title="Star this merchant" style="background: none; border: none; font-size: 1.3rem; cursor: pointer; padding: 0; line-height: 1;">☆</button>
                        <span id="merchantValue" class="value" style="color: #1f2937;">--</span>
                    </div>
                </div>
                <div class="detail-row">
                    <span class="label">Amount</span>
                    <span id="amountValue" class="value" style="text-align: right;">--</span>
                </div>

                <div class="detail-row" style="position: relative;">
                    <span class="label">Date</span>
                    <span id="dateValue" class="value date-pill" title="Tap to correct date" onclick="openDatePicker()">--</span>
                    <input type="date" id="datePicker" aria-label="Date picker" style="position: absolute; opacity: 0; pointer-events: none; width: 0; height: 0;">
                </div>
                <div class="detail-row" style="position: relative;">
                    <span class="label">Category</span>
                    <span id="categoryValue" class="value category-pill" title="Tap to change category" onclick="openCategorySelector()">--</span>
                    <select id="inlineCategorySelect" style="display: none; font-size: 0.9rem; padding: 4px; border-radius: 6px; border: 1px solid #d1d5db; background: white; max-width: 180px;" aria-label="Category selector"></select>
                </div>
                <div class="detail-row">
                    <span class="label">Added to</span>
                    <span id="accountValue" class="value" style="color: #374151;">__MM_ACCOUNT__</span>
                </div>
            </div>

            <!-- Historical name legend — shown only when used_historical_name is true -->
            <div id="historicalLegend" style="display:none; font-size:0.75rem; color:#677ae3; font-style:italic; margin-bottom:0.75rem; text-align:center;">💜 matched from history</div>
            
            <!-- Duplicate Warning Notice -->
            <div id="duplicateNotice" style="display:none; margin-bottom:1rem; padding:0.6rem; background:#fef3c7; color:#92400e; border-radius:8px; font-size:0.85rem; border:1px solid #fde68a; text-align:center; width: 100%; box-sizing: border-box;">
                ⚠️ <strong>Duplicate Detected:</strong> This receipt was already imported into Monarch.
            </div>

            <div id="errorContainer" style="display:none; text-align: center;">
                <p id="errorMessage" style="color: #b91c1c; font-weight: bold; margin: 1rem 0; font-size: 1.05rem;"></p>
                <div style="margin-top: 0.8rem; padding: 0.75rem; background: #fff3cd; color: #856404; border-radius: 10px; font-size: 0.88rem; border: 1px solid #ffeeba; line-height: 1.4;">
                    💾 <strong>Saved to Failed Transactions!</strong><br>
                    You can retry it now or at a later time from the menu.
                </div>
            </div>
            
            <div id="successActions" style="display: flex; gap: 8px; width: 100%; justify-content: center; margin-top: 1rem; flex-wrap: wrap;">
                <button id="editMappingBtn" onclick="openMappingModal()" style="flex: 1; min-width: 110px; background: linear-gradient(to right, #fcad03, #f76b1c); color: white; border: none; padding: 8px 12px; border-radius: 8px; cursor: pointer; font-weight: bold; font-size: 0.9rem;">Edit Mapping</button>
                <button id="forceSubmitBtn" onclick="forceSubmit()" style="display:none; flex: 1; min-width: 110px; background: linear-gradient(to right, #ef4444, #b91c1c); color: white; border: none; padding: 8px 12px; border-radius: 8px; cursor: pointer; font-weight: bold; font-size: 0.9rem;">⚡ Force Sync</button>
                <a href="/" style="flex: 1; min-width: 100px; background: #4b5563; color: white; border: none; padding: 8px 12px; border-radius: 8px; cursor: pointer; font-weight: bold; font-size: 0.9rem; text-decoration: none; text-align: center; display: inline-flex; align-items: center; justify-content: center;">Return 🏡</a>
            </div>

            <div id="errorActions" style="display: none; gap: 8px; width: 100%; justify-content: center; margin-top: 1rem; flex-wrap: wrap;">
                <button id="retryErrorBtn" onclick="forceSubmit()" style="flex: 1; min-width: 120px; background: linear-gradient(to right, #4f46e5, #7c3aed); color: white; border: none; padding: 8px 12px; border-radius: 8px; cursor: pointer; font-weight: bold; font-size: 0.9rem;">🔄 Retry Now</button>
                <button id="viewFailedBtn" onclick="openFailedModal(event)" style="flex: 1; min-width: 140px; background: linear-gradient(to right, #e11d48, #be123c); color: white; border: none; padding: 8px 12px; border-radius: 8px; cursor: pointer; font-weight: bold; font-size: 0.9rem;">⚠️ View Failed Txns</button>
                <a href="/" style="flex: 1; min-width: 100px; background: #4b5563; color: white; border: none; padding: 8px 12px; border-radius: 8px; cursor: pointer; font-weight: bold; font-size: 0.9rem; text-decoration: none; text-align: center; display: inline-flex; align-items: center; justify-content: center;">Return 🏡</a>
            </div>
            <footer style="margin-top: 1.5rem; padding-top: 1rem; border-top: 1px solid rgba(5, 150, 105, 0.1); display: flex; flex-direction: column; align-items: center; gap: 6px; width: 100%;">
                <a href="https://www.egodevnull.com" target="_blank" rel="noopener noreferrer" style="text-decoration: none;">
                    <div class="footer-brand" style="font-family: 'Inter', system-ui, -apple-system, sans-serif; font-weight: 700; font-size: 0.95rem; color: #112217;">ego<span style="color: #047857;">dev</span>null</div>
                </a>
                <div style="font-size: 0.82rem; color: #666; text-align: center;">
                    <span style="font-style: italic;">v2.13 · 20261218.1241</span> &copy; 2026 Tom Olick
                </div>
            </footer>
        </div>

        <!-- Mapping Modal -->
        <div id="mappingModal" style="display:none; position: fixed; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.5); z-index: 2000; justify-content: center; align-items: center;">
            <div class="card" style="display: flex; width: 90%; max-width: 380px; padding: 1.5rem;">
                <h3 style="margin-top: 0; color: #374151;">Edit Mapping</h3>
                
                <div style="width: 100%; text-align: left; margin-bottom: 1rem;">
                    <label style="font-size: 0.8rem; color: #6b7280; display: block; margin-bottom: 4px;">Receipt Merchant (case insensitive)</label>
                    <input type="text" id="mapReceiptMerchant" readonly style="width: 100%; padding: 8px; border: 1px solid #e5e7eb; border-radius: 6px; background: #f3f4f6; color: #6b7280;">
                </div>

                <div style="width: 100%; text-align: left; margin-bottom: 1rem;">
                    <label style="font-size: 0.8rem; color: #6b7280; display: block; margin-bottom: 4px;">Monarch Merchant Name</label>
                    <input type="text" id="mapMonarchMerchant" style="width: 100%; padding: 8px; border: 1px solid #d1d5db; border-radius: 6px;">
                </div>

                <div style="width: 100%; text-align: left; margin-bottom: 1.5rem;">
                    <label style="font-size: 0.8rem; color: #6b7280; display: block; margin-bottom: 4px;">Category</label>
                    <select id="mapCategory" style="width: 100%; padding: 8px; border: 1px solid #d1d5db; border-radius: 6px; background: white;">
                        <option value="">Loading categories...</option>
                    </select>
                </div>

                <div style="display: flex; gap: 10px; width: 100%;">
                    <button onclick="deleteMapping()" id="deleteMappingBtn" style="padding: 8px 16px; border: 1px solid #fee2e2; background: #fee2e2; border-radius: 6px; cursor: pointer; color: #991b1b; display: none;">Delete</button>
                    <div style="display: flex; gap: 10px; margin-left: auto;">
                        <button onclick="closeMappingModal()" style="padding: 8px 16px; border: 1px solid #d1d5db; background: white; border-radius: 6px; cursor: pointer; color: #374151;">Cancel</button>
                        <button onclick="saveMapping()" style="padding: 8px 16px; border: none; background: #4f46e5; color: white; border-radius: 6px; cursor: pointer;">Save</button>
                    </div>
                </div>
            </div>
        </div>

        <!-- Delete Confirmation Modal -->
        <div id="deleteConfirmModal" style="display:none; position: fixed; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.5); z-index: 2001; justify-content: center; align-items: center;">
            <div class="card" style="display: flex; max-width: 350px; padding: 2rem; text-align: center;">
                <div style="font-size: 3rem; margin-bottom: 1rem;">🗑️</div>
                <h3 style="margin-top: 0; color: #1f2937; margin-bottom: 0.5rem;">Delete Mapping?</h3>
                <p style="color: #6b7280; margin-bottom: 1.5rem;">Are you sure you want to delete this mapping rule? Future transactions from this merchant will not be auto-mapped.</p>
                
                <div style="display: flex; gap: 10px; width: 100%; justify-content: center;">
                    <button onclick="closeDeleteConfirm()" style="padding: 8px 16px; border: 1px solid #d1d5db; background: white; border-radius: 6px; cursor: pointer; color: #374151;">Cancel</button>
                    <button onclick="confirmDeleteMapping()" style="padding: 8px 16px; border: none; background: #ef4444; color: white; border-radius: 6px; cursor: pointer;">Delete</button>
                </div>
            </div>
        </div>

        <!-- Toast Notification -->
        <div id="toast" class="toast">Mapping saved!</div>

        <!-- History Log Modal -->
        <div id="historyModal"
            style="display:none; position:fixed; top:0; left:0; width:100%; height:100%; background:rgba(0,0,0,0.5); z-index:2500; justify-content:center; align-items:center;">
            <div style="position:relative; margin: 1rem; max-width: 600px; width: 95%; background: linear-gradient(135deg, #f5d6cd 0%, #e2b4a7 100%); border-radius: 20px; padding: 2rem; box-shadow: 0 10px 25px rgba(0,0,0,0.2); box-sizing: border-box;">
                <span id="closeHistoryModal"
                    style="position:absolute; top: 15px; right: 20px; font-size: 1.5rem; cursor: pointer; color: #aaa;">&times;</span>
                <h2
                    style="color: #4a4a4a; margin-top: 0; display: flex; align-items: center; gap: 10px; font-size: 1.8rem; justify-content: center; font-family: 'Sriracha', cursive;">
                    📜 History Log</h2>

                <div id="historyTableContainer"
                    style="overflow-x: hidden; margin-top: 1rem; max-height: 400px; overflow-y: auto;">
                    <div class="history-header">
                        <div class="history-header-merchant">Merchant</div>
                        <div class="history-header-amount">Amount</div>
                        <div class="history-header-date">Date</div>
                        <div class="history-header-action"></div>
                    </div>
                    <div id="historyTableBody">
                        <!-- Loaded dynamically -->
                    </div>
                    <div id="historyLoading" style="text-align: center; padding: 2rem 0; color: #666;">
                        Loading transactions... ⏳
                    </div>
                    <div id="historyNoData" style="display: none; text-align: center; padding: 2rem 0; color: #666;">
                        No transactions processed yet. 📂
                    </div>
                </div>
            </div>
        </div>

        <!-- Failed Transactions Modal -->
        <div id="failedModal"
            style="display:none; position:fixed; top:0; left:0; width:100%; height:100%; background:rgba(0,0,0,0.5); z-index:2500; justify-content:center; align-items:center;">
            <div style="position:relative; margin: 1rem; max-width: 650px; width: 95%; background: linear-gradient(135deg, #fce4dc 0%, #f7c9bc 100%); border-radius: 20px; padding: 2rem; box-shadow: 0 10px 25px rgba(0,0,0,0.2); box-sizing: border-box;">
                <span id="closeFailedModal"
                    style="position:absolute; top: 15px; right: 20px; font-size: 1.5rem; cursor: pointer; color: #aaa;">&times;</span>
                <div style="display:flex; align-items:center; justify-content:space-between; margin-bottom: 1rem; flex-wrap:wrap; gap:10px;">
                    <h2 style="color: #4a4a4a; margin: 0; display: flex; align-items: center; gap: 8px; font-size: 1.6rem; font-family: 'Sriracha', cursive;">
                        ⚠️ Failed Transactions <span id="failedModalCount" style="font-size: 0.9rem; background: #e53e3e; color: white; border-radius: 999px; padding: 2px 8px; font-family: sans-serif;">0</span>
                    </h2>
                    <div style="display: flex; gap: 8px; margin-right: 28px;">
                        <button id="retryAllFailedBtn" onclick="retryAllFailedTxns()" style="background: linear-gradient(135deg, #4f46e5 0%, #7c3aed 100%); color: white; border: none; padding: 6px 12px; border-radius: 8px; cursor: pointer; font-size: 0.85rem; font-family: inherit; display: flex; align-items: center; gap: 4px;">
                            <span>🔄 Retry All</span>
                        </button>
                        <button id="clearAllFailedBtn" onclick="clearAllFailedTxns()" style="background: rgba(239, 68, 68, 0.15); color: #b91c1c; border: 1px solid rgba(239, 68, 68, 0.3); padding: 6px 12px; border-radius: 8px; cursor: pointer; font-size: 0.85rem; font-family: inherit;">
                            <span>🗑️ Clear All</span>
                        </button>
                    </div>
                </div>

                <div id="failedTableContainer"
                    style="overflow-x: hidden; margin-top: 0.5rem; max-height: 420px; overflow-y: auto;">
                    <div id="failedTableBody">
                        <!-- Loaded dynamically -->
                    </div>
                    <div id="failedLoading" style="text-align: center; padding: 2rem 0; color: #666;">
                        Loading failed transactions... ⏳
                    </div>
                    <div id="failedNoData" style="display: none; text-align: center; padding: 2rem 0; color: #666;">
                        No failed transactions! All clear 🎉
                    </div>
                </div>
            </div>
        </div>

        <!-- Edit Failed Transaction Modal -->
        <div id="editFailedModal" style="display:none; position: fixed; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.5); z-index: 3000; justify-content: center; align-items: center;">
            <div class="card" style="display: flex; width: 90%; max-width: 400px; padding: 1.5rem; background: #fff; border-radius: 16px;">
                <h3 style="margin-top: 0; color: #374151; font-family: 'Sriracha', cursive;">✏️ Edit Failed Transaction</h3>
                <input type="hidden" id="editFailedId">
                
                <div style="width: 100%; text-align: left; margin-bottom: 0.8rem;">
                    <label style="font-size: 0.8rem; color: #6b7280; display: block; margin-bottom: 3px;">Merchant Name</label>
                    <input type="text" id="editFailedMerchant" style="width: 100%; padding: 8px; border: 1px solid #d1d5db; border-radius: 6px; box-sizing: border-box;">
                </div>

                <div style="width: 100%; display: flex; gap: 10px; margin-bottom: 0.8rem;">
                    <div style="flex: 1; text-align: left;">
                        <label style="font-size: 0.8rem; color: #6b7280; display: block; margin-bottom: 3px;">Amount</label>
                        <input type="number" step="0.01" id="editFailedAmount" style="width: 100%; padding: 8px; border: 1px solid #d1d5db; border-radius: 6px; box-sizing: border-box;">
                    </div>
                    <div style="width: 100px; text-align: left;">
                        <label style="font-size: 0.8rem; color: #6b7280; display: block; margin-bottom: 3px;">Currency</label>
                        <select id="editFailedCurrency" style="width: 100%; padding: 8px; border: 1px solid #d1d5db; border-radius: 6px; background: white; box-sizing: border-box;">
                            <option value="EUR">EUR</option>
                            <option value="USD">USD</option>
                            <option value="GBP">GBP</option>
                            <option value="JPY">JPY</option>
                            <option value="CZK">CZK</option>
                            <option value="HUF">HUF</option>
                        </select>
                    </div>
                </div>

                <div style="width: 100%; text-align: left; margin-bottom: 0.8rem;">
                    <label style="font-size: 0.8rem; color: #6b7280; display: block; margin-bottom: 3px;">Date</label>
                    <input type="date" id="editFailedDate" style="width: 100%; padding: 8px; border: 1px solid #d1d5db; border-radius: 6px; box-sizing: border-box;">
                </div>

                <div style="width: 100%; text-align: left; margin-bottom: 0.8rem;">
                    <label style="font-size: 0.8rem; color: #6b7280; display: block; margin-bottom: 3px;">Category</label>
                    <select id="editFailedCategory" style="width: 100%; padding: 8px; border: 1px solid #d1d5db; border-radius: 6px; background: white; box-sizing: border-box;">
                        <option value="">Select Category (Optional)</option>
                    </select>
                </div>

                <div style="width: 100%; display: flex; gap: 1rem; margin-bottom: 1.2rem; align-items: center;">
                    <label style="display: flex; align-items: center; gap: 5px; font-size: 0.85rem; color: #4b5563; cursor: pointer;">
                        <input type="checkbox" id="editFailedIsCredit"> Is Credit?
                    </label>
                    <label style="display: flex; align-items: center; gap: 5px; font-size: 0.85rem; color: #4b5563; cursor: pointer;">
                        <input type="checkbox" id="editFailedIsCash"> Is Cash?
                    </label>
                </div>

                <div style="display: flex; gap: 10px; width: 100%; justify-content: flex-end;">
                    <button onclick="closeEditFailedModal()" style="padding: 8px 16px; border: 1px solid #d1d5db; background: white; border-radius: 6px; cursor: pointer; color: #374151;">Cancel</button>
                    <button onclick="saveAndRetryFailedTx()" style="padding: 8px 16px; border: none; background: #4f46e5; color: white; border-radius: 6px; cursor: pointer;">Save & Retry 🚀</button>
                </div>
            </div>
        </div>

        <!-- Manage Starred Merchants Modal -->
        <div id="manageStarredModal" style="display:none; position: fixed; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.5); z-index: 2500; justify-content: center; align-items: center;">
            <div style="position:relative; margin: 1rem; max-width: 500px; width: 92%; background: linear-gradient(135deg, #ede9fe 0%, #ddd6fe 100%); border-radius: 20px; padding: 1.8rem; box-shadow: 0 10px 25px rgba(0,0,0,0.2); box-sizing: border-box;">
                <span id="closeManageStarredModal" onclick="closeManageStarredModal()" style="position:absolute; top: 15px; right: 20px; font-size: 1.5rem; cursor: pointer; color: #4c1d95; font-weight: bold;">&times;</span>
                <h2 style="color: #4c1d95; margin-top: 0; margin-bottom: 1rem; display: flex; align-items: center; gap: 8px; font-size: 1.5rem; font-family: 'Sriracha', cursive; justify-content: center;">
                    ⭐ Starred Merchants
                </h2>

                <!-- Add Merchant Input -->
                <div style="display: flex; gap: 8px; margin-bottom: 1rem;">
                    <input type="text" id="newMerchantInput" placeholder="New merchant name..." style="flex: 1; height: 42px; padding: 0.5rem 0.8rem; border: 1px solid #8b5cf6; border-radius: 8px; font-size: 0.95rem; box-sizing: border-box; background: white;" onkeydown="if(event.key==='Enter') addNewStarredMerchant()">
                    <button onclick="addNewStarredMerchant()" style="background: linear-gradient(135deg, #7c3aed 0%, #6d28d9 100%); color: white; border: none; padding: 0 16px; border-radius: 8px; cursor: pointer; font-size: 0.95rem; font-weight: bold; height: 42px; display: flex; align-items: center; gap: 4px;">
                        <span>Add ⭐</span>
                    </button>
                </div>

                <!-- Search / Filter Input -->
                <div style="margin-bottom: 0.8rem;">
                    <input type="text" id="searchMerchantsInput" oninput="filterMerchantsList()" placeholder="🔍 Filter merchants..." style="width: 100%; height: 38px; padding: 0.4rem 0.8rem; border: 1px solid rgba(124, 58, 237, 0.4); border-radius: 8px; font-size: 0.9rem; box-sizing: border-box; background: rgba(255,255,255,0.95);">
                </div>

                <!-- Merchants List -->
                <div id="merchantsListContainer" style="max-height: 300px; overflow-y: auto; background: rgba(255,255,255,0.95); border-radius: 12px; padding: 0.5rem; border: 1px solid rgba(124, 58, 237, 0.25);">
                <div id="merchantsListBody">
                    <!-- Loaded dynamically -->
                </div>
                <div id="merchantsLoading" style="text-align: center; padding: 1.5rem 0; color: #4c1d95; font-size: 0.9rem;">
                    Loading merchants... ⏳
                </div>
                <div id="merchantsNoData" style="display: none; text-align: center; padding: 1.5rem 0; color: #4c1d95; font-size: 0.9rem;">
                    No merchants found. Add one above! ⭐
                </div>
            </div>
        </div>
    </div>

        <script>
            const jobId = "__JOB_ID__";
            const pollInterval = 500; // 0.5 seconds
            
            let toastTimeout = null;

            function showToast(message, type = 'success') {
                const toast = document.getElementById("toast");
                if (toastTimeout) clearTimeout(toastTimeout);
                
                toast.textContent = message;
                toast.className = "toast show " + type;
                
                toastTimeout = setTimeout(function(){ 
                    toast.className = toast.className.replace("show", ""); 
                    toastTimeout = null;
                }, 3000);
            }

            function showConfirmToast(message, onConfirm) {
                const toast = document.getElementById("toast");
                if (toastTimeout) clearTimeout(toastTimeout);
                
                toast.innerHTML = `
                    <div style="display: flex; align-items: center; justify-content: space-between; gap: 15px;">
                        <span>${message}</span>
                        <div style="display: flex; gap: 8px;">
                            <button id="toastConfirmBtn" style="background: white; color: #be185d; border: none; padding: 4px 10px; border-radius: 4px; font-weight: bold; cursor: pointer; font-size: 0.8rem; font-family: inherit;">Confirm</button>
                            <button id="toastCancelBtn" style="background: rgba(255,255,255,0.2); color: white; border: none; padding: 4px 10px; border-radius: 4px; cursor: pointer; font-size: 0.8rem; font-family: inherit;">Cancel</button>
                        </div>
                    </div>
                `;
                toast.className = "toast show error";
                
                document.getElementById("toastConfirmBtn").onclick = () => {
                    toast.className = toast.className.replace("show", "");
                    onConfirm();
                };
                
                document.getElementById("toastCancelBtn").onclick = () => {
                    toast.className = toast.className.replace("show", "");
                };
            }

            function forceSubmit() {
                document.getElementById('resultCard').style.display = 'none';
                document.getElementById('loadingOverlay').style.display = 'flex';
                document.getElementById('loadingSubtitle').textContent = "forcing submission...";
                
                fetch(`/job/${jobId}/retry?force=true`, { method: 'POST' })
                    .then(r => r.json())
                    .then(data => {
                        console.log("Retry started");
                        setTimeout(checkStatus, pollInterval);
                    })
                    .catch(err => showError("Retry failed: " + err));
            }
            
            function checkStatus() {
                fetch(`/job/${jobId}`)
                    .then(response => response.json())
                    .then(data => {
                        if (data.status === 'completed') {
                            showSuccess(data.result);
                        } else if (data.status === 'failed') {
                            showError(data.error);
                        } else {
                            if (data.step) {
                                document.getElementById('loadingSubtitle').textContent = data.step;
                            }
                            if (data.progress !== undefined) {
                                const bar = document.getElementById('progressBar');
                                if (bar) bar.style.width = data.progress + '%';
                            }
                            setTimeout(checkStatus, pollInterval);
                        }
                    })
                    .catch(err => {
                        console.error("Polling error:", err);
                        showError("Communication error: " + err);
                    });
            }
            
            function showSuccess(result) {
                document.getElementById('loadingOverlay').style.display = 'none';
                document.getElementById('resultCard').style.display = 'flex';
                document.getElementById('successActions').style.display = 'flex';
                document.getElementById('errorActions').style.display = 'none';
                document.getElementById('errorContainer').style.display = 'none';
                document.getElementById('detailsContainer').style.display = 'block';
                
                const data = result.status === 'duplicate' ? result.data : result;
                const isDuplicate = result.status === 'duplicate';
                
                if (isDuplicate) {
                    document.getElementById('cardIcon').textContent = '⚠️';
                    document.getElementById('cardTitle').textContent = 'Duplicate Receipt';
                    document.getElementById('cardTitle').style.color = '#b45309';
                    document.getElementById('duplicateNotice').style.display = 'block';
                    document.getElementById('forceSubmitBtn').style.display = 'inline-block';
                    document.getElementById('editMappingBtn').style.display = 'none';
                } else {
                    document.getElementById('cardIcon').textContent = '🎉';
                    document.getElementById('cardTitle').textContent = 'Transaction Processed';
                    document.getElementById('cardTitle').style.color = '#4a4a4a';
                    document.getElementById('duplicateNotice').style.display = 'none';
                    document.getElementById('forceSubmitBtn').style.display = 'none';
                    document.getElementById('editMappingBtn').style.display = 'inline-block';

                    confetti({
                        particleCount: 150,
                        spread: 70,
                        origin: { y: 0.6 }
                    });
                }
                
                let amountHtml = `${parseFloat(data.amount).toFixed(2)} ${data.currency}`;
                
                if (data.monarch_tx_id) {
                    const deepLink = `intent://transactions/${data.monarch_tx_id}#Intent;scheme=monarchmoney;package=com.monarchmoney.mobile;S.browser_fallback_url=https%3A%2F%2Fapp.monarch.com%2Ftransactions%2F${data.monarch_tx_id};end`;
                    const linkColor = data.is_credit ? "#16a34a" : "#2563eb";
                    amountHtml = `<a href="${deepLink}" target="_blank" style="text-decoration:none; color:${linkColor};">${amountHtml}</a>`;
                }
                
                if (data.original_amount && data.original_currency) {
                    let rateInfo = "";
                    if (data.exchange_rate) {
                        rateInfo = ` @ ${parseFloat(data.exchange_rate).toFixed(3)}`;
                    }
                    amountHtml += `<br><span style="font-size:0.8em; color:#6b7280; font-weight:normal;">(${parseFloat(data.original_amount).toFixed(2)} ${data.original_currency}${rateInfo})</span>`;
                }
                
                if (!isDuplicate) {
                    if (data.used_historical_name || data.original_merchant_name) {
                        document.getElementById('editMappingBtn').style.display = 'inline-block';
                        document.getElementById('editMappingBtn').textContent = "Edit Mapping";
                    } else {
                        document.getElementById('editMappingBtn').style.display = 'inline-block';
                        document.getElementById('editMappingBtn').textContent = "Add Mapping";
                    }
                } else {
                    document.getElementById('editMappingBtn').style.display = 'none';
                }

                document.getElementById('amountValue').innerHTML = amountHtml;

                const isHistorical = !!data.used_historical_name;

                document.getElementById('merchantValue').textContent =
                    (isHistorical ? '💜 ' : '') + data.merchant;

                const isStarred = !!data.is_starred;
                window.currentMerchantStarred = isStarred;
                updateStarIcon(isStarred);

                if (data.merchant) {
                    fetch(`/api/merchants/${encodeURIComponent(data.merchant)}/status`)
                        .then(res => res.json())
                        .then(statusData => {
                            if (statusData && typeof statusData.is_starred === 'boolean') {
                                window.currentMerchantStarred = statusData.is_starred;
                                updateStarIcon(statusData.is_starred);
                            }
                        })
                        .catch(err => console.error("Error fetching merchant status:", err));
                }

                document.getElementById('dateValue').innerHTML = data.date;
                document.getElementById('datePicker').value = data.date;

                let catDisplay = data.category_name || "--";
                if (data.category_emoji) {
                    catDisplay = data.category_emoji + " " + catDisplay;
                }
                document.getElementById('categoryValue').textContent =
                    (isHistorical ? '💜 ' : '') + catDisplay;

                document.getElementById('historicalLegend').style.display = isHistorical ? 'block' : 'none';

                const accountValueEl = document.getElementById('accountValue');
                if (accountValueEl) {
                    const accName = data.account_name || (data.is_cash ? "Cash On Hand" : (mmAccountName || "__MM_ACCOUNT__"));
                    accountValueEl.textContent = accName;
                }
                
                window.currentTransactionData = data;
                fetchCategories();
                updateFailedBadgeCount();
            }

            async function confirmDeleteMapping() {
                closeDeleteConfirm();
                const receiptName = document.getElementById('mapReceiptMerchant').value;
                const btn = document.getElementById('deleteMappingBtn');
                const origText = btn.textContent;
                btn.textContent = "Deleting...";
                btn.disabled = true;
                
                try {
                     const res = await fetch('/api/mapping', {
                        method: 'DELETE',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({ receipt_merchant_name: receiptName })
                    });
                    
                    if (res.ok) {
                         showToast("Mapping deleted.", "success");
                         closeMappingModal();
                         document.getElementById('editMappingBtn').textContent = "Add Mapping";
                         if (window.currentTransactionData) {
                             delete window.currentTransactionData.original_merchant_name;
                         }
                    } else {
                        const err = await res.json();
                        showToast("Error deleting: " + err.detail, "error");
                    }
                } catch (e) {
                    showToast("Network error: " + e, "error");
                } finally {
                    btn.textContent = origText;
                    btn.disabled = false;
                }
            }
            
            async function saveMapping() {
                const payload = {
                    receipt_merchant_name: document.getElementById('mapReceiptMerchant').value,
                    monarch_merchant_name: document.getElementById('mapMonarchMerchant').value,
                    category_name: document.getElementById('mapCategory').value,
                    monarch_tx_id: window.currentTransactionData?.monarch_tx_id
                };

                if (!payload.category_name) {
                    showToast("Please select a category", "error");
                    return;
                }

                const btn = document.querySelector('#mappingModal button:last-child');
                const origText = btn.textContent;
                btn.textContent = "Saving...";
                btn.disabled = true;

                try {
                    const res = await fetch('/api/mapping', {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify(payload)
                    });

                    if (res.ok) {
                        showToast("Mapping saved! Transaction updated in Monarch.", "success");
                        closeMappingModal();
                        
                        if (!window.currentTransactionData.original_merchant_name) {
                            window.currentTransactionData.original_merchant_name = payload.receipt_merchant_name;
                        }
                        window.currentTransactionData.merchant = payload.monarch_merchant_name;
                        window.currentTransactionData.category_name = payload.category_name;
                        
                        document.getElementById('editMappingBtn').textContent = "Edit Mapping";
                        document.getElementById('merchantValue').textContent = payload.monarch_merchant_name;
                        
                        let emoji = "";
                        if (cachedCategories) {
                             const catObj = cachedCategories.find(c => c.name === payload.category_name);
                             if (catObj) emoji = catObj.emoji;
                        }
                        document.getElementById('categoryValue').textContent = (emoji ? emoji + " " : "") + payload.category_name;
                    } else {
                        const err = await res.json();
                        showToast("Error saving: " + err.detail, "error");
                    }
                } catch (e) {
                    showToast("Network error: " + e, "error");
                } finally {
                    btn.textContent = origText;
                    btn.disabled = false;
                }
            }
            
            // --- Mapping Logic ---
            let cachedCategories = null;
            let mmAccountName = null;

            async function fetchSettings() {
                if (mmAccountName) return;
                try {
                    const res = await fetch('/api/settings');
                    if (res.ok) {
                        const data = await res.json();
                        if (data && data.account_name) {
                            mmAccountName = data.account_name;
                        }
                    }
                } catch (e) {
                    console.error("Failed to fetch settings:", e);
                }
            }
            fetchSettings();

            async function fetchCategories() {
                if (cachedCategories) return;
                try {
                    const res = await fetch('/api/categories');
                    const data = await res.json();
                    cachedCategories = data.categories;
                    populateCategoryDropdown();
                } catch (e) {
                    console.error("Failed to fetch categories", e);
                }
            }

            function populateCategoryDropdown() {
                const select = document.getElementById('mapCategory');
                if (select) {
                    select.innerHTML = '<option value="">Select Category</option>';
                    if (cachedCategories) {
                        cachedCategories.forEach(cat => {
                            const opt = document.createElement('option');
                            opt.value = cat.name;
                            opt.textContent = (cat.emoji ? cat.emoji + " " : "") + cat.name;
                            select.appendChild(opt);
                        });
                    }
                }
                const editSelect = document.getElementById('editFailedCategory');
                if (editSelect && cachedCategories) {
                    editSelect.innerHTML = '<option value="">Select Category (Optional)</option>';
                    cachedCategories.forEach(cat => {
                        const opt = document.createElement('option');
                        opt.value = cat.name;
                        opt.textContent = (cat.emoji ? cat.emoji + " " : "") + cat.name;
                        editSelect.appendChild(opt);
                    });
                }
            }

            function openMappingModal() {
                const data = window.currentTransactionData;
                if (!data) return;

                const receiptName = data.original_merchant_name || data.merchant;
                document.getElementById('mapReceiptMerchant').value = String(receiptName).toLowerCase();
                document.getElementById('mapMonarchMerchant').value = data.merchant;
                
                if (data.original_merchant_name) {
                    document.getElementById('deleteMappingBtn').style.display = 'block';
                } else {
                    document.getElementById('deleteMappingBtn').style.display = 'none';
                }
                
                if (data.category_name) {
                     const select = document.getElementById('mapCategory');
                     for(let i=0; i<select.options.length; i++) {
                         if (select.options[i].value === data.category_name) {
                             select.selectedIndex = i;
                             break;
                         }
                     }
                }

                document.getElementById('mappingModal').style.display = 'flex';
            }

            function deleteMapping() {
                document.getElementById('deleteConfirmModal').style.display = 'flex';
            }
            
            function closeDeleteConfirm() {
                document.getElementById('deleteConfirmModal').style.display = 'none';
            }

            function closeMappingModal() {
                document.getElementById('mappingModal').style.display = 'none';
            }
            
            function showError(msg) {
                console.error("Debug Error:", msg);
                document.getElementById('loadingOverlay').style.display = 'none';
                document.getElementById('resultCard').style.display = 'flex';
                
                document.getElementById('cardIcon').textContent = '⚠️';
                document.getElementById('cardTitle').textContent = 'Oops! Import Failed';
                document.getElementById('cardTitle').style.color = '#e53e3e';
                
                document.getElementById('detailsContainer').style.display = 'none';
                document.getElementById('historicalLegend').style.display = 'none';
                document.getElementById('errorContainer').style.display = 'block';
                document.getElementById('errorMessage').textContent = msg;
                document.getElementById('successActions').style.display = 'none';
                document.getElementById('errorActions').style.display = 'flex';
                
                updateFailedBadgeCount();
            }

            // ── Editable Date ──────────────────────────────────────────────
            function openDatePicker() {
                const picker = document.getElementById('datePicker');
                const currentText = document.getElementById('dateValue').textContent.replace(/[^\\d\\-]/g, '').trim();
                if (currentText) picker.value = currentText;
                picker.showPicker ? picker.showPicker() : picker.click();
            }

            document.getElementById('datePicker').addEventListener('change', async function() {
                const newDate = this.value;
                await onDateChanged(newDate);
            });

            async function onDateChanged(newDate) {
                const data = window.currentTransactionData;
                if (!data || !data.monarch_tx_id) {
                    showToast('Cannot update date: no transaction ID.', 'error');
                    return;
                }

                if (newDate === data.date) return;

                const pill = document.getElementById('dateValue');
                pill.classList.add('updating');
                pill.innerHTML = newDate + '&#160;⏳';

                try {
                    const payload = {
                        monarch_tx_id: data.monarch_tx_id,
                        new_date: newDate,
                        original_currency: data.original_currency || data.currency || 'USD',
                        original_amount: data.original_amount ?? data.amount,
                        is_credit: data.is_credit || false
                    };

                    const res = await fetch('/api/transaction/update-date', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(payload)
                    });

                    if (!res.ok) {
                        const err = await res.json();
                        throw new Error(err.detail || 'Update failed');
                    }

                    const result = await res.json();

                    data.date = result.new_date;
                    data.amount = result.new_amount;
                    if (result.exchange_rate !== null && result.exchange_rate !== undefined) {
                        data.exchange_rate = result.exchange_rate;
                    }

                    pill.innerHTML = result.new_date;
                    document.getElementById('datePicker').value = result.new_date;

                    let amountHtml = `${parseFloat(result.new_amount).toFixed(2)} ${data.currency}`;
                    if (data.monarch_tx_id) {
                        const deepLink = `intent://transactions/${data.monarch_tx_id}#Intent;scheme=monarchmoney;package=com.monarchmoney.mobile;S.browser_fallback_url=https%3A%2F%2Fapp.monarch.com%2Ftransactions%2F${data.monarch_tx_id};end`;
                        const linkColor = data.is_credit ? '#16a34a' : '#2563eb';
                        amountHtml = `<a href="${deepLink}" style="text-decoration:none; color:${linkColor};">${amountHtml}</a>`;
                    }
                    if (data.original_amount && data.original_currency) {
                        let rateInfo = '';
                        if (result.exchange_rate) {
                            rateInfo = ` @ ${parseFloat(result.exchange_rate).toFixed(3)}`;
                        }
                        amountHtml += `<br><span style="font-size: 0.8em; color: #352224;">(${parseFloat(data.original_amount).toFixed(2)} ${data.original_currency}${rateInfo})</span>`;
                    }
                    document.getElementById('amountValue').innerHTML = amountHtml;

                    showToast('✅ Date & rate updated!', 'success');

                } catch(e) {
                    const revDate = document.getElementById('datePicker').value || (data.date || '--');
                    pill.innerHTML = revDate;
                    showToast('Error: ' + e.message, 'error');
                } finally {
                    pill.classList.remove('updating');
                }
            }

            // ── Editable Category ──────────────────────────────────────────
            async function openCategorySelector() {
                const select = document.getElementById('inlineCategorySelect');
                const pill = document.getElementById('categoryValue');
                
                await fetchCategories();
                
                select.innerHTML = '<option value="">Select Category</option>';
                if (cachedCategories) {
                    cachedCategories.forEach(cat => {
                        const opt = document.createElement('option');
                        opt.value = cat.name;
                        opt.textContent = (cat.emoji ? cat.emoji + " " : "") + cat.name;
                        select.appendChild(opt);
                    });
                }
                
                const data = window.currentTransactionData;
                if (data && data.category_name) {
                    for(let i=0; i<select.options.length; i++) {
                        if (select.options[i].value === data.category_name) {
                            select.selectedIndex = i;
                            break;
                        }
                    }
                }
                
                pill.style.display = 'none';
                select.style.display = 'inline-block';
                select.focus();
            }

            document.getElementById('inlineCategorySelect').addEventListener('change', async function() {
                const newCategory = this.value;
                if (!newCategory) {
                    closeCategorySelector();
                    return;
                }
                await onCategoryChanged(newCategory);
            });

            document.getElementById('inlineCategorySelect').addEventListener('blur', function() {
                closeCategorySelector();
            });

            function closeCategorySelector() {
                document.getElementById('categoryValue').style.display = 'inline-flex';
                document.getElementById('inlineCategorySelect').style.display = 'none';
            }

            async function onCategoryChanged(newCategory) {
                const data = window.currentTransactionData;
                if (!data || !data.monarch_tx_id) {
                    showToast('Cannot update category: no transaction ID.', 'error');
                    closeCategorySelector();
                    return;
                }

                if (newCategory === data.category_name) {
                    closeCategorySelector();
                    return;
                }

                const pill = document.getElementById('categoryValue');
                pill.classList.add('updating');
                pill.innerHTML = newCategory + '&#160;⏳';
                closeCategorySelector();

                try {
                    const payload = {
                        monarch_tx_id: data.monarch_tx_id,
                        category_name: newCategory
                    };

                    const res = await fetch('/api/transaction/update-category', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(payload)
                    });

                    if (!res.ok) {
                        const err = await res.json();
                        throw new Error(err.detail || 'Update failed');
                    }

                    const result = await res.json();

                    data.category_name = newCategory;
                    if (result.category_emoji !== undefined) {
                        data.category_emoji = result.category_emoji;
                    } else {
                        delete data.category_emoji;
                    }

                    const isHistorical = !!data.used_historical_name;
                    let catDisplay = newCategory;
                    if (data.category_emoji) {
                        catDisplay = data.category_emoji + ' ' + catDisplay;
                    }
                    pill.innerHTML = (isHistorical ? '💜 ' : '') + catDisplay;

                    showToast('✅ Category updated in Monarch!', 'success');

                } catch(e) {
                    const isHistorical = !!data.used_historical_name;
                    let origDisplay = data.category_name || '--';
                    if (data.category_emoji) {
                        origDisplay = data.category_emoji + ' ' + origDisplay;
                    }
                    pill.innerHTML = (isHistorical ? '💜 ' : '') + origDisplay;
                    showToast('Error: ' + e.message, 'error');
                } finally {
                    pill.classList.remove('updating');
                }
            }

            // --- Hamburger Menu and History Modal Logic ---
            const dlTrigger = document.getElementById('deepLinkTrigger');
            const dlDropdown = document.getElementById('deepLinkDropdown');

            dlTrigger.addEventListener('click', (e) => {
                e.stopPropagation();
                const isOpen = dlDropdown.style.display === 'flex';
                if (isOpen) {
                    dlDropdown.style.display = 'none';
                    dlTrigger.classList.remove('open');
                } else {
                    dlDropdown.style.display = 'flex';
                    dlTrigger.classList.add('open');
                }
            });

            document.addEventListener('click', (e) => {
                if (!dlTrigger.contains(e.target) && !dlDropdown.contains(e.target)) {
                    dlDropdown.style.display = 'none';
                    dlTrigger.classList.remove('open');
                }
            });

            const dlLinks = document.querySelectorAll('.deep-link-item');
            dlLinks.forEach(link => {
                link.addEventListener('click', () => {
                    dlDropdown.style.display = 'none';
                    dlTrigger.classList.remove('open');
                });
            });

            // Update App Logic
            const updateAppBtn = document.getElementById('updateAppLink');
            if (updateAppBtn) {
                updateAppBtn.addEventListener('click', async (e) => {
                    e.preventDefault();
                    showToast("Updating app...", "success");
                    try {
                        if ('serviceWorker' in navigator) {
                            const registrations = await navigator.serviceWorker.getRegistrations();
                            for (let registration of registrations) {
                                await registration.unregister();
                            }
                        }
                        if ('caches' in window) {
                            const cacheNames = await caches.keys();
                            await Promise.all(cacheNames.map(name => caches.delete(name)));
                        }
                    } catch (err) {
                        console.error("Failed to clear app cache:", err);
                    }
                    const url = new URL('/', window.location.origin);
                    url.searchParams.set('v', Date.now());
                    url.searchParams.set('updated', '1');
                    window.location.href = url.toString();
                });
            }

            const urlParams = new URLSearchParams(window.location.search);
            if (urlParams.get('updated') === '1') {
                showToast("✨ Updated to the latest version!", "success");
                urlParams.delete('updated');
                urlParams.delete('v');
                const newSearch = urlParams.toString() ? ('?' + urlParams.toString()) : '';
                const cleanUrl = window.location.pathname + newSearch + window.location.hash;
                window.history.replaceState({}, document.title, cleanUrl);
            }

            // Touch handlers for swipe-to-delete on mobile
            let touchStartX = 0;
            let touchStartY = 0;
            let isSwiping = false;

            function initSwipeToDelete(rowWrapper) {
                const content = rowWrapper.querySelector('.history-row-content');
                let dx = 0;
                
                rowWrapper.addEventListener('touchstart', (e) => {
                    touchStartX = e.touches[0].clientX;
                    touchStartY = e.touches[0].clientY;
                    dx = 0;
                    isSwiping = false;
                    rowWrapper.style.transition = 'none';
                }, { passive: true });

                rowWrapper.addEventListener('touchmove', (e) => {
                    const currentX = e.touches[0].clientX;
                    const currentY = e.touches[0].clientY;
                    dx = touchStartX - currentX;
                    const dy = Math.abs(touchStartY - currentY);
                    
                    if (dy > Math.abs(dx)) return;

                    if (Math.abs(dx) > 10) isSwiping = true;

                    if (isSwiping) {
                        if (e.cancelable) e.preventDefault();
                        const baseTranslate = rowWrapper.classList.contains('swiped') ? -80 : 0;
                        let targetX = baseTranslate - dx;

                        if (targetX > 0) targetX = 0;
                        else if (targetX < -120) targetX = -120;

                        rowWrapper.style.transform = `translateX(${targetX}px)`;
                    }
                }, { passive: false });

                rowWrapper.addEventListener('touchend', (e) => {
                    if (!isSwiping) return;
                    
                    rowWrapper.style.transition = 'transform 0.15s ease-out';
                    const baseTranslate = rowWrapper.classList.contains('swiped') ? -80 : 0;
                    const finalTranslate = baseTranslate - dx;

                    if (finalTranslate < -35) {
                        document.querySelectorAll('.history-row-wrapper.swiped').forEach(el => {
                            if (el !== rowWrapper) {
                                el.style.transition = 'transform 0.15s ease-out';
                                el.style.transform = 'translateX(0)';
                                el.classList.remove('swiped');
                            }
                        });
                        rowWrapper.style.transform = 'translateX(-80px)';
                        rowWrapper.classList.add('swiped');
                    } else {
                        rowWrapper.style.transform = 'translateX(0)';
                        rowWrapper.classList.remove('swiped');
                    }
                }, { passive: true });

                window.addEventListener('touchstart', (e) => {
                    if (!rowWrapper.contains(e.target) && rowWrapper.classList.contains('swiped')) {
                        rowWrapper.style.transition = 'transform 0.15s ease-out';
                        rowWrapper.style.transform = 'translateX(0)';
                        rowWrapper.classList.remove('swiped');
                    }
                }, { passive: true });
            }

            async function deleteLogEntry(logId, rowWrapper) {
                try {
                    const res = await fetch(`/api/logs/${logId}`, {
                        method: 'DELETE'
                    });
                    if (res.ok) {
                        showToast("Log entry deleted", "success");
                        rowWrapper.style.transition = "max-height 0.3s ease-out, opacity 0.3s ease-out, padding 0.3s ease-out";
                        rowWrapper.style.maxHeight = rowWrapper.offsetHeight + "px";
                        rowWrapper.offsetHeight;
                        rowWrapper.style.maxHeight = "0";
                        rowWrapper.style.opacity = "0";
                        rowWrapper.style.paddingTop = "0";
                        rowWrapper.style.paddingBottom = "0";
                        rowWrapper.style.border = "none";
                        setTimeout(() => {
                            rowWrapper.remove();
                            if (historyTableBody.children.length === 0) {
                                historyNoData.style.display = "block";
                            }
                        }, 300);
                    } else {
                        const err = await res.json();
                        showToast("Error deleting: " + err.detail, "error");
                    }
                } catch (e) {
                    showToast("Failed to delete transaction: " + e, "error");
                }
            }

            // History Modal Logic
            const historyModal = document.getElementById('historyModal');
            const openHistoryBtn = document.getElementById('historyLogLink');
            const closeHistoryBtn = document.getElementById('closeHistoryModal');
            const historyTableBody = document.getElementById('historyTableBody');
            const historyLoading = document.getElementById('historyLoading');
            const historyNoData = document.getElementById('historyNoData');

            openHistoryBtn.onclick = function (e) {
                e.preventDefault();
                historyModal.style.display = "flex";
                fetchHistoryLogs();
            }

            function dismissDeleteConfirmation() {
                const toast = document.getElementById("toast");
                if (toast && toast.className.includes("show") && document.getElementById("toastConfirmBtn")) {
                    toast.className = toast.className.replace("show", "");
                }
            }

            closeHistoryBtn.onclick = function () {
                historyModal.style.display = "none";
                dismissDeleteConfirmation();
            }

            async function fetchHistoryLogs() {
                try {
                    historyLoading.style.display = "block";
                    historyNoData.style.display = "none";
                    historyTableBody.innerHTML = "";

                    const res = await fetch("/api/logs");
                    if (!res.ok) throw new Error("Failed to fetch logs");
                    const logs = await res.json();

                    historyLoading.style.display = "none";

                    if (logs.length === 0) {
                        historyNoData.style.display = "block";
                        return;
                    }

                    logs.forEach(log => {
                        const rowWrapper = document.createElement("div");
                        rowWrapper.className = "history-row-wrapper";

                        const contentRow = document.createElement("div");
                        contentRow.className = "history-row-content";

                        const merchantCol = document.createElement("div");
                        merchantCol.style.flex = "2";
                        merchantCol.style.textAlign = "left";
                        
                        const merchantText = log.merchant;
                        const cashEmoji = log.is_cash ? " 💵" : "";

                        if (log.monarch_tx_id) {
                            const deepLink = `intent://transactions/${log.monarch_tx_id}#Intent;scheme=monarchmoney;package=com.monarchmoney.mobile;S.browser_fallback_url=https%3A%2F%2Fapp.monarch.com%2Ftransactions%2F${log.monarch_tx_id};end`;
                            merchantCol.innerHTML = `<a href="${deepLink}" target="_blank" style="text-decoration: underline; color: #059669;" title="View in Monarch">${merchantText}</a>${cashEmoji}`;
                        } else {
                            merchantCol.textContent = merchantText + cashEmoji;
                        }
                        contentRow.appendChild(merchantCol);

                        const amountCol = document.createElement("div");
                        amountCol.style.flex = "1";
                        amountCol.style.textAlign = "right";
                        amountCol.style.marginRight = "12px";
                        
                        const isPositive = log.amount >= 0;
                        amountCol.className = isPositive ? "amount-green" : "amount-red";

                        const getCurrencySymbol = (code) => {
                            if (code === "USD") return "$";
                            if (code === "EUR") return "€";
                            if (code === "GBP") return "£";
                            if (code === "JPY") return "¥";
                            return code + " ";
                        };

                        const symbol = getCurrencySymbol(log.currency);
                        const prefix = isPositive ? "+" : "-";
                        const absAmount = Math.abs(log.amount).toFixed(2);
                        let amountText = `${prefix}${symbol}${absAmount}`;

                        if (log.original_amount && log.original_currency) {
                            const originalText = `(${parseFloat(log.original_amount).toFixed(2)} ${log.original_currency})`;
                            amountCol.innerHTML = `<span>${amountText}</span><br><span style="font-size: 0.75rem; color: #352224; font-style: italic; font-weight: normal;">${originalText}</span>`;
                        } else {
                            amountCol.textContent = amountText;
                        }
                        contentRow.appendChild(amountCol);

                        const dateCol = document.createElement("div");
                        dateCol.style.flex = "1";
                        dateCol.style.textAlign = "center";
                        dateCol.style.maxWidth = "90px";
                        dateCol.textContent = log.date;
                        contentRow.appendChild(dateCol);

                        // Desktop Delete Button
                        const desktopDelBtn = document.createElement("button");
                        desktopDelBtn.className = "history-desktop-delete-btn";
                        desktopDelBtn.title = "Delete log";
                        desktopDelBtn.setAttribute("aria-label", "Delete log");
                        desktopDelBtn.innerHTML = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="display:block;"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path><line x1="10" y1="11" x2="10" y2="17"></line><line x1="14" y1="11" x2="14" y2="17"></line></svg>`;
                        desktopDelBtn.onclick = (e) => {
                            e.stopPropagation();
                            showConfirmToast(`Delete "${log.merchant}"?`, async () => {
                                await deleteLogEntry(log.id, rowWrapper);
                            });
                        };
                        contentRow.appendChild(desktopDelBtn);

                        rowWrapper.appendChild(contentRow);

                        const deleteBtn = document.createElement("div");
                        deleteBtn.className = "history-row-delete-btn";
                        deleteBtn.textContent = "Delete";
                        deleteBtn.onclick = (e) => {
                            e.stopPropagation();
                            showConfirmToast(`Delete "${log.merchant}"?`, async () => {
                                await deleteLogEntry(log.id, rowWrapper);
                            });
                        };
                        rowWrapper.appendChild(deleteBtn);
                        
                        initSwipeToDelete(rowWrapper);

                        historyTableBody.appendChild(rowWrapper);
                    });
                } catch (err) {
                    console.error(err);
                    historyLoading.style.display = "none";
                    historyTableBody.innerHTML = `<tr><td colspan="3" style="text-align: center; color: #dc2626; padding: 2rem 0;">Error loading history logs.</td></tr>`;
                }
            }

            // =========================================================
            // ⚠️ Failed Transactions Logic
            // =========================================================
            const failedModal = document.getElementById('failedModal');
            const closeFailedBtn = document.getElementById('closeFailedModal');
            const failedTableBody = document.getElementById('failedTableBody');
            const failedLoading = document.getElementById('failedLoading');
            const failedNoData = document.getElementById('failedNoData');
            const editFailedModal = document.getElementById('editFailedModal');

            let failedTransactionsCache = [];

            async function updateFailedBadgeCount() {
                try {
                    const res = await fetch('/api/failed-transactions/count');
                    if (res.ok) {
                        const data = await res.json();
                        const count = data.count || 0;
                        const badge = document.getElementById('failedBadge');
                        const modalCount = document.getElementById('failedModalCount');
                        if (badge) {
                            badge.textContent = count;
                            badge.style.display = count > 0 ? 'inline-block' : 'none';
                        }
                        if (modalCount) {
                            modalCount.textContent = count;
                        }
                    }
                } catch (e) {
                    console.error("Failed to update badge count:", e);
                }
            }

            function openFailedModal(e) {
                if (e) e.preventDefault();
                failedModal.style.display = "flex";
                fetchFailedTransactions();
            }

            closeFailedBtn.onclick = function () {
                failedModal.style.display = "none";
            };

            window.addEventListener('click', (event) => {
                if (event.target === historyModal) {
                    historyModal.style.display = "none";
                    dismissDeleteConfirmation();
                }
                if (event.target === failedModal) {
                    failedModal.style.display = "none";
                }
                if (event.target === editFailedModal) {
                    closeEditFailedModal();
                }
            });

            async function fetchFailedTransactions() {
                try {
                    failedLoading.style.display = "block";
                    failedNoData.style.display = "none";
                    failedTableBody.innerHTML = "";

                    const res = await fetch("/api/failed-transactions");
                    if (!res.ok) throw new Error("Failed to fetch failed transactions");
                    failedTransactionsCache = await res.json();

                    failedLoading.style.display = "none";

                    if (failedTransactionsCache.length === 0) {
                        failedNoData.style.display = "block";
                        updateFailedBadgeCount();
                        return;
                    }

                    renderFailedTransactions(failedTransactionsCache);
                    updateFailedBadgeCount();
                } catch (err) {
                    console.error(err);
                    failedLoading.style.display = "none";
                    failedTableBody.innerHTML = `<div style="text-align: center; color: #dc2626; padding: 2rem 0;">Error loading failed transactions: ${err.message}</div>`;
                }
            }

            function renderFailedTransactions(items) {
                failedTableBody.innerHTML = "";
                if (items.length === 0) {
                    failedNoData.style.display = "block";
                    return;
                }
                failedNoData.style.display = "none";

                items.forEach(tx => {
                    const card = document.createElement("div");
                    card.className = "failed-item-card";
                    card.id = `failed-card-${tx.id}`;

                    const sourceIcon = tx.source_type === "manual" ? "✍️ Manual" : "🧾 Receipt";
                    const amountDisplay = tx.amount !== null && tx.amount !== undefined 
                        ? `${parseFloat(tx.amount).toFixed(2)} ${tx.currency}` 
                        : (tx.source_type === "receipt" ? "Amount Pending" : "0.00");
                    
                    const dateDisplay = tx.date || (tx.created_at ? tx.created_at.split("T")[0] : "");
                    const imageBtn = tx.has_image 
                        ? `<a href="/api/failed-transactions/${tx.id}/image" target="_blank" style="text-decoration:none; font-size:1rem;" title="View Receipt Image">🖼️</a>` 
                        : "";

                    const retryCountBadge = tx.retry_count > 0 
                        ? `<span style="font-size:0.75rem; color:#b91c1c; margin-left:6px;">(Retried ${tx.retry_count}x)</span>` 
                        : "";

                    card.innerHTML = `
                        <div class="failed-item-header">
                            <div class="failed-item-merchant">
                                <span style="font-size: 0.8rem; background: rgba(102,126,234,0.15); color: #4f46e5; padding: 2px 6px; border-radius: 4px;">${sourceIcon}</span>
                                <span>${tx.merchant}</span>
                                ${imageBtn}
                                ${retryCountBadge}
                            </div>
                            <div class="failed-item-amount">${amountDisplay}</div>
                        </div>
                        <div class="failed-error-banner">
                            ⚠️ ${tx.error_message}
                        </div>
                        <div class="failed-item-actions">
                            <div class="failed-meta">
                                📅 ${dateDisplay} ${tx.category_name ? `• 🏷️ ${tx.category_name}` : ''}
                            </div>
                            <div class="failed-btn-group">
                                <button class="btn-failed-retry" onclick="retrySingleFailedTx(${tx.id}, this)">🔄 Retry</button>
                                <button class="btn-failed-edit" onclick="openEditFailedModal(${tx.id})">✏️ Edit</button>
                                <button class="btn-failed-del" onclick="deleteSingleFailedTx(${tx.id})">🗑️</button>
                            </div>
                        </div>
                    `;

                    failedTableBody.appendChild(card);
                });
            }

            async function retrySingleFailedTx(id, btn) {
                const origText = btn ? btn.textContent : "Retry";
                if (btn) {
                    btn.textContent = "Retrying... ⏳";
                    btn.disabled = true;
                }

                try {
                    const res = await fetch(`/api/failed-transactions/${id}/retry`, {
                        method: 'POST'
                    });

                    if (res.ok) {
                        showToast("✅ Transaction imported successfully!", "success");
                        const card = document.getElementById(`failed-card-${id}`);
                        if (card) {
                            card.style.transition = "all 0.3s ease";
                            card.style.opacity = "0";
                            card.style.transform = "scale(0.95)";
                            setTimeout(() => {
                                card.remove();
                                failedTransactionsCache = failedTransactionsCache.filter(t => t.id !== id);
                                if (failedTransactionsCache.length === 0) {
                                    failedNoData.style.display = "block";
                                }
                                updateFailedBadgeCount();
                            }, 300);
                        }
                    } else {
                        const err = await res.json();
                        showToast("❌ " + (err.detail || "Retry failed"), "error");
                        await fetchFailedTransactions();
                    }
                } catch (e) {
                    showToast("❌ Network error: " + e.message, "error");
                } finally {
                    if (btn) {
                        btn.textContent = origText;
                        btn.disabled = false;
                    }
                }
            }

            async function retryAllFailedTxns() {
                const btn = document.getElementById('retryAllFailedBtn');
                const origText = btn.innerHTML;
                btn.innerHTML = "<span>Retrying All... ⏳</span>";
                btn.disabled = true;

                try {
                    const res = await fetch('/api/failed-transactions/retry-all', {
                        method: 'POST'
                    });

                    if (res.ok) {
                        const result = await res.json();
                        showToast(`Processed ${result.total}: ${result.succeeded} succeeded, ${result.failed} failed.`, result.failed === 0 ? "success" : "error");
                        await fetchFailedTransactions();
                    } else {
                        const err = await res.json();
                        showToast("Error: " + (err.detail || "Bulk retry failed"), "error");
                    }
                } catch (e) {
                    showToast("Network error: " + e.message, "error");
                } finally {
                    btn.innerHTML = origText;
                    btn.disabled = false;
                }
            }

            async function clearAllFailedTxns() {
                showConfirmToast("Clear ALL failed transactions?", async () => {
                    try {
                        const res = await fetch('/api/failed-transactions', {
                            method: 'DELETE'
                        });
                        if (res.ok) {
                            showToast("All failed transactions cleared", "success");
                            await fetchFailedTransactions();
                        } else {
                            const err = await res.json();
                            showToast("Error: " + err.detail, "error");
                        }
                    } catch (e) {
                        showToast("Network error: " + e.message, "error");
                    }
                });
            }

            async function deleteSingleFailedTx(id) {
                showConfirmToast("Delete this failed transaction?", async () => {
                    try {
                        const res = await fetch(`/api/failed-transactions/${id}`, {
                            method: 'DELETE'
                        });
                        if (res.ok) {
                            showToast("Failed transaction deleted", "success");
                            const card = document.getElementById(`failed-card-${id}`);
                            if (card) {
                                card.remove();
                                failedTransactionsCache = failedTransactionsCache.filter(t => t.id !== id);
                                if (failedTransactionsCache.length === 0) {
                                    failedNoData.style.display = "block";
                                }
                                updateFailedBadgeCount();
                            }
                        } else {
                            const err = await res.json();
                            showToast("Error: " + err.detail, "error");
                        }
                    } catch (e) {
                        showToast("Network error: " + e.message, "error");
                    }
                });
            }

            async function openEditFailedModal(id) {
                const tx = failedTransactionsCache.find(t => t.id === id);
                if (!tx) return;

                await fetchCategories();

                document.getElementById('editFailedId').value = tx.id;
                document.getElementById('editFailedMerchant').value = tx.merchant !== "Receipt (OCR Pending)" ? tx.merchant : "";
                document.getElementById('editFailedAmount').value = tx.amount !== null && tx.amount !== undefined ? tx.amount : "";
                document.getElementById('editFailedCurrency').value = tx.currency || "EUR";
                document.getElementById('editFailedDate').value = tx.date || new Date().toISOString().split('T')[0];
                document.getElementById('editFailedIsCredit').checked = !!tx.is_credit;
                document.getElementById('editFailedIsCash').checked = !!tx.is_cash;

                const catSelect = document.getElementById('editFailedCategory');
                if (catSelect && tx.category_name) {
                    for (let i = 0; i < catSelect.options.length; i++) {
                        if (catSelect.options[i].value === tx.category_name) {
                            catSelect.selectedIndex = i;
                            break;
                        }
                    }
                }

                editFailedModal.style.display = "flex";
            }

            function closeEditFailedModal() {
                editFailedModal.style.display = "none";
            }

            async function saveAndRetryFailedTx() {
                const id = document.getElementById('editFailedId').value;
                const merchant = document.getElementById('editFailedMerchant').value.trim();
                const amountVal = document.getElementById('editFailedAmount').value;
                const amount = amountVal ? parseFloat(amountVal) : 0.0;
                const currency = document.getElementById('editFailedCurrency').value;
                const date = document.getElementById('editFailedDate').value;
                const category_name = document.getElementById('editFailedCategory').value;
                const is_credit = document.getElementById('editFailedIsCredit').checked;
                const is_cash = document.getElementById('editFailedIsCash').checked;

                if (!merchant) {
                    showToast("Merchant name is required", "error");
                    return;
                }

                try {
                    const updateRes = await fetch(`/api/failed-transactions/${id}`, {
                        method: 'PUT',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            merchant,
                            amount,
                            currency,
                            date,
                            category_name,
                            is_credit,
                            is_cash
                        })
                    });

                    if (!updateRes.ok) {
                        const err = await updateRes.json();
                        throw new Error(err.detail || "Failed to update transaction");
                    }

                    closeEditFailedModal();
                    showToast("Changes saved. Retrying transaction...", "success");
                    await retrySingleFailedTx(id, null);
                } catch (e) {
                    showToast("Error: " + e.message, "error");
                }
            }

            // --- Starred Merchants Support ---
            let allMerchantsCache = [];

            function updateStarIcon(isStarred) {
                const btn = document.getElementById('starMerchantBtn');
                if (!btn) return;
                if (isStarred) {
                    btn.textContent = '⭐';
                    btn.title = 'Starred Merchant (Click to unstar)';
                } else {
                    btn.textContent = '☆';
                    btn.title = 'Star this merchant';
                }
            }

            async function toggleProcessedMerchantStar() {
                if (!window.currentTransactionData || !window.currentTransactionData.merchant) return;
                const merchantName = window.currentTransactionData.merchant;
                const newStarState = !window.currentMerchantStarred;
                
                try {
                    const res = await fetch(`/api/merchants/${encodeURIComponent(merchantName)}/star`, {
                        method: 'PUT',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ is_starred: newStarState })
                    });
                    if (res.ok) {
                        const data = await res.json();
                        window.currentMerchantStarred = !!data.is_starred;
                        updateStarIcon(window.currentMerchantStarred);
                        showToast(window.currentMerchantStarred ? `"${merchantName}" starred! ⭐` : `"${merchantName}" unstarred`, 'success');
                    } else {
                        showToast('Failed to update star', 'error');
                    }
                } catch (e) {
                    showToast('Error: ' + e.message, 'error');
                }
            }

            async function openManageStarredModal(e) {
                if (e) e.preventDefault();
                const deepLinkDropdown = document.getElementById('deepLinkDropdown');
                if (deepLinkDropdown) deepLinkDropdown.classList.remove('show');
                
                document.getElementById('manageStarredModal').style.display = 'flex';
                document.getElementById('newMerchantInput').value = '';
                document.getElementById('searchMerchantsInput').value = '';
                await fetchManageMerchants();
            }

            function closeManageStarredModal() {
                document.getElementById('manageStarredModal').style.display = 'none';
            }

            async function fetchManageMerchants() {
                const loadingEl = document.getElementById('merchantsLoading');
                const noDataEl = document.getElementById('merchantsNoData');
                const bodyEl = document.getElementById('merchantsListBody');
                
                if (loadingEl) loadingEl.style.display = 'block';
                if (noDataEl) noDataEl.style.display = 'none';
                if (bodyEl) bodyEl.innerHTML = '';
                
                try {
                    const res = await fetch('/api/merchants');
                    if (res.ok) {
                        const data = await res.json();
                        allMerchantsCache = data.merchants || [];
                        renderMerchantsList(allMerchantsCache);
                    } else {
                        showToast('Failed to load merchants', 'error');
                    }
                } catch (e) {
                    showToast('Network error: ' + e.message, 'error');
                } finally {
                    if (loadingEl) loadingEl.style.display = 'none';
                }
            }

            function renderMerchantsList(merchants) {
                const bodyEl = document.getElementById('merchantsListBody');
                const noDataEl = document.getElementById('merchantsNoData');
                if (!bodyEl) return;
                
                bodyEl.innerHTML = '';
                if (!merchants || merchants.length === 0) {
                    if (noDataEl) noDataEl.style.display = 'block';
                    return;
                }
                if (noDataEl) noDataEl.style.display = 'none';
                
                merchants.forEach(m => {
                    const item = document.createElement('div');
                    item.className = 'merchant-list-item';
                    item.style.cssText = 'display:flex; align-items:center; justify-content:space-between; padding:9px 12px; margin-bottom:6px; background:linear-gradient(135deg, #7c3aed 0%, #6d28d9 100%); border:1px solid rgba(221, 214, 254, 0.3); border-radius:8px; transition: background 0.15s ease;';
                    item.onmouseover = () => { item.style.background = 'linear-gradient(135deg, #8b5cf6 0%, #7c3aed 100%)'; };
                    item.onmouseout = () => { item.style.background = 'linear-gradient(135deg, #7c3aed 0%, #6d28d9 100%)'; };
                    
                    const isStarred = !!m.is_starred;
                    const starIcon = isStarred ? '⭐' : '☆';
                    const starTitle = isStarred ? 'Starred (click to unstar)' : 'Unstarred (click to star)';
                    const starColor = isStarred ? '#fbbf24' : '#e0e7ff';
                    
                    item.innerHTML = `
                        <div style="display:flex; align-items:center; gap:8px; flex:1; min-width:0;">
                            <button onclick="toggleMerchantItemStar('${encodeURIComponent(m.name)}', ${isStarred})" title="${starTitle}" style="background:none; border:none; font-size:1.25rem; cursor:pointer; padding:0; line-height:1; color:${starColor};">
                                ${starIcon}
                            </button>
                            <span style="font-weight:600; color:#ffffff; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;" title="${m.name}">${m.name}</span>
                        </div>
                        <button onclick="deleteMerchantItem('${encodeURIComponent(m.name)}')" title="Delete merchant" style="background:rgba(254, 202, 202, 0.15); border:1px solid rgba(252, 165, 165, 0.45); border-radius:6px; padding:4px 6px; cursor:pointer; display:flex; align-items:center; justify-content:center; transition: all 0.15s ease;" onmouseover="this.style.background='rgba(252, 165, 165, 0.3)'; this.style.borderColor='#fca5a5';" onmouseout="this.style.background='rgba(254, 202, 202, 0.15)'; this.style.borderColor='rgba(252, 165, 165, 0.45)';">
                            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="#fca5a5" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" style="display:block;"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path><line x1="10" y1="11" x2="10" y2="17"></line><line x1="14" y1="11" x2="14" y2="17"></line></svg>
                        </button>
                    `;
                    bodyEl.appendChild(item);
                });
            }

            function filterMerchantsList() {
                const q = (document.getElementById('searchMerchantsInput').value || '').trim().toLowerCase();
                if (!q) {
                    renderMerchantsList(allMerchantsCache);
                    return;
                }
                const filtered = allMerchantsCache.filter(m => m.name.toLowerCase().includes(q));
                renderMerchantsList(filtered);
            }

            async function addNewStarredMerchant() {
                const input = document.getElementById('newMerchantInput');
                const name = (input.value || '').trim();
                if (!name) {
                    showToast('Please enter a merchant name', 'error');
                    return;
                }
                
                try {
                    const res = await fetch('/api/merchants', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ name: name, is_starred: true })
                    });
                    if (res.ok) {
                        input.value = '';
                        showToast(`Added "${name}" to Starred Merchants! ⭐`, 'success');
                        await fetchManageMerchants();
                    } else {
                        const err = await res.json();
                        showToast('Error: ' + (err.detail || 'Could not add merchant'), 'error');
                    }
                } catch (e) {
                    showToast('Network error: ' + e.message, 'error');
                }
            }

            async function toggleMerchantItemStar(encodedName, currentStarred) {
                const merchantName = decodeURIComponent(encodedName);
                const newStarState = !currentStarred;
                try {
                    const res = await fetch(`/api/merchants/${encodedName}/star`, {
                        method: 'PUT',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ is_starred: newStarState })
                    });
                    if (res.ok) {
                        showToast(newStarState ? `"${merchantName}" starred! ⭐` : `"${merchantName}" unstarred`, 'success');
                        await fetchManageMerchants();
                    } else {
                        showToast('Failed to update star', 'error');
                    }
                } catch (e) {
                    showToast('Network error: ' + e.message, 'error');
                }
            }

            async function deleteMerchantItem(encodedName) {
                const merchantName = decodeURIComponent(encodedName);
                showConfirmToast(`Delete "${merchantName}"?`, async () => {
                    try {
                        const res = await fetch(`/api/merchants/${encodedName}`, {
                            method: 'DELETE'
                        });
                        if (res.ok) {
                            showToast(`"${merchantName}" deleted`, 'success');
                            await fetchManageMerchants();
                        } else {
                            showToast('Failed to delete merchant', 'error');
                        }
                    } catch (e) {
                        showToast('Network error: ' + e.message, 'error');
                    }
                });
            }

            // Start polling and load initial badge count
            updateFailedBadgeCount();
            setTimeout(checkStatus, 100);
        </script>

    </body>
</html>
"""

@app.post("/manual")
async def handle_manual_entry(
    background_tasks: BackgroundTasks,
    amount: float = Form(...),
    currency: str = Form(...),
    date: str = Form(...),
    merchant: str = Form(...),
    is_cash: Optional[bool] = Form(False),
    is_credit: Optional[bool] = Form(False),
    notes: Optional[str] = Form(None)
):
    """
    Handle Manual Entry POST request.
    """
    try:
        job_id = str(uuid.uuid4())
        mm_account = get_required_env("MM_ACCOUNT")
        
        manual_data = {
            "amount": amount,
            "currency": currency,
            "date": date,
            "merchant": merchant,
            "is_cash": is_cash,
            "is_credit": is_credit,
            "notes": notes
        }
        
        # Start background task
        background_tasks.add_task(process_background_job, job_id, None, None, manual_data)
        
        # Return Loading HTML
        return HTMLResponse(content=LOADING_HTML.replace("__JOB_ID__", job_id).replace("__MM_ACCOUNT__", mm_account))

    except Exception as e:
        print(f"Error starting job: {e}")
        return HTMLResponse(content="Error starting job", status_code=500)

@app.post("/share")
async def handle_share(
    background_tasks: BackgroundTasks,
    currency: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None)
):
    """
    Handle Share Target POST request. 
    Starts processing in background and returns a loading page that polls for status.
    If no file is received (e.g. Chrome on Android dropping share intent files),
    renders a friendly fallback guiding the user to the in-app file upload.
    """
    if not file:
        return HTMLResponse(
            content="""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Monarch Money Bridge</title>
    <style>
        body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; display: flex; align-items: center; justify-content: center; min-height: 100vh; background-color: #064e3b; margin: 0; padding: 1.5rem; box-sizing: border-box; }
        .card { background: linear-gradient(135deg, #fce4dc 0%, #f7c9bc 100%); padding: 2.5rem; border-radius: 20px; box-shadow: 0 10px 30px rgba(0,0,0,0.3); max-width: 440px; width: 100%; text-align: center; }
        h2 { color: #991b1b; margin-top: 0.5rem; font-size: 1.5rem; }
        p { color: #4b5563; line-height: 1.5; font-size: 0.95rem; }
        .btn { background: #059669; color: white; border: none; padding: 0.85rem 1.6rem; border-radius: 9999px; text-decoration: none; font-weight: bold; display: inline-block; margin-top: 1.2rem; cursor: pointer; }
        .sublink { display: block; margin-top: 1rem; color: #4b5563; text-decoration: underline; font-size: 0.85rem; }
    </style>
</head>
<body>
    <div class="card">
        <div style="font-size: 3.5rem;">🧾</div>
        <h2>No Receipt Image Received</h2>
        <p>Chrome on Android currently has a known bug (<a href="https://issues.chromium.org/issues/559665266" target="_blank" style="color: #059669;">Chromium #559665266</a>) that drops image attachments when sharing from the Android share sheet.</p>
        <p>Please use the in-app file upload instead.</p>
        <a href="/?upload=1" class="btn">Return Home</a>
    </div>
</body>
</html>""",
            status_code=200
        )
    try:
        # Read file immediately before response closes
        content = await file.read()
        job_id = str(uuid.uuid4())
        mm_account = get_required_env("MM_ACCOUNT")
        
        # Start background task
        background_tasks.add_task(process_background_job, job_id, content, currency)
        
        # Return Loading HTML
        return HTMLResponse(content=LOADING_HTML.replace("__JOB_ID__", job_id).replace("__MM_ACCOUNT__", mm_account))

    except Exception as e:
        print(f"Error starting job: {e}")
        return HTMLResponse(content="Error starting job", status_code=500)

@app.get("/api/settings")
async def get_settings():
    """
    Return basic bridge configuration for frontend display.
    """
    return {
        "account_name": get_required_env("MM_ACCOUNT"),
        "cash_account_name": "Cash On Hand"
    }

class MerchantCreate(BaseModel):
    name: str
    is_starred: bool = True

class MerchantStarRequest(BaseModel):
    is_starred: Optional[bool] = True

@app.get("/api/merchants")
async def get_merchants(starred: Optional[bool] = None, q: Optional[str] = None, db: AsyncSession = Depends(get_db)):
    """
    List merchants, optionally filtered by starred status and query string.
    """
    try:
        stmt = select(Merchant)
        if starred is not None:
            stmt = stmt.where(Merchant.is_starred == starred)
        if q:
            stmt = stmt.where(Merchant.name.ilike(f"%{q.strip()}%"))
        
        stmt = stmt.order_by(Merchant.is_starred.desc(), func.lower(Merchant.name).asc())
        result = await db.execute(stmt)
        merchants = result.scalars().all()
        return {
            "merchants": [
                {
                    "id": m.id,
                    "name": m.name,
                    "is_starred": m.is_starred,
                    "created_at": m.created_at.isoformat() if m.created_at else None,
                    "updated_at": m.updated_at.isoformat() if m.updated_at else None,
                }
                for m in merchants
            ]
        }
    except Exception as e:
        print(f"Error fetching merchants: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/merchants/starred")
async def get_starred_merchants(db: AsyncSession = Depends(get_db)):
    """
    Get all starred merchants, along with their mapped category if configured.
    """
    try:
        stmt = select(Merchant).where(Merchant.is_starred == True).order_by(func.lower(Merchant.name).asc())
        result = await db.execute(stmt)
        starred = result.scalars().all()

        # Fetch mappings to auto-populate category if present
        starred_names = [s.name.strip().lower() for s in starred] if starred else []
        mapping_map = {}

        if starred_names:
            # Chunking to avoid SQLite param limits (max 999 params, we use 2 per item = 450 items max chunk)
            # Postgres supports up to 65535 parameters, allowing much larger chunks
            chunk_size = 32000 if db.bind.dialect.name == "postgresql" else 450
            for i in range(0, len(starred_names), chunk_size):
                chunk = starred_names[i:i + chunk_size]
                stmt_map = select(MerchantMapping).where(
                    or_(
                        func.trim(func.lower(MerchantMapping.receipt_merchant_name)).in_(chunk),
                        func.trim(func.lower(MerchantMapping.monarch_merchant_name)).in_(chunk)
                    )
                )
                chunk_result = await db.execute(stmt_map)
                for m in chunk_result.scalars().all():
                    if m.receipt_merchant_name:
                        mapping_map[m.receipt_merchant_name.strip().lower()] = m.category_name
                    if m.monarch_merchant_name:
                        mapping_map[m.monarch_merchant_name.strip().lower()] = m.category_name

        data = []
        for s in starred:
            name_clean = s.name.strip()
            cat = mapping_map.get(name_clean.lower())
            data.append({
                "id": s.id,
                "name": name_clean,
                "is_starred": True,
                "mapped_category": cat
            })
        return {"merchants": data}
    except Exception as e:
        print(f"Error fetching starred merchants: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/merchants/{name}/status")
async def get_merchant_status(name: str, db: AsyncSession = Depends(get_db)):
    try:
        clean_name = name.strip()
        stmt = select(Merchant).where(func.lower(Merchant.name) == clean_name.lower())
        result = await db.execute(stmt)
        merchant = result.scalar_one_or_none()
        return {
            "name": clean_name,
            "exists": merchant is not None,
            "is_starred": merchant.is_starred if merchant else False
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/merchants")
async def create_or_star_merchant(payload: MerchantCreate, db: AsyncSession = Depends(get_db)):
    clean_name = payload.name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="Merchant name cannot be empty")
    try:
        stmt = select(Merchant).where(func.lower(Merchant.name) == clean_name.lower())
        result = await db.execute(stmt)
        existing = result.scalar_one_or_none()
        if existing:
            existing.is_starred = payload.is_starred
            await db.commit()
            await db.refresh(existing)
            invalidate_merchant_star_cache(existing.name, existing.is_starred)
            return {"id": existing.id, "name": existing.name, "is_starred": existing.is_starred, "created": False}
        
        new_m = Merchant(name=clean_name, is_starred=payload.is_starred)
        db.add(new_m)
        await db.commit()
        await db.refresh(new_m)
        invalidate_merchant_star_cache(new_m.name, new_m.is_starred)
        return {"id": new_m.id, "name": new_m.name, "is_starred": new_m.is_starred, "created": True}
    except Exception as e:
        await db.rollback()
        raise HTTPException(status_code=500, detail=str(e))

@app.put("/api/merchants/{name}/star")
async def toggle_merchant_star(name: str, payload: Optional[MerchantStarRequest] = None, db: AsyncSession = Depends(get_db)):
    clean_name = name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="Merchant name cannot be empty")
    try:
        stmt = select(Merchant).where(func.lower(Merchant.name) == clean_name.lower())
        result = await db.execute(stmt)
        existing = result.scalar_one_or_none()
        
        if existing:
            if payload and payload.is_starred is not None:
                existing.is_starred = payload.is_starred
            else:
                existing.is_starred = not existing.is_starred
            await db.commit()
            await db.refresh(existing)
            invalidate_merchant_star_cache(existing.name, existing.is_starred)
            return {"id": existing.id, "name": existing.name, "is_starred": existing.is_starred}
        else:
            is_starred = payload.is_starred if (payload and payload.is_starred is not None) else True
            new_m = Merchant(name=clean_name, is_starred=is_starred)
            db.add(new_m)
            await db.commit()
            await db.refresh(new_m)
            invalidate_merchant_star_cache(new_m.name, new_m.is_starred)
            return {"id": new_m.id, "name": new_m.name, "is_starred": new_m.is_starred}
    except Exception as e:
        await db.rollback()
        raise HTTPException(status_code=500, detail=str(e))

@app.delete("/api/merchants/{name}")
async def delete_merchant(name: str, db: AsyncSession = Depends(get_db)):
    clean_name = name.strip()
    try:
        stmt = select(Merchant).where(func.lower(Merchant.name) == clean_name.lower())
        result = await db.execute(stmt)
        existing = result.scalar_one_or_none()
        if not existing:
            if clean_name.isdigit():
                stmt_id = select(Merchant).where(Merchant.id == int(clean_name))
                res_id = await db.execute(stmt_id)
                existing = res_id.scalar_one_or_none()
        
        if existing:
            deleted_name = existing.name
            await db.delete(existing)
            await db.commit()
            invalidate_merchant_star_cache(deleted_name, False)
            return {"success": True, "message": f"Merchant '{deleted_name}' deleted"}
        invalidate_merchant_star_cache(clean_name, False)
        return {"success": True, "message": "Merchant not found or already deleted"}
    except Exception as e:
        await db.rollback()
        raise HTTPException(status_code=500, detail=str(e))

class MappingRequest(BaseModel):
    receipt_merchant_name: str
    monarch_merchant_name: str
    category_name: str
    monarch_tx_id: Optional[str] = None

@app.get("/api/merchant-names")
async def get_merchant_names(db: AsyncSession = Depends(get_db)):
    """
    Return a sorted, distinct list of Monarch merchant names from the merchant_mappings table.
    Used by the frontend to build the HISTORICAL_MERCHANT_NAMES localStorage cache, and by
    the backend to hint the Gemini AI during OCR inference.
    """
    try:
        names = await get_cached_historical_merchants(db)
        return {"merchant_names": names}
    except Exception as e:
        print(f"Error fetching merchant names: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/categories")
async def get_categories(db: AsyncSession = Depends(get_db)):
    """
    Fetch categories from Monarch (using cached session) and local DB.
    """
    try:
        # 1. Try to get from local DB first (faster)
        local_cats_result = await db.execute(select(Category).where(Category.is_hidden == False))
        local_cats = local_cats_result.scalars().all()
        
        if local_cats:
             # Sort by name
             local_cats.sort(key=lambda x: x.category_name.lower())
             return {"categories": [{"name": c.category_name, "emoji": c.category_emoji} for c in local_cats]}

        # 2. Fallback to Monarch API (if local empty)
        creds = await get_latest_credentials(db)
        if not creds:
             raise HTTPException(status_code=400, detail="No credentials found")
             
        mm = await get_monarch_client(db, creds.id)
        cat_data = await mm.get_transaction_categories()
        
        # Transform for frontend
        categories = []
        for c in cat_data.get('categories', []):
             categories.append({"name": c['name'], "emoji": ""}) # API doesn't give emoji easily here?
        
        # Sort by name
        categories.sort(key=lambda x: x['name'].lower())
             
        return {"categories": categories}
    except Exception as e:
        print(f"Error fetching categories: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/mapping")
async def save_mapping(request: Request, mapping: MappingRequest, db: AsyncSession = Depends(get_db)):
    """
    Create or update a merchant mapping.
    """
    if not request.state.is_authenticated:
        raise HTTPException(status_code=401, detail="Unauthorized")
    try:
        # Enforce lowercase for the key
        lower_receipt_name = mapping.receipt_merchant_name.lower()
        
        # Check if exists
        stmt = select(MerchantMapping).where(MerchantMapping.receipt_merchant_name == lower_receipt_name)
        result = await db.execute(stmt)
        existing = result.scalar_one_or_none()
        
        if existing:
            existing.monarch_merchant_name = mapping.monarch_merchant_name
            existing.category_name = mapping.category_name
        else:
            new_mapping = MerchantMapping(
                receipt_merchant_name=lower_receipt_name,
                monarch_merchant_name=mapping.monarch_merchant_name,
                category_name=mapping.category_name
            )
            db.add(new_mapping)
            
        await db.commit()
        invalidate_mapping_caches()

        if mapping.monarch_tx_id:
            # Try to get the monarch_category_id from local DB
            cat_stmt = select(Category).where(Category.category_name == mapping.category_name)
            cat_result = await db.execute(cat_stmt)
            category = cat_result.scalar_one_or_none()
            
            category_id = category.monarch_category_id if category else None

            creds = await get_latest_credentials(db)
            if creds:
                mm = await get_monarch_client(db, creds.id)
                await mm.update_transaction(
                    transaction_id=mapping.monarch_tx_id,
                    merchant_name=mapping.monarch_merchant_name,
                    category_id=category_id
                )

        return {"status": "success"}
    except Exception as e:
        await db.rollback()
        print(f"Error saving mapping: {e}")
        raise HTTPException(status_code=500, detail=str(e))

class DeleteMappingRequest(BaseModel):
    receipt_merchant_name: str

@app.delete("/api/mapping")
async def delete_mapping(req: DeleteMappingRequest, db: AsyncSession = Depends(get_db)):
    """
    Delete a merchant mapping.
    """
    try:
        # Enforce lowercase for the key
        lower_receipt_name = req.receipt_merchant_name.lower()
        
        stmt = select(MerchantMapping).where(MerchantMapping.receipt_merchant_name == lower_receipt_name)
        result = await db.execute(stmt)
        existing = result.scalar_one_or_none()
        
        if existing:
            await db.delete(existing)
            await db.commit()
            invalidate_mapping_caches()
            return {"status": "success", "message": "Mapping deleted"}
        else:
             raise HTTPException(status_code=404, detail="Mapping not found")
             
    except Exception as e:
        await db.rollback()
        print(f"Error deleting mapping: {e}")
        if isinstance(e, HTTPException): raise e
        raise HTTPException(status_code=500, detail=str(e))

async def _update_history_log(db: AsyncSession, monarch_tx_id: str, new_date: str, new_amount: Optional[float] = None):
    """Helper to update the date and optionally the amount in the history log."""
    try:
        from .models import Log
        log_stmt = select(Log).where(Log.monarch_tx_id == monarch_tx_id)
        log_res = await db.execute(log_stmt)
        log_entry = log_res.scalar_one_or_none()
        if log_entry:
            log_entry.date = new_date
            if new_amount is not None:
                log_entry.amount = new_amount
                print(f"Updated history log entry for transaction {monarch_tx_id}: new date={new_date}, amount={new_amount}")
            else:
                print(f"Updated history log entry for transaction {monarch_tx_id}: new date={new_date} (USD)")
            await db.commit()
    except Exception as e:
        print(f"Failed to update history log entry: {e}")

class UpdateDateRequest(BaseModel):
    monarch_tx_id: str
    new_date: str            # YYYY-MM-DD
    original_currency: str   # e.g. "EUR" — the foreign currency before conversion
    original_amount: float   # The original foreign-currency amount
    is_credit: Optional[bool] = False

@app.post("/api/transaction/update-date")
async def update_transaction_date(req: UpdateDateRequest, db: AsyncSession = Depends(get_db)):
    """
    Update a transaction's date in Monarch, recalculating the USD amount and notes
    using the exchange rate for the new date.

    If original_currency is USD, only the date is updated (no conversion needed).
    """
    try:
        from .services.currency import get_exchange_rate

        creds = await get_latest_credentials(db)
        if not creds:
            raise HTTPException(status_code=400, detail="No Monarch credentials configured")

        mm = await get_monarch_client(db, creds.id)
        from .services.monarch import update_transaction_fields

        new_date = req.new_date
        original_currency = req.original_currency.upper().strip()
        original_amount = req.original_amount
        is_credit = req.is_credit or False

        if original_currency in ("USD", ""):
            # No conversion needed — just update the date
            await update_transaction_fields(
                mm,
                transaction_id=req.monarch_tx_id,
                date=new_date,
            )

            # Update logs table record if it exists
            await _update_history_log(db, req.monarch_tx_id, new_date)

            print(f"Updated transaction {req.monarch_tx_id}: new date={new_date} (USD, no conversion)")
            return {
                "status": "success",
                "new_date": new_date,
                "new_amount": original_amount,
                "exchange_rate": None,
                "original_currency": original_currency,
            }
        else:
            # Re-fetch exchange rate for the new date
            rate = await get_exchange_rate(original_currency, "USD", new_date)
            new_usd = round(original_amount * rate, 2)
            # Sign: credits are positive, debits are negative
            signed_amount = abs(new_usd) if is_credit else -abs(new_usd)

            # Build notes in the same format as push_transaction
            notes = (
                f"Original Price: {original_currency} {original_amount:.2f}\n"
                f"Exchange Rate: {rate} USD/{original_currency}"
            )

            update_result = await update_transaction_fields(
                mm,
                transaction_id=req.monarch_tx_id,
                date=new_date,
                amount=signed_amount,
                notes=notes,
            )

            # Update logs table record if it exists
            await _update_history_log(db, req.monarch_tx_id, new_date, signed_amount)

            print(
                f"Updated transaction {req.monarch_tx_id}: new date={new_date}, "
                f"{original_currency} {original_amount:.2f} -> USD {new_usd:.2f} @ {rate} "
                f"(amount_updated={update_result['amount_updated']})"
            )
            return {
                "status": "success",
                "new_date": new_date,
                "new_amount": new_usd,
                "exchange_rate": rate,
                "original_currency": original_currency,
                "amount_updated": update_result["amount_updated"],
            }

    except HTTPException:
        raise
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

class UpdateCategoryRequest(BaseModel):
    monarch_tx_id: str
    category_name: str

@app.post("/api/transaction/update-category")
async def update_transaction_category(req: UpdateCategoryRequest, db: AsyncSession = Depends(get_db)):
    """
    Update a transaction's category in Monarch Money and locally.
    Does not edit mapping rules.
    """
    try:
        creds = await get_latest_credentials(db)
        if not creds:
            raise HTTPException(status_code=400, detail="No Monarch credentials configured")

        mm = await get_monarch_client(db, creds.id)

        # Try to get the monarch_category_id from local DB
        cat_stmt = select(Category).where(Category.category_name == req.category_name)
        cat_result = await db.execute(cat_stmt)
        category = cat_result.scalar_one_or_none()
        
        category_id = category.monarch_category_id if category else None

        # Fallback: if category_id not in local DB, fetch from Monarch API directly
        if not category_id:
            try:
                cat_data = await mm.get_transaction_categories()
                for c in cat_data.get("categories", []):
                    if c.get("name", "").lower() == req.category_name.lower():
                        category_id = c.get("id")
                        break
            except Exception as e:
                print(f"Failed to fetch categories from Monarch API: {e}")

        if not category_id:
            raise HTTPException(status_code=400, detail=f"Category '{req.category_name}' not configured or missing monarch ID")

        # Update in Monarch Money
        await mm.update_transaction(
            transaction_id=req.monarch_tx_id,
            category_id=category_id
        )

        # Update local Transaction table's parsed_data JSON if it exists
        tx_stmt = select(Transaction).where(Transaction.parsed_data["monarch_tx_id"].as_string() == req.monarch_tx_id)
        tx_result = await db.execute(tx_stmt)
        tx = tx_result.scalar_one_or_none()
        if tx:
            parsed = dict(tx.parsed_data) if tx.parsed_data else {}
            parsed["category_name"] = req.category_name
            if category.category_emoji:
                parsed["category_emoji"] = category.category_emoji
            else:
                parsed.pop("category_emoji", None)
            tx.parsed_data = parsed
            from sqlalchemy.orm.attributes import flag_modified
            flag_modified(tx, "parsed_data")
            await db.commit()

        return {"status": "success", "category_emoji": category.category_emoji}
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/logs")
async def get_logs(db: AsyncSession = Depends(get_db)):
    """
    Get the last 20 processed transactions from the log.
    """
    try:
        from .models import Log
        stmt = select(Log).order_by(Log.created_at.desc()).limit(20)
        result = await db.execute(stmt)
        logs = result.scalars().all()
        
        return [
            {
                "id": log.id,
                "merchant": log.merchant,
                "amount": log.amount,
                "currency": log.currency,
                "date": log.date,
                "original_amount": log.original_amount,
                "original_currency": log.original_currency,
                "is_cash": log.is_cash,
                "monarch_tx_id": log.monarch_tx_id,
                "created_at": log.created_at.isoformat() if log.created_at else None
            }
            for log in logs
        ]
    except Exception as e:
        print(f"Error fetching logs: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.delete("/api/logs/{log_id}")
async def delete_log_entry(log_id: int, db: AsyncSession = Depends(get_db)):
    """
    Delete a history log entry from the local logs database table only.
    Does NOT delete from Monarch Money or local Transaction tables.
    """
    try:
        from .models import Log
        log_stmt = select(Log).where(Log.id == log_id)
        log_result = await db.execute(log_stmt)
        log_entry = log_result.scalar_one_or_none()
        
        if not log_entry:
            raise HTTPException(status_code=404, detail="Log entry not found")

        # Delete Log entry only
        await db.delete(log_entry)
        await db.commit()
        
        return {"status": "success", "message": "Log entry deleted"}
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================================
# ⚠️ Failed Transactions Routes
# =============================================================================

class FailedTransactionUpdateRequest(BaseModel):
    merchant: Optional[str] = None
    amount: Optional[float] = None
    currency: Optional[str] = None
    date: Optional[str] = None
    category_name: Optional[str] = None
    is_cash: Optional[bool] = None
    is_credit: Optional[bool] = None
    notes: Optional[str] = None

@app.get("/api/failed-transactions")
async def get_failed_transactions(db: AsyncSession = Depends(get_db)):
    """
    Get all failed transactions ordered by creation date descending.
    Excludes large raw_content binary bytes for performance.
    """
    try:
        stmt = (
            select(
                FailedTransaction,
                FailedTransaction.raw_content.is_not(None).label("has_image")
            )
            .options(defer(FailedTransaction.raw_content))
            .order_by(FailedTransaction.created_at.desc())
        )
        result = await db.execute(stmt)
        
        items = []
        for tx, has_image in result.all():
            parsed = sanitize_failed_transaction_data(tx.parsed_data)
            manual = sanitize_failed_transaction_data(tx.manual_data)
            display_data = parsed or manual or {}
            items.append({
                "id": tx.id,
                "source_type": tx.source_type,
                "error_message": tx.error_message,
                "retry_count": tx.retry_count or 0,
                "created_at": tx.created_at.isoformat() if tx.created_at else None,
                "updated_at": tx.updated_at.isoformat() if tx.updated_at else None,
                "has_image": bool(has_image),
                "user_currency": tx.user_currency,
                "merchant": display_data.get("merchant") or "Receipt (OCR Pending)",
                "amount": display_data.get("amount"),
                "currency": display_data.get("currency") or tx.user_currency or "EUR",
                "date": display_data.get("date") or "",
                "is_cash": bool(display_data.get("is_cash", False)),
                "is_credit": bool(display_data.get("is_credit", False)),
                "notes": display_data.get("notes") or "",
                "category_name": display_data.get("category_name") or "",
                "category_emoji": display_data.get("category_emoji") or "",
                "original_amount": display_data.get("original_amount"),
                "original_currency": display_data.get("original_currency"),
                "parsed_data": parsed,
                "manual_data": manual
            })
        return items
    except Exception as e:
        print(f"Error fetching failed transactions: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/failed-transactions/count")
async def get_failed_transactions_count(db: AsyncSession = Depends(get_db)):
    """
    Get the total count of failed transactions for the UI badge.
    """
    try:
        from sqlalchemy import func as sql_func
        stmt = select(sql_func.count()).select_from(FailedTransaction)
        result = await db.execute(stmt)
        count = result.scalar_one() or 0
        return {"count": count}
    except Exception as e:
        print(f"Error counting failed transactions: {e}")
        return {"count": 0}

@app.get("/api/failed-transactions/{failed_id}/image")
async def get_failed_transaction_image(failed_id: int, db: AsyncSession = Depends(get_db)):
    """
    Serve the stored receipt image if available.
    """
    tx = await db.get(FailedTransaction, failed_id)
    if not tx or not tx.raw_content:
        raise HTTPException(status_code=404, detail="Image not found")
    
    media_type = "image/jpeg"
    if tx.raw_content.startswith(b"\x89PNG\r\n\x1a\n"):
        media_type = "image/png"
    elif tx.raw_content.startswith(b"GIF87a") or tx.raw_content.startswith(b"GIF89a"):
        media_type = "image/gif"
    elif tx.raw_content.startswith(b"RIFF") and b"WEBP" in tx.raw_content[:12]:
        media_type = "image/webp"
        
    return Response(content=tx.raw_content, media_type=media_type)

@app.put("/api/failed-transactions/{failed_id}")
async def update_failed_transaction(
    failed_id: int, 
    update_req: FailedTransactionUpdateRequest, 
    db: AsyncSession = Depends(get_db)
):
    """
    Update editable fields of a failed transaction before retry.
    """
    tx = await db.get(FailedTransaction, failed_id)
    if not tx:
        raise HTTPException(status_code=404, detail="Failed transaction not found")
        
    data = sanitize_failed_transaction_data(dict(tx.parsed_data or tx.manual_data or {}))
    if update_req.merchant is not None: data["merchant"] = update_req.merchant
    if update_req.amount is not None: data["amount"] = update_req.amount
    if update_req.currency is not None:
        data["currency"] = update_req.currency
        tx.user_currency = update_req.currency
    if update_req.date is not None: data["date"] = update_req.date
    if update_req.category_name is not None: data["category_name"] = update_req.category_name
    if update_req.is_cash is not None: data["is_cash"] = update_req.is_cash
    if update_req.is_credit is not None: data["is_credit"] = update_req.is_credit
    if update_req.notes is not None: data["notes"] = update_req.notes
    
    from sqlalchemy.orm.attributes import flag_modified
    if tx.source_type == "manual":
        tx.manual_data = data
        flag_modified(tx, "manual_data")
    else:
        tx.parsed_data = data
        flag_modified(tx, "parsed_data")
        
    await db.commit()
    return {"status": "ok", "message": "Transaction updated successfully"}

@app.post("/api/failed-transactions/{failed_id}/retry")
async def retry_failed_transaction(
    failed_id: int,
    db: AsyncSession = Depends(get_db)
):
    """
    Retry a specific failed transaction.
    On success: pushes to Monarch, adds to Transaction & Log tables, and deletes from FailedTransaction table.
    """
    tx = await db.get(FailedTransaction, failed_id)
    if not tx:
        raise HTTPException(status_code=404, detail="Failed transaction not found")
        
    try:
        from .services.orchestrator import process_transaction, process_manual_transaction, process_parsed_transaction
        
        result = None
        if tx.parsed_data:
            # We already have parsed/edited fields, retry from parsed data
            retry_data = sanitize_failed_transaction_data(dict(tx.parsed_data))
            img_hash = tx.image_hash or f"retry_{tx.id}_{uuid.uuid4().hex[:6]}"
            result = await process_parsed_transaction(
                data=retry_data,
                image_hash=img_hash,
                db=db,
                user_currency_override=retry_data.get("currency") or tx.user_currency,
                force_override=True
            )
        elif tx.source_type == "manual" and tx.manual_data:
            retry_data = sanitize_failed_transaction_data(dict(tx.manual_data))
            result = await process_manual_transaction(
                manual_data=retry_data,
                db=db,
                force_override=True
            )
        elif tx.raw_content:
            # Re-run full OCR extraction and processing
            result = await process_transaction(
                content=tx.raw_content,
                db=db,
                user_currency=tx.user_currency,
                force_override=True
            )
        else:
            raise ValueError("No transaction data or image content found to retry.")
            
        # If successful, delete from failed_transactions
        await db.delete(tx)
        await db.commit()
        return {"status": "success", "result": result}
        
    except Exception as e:
        tx.retry_count = (tx.retry_count or 0) + 1
        tx.error_message = str(e)
        await db.commit()
        raise HTTPException(status_code=500, detail=f"Retry failed: {str(e)}")

@app.post("/api/failed-transactions/retry-all")
async def retry_all_failed_transactions(db: AsyncSession = Depends(get_db)):
    """
    Retry all failed transactions sequentially.
    Returns summary of successes and failures.
    """
    stmt = (
        select(FailedTransaction)
        .options(defer(FailedTransaction.raw_content))
        .order_by(FailedTransaction.created_at.asc())
    )
    result = await db.execute(stmt)
    failed_list = result.scalars().all()
    
    if not failed_list:
        return {"status": "ok", "total": 0, "succeeded": 0, "failed": 0, "results": []}
        
    from .services.orchestrator import process_transaction, process_manual_transaction, process_parsed_transaction
    
    mm_client = None
    try:
        creds = await get_latest_credentials(db)
        if creds:
            mm_client = await get_monarch_client(db, creds.id)
    except Exception as e:
        print(f"⚠️ Retry all: Could not pre-auth Monarch client ({e}), will auth per-item")

    succeeded = 0
    failed = 0
    results = []
    
    for tx in failed_list:
        tx_id = tx.id
        merchant = (tx.parsed_data or tx.manual_data or {}).get("merchant", f"Transaction #{tx_id}")
        try:
            if tx.parsed_data:
                retry_data = sanitize_failed_transaction_data(dict(tx.parsed_data))
                img_hash = tx.image_hash or f"retry_{tx.id}_{uuid.uuid4().hex[:6]}"
                res = await process_parsed_transaction(
                    data=retry_data,
                    image_hash=img_hash,
                    db=db,
                    user_currency_override=retry_data.get("currency") or tx.user_currency,
                    force_override=True,
                    mm_client=mm_client,
                )
            elif tx.source_type == "manual" and tx.manual_data:
                retry_data = sanitize_failed_transaction_data(dict(tx.manual_data))
                res = await process_manual_transaction(
                    manual_data=retry_data,
                    db=db,
                    force_override=True,
                    mm_client=mm_client,
                )
            else:
                raw_res = await db.execute(
                    select(FailedTransaction.raw_content).where(FailedTransaction.id == tx_id)
                )
                raw_bytes = raw_res.scalar_one_or_none()
                if raw_bytes:
                    res = await process_transaction(
                        content=raw_bytes,
                        db=db,
                        user_currency=tx.user_currency,
                        force_override=True,
                        mm_client=mm_client,
                    )
                else:
                    raise ValueError("No data or content available to retry")
                
            await db.delete(tx)
            await db.commit()
            succeeded += 1
            results.append({"id": tx_id, "merchant": merchant, "status": "success"})
        except Exception as e:
            tx.retry_count = (tx.retry_count or 0) + 1
            tx.error_message = str(e)
            await db.commit()
            failed += 1
            results.append({"id": tx_id, "merchant": merchant, "status": "failed", "error": str(e)})
            
    return {
        "status": "ok",
        "total": len(failed_list),
        "succeeded": succeeded,
        "failed": failed,
        "results": results
    }

@app.delete("/api/failed-transactions/{failed_id}")
async def delete_failed_transaction(failed_id: int, db: AsyncSession = Depends(get_db)):
    tx = await db.get(FailedTransaction, failed_id)
    if not tx:
        raise HTTPException(status_code=404, detail="Failed transaction not found")
    await db.delete(tx)
    await db.commit()
    return {"status": "ok", "message": "Failed transaction deleted"}

@app.delete("/api/failed-transactions")
async def clear_all_failed_transactions(db: AsyncSession = Depends(get_db)):
    from sqlalchemy import delete as sql_delete
    await db.execute(sql_delete(FailedTransaction))
    await db.commit()
    return {"status": "ok", "message": "All failed transactions cleared"}


# =============================================================================
# 🔥 IGNITE — FIRE Simulation Routes
# =============================================================================

@app.get("/fire", response_class=HTMLResponse)
async def fire_page(request: Request):
    """Serve the Ignite FIRE dashboard page."""
    fire_html = _read_static_html("bridge_app/static/fire.html")
    
    # Inject authentication state
    is_auth_str = "true" if request.state.is_authenticated else "false"
    fire_html = fire_html.replace(
        "/* INIT_AUTH_STATE */", 
        f"</style><script>window.IS_AUTHENTICATED = {is_auth_str};</script><style>"
    )
    fire_html = _inject_shared_footer(fire_html)
    
    return HTMLResponse(content=fire_html)


class FireSettingsUpdate(BaseModel):
    current_age: Optional[int] = None
    retirement_age: Optional[int] = None
    annual_contribution: Optional[int] = None
    annual_retirement_spending: Optional[int] = None
    risk_tolerance: Optional[str] = None
    inflation_rate: Optional[float] = None
    final_age: Optional[int] = None
    social_security_enabled: Optional[bool] = None
    social_security_pia: Optional[int] = None
    social_security_fra: Optional[int] = None
    social_security_birth_month: Optional[int] = None
    social_security_birth_year: Optional[int] = None
    social_security_withdrawal_month: Optional[int] = None
    social_security_withdrawal_year: Optional[int] = None
    effective_tax_rate: Optional[float] = None
    pre_medicare_healthcare: Optional[int] = None
    post_75_spend_change: Optional[float] = None
    ss_stop_work_adjust: Optional[bool] = None
    tax_regime: Optional[str] = None
    barista_annual_income: Optional[int] = None
    barista_until_age: Optional[int] = None
    withdrawal_strategy: Optional[str] = None
    guardrail_cut_pct: Optional[float] = None
    return_model: Optional[str] = None
    glidepath_enabled: Optional[bool] = None
    custom_return: Optional[float] = None
    custom_volatility: Optional[float] = None
    cashflow_events: Optional[List[dict]] = None
    ss_spouse_enabled: Optional[bool] = None
    ss_spouse_pia: Optional[int] = None
    ss_spouse_fra: Optional[int] = None
    ss_spouse_birth_month: Optional[int] = None
    ss_spouse_birth_year: Optional[int] = None
    ss_spouse_withdrawal_month: Optional[int] = None
    ss_spouse_withdrawal_year: Optional[int] = None
    ss_spouse_stop_work_adjust: Optional[bool] = None


def _fire_settings_to_dict(settings_obj: Any) -> dict:
    def _val(attr: str, default: Any) -> Any:
        v = getattr(settings_obj, attr, None)
        return v if v is not None else default

    return {
        "current_age": _val("current_age", 30),
        "retirement_age": _val("retirement_age", 55),
        "annual_contribution": _val("annual_contribution", 50000),
        "annual_retirement_spending": _val("annual_retirement_spending", 40000),
        "risk_tolerance": _val("risk_tolerance", "moderate"),
        "inflation_rate": _val("inflation_rate", 0.03),
        "final_age": _val("final_age", 85),
        "social_security_enabled": bool(_val("social_security_enabled", False)),
        "social_security_pia": _val("social_security_pia", 0),
        "social_security_fra": _val("social_security_fra", 67),
        "social_security_birth_month": _val("social_security_birth_month", 1),
        "social_security_birth_year": _val("social_security_birth_year", 1980),
        "social_security_withdrawal_month": _val("social_security_withdrawal_month", 1),
        "social_security_withdrawal_year": _val("social_security_withdrawal_year", 2047),
        "effective_tax_rate": float(_val("effective_tax_rate", 0.0)),
        "pre_medicare_healthcare": int(_val("pre_medicare_healthcare", 0)),
        "post_75_spend_change": float(_val("post_75_spend_change", 0.0)),
        "ss_stop_work_adjust": bool(_val("ss_stop_work_adjust", False)),
        "tax_regime": _val("tax_regime", "us_federal"),
        "barista_annual_income": int(_val("barista_annual_income", 0)),
        "barista_until_age": int(_val("barista_until_age", 65)),
        "withdrawal_strategy": _val("withdrawal_strategy", "fixed"),
        "guardrail_cut_pct": float(_val("guardrail_cut_pct", 0.15)),
        "return_model": _val("return_model", "normal"),
        "glidepath_enabled": bool(_val("glidepath_enabled", False)),
        "custom_return": float(_val("custom_return", 0.07)),
        "custom_volatility": float(_val("custom_volatility", 0.14)),
        "cashflow_events": list(_val("cashflow_events", [])),
        "ss_spouse_enabled": bool(_val("ss_spouse_enabled", False)),
        "ss_spouse_pia": int(_val("ss_spouse_pia", 0)),
        "ss_spouse_fra": int(_val("ss_spouse_fra", 67)),
        "ss_spouse_birth_month": int(_val("ss_spouse_birth_month", 1)),
        "ss_spouse_birth_year": int(_val("ss_spouse_birth_year", 1981)),
        "ss_spouse_withdrawal_month": int(_val("ss_spouse_withdrawal_month", 1)),
        "ss_spouse_withdrawal_year": int(_val("ss_spouse_withdrawal_year", 2048)),
        "ss_spouse_stop_work_adjust": bool(_val("ss_spouse_stop_work_adjust", False)),
    }


@app.get("/api/fire/settings")
async def get_fire_settings(request: Request, db: AsyncSession = Depends(get_db)):
    """Get current FIRE simulation settings."""
    if not request.state.is_authenticated:
        # Return default values for unauthenticated users instead of reading DB
        return DEMO_DEFAULTS.copy()

    result = await db.execute(select(FireSettings).where(FireSettings.id == 1))
    settings = result.scalar_one_or_none()

    if not settings:
        # Create default settings
        settings = FireSettings(id=1)
        db.add(settings)
        await db.commit()
        await db.refresh(settings)

    return _fire_settings_to_dict(settings)


@app.put("/api/fire/settings")
async def update_fire_settings(
    request: Request,
    updates: FireSettingsUpdate,
    db: AsyncSession = Depends(get_db)
):
    """Update FIRE simulation settings."""
    if not request.state.is_authenticated:
        # Pretend it updated for unauthorized users
        return {
            "status": "success",
            **updates.model_dump(exclude_none=True)
        }

    result = await db.execute(select(FireSettings).where(FireSettings.id == 1))
    settings = result.scalar_one_or_none()

    if not settings:
        settings = FireSettings(id=1)
        db.add(settings)

    # Apply updates
    update_data = updates.model_dump(exclude_none=True)
    for key, value in update_data.items():
        setattr(settings, key, value)

    await db.commit()
    await db.refresh(settings)

    return {
        "status": "success",
        **_fire_settings_to_dict(settings),
    }


class SimulateRequest(BaseModel):
    settings: Optional[FireSettingsUpdate] = None
    current_portfolio: Optional[float] = None
    demo_pre_tax: Optional[float] = None
    demo_tax_free: Optional[float] = None
    demo_taxable: Optional[float] = None
    is_demo: bool = False
    force_refresh: bool = False


def _build_simulation_response(
    result,
    current_portfolio: float,
    account_breakdown: list,
    monthly_spend_avg: float,
    settings_dict: dict,
    saved_settings_dict: dict,
    tax_bucket_summary: dict,
    cashflow_metrics: dict,
) -> dict:
    return {
        "years": result.years,
        "percentile_5": result.percentile_5,
        "percentile_25": result.percentile_25,
        "percentile_50": result.percentile_50,
        "percentile_75": result.percentile_75,
        "percentile_95": result.percentile_95,
        "retirement_probability": result.retirement_probability,
        "fire_date_age": result.fire_date_age,
        "fire_date_year": result.fire_date_year,
        "swr": result.swr,
        "required_spend_for_target": result.required_spend_for_target,
        "effective_ss_pia": result.effective_ss_pia,
        "effective_ss_mba": result.effective_ss_mba,
        "effective_spouse_pia": result.effective_spouse_pia,
        "effective_spouse_mba": result.effective_spouse_mba,
        "fi_number": result.fi_number,
        "fi_progress_pct": result.fi_progress_pct,
        "coast_fire_number": result.coast_fire_number,
        "coast_fire_age": result.coast_fire_age,
        "current_portfolio": current_portfolio,
        "risk_profile_label": result.risk_profile_label,
        "account_breakdown": account_breakdown,
        "tax_bucket_summary": tax_bucket_summary,
        "cashflow_metrics": cashflow_metrics,
        "monthly_spend_avg": monthly_spend_avg,
        "settings": settings_dict,
        "saved_settings": saved_settings_dict,
    }


def _build_sim_input_from_dict(settings_dict: dict, portfolio: float) -> "SimulationInput":
    from .services.fire_engine import SimulationInput

    return SimulationInput(
        current_portfolio=portfolio,
        current_age=settings_dict["current_age"],
        retirement_age=settings_dict["retirement_age"],
        annual_contribution=settings_dict["annual_contribution"],
        annual_retirement_spending=settings_dict["annual_retirement_spending"],
        risk_tolerance=settings_dict["risk_tolerance"],
        inflation_rate=settings_dict["inflation_rate"],
        final_age=settings_dict["final_age"],
        social_security_enabled=settings_dict["social_security_enabled"],
        social_security_pia=settings_dict["social_security_pia"],
        social_security_fra=settings_dict["social_security_fra"],
        social_security_birth_month=settings_dict["social_security_birth_month"],
        social_security_birth_year=settings_dict["social_security_birth_year"],
        social_security_withdrawal_month=settings_dict["social_security_withdrawal_month"],
        social_security_withdrawal_year=settings_dict["social_security_withdrawal_year"],
        effective_tax_rate=settings_dict.get("effective_tax_rate", 0.0),
        pre_medicare_healthcare=settings_dict.get("pre_medicare_healthcare", 0),
        post_75_spend_change=settings_dict.get("post_75_spend_change", 0.0),
        ss_stop_work_adjust=settings_dict.get("ss_stop_work_adjust", False),
        tax_regime=settings_dict.get("tax_regime", "us_federal"),
        barista_annual_income=settings_dict.get("barista_annual_income", 0),
        barista_until_age=settings_dict.get("barista_until_age", 65),
        withdrawal_strategy=settings_dict.get("withdrawal_strategy", "fixed"),
        guardrail_cut_pct=settings_dict.get("guardrail_cut_pct", 0.15),
        return_model=settings_dict.get("return_model", "normal"),
        glidepath_enabled=settings_dict.get("glidepath_enabled", False),
        custom_return=settings_dict.get("custom_return", 0.07),
        custom_volatility=settings_dict.get("custom_volatility", 0.14),
        cashflow_events=settings_dict.get("cashflow_events") or [],
        ss_spouse_enabled=settings_dict.get("ss_spouse_enabled", False),
        ss_spouse_pia=settings_dict.get("ss_spouse_pia", 0),
        ss_spouse_fra=settings_dict.get("ss_spouse_fra", 67),
        ss_spouse_birth_month=settings_dict.get("ss_spouse_birth_month", 1),
        ss_spouse_birth_year=settings_dict.get("ss_spouse_birth_year", 1981),
        ss_spouse_withdrawal_month=settings_dict.get("ss_spouse_withdrawal_month", 1),
        ss_spouse_withdrawal_year=settings_dict.get("ss_spouse_withdrawal_year", 2048),
        ss_spouse_stop_work_adjust=settings_dict.get("ss_spouse_stop_work_adjust", False),
    )


def _handle_demo_simulation(req: Optional[SimulateRequest]) -> dict:
    from .services.fire_engine import simulate, summarize_tax_buckets

    saved_settings = DEMO_DEFAULTS.copy()
    overrides = req.settings.model_dump(exclude_none=True) if (req and req.settings) else {}
    active_settings = {**saved_settings, **overrides}

    default_pre_tax = 300_000.0
    default_tax_free = 100_000.0
    default_taxable = 100_000.0

    has_bucket_override = req is not None and any(
        val is not None
        for val in (req.demo_pre_tax, req.demo_tax_free, req.demo_taxable)
    )
    if has_bucket_override:
        pre_tax_bal = round(max(0.0, float(req.demo_pre_tax if req.demo_pre_tax is not None else default_pre_tax)), 2)
        tax_free_bal = round(max(0.0, float(req.demo_tax_free if req.demo_tax_free is not None else default_tax_free)), 2)
        taxable_bal = round(max(0.0, float(req.demo_taxable if req.demo_taxable is not None else default_taxable)), 2)
        demo_portfolio = round(pre_tax_bal + tax_free_bal + taxable_bal, 2)
    elif req and req.current_portfolio is not None:
        demo_portfolio = round(max(0.0, float(req.current_portfolio)), 2)
        pre_tax_bal = round(demo_portfolio * 0.60, 2)
        tax_free_bal = round(demo_portfolio * 0.20, 2)
        taxable_bal = round(max(0.0, demo_portfolio - pre_tax_bal - tax_free_bal), 2)
    else:
        pre_tax_bal = default_pre_tax
        tax_free_bal = default_tax_free
        taxable_bal = default_taxable
        demo_portfolio = 500_000.0

    demo_breakdown = [
        {
            "name": "401(k) Plan",
            "balance": pre_tax_bal,
            "type": "Investments",
            "subtype": "401k",
            "isAsset": True,
            "taxBucket": "pre_tax",
        },
        {
            "name": "Roth IRA",
            "balance": tax_free_bal,
            "type": "Investments",
            "subtype": "Roth IRA",
            "isAsset": True,
            "taxBucket": "tax_free",
        },
        {
            "name": "Taxable Brokerage",
            "balance": taxable_bal,
            "type": "Investments",
            "subtype": "Brokerage",
            "isAsset": True,
            "taxBucket": "taxable",
        },
    ]
    demo_cashflow_metrics = {
        "monthly_spend_avg": 6015.0,
        "raw_monthly_spend_avg": 6650.0,
        "annual_savings_avg": 30000,
        "annual_income_avg": 110000,
        "savings_rate": 0.273,
        "outlier_months_trimmed": 1,
    }

    sim_input = _build_sim_input_from_dict(active_settings, demo_portfolio)
    result = simulate(sim_input)
    tax_bucket_summary = summarize_tax_buckets(
        demo_breakdown,
        inp=sim_input,
        safe_spend=result.required_spend_for_target,
    )

    return _build_simulation_response(
        result=result,
        current_portfolio=demo_portfolio,
        account_breakdown=demo_breakdown,
        monthly_spend_avg=demo_cashflow_metrics["monthly_spend_avg"],
        settings_dict=active_settings,
        saved_settings_dict=saved_settings,
        tax_bucket_summary=tax_bucket_summary,
        cashflow_metrics=demo_cashflow_metrics,
    )


@app.post("/api/fire/simulate")
async def run_fire_simulation(request: Request, req: Optional[SimulateRequest] = None, db: AsyncSession = Depends(get_db)):
    """
    Run a full FIRE Monte Carlo simulation using live Monarch data.
    Set DEMO_MODE=1 in env to return static fictional data for recording/testing.
    """
    from .services.fire_engine import (
        simulate,
        filter_accounts,
        summarize_tax_buckets,
        extract_cashflow_metrics,
    )

    # ── Demo Mode Enforcement ──────────────────────────────────────────────
    is_demo = (req and req.is_demo) or not request.state.is_authenticated

    if is_demo:
        return await run_in_threadpool(_handle_demo_simulation, req)
    # ── End Demo Mode ──────────────────────────────────────────────────────

    # 1. Get Monarch client
    creds = await get_latest_credentials(db)
    if not creds:
        raise HTTPException(status_code=503, detail="No Monarch credentials configured.")

    try:
        mm = await get_monarch_client(db, creds.id)
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Monarch connection failed: {e}")

    # 2 & 3. Fetch accounts and trailing 12 complete calendar months of cashflow concurrently
    now = datetime.now()
    end_dt = now.replace(day=1) - timedelta(days=1)
    start_year = end_dt.year if end_dt.month == 12 else end_dt.year - 1
    start_month = 1 if end_dt.month == 12 else end_dt.month + 1
    start_date = f"{start_year:04d}-{start_month:02d}-01"
    end_date = end_dt.strftime("%Y-%m-%d")
    force_refresh = bool(req and req.force_refresh)

    accounts_res, cashflow_res = await asyncio.gather(
        _get_accounts_cached(mm, force_refresh=force_refresh),
        get_cashflow_summary_cached(mm, start_date=start_date, end_date=end_date, force_refresh=force_refresh),
        return_exceptions=True,
    )

    if isinstance(accounts_res, Exception):
        raise HTTPException(status_code=502, detail=f"Failed to fetch accounts: {accounts_res}")
    try:
        total_portfolio, account_breakdown = filter_accounts(accounts_res)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to fetch accounts: {e}")

    # Gather stored monthly expenses from SpendingReport for outlier trimming if available
    monthly_expenses: List[float] = []
    try:
        sr_stmt = select(SpendingReport).where(SpendingReport.year.in_([start_year, end_dt.year]))
        sr_res = await db.execute(sr_stmt)
        start_ym = start_date[:7]
        end_ym = end_date[:7]
        for sr in sr_res.scalars().all():
            for ym, val in (sr.monthly_spending or {}).items():
                if start_ym <= ym <= end_ym and val is not None:
                    monthly_expenses.append(float(val))
    except Exception as e:
        print(f"⚠️ Could not query SpendingReport monthly expenses: {e}")

    if isinstance(cashflow_res, Exception):
        print(f"⚠️ Could not fetch cashflow: {cashflow_res}")
        cashflow_metrics = extract_cashflow_metrics({}, monthly_expenses)
    else:
        try:
            cashflow_metrics = extract_cashflow_metrics(cashflow_res, monthly_expenses)
        except Exception as e:
            print(f"⚠️ Could not parse cashflow: {e}")
            cashflow_metrics = extract_cashflow_metrics({}, monthly_expenses)

    # 4. Load settings and merge transient What-If overrides (without mutating DB)
    settings_result = await db.execute(select(FireSettings).where(FireSettings.id == 1))
    settings = settings_result.scalar_one_or_none()
    if not settings:
        settings = FireSettings(id=1)

    saved_settings_dict = _fire_settings_to_dict(settings)
    overrides = req.settings.model_dump(exclude_none=True) if (req and req.settings) else {}
    active_settings_dict = {**saved_settings_dict, **overrides}

    # 5. Build simulation input
    sim_input = _build_sim_input_from_dict(active_settings_dict, total_portfolio)

    # 6. Run simulation
    try:
        result = await run_in_threadpool(simulate, sim_input)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Simulation failed: {e}")

    tax_bucket_summary = summarize_tax_buckets(
        account_breakdown,
        inp=sim_input,
        safe_spend=result.required_spend_for_target,
    )

    # 7. Return results
    return _build_simulation_response(
        result=result,
        current_portfolio=result.current_portfolio,
        account_breakdown=account_breakdown,
        monthly_spend_avg=cashflow_metrics["monthly_spend_avg"],
        settings_dict=active_settings_dict,
        saved_settings_dict=saved_settings_dict,
        tax_bucket_summary=tax_bucket_summary,
        cashflow_metrics=cashflow_metrics,
    )


# =============================================================================
# 📊 SPENDING REPORT Routes
# =============================================================================

@app.get("/spending", response_class=HTMLResponse)
async def spending_page(request: Request):
    """Serve the Spending Report dashboard page."""
    spending_html = _read_static_html("bridge_app/static/spending.html")
    
    # Inject authentication state
    is_auth_str = "true" if request.state.is_authenticated else "false"
    spending_html = spending_html.replace(
        "/* INIT_AUTH_STATE */", 
        f"</style><script>window.IS_AUTHENTICATED = {is_auth_str};</script><style>"
    )
    spending_html = _inject_shared_footer(spending_html)
    
    return HTMLResponse(content=spending_html)


@app.get("/api/spending")
async def get_spending_report_endpoint(
    request: Request,
    year: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
):
    """Fetch stored spending report for a given year."""
    from .services.currency import get_annual_average_rate
    from .services.spending_service import (
        DE_TAX_ESTIMATE_MIN_YEAR,
        calculate_coupled_us_de_taxes,
        calculate_de_dividend_tax,
        calculate_de_gkv_liability,
        calculate_us_residency_comparison,
    )

    target_year = year or datetime.now().year
    
    stmt = (
        select(SpendingReport)
        .where(SpendingReport.year == target_year)
        .order_by(SpendingReport.updated_at.desc())
    )
    res = await db.execute(stmt)
    report = res.scalars().first()

    if not report:
        return {
            "status": "not_found",
            "year": target_year,
            "message": f"No spending report found for {target_year}. Click Recalculate to generate one.",
        }

    us_tax_estimate = None
    de_tax_estimate = None
    de_gkv_estimate = None
    combined_tax_summary = None
    us_residency_comparison = None
    if report.year >= DE_TAX_ESTIMATE_MIN_YEAR and isinstance(report.summary, dict):
        has_de_taxable = report.summary.get("de_taxable_income") is not None
        us_breakdown = report.summary.get("taxable_earnings_breakdown")
        has_us_breakdown = isinstance(us_breakdown, dict)
        if has_de_taxable or has_us_breakdown:
            try:
                fx_meta = await get_annual_average_rate("USD", "EUR", report.year)
            except Exception as fx_err:
                logger.warning(
                    f"Failed to fetch annual USD->EUR FX rate for {report.year}: {fx_err}"
                )
                fx_meta = {
                    "rate": 0.92,
                    "start_date": None,
                    "end_date": None,
                    "days_count": 0,
                    "year": report.year,
                    "source": "static_fallback",
                    "is_fallback": True,
                }
            de_taxable_usd = report.summary.get("de_taxable_income")
            de_breakdown_raw = report.summary.get("de_taxable_income_breakdown")
            de_breakdown_dict = (
                de_breakdown_raw if isinstance(de_breakdown_raw, dict) else None
            )
            de_progression_usd = float(
                report.summary.get("de_progression_income_usd") or 0.0
            )
            de_gkv_estimate = (
                calculate_de_gkv_liability(
                    de_taxable_usd,
                    year=report.year,
                    usd_to_eur_rate=fx_meta["rate"],
                    fx_meta=fx_meta,
                    de_breakdown=de_breakdown_dict,
                )
                if has_de_taxable
                else None
            )
            if has_us_breakdown:
                if de_breakdown_dict is not None:
                    de_div_usd = float(de_breakdown_dict.get("dividends", 0.0) or 0.0)
                    de_cg_usd = float(
                        de_breakdown_dict.get("capital_gains", 0.0) or 0.0
                    )
                elif has_de_taxable:
                    de_div_usd = float(de_taxable_usd or 0.0)
                    de_cg_usd = 0.0
                else:
                    de_div_usd = 0.0
                    de_cg_usd = 0.0

                coupled = calculate_coupled_us_de_taxes(
                    year=report.year,
                    usd_to_eur_rate=fx_meta["rate"],
                    us_dividends_usd=float(us_breakdown.get("dividends", 0.0) or 0.0),
                    us_capital_gains_usd=float(
                        us_breakdown.get("capital_gains", 0.0) or 0.0
                    ),
                    us_interest_usd=float(us_breakdown.get("interest", 0.0) or 0.0),
                    us_wages_bonus_usd=float(
                        us_breakdown.get("wages_bonus", 0.0) or 0.0
                    ),
                    de_dividends_usd=de_div_usd,
                    de_capital_gains_usd=de_cg_usd,
                    gkv_sonderausgaben_eur=(
                        de_gkv_estimate["already_paid_eur"] if de_gkv_estimate else 0.0
                    ),
                    de_gkv_assessed_eur=(
                        de_gkv_estimate["total_assessed_eur"] if de_gkv_estimate else 0.0
                    ),
                    de_gkv_remaining_owed_eur=(
                        de_gkv_estimate["remaining_owed_eur"] if de_gkv_estimate else 0.0
                    ),
                    de_gkv_already_paid_eur=(
                        de_gkv_estimate["already_paid_eur"] if de_gkv_estimate else 0.0
                    ),
                    fx_meta=fx_meta,
                    de_breakdown=de_breakdown_dict,
                    de_progression_income_usd=de_progression_usd,
                )
                if coupled is not None:
                    us_tax_estimate = coupled["us_tax_estimate"]
                    de_tax_estimate = coupled["de_tax_estimate"] if has_de_taxable else None
                    combined_tax_summary = coupled["combined_tax_summary"]
                    us_residency_comparison = calculate_us_residency_comparison(
                        year=report.year,
                        usd_to_eur_rate=fx_meta["rate"],
                        baseline_us_breakdown=us_breakdown,
                        baseline_de_breakdown=de_breakdown_dict,
                        de_progression_income_usd=de_progression_usd,
                        fx_meta=fx_meta,
                        coupled_baseline=coupled,
                        de_gkv_baseline=de_gkv_estimate,
                    )
            else:
                de_tax_estimate = calculate_de_dividend_tax(
                    de_taxable_usd,
                    year=report.year,
                    usd_to_eur_rate=fx_meta["rate"],
                    fx_meta=fx_meta,
                    gkv_sonderausgaben_eur=(
                        de_gkv_estimate["already_paid_eur"] if de_gkv_estimate else 0.0
                    ),
                    de_breakdown=de_breakdown_dict,
                    de_progression_income_usd=de_progression_usd,
                )

    return {
        "status": "ok",
        "year": report.year,
        "start_date": report.start_date,
        "end_date": report.end_date,
        "include_hidden": report.include_hidden,
        "summary": report.summary,
        "us_tax_estimate": us_tax_estimate,
        "de_tax_estimate": de_tax_estimate,
        "de_gkv_estimate": de_gkv_estimate,
        "combined_tax_summary": combined_tax_summary,
        "us_residency_comparison": us_residency_comparison,
        "category_groups": report.category_groups,
        "categories": report.categories,
        "category_to_group": report.category_to_group or {},
        "monthly_spending": report.monthly_spending,
        "monthly_category_groups": report.monthly_category_groups,
        "monthly_categories": report.monthly_categories,
        "daily_spending": (report.summary or {}).get("daily_spending") or {},
        "daily_category_groups": (report.summary or {}).get("daily_category_groups") or {},
        "daily_categories": (report.summary or {}).get("daily_categories") or {},
        "sync_status": report.sync_status,
        "error_message": report.error_message,
        "last_synced_at": format_utc_iso(report.last_synced_at),
        "updated_at": format_utc_iso(report.updated_at),
    }


class TaxSimulatorEvent(BaseModel):
    event_type: str
    amount: float
    currency: str = "USD"


class TaxSimulatorRequest(BaseModel):
    year: Optional[int] = None
    events: list[TaxSimulatorEvent]


@app.post("/api/spending/tax-simulator")
async def tax_simulator_endpoint(
    payload: TaxSimulatorRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Simulate the marginal US tax, German tax, and TK GKV/PV impact of incremental income events."""
    from .services.currency import get_annual_average_rate
    from .services.spending_service import (
        DE_TAX_ESTIMATE_MIN_YEAR,
        simulate_tax_impact,
    )

    target_year = payload.year or datetime.now().year
    if target_year < DE_TAX_ESTIMATE_MIN_YEAR:
        raise HTTPException(
            status_code=400,
            detail=f"Tax simulator is only available for {DE_TAX_ESTIMATE_MIN_YEAR} and later.",
        )

    stmt = (
        select(SpendingReport)
        .where(SpendingReport.year == target_year)
        .order_by(SpendingReport.updated_at.desc())
    )
    res = await db.execute(stmt)
    report = res.scalars().first()
    if not report:
        raise HTTPException(
            status_code=404,
            detail=f"No spending report found for {target_year}. Click Refresh Data to generate one.",
        )

    summary = report.summary if isinstance(report.summary, dict) else {}
    us_breakdown = summary.get("taxable_earnings_breakdown")
    if not isinstance(us_breakdown, dict):
        raise HTTPException(
            status_code=400,
            detail=f"Spending report for {target_year} needs recalculation before running the tax simulator.",
        )

    de_breakdown = summary.get("de_taxable_income_breakdown")
    if not isinstance(de_breakdown, dict):
        de_breakdown = {
            "dividends": float(summary.get("de_taxable_income") or 0.0),
            "capital_gains": 0.0,
        }

    try:
        fx_meta = await get_annual_average_rate("USD", "EUR", report.year)
    except Exception as fx_err:
        logger.warning(
            f"Failed to fetch annual USD->EUR FX rate for {report.year}: {fx_err}"
        )
        fx_meta = {
            "rate": 0.92,
            "start_date": None,
            "end_date": None,
            "days_count": 0,
            "year": report.year,
            "source": "static_fallback",
            "is_fallback": True,
        }

    de_progression_usd = float(summary.get("de_progression_income_usd") or 0.0)
    try:
        result = simulate_tax_impact(
            year=report.year,
            usd_to_eur_rate=fx_meta["rate"],
            baseline_us_breakdown=us_breakdown,
            baseline_de_breakdown=de_breakdown,
            events=[ev.model_dump() for ev in payload.events],
            fx_meta=fx_meta,
            de_progression_income_usd=de_progression_usd,
        )
    except ValueError as val_err:
        raise HTTPException(status_code=400, detail=str(val_err))

    return {"status": "ok", **(result or {})}


class ResidencyComparisonRequest(BaseModel):
    year: Optional[int] = None
    state_code: str = "none"
    custom_state_rate_pct: float = 0.0
    us_health_insurance_usd: float = 0.0
    qualified_dividend_ratio: Optional[float] = None
    stcg_ratio: Optional[float] = None
    include_wages_bonus: bool = True


@app.post("/api/spending/residency-comparison")
async def residency_comparison_endpoint(
    payload: ResidencyComparisonRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Compare hypothetical US-resident taxes & healthcare vs. Germany-resident burden."""
    from .services.currency import get_annual_average_rate
    from .services.spending_service import (
        DE_TAX_ESTIMATE_MIN_YEAR,
        US_QUALIFIED_DIVIDEND_RATIO,
        US_STCG_RATIO,
        calculate_us_residency_comparison,
    )

    target_year = payload.year or datetime.now().year
    if target_year < DE_TAX_ESTIMATE_MIN_YEAR:
        raise HTTPException(
            status_code=400,
            detail=f"Residency comparison is only available for {DE_TAX_ESTIMATE_MIN_YEAR} and later.",
        )

    stmt = (
        select(SpendingReport)
        .where(SpendingReport.year == target_year)
        .order_by(SpendingReport.updated_at.desc())
    )
    res = await db.execute(stmt)
    report = res.scalars().first()
    if not report:
        raise HTTPException(
            status_code=404,
            detail=f"No spending report found for {target_year}. Click Refresh Data to generate one.",
        )

    summary = report.summary if isinstance(report.summary, dict) else {}
    us_breakdown = summary.get("taxable_earnings_breakdown")
    if not isinstance(us_breakdown, dict):
        raise HTTPException(
            status_code=400,
            detail=f"Spending report for {target_year} needs recalculation before running the residency comparison.",
        )

    de_breakdown = summary.get("de_taxable_income_breakdown")
    if not isinstance(de_breakdown, dict):
        de_breakdown = {
            "dividends": float(summary.get("de_taxable_income") or 0.0),
            "capital_gains": 0.0,
        }

    try:
        fx_meta = await get_annual_average_rate("USD", "EUR", report.year)
    except Exception as fx_err:
        logger.warning(
            f"Failed to fetch annual USD->EUR FX rate for {report.year}: {fx_err}"
        )
        fx_meta = {
            "rate": 0.92,
            "start_date": None,
            "end_date": None,
            "days_count": 0,
            "year": report.year,
            "source": "static_fallback",
            "is_fallback": True,
        }

    de_progression_usd = float(summary.get("de_progression_income_usd") or 0.0)
    qd_ratio = (
        payload.qualified_dividend_ratio
        if payload.qualified_dividend_ratio is not None
        else US_QUALIFIED_DIVIDEND_RATIO
    )
    stcg_ratio = payload.stcg_ratio if payload.stcg_ratio is not None else US_STCG_RATIO
    try:
        result = calculate_us_residency_comparison(
            year=report.year,
            usd_to_eur_rate=fx_meta["rate"],
            baseline_us_breakdown=us_breakdown,
            baseline_de_breakdown=de_breakdown,
            de_progression_income_usd=de_progression_usd,
            state_code=payload.state_code,
            custom_state_rate_pct=payload.custom_state_rate_pct,
            us_health_insurance_usd=payload.us_health_insurance_usd,
            qualified_dividend_ratio=qd_ratio,
            stcg_ratio=stcg_ratio,
            include_wages_bonus=payload.include_wages_bonus,
            fx_meta=fx_meta,
        )
    except ValueError as val_err:
        raise HTTPException(status_code=400, detail=str(val_err))

    return {"status": "ok", **(result or {})}


@app.post("/api/spending/recalculate")
async def recalculate_spending_report_endpoint(
    background_tasks: BackgroundTasks,
    request: Request,
    year: Optional[int] = None,
    include_hidden: bool = False,
    db: AsyncSession = Depends(get_db),
):
    """Trigger background recalculation of the spending report from Monarch Money."""
    from .services.spending_service import calculate_and_save_spending_report
    target_year = year or datetime.now().year

    stmt = (
        select(SpendingReport)
        .where(SpendingReport.year == target_year)
        .order_by(SpendingReport.updated_at.desc())
    )
    res = await db.execute(stmt)
    report = res.scalars().first()

    if not report:
        report = SpendingReport(
            year=target_year,
            start_date=f"{target_year}-01-01",
            end_date=f"{target_year}-12-31",
            include_hidden=include_hidden,
            sync_status="syncing",
        )
        db.add(report)
    else:
        report.sync_status = "syncing"
        report.error_message = None

    await db.commit()

    background_tasks.add_task(
        calculate_and_save_spending_report,
        year=target_year,
        include_hidden=include_hidden,
    )

    return {
        "status": "syncing",
        "year": target_year,
        "message": f"Recalculation started for {target_year}.",
    }


@app.get("/api/spending/status")
async def get_spending_status_endpoint(
    year: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
):
    """Check sync/recalculation status for a given year."""
    target_year = year or datetime.now().year
    stmt = select(SpendingReport).where(SpendingReport.year == target_year).order_by(SpendingReport.updated_at.desc())
    res = await db.execute(stmt)
    report = res.scalars().first()

    if not report:
        return {"status": "not_found", "year": target_year, "sync_status": "none"}

    return {
        "status": "ok",
        "year": report.year,
        "sync_status": report.sync_status,
        "error_message": report.error_message,
        "last_synced_at": format_utc_iso(report.last_synced_at),
        "updated_at": format_utc_iso(report.updated_at),
    }


@app.get("/api/spending/years")
async def get_spending_years_endpoint(db: AsyncSession = Depends(get_db)):
    """List all years that have reports stored in the database."""
    stmt = select(SpendingReport.year).distinct().order_by(SpendingReport.year.desc())
    res = await db.execute(stmt)
    years = [r[0] for r in res.all()]
    current_year = datetime.now().year
    if current_year not in years:
        years.insert(0, current_year)
    return {"years": sorted(list(set(years)), reverse=True)}


# =============================================================================
# 📈 NET WORTH REPORT Routes
# =============================================================================

@app.get("/net-worth", response_class=HTMLResponse)
@app.get("/networth", response_class=HTMLResponse)
async def net_worth_page(request: Request):
    """Serve the Net Worth Performance Analytics dashboard page."""
    net_worth_html = _read_static_html("bridge_app/static/net_worth.html")

    is_auth_str = "true" if request.state.is_authenticated else "false"
    net_worth_html = net_worth_html.replace(
        "/* INIT_AUTH_STATE */",
        f"</style><script>window.IS_AUTHENTICATED = {is_auth_str};</script><style>",
    )
    net_worth_html = _inject_shared_footer(net_worth_html)

    return HTMLResponse(content=net_worth_html)


@app.get("/api/net-worth")
async def get_net_worth_report_endpoint(
    request: Request,
    start_date: str = "2024-01-01",
    db: AsyncSession = Depends(get_db),
):
    """Fetch stored net worth report or compute on-demand if none exists yet."""
    from .services.net_worth_service import (
        calculate_and_save_net_worth_report,
        get_latest_net_worth_report,
        get_net_worth_sync_progress,
    )

    report = await get_latest_net_worth_report(db, start_date=start_date)

    has_weekly = bool(
        report
        and report.summary
        and report.summary.get("weekly_history")
        and len(report.summary["weekly_history"]) > 0
        and isinstance(report.summary["weekly_history"][-1], dict)
        and "retirement_balance" in report.summary["weekly_history"][-1]
    )
    has_retirement = bool(
        report
        and report.summary
        and report.summary.get("retirement_analytics")
        and "has_taxable_retirement_breakdown" in report.summary
    )

    if (
        not report
        or (report.summary is None and report.sync_status != "syncing")
        or (report.sync_status != "syncing" and (not has_weekly or not has_retirement))
    ):
        try:
            return await calculate_and_save_net_worth_report(start_date=start_date)
        except Exception as e:
            logger.warning(f"Auto-calculation of net worth report failed: {e}")
            if not report:
                return {
                    "status": "not_found",
                    "start_date": start_date,
                    "message": f"No net worth report found for {start_date}. Click Refresh Data to generate one.",
                }

    return {
        "status": "ok",
        "start_date": report.start_date,
        "latest_date": report.latest_date,
        "summary": report.summary,
        "retirement_analytics": (report.summary or {}).get("retirement_analytics") or {},
        "history": report.history or [],
        "weekly_history": (report.summary or {}).get("weekly_history") or [],
        "daily_history": (report.summary or {}).get("daily_history") or [],
        "sync_status": report.sync_status,
        "error_message": report.error_message,
        "progress": (
            get_net_worth_sync_progress(start_date)
            if report.sync_status == "syncing"
            else None
        ),
        "last_synced_at": format_utc_iso(report.last_synced_at),
        "updated_at": format_utc_iso(report.updated_at),
    }


@app.post("/api/net-worth/recalculate")
async def recalculate_net_worth_report_endpoint(
    background_tasks: BackgroundTasks,
    request: Request,
    start_date: str = "2024-01-01",
    years: Optional[str] = None,
    full: bool = False,
    background: bool = False,
    db: AsyncSession = Depends(get_db),
):
    """Recalculate the Net Worth Performance report from Monarch Money."""
    from .services.net_worth_service import (
        calculate_and_save_net_worth_report,
        get_latest_net_worth_report,
        init_net_worth_sync_progress,
    )

    parsed_years: Optional[List[int]] = None
    if not full:
        if years:
            try:
                parsed_years = sorted(
                    {int(part.strip()) for part in years.split(",") if part.strip()}
                )
            except ValueError:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid 'years' parameter; expected comma-separated 4-digit years.",
                )
            if not parsed_years or any(y < 2000 or y > 2100 for y in parsed_years):
                raise HTTPException(
                    status_code=400,
                    detail="Invalid 'years' parameter; years must be between 2000 and 2100.",
                )
        else:
            parsed_years = [datetime.now().year]

    if background:
        report = await get_latest_net_worth_report(db, start_date=start_date)
        has_existing_history = bool(
            report and isinstance(report.history, list) and len(report.history) > 0
        )
        if not report:
            report = NetWorthReport(
                start_date=start_date,
                sync_status="syncing",
            )
            db.add(report)
        else:
            report.sync_status = "syncing"
            report.error_message = None
        await db.commit()

        progress = init_net_worth_sync_progress(
            start_date=start_date,
            years=parsed_years if has_existing_history else None,
        )

        background_tasks.add_task(
            calculate_and_save_net_worth_report,
            start_date=start_date,
            years=parsed_years,
        )
        scope_label = (
            "full history"
            if parsed_years is None
            else ", ".join(str(y) for y in parsed_years)
        )
        return {
            "status": "syncing",
            "start_date": start_date,
            "years": parsed_years,
            "progress": progress,
            "message": f"Net worth recalculation started ({scope_label}).",
        }

    try:
        return await calculate_and_save_net_worth_report(
            start_date=start_date,
            years=parsed_years,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/net-worth/status")
async def get_net_worth_status_endpoint(
    start_date: str = "2024-01-01",
    db: AsyncSession = Depends(get_db),
):
    """Check sync/recalculation status for the net worth report."""
    from .services.net_worth_service import (
        get_latest_net_worth_report,
        get_net_worth_sync_progress,
    )

    report = await get_latest_net_worth_report(db, start_date=start_date)
    if not report:
        return {
            "status": "not_found",
            "start_date": start_date,
            "sync_status": "none",
            "progress": get_net_worth_sync_progress(start_date),
        }

    return {
        "status": "ok",
        "start_date": report.start_date,
        "sync_status": report.sync_status,
        "error_message": report.error_message,
        "progress": get_net_worth_sync_progress(start_date),
        "last_synced_at": format_utc_iso(report.last_synced_at),
        "updated_at": format_utc_iso(report.updated_at),
    }


@app.get("/api/net-worth/chart.png")
async def get_net_worth_chart_png_endpoint(
    request: Request,
    start_date: str = "2024-01-01",
    db: AsyncSession = Depends(get_db),
):
    """Generate and return a dark-mode high-resolution PNG chart of Net Worth performance."""
    if not getattr(request.state, "is_authenticated", False):
        raise HTTPException(status_code=401, detail="Unauthorized")

    from .services.net_worth_service import (
        calculate_and_save_net_worth_report,
        generate_net_worth_png,
        get_latest_net_worth_report,
    )

    try:
        import matplotlib  # noqa: F401
    except ImportError:
        raise HTTPException(
            status_code=501, detail="Matplotlib not installed on server"
        )

    report = await get_latest_net_worth_report(db, start_date=start_date)
    if not report or not report.history:
        try:
            payload = await calculate_and_save_net_worth_report(start_date=start_date)
        except Exception as e:
            raise HTTPException(
                status_code=404, detail=f"No net worth report data available: {e}"
            )
    else:
        payload = {
            "summary": report.summary or {},
            "history": report.history or [],
        }

    png_bytes = await run_in_threadpool(generate_net_worth_png, payload)
    if png_bytes is None:
        raise HTTPException(
            status_code=404, detail="Unable to generate chart from empty history"
        )

    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={
            "Content-Disposition": 'inline; filename="net_worth_performance.png"'
        },
    )


# =============================================================================
# 💼 INVESTMENT ACCOUNTS ANALYTICS Routes
# =============================================================================

@app.get("/investments", response_class=HTMLResponse)
async def investments_page(request: Request):
    """Serve the Per-Account Investment Analytics dashboard page."""
    inv_html = _read_static_html("bridge_app/static/investments.html")

    is_auth_str = "true" if request.state.is_authenticated else "false"
    inv_html = inv_html.replace(
        "/* INIT_AUTH_STATE */",
        f"</style><script>window.IS_AUTHENTICATED = {is_auth_str};</script><style>",
    )
    inv_html = _inject_shared_footer(inv_html)

    return HTMLResponse(content=inv_html)


@app.get("/api/investments")
async def get_investments_report_endpoint(
    request: Request,
    start_date: str = "2024-01-01",
    db: AsyncSession = Depends(get_db),
):
    """Fetch stored per-account investment analytics report or compute on-demand."""
    from .services.investment_accounts_service import (
        calculate_and_save_investments_report,
        get_investments_sync_progress,
        get_latest_investments_report,
    )

    report = await get_latest_investments_report(db, start_date=start_date)

    if not report or (report.summary is None and report.sync_status != "syncing"):
        try:
            return await calculate_and_save_investments_report(start_date=start_date)
        except Exception as e:
            logger.warning(f"Auto-calculation of investments report failed: {e}")
            if not report:
                return {
                    "status": "not_found",
                    "start_date": start_date,
                    "message": f"No investments report found for {start_date}. Click Refresh Data to sync.",
                }

    return {
        "status": "ok",
        "start_date": report.start_date,
        "latest_date": report.latest_date,
        "summary": report.summary or {},
        "accounts": report.accounts or [],
        "benchmark": report.benchmark or {},
        "sync_status": report.sync_status,
        "error_message": report.error_message,
        "progress": (
            get_investments_sync_progress(start_date)
            if report.sync_status == "syncing"
            else None
        ),
        "last_synced_at": format_utc_iso(report.last_synced_at),
        "updated_at": format_utc_iso(report.updated_at),
    }


@app.post("/api/investments/recalculate")
async def recalculate_investments_report_endpoint(
    background_tasks: BackgroundTasks,
    request: Request,
    start_date: str = "2024-01-01",
    years: Optional[str] = None,
    full: bool = False,
    background: bool = False,
    db: AsyncSession = Depends(get_db),
):
    """Recalculate per-account investment analytics from Monarch Money.

    Defaults to an incremental refresh of the current calendar year (merged into
    the stored multi-year history from `start_date`, or auto-backfilled if no
    prior report exists). Pass `years=2025,2026` to target specific years or
    `full=true` to force a full historical recompute.
    """
    from .services.investment_accounts_service import (
        calculate_and_save_investments_report,
        get_latest_investments_report,
        init_investments_sync_progress,
    )

    parsed_years: Optional[List[int]] = None
    if not full:
        if years:
            try:
                parsed_years = sorted(
                    {int(part.strip()) for part in years.split(",") if part.strip()}
                )
            except ValueError:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid 'years' parameter; expected comma-separated 4-digit years.",
                )
            if not parsed_years or any(y < 2000 or y > 2100 for y in parsed_years):
                raise HTTPException(
                    status_code=400,
                    detail="Invalid 'years' parameter; years must be between 2000 and 2100.",
                )
        else:
            parsed_years = [datetime.now().year]

    if background:
        report = await get_latest_investments_report(db, start_date=start_date)
        has_existing_accounts = bool(
            report and isinstance(report.accounts, list) and len(report.accounts) > 0
        )
        if report:
            report.sync_status = "syncing"
            report.error_message = None
            await db.commit()

        progress = init_investments_sync_progress(
            start_date=start_date,
            years=parsed_years if has_existing_accounts else None,
        )

        background_tasks.add_task(
            calculate_and_save_investments_report,
            start_date=start_date,
            years=parsed_years,
        )
        scope_label = (
            "full history"
            if parsed_years is None
            else ", ".join(str(y) for y in parsed_years)
        )
        return {
            "status": "syncing",
            "start_date": start_date,
            "years": parsed_years,
            "progress": progress,
            "message": f"Investments recalculation started ({scope_label}).",
        }

    try:
        return await calculate_and_save_investments_report(
            start_date=start_date,
            years=parsed_years,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/investments/status")
async def get_investments_status_endpoint(
    start_date: str = "2024-01-01",
    db: AsyncSession = Depends(get_db),
):
    """Check sync/recalculation status for the per-account investments report."""
    from .services.investment_accounts_service import (
        get_investments_sync_progress,
        get_latest_investments_report,
    )

    report = await get_latest_investments_report(db, start_date=start_date)
    if not report:
        return {
            "status": "not_found",
            "start_date": start_date,
            "sync_status": "none",
            "progress": get_investments_sync_progress(start_date),
        }

    return {
        "status": "ok",
        "start_date": report.start_date,
        "sync_status": report.sync_status,
        "error_message": report.error_message,
        "progress": get_investments_sync_progress(start_date),
        "last_synced_at": format_utc_iso(report.last_synced_at),
        "updated_at": format_utc_iso(report.updated_at),
    }


app.mount("/", StaticFiles(directory="bridge_app/static", html=True), name="static")

