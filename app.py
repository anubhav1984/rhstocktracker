import logging
import os
from typing import Any, Dict, List

import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request, session
from flask_wtf.csrf import CSRFError, CSRFProtect, generate_csrf

from main import DEFAULT_EXCLUDE_TICKERS, reconcile_portfolio
from robinhood_client import RobinhoodClient
from sheets_client import DEFAULT_CREDENTIALS_PATH, SheetsClient

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

app = Flask(__name__)
app.config["SECRET_KEY"] = os.getenv("FLASK_SECRET_KEY") or os.urandom(32)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

csrf = CSRFProtect(app)


@app.errorhandler(CSRFError)
def handle_csrf_error(exc: CSRFError):
    return (
        jsonify(
            {
                "status": "error",
                "message": f"CSRF validation failed: {exc.description}",
            }
        ),
        400,
    )


def _check_system_config() -> Dict[str, Any]:
    sheet_url = (os.getenv("GOOGLE_SHEET_URL") or "").strip()
    has_sheet_url = bool(sheet_url)
    has_credentials = os.path.isfile(DEFAULT_CREDENTIALS_PATH)
    missing: List[str] = []
    if not has_sheet_url:
        missing.append("GOOGLE_SHEET_URL in .env")
    if not has_credentials:
        missing.append("credentials.json")

    return {
        "ready": has_sheet_url and has_credentials,
        "has_sheet_url": has_sheet_url,
        "has_credentials": has_credentials,
        "missing": missing,
    }


@app.route("/", methods=["GET"])
def index():
    default_excludes_str = ", ".join(DEFAULT_EXCLUDE_TICKERS)
    return render_template(
        "index.html",
        default_exclude_tickers=default_excludes_str,
    )


@app.route("/api/csrf-token", methods=["GET"])
def get_csrf_token():
    return jsonify({"csrf_token": generate_csrf()})


@app.route("/api/status", methods=["GET"])
def api_status():
    cfg = _check_system_config()
    return jsonify(
        {
            **cfg,
            "authenticated": bool(session.get("rh_access_token")),
            "default_exclude_tickers": DEFAULT_EXCLUDE_TICKERS,
        }
    )


@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""

    if not username or not password:
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "Username and password are required.",
                }
            ),
            400,
        )

    try:
        client = RobinhoodClient()
        result = client.login(username, password)
    except requests.RequestException as exc:
        logger.exception("Robinhood login request failed")
        return (
            jsonify(
                {
                    "status": "error",
                    "message": f"Network error contacting Robinhood: {exc}",
                }
            ),
            502,
        )

    if result.get("status") == "success":
        session["rh_access_token"] = result["access_token"]
        session.pop("rh_challenge_id", None)
        session.pop("rh_inquiries_url", None)
        return jsonify({"status": "success"})

    if result.get("status") == "mfa_required":
        session["rh_challenge_id"] = result["challenge_id"]
        session["rh_inquiries_url"] = result["inquiries_url"]
        return jsonify(
            {
                "status": "mfa_required",
                "challenge_type": result.get("challenge_type", "sms"),
            }
        )

    return (
        jsonify(
            {
                "status": "error",
                "message": result.get("message", "Authentication failed."),
            }
        ),
        401,
    )


@app.route("/api/mfa", methods=["POST"])
def api_mfa():
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip()
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""

    challenge_id = session.get("rh_challenge_id")
    inquiries_url = session.get("rh_inquiries_url")

    if not challenge_id or not inquiries_url:
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "MFA session expired. Please sign in again.",
                }
            ),
            400,
        )

    if not code:
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "Please enter the verification code.",
                }
            ),
            400,
        )

    if not username or not password:
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "Credentials missing from request. Please sign in again.",
                }
            ),
            400,
        )

    try:
        client = RobinhoodClient(
            challenge_id=challenge_id,
            inquiries_url=inquiries_url,
        )
        result = client.submit_mfa(code, username, password)
    except requests.RequestException as exc:
        logger.exception("Robinhood MFA verification failed")
        return (
            jsonify(
                {
                    "status": "error",
                    "message": f"Network error verifying MFA: {exc}",
                }
            ),
            502,
        )

    if result.get("status") == "success":
        session["rh_access_token"] = result["access_token"]
        session.pop("rh_challenge_id", None)
        session.pop("rh_inquiries_url", None)
        return jsonify({"status": "success"})

    return (
        jsonify(
            {
                "status": "error",
                "message": result.get("message", "MFA verification failed."),
            }
        ),
        401,
    )


@app.route("/api/mfa_fallback", methods=["POST"])
def api_mfa_fallback():
    inquiries_url = session.get("rh_inquiries_url")
    if not inquiries_url:
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "MFA session expired. Please sign in again.",
                }
            ),
            400,
        )

    try:
        client = RobinhoodClient(
            challenge_id=session.get("rh_challenge_id"),
            inquiries_url=inquiries_url,
        )
        result = client.trigger_fallback()
    except requests.RequestException as exc:
        logger.exception("Robinhood MFA fallback failed")
        return (
            jsonify(
                {
                    "status": "error",
                    "message": f"Network error switching MFA method: {exc}",
                }
            ),
            502,
        )

    if result.get("status") == "success":
        session["rh_challenge_id"] = result["challenge_id"]
        return jsonify(
            {
                "status": "success",
                "challenge_type": result.get("challenge_type", "sms"),
            }
        )

    return (
        jsonify(
            {
                "status": "error",
                "message": result.get("message", "Unable to switch to SMS fallback."),
            }
        ),
        400,
    )


@app.route("/api/mfa_poll", methods=["POST"])
def api_mfa_poll():
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""

    challenge_id = session.get("rh_challenge_id")
    inquiries_url = session.get("rh_inquiries_url")

    if not challenge_id or not inquiries_url:
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "Push approval session expired. Please sign in again.",
                }
            ),
            400,
        )

    if not username or not password:
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "Credentials missing from poll request. Please sign in again.",
                }
            ),
            400,
        )

    try:
        client = RobinhoodClient(
            challenge_id=challenge_id,
            inquiries_url=inquiries_url,
        )
        result = client.poll_push_challenge(username, password)
    except requests.RequestException as exc:
        logger.exception("Robinhood push poll failed")
        return (
            jsonify(
                {
                    "status": "error",
                    "message": f"Network error polling approval status: {exc}",
                }
            ),
            502,
        )

    if result.get("status") == "success":
        session["rh_access_token"] = result["access_token"]
        session.pop("rh_challenge_id", None)
        session.pop("rh_inquiries_url", None)
        return jsonify({"status": "success"})

    if result.get("status") == "pending":
        return jsonify({"status": "pending"})

    return (
        jsonify(
            {
                "status": "error",
                "message": result.get("message", "Push approval failed."),
            }
        ),
        400,
    )


@app.route("/api/accounts", methods=["GET"])
def api_accounts():
    access_token = session.get("rh_access_token")
    if not access_token:
        return (
            jsonify({"status": "error", "message": "Not authenticated."}),
            401,
        )

    try:
        client = RobinhoodClient(session_token=access_token)
        accounts = client.get_accounts()
        return jsonify({"status": "success", "accounts": accounts})
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 401:
            session.pop("rh_access_token", None)
            return (
                jsonify(
                    {
                        "status": "error",
                        "message": "Robinhood session expired. Please sign in again.",
                    }
                ),
                401,
            )
        logger.exception("Failed fetching Robinhood accounts")
        return (
            jsonify({"status": "error", "message": f"Robinhood API error: {exc}"}),
            502,
        )
    except Exception as exc:
        logger.exception("Unexpected error fetching accounts")
        return jsonify({"status": "error", "message": str(exc)}), 500


@app.route("/api/sync", methods=["POST"])
def api_sync():
    access_token = session.get("rh_access_token")
    if not access_token:
        return (
            jsonify({"status": "error", "message": "Not authenticated."}),
            401,
        )

    cfg = _check_system_config()
    if not cfg["ready"]:
        return (
            jsonify(
                {
                    "status": "error",
                    "message": f"Missing configuration: {', '.join(cfg['missing'])}.",
                }
            ),
            400,
        )

    data = request.get_json(silent=True) or {}
    account_number = (data.get("account_number") or "").strip() or None
    worksheet_name = (data.get("worksheet_name") or "").strip() or None
    raw_excludes = data.get("exclude_tickers")

    if raw_excludes is None:
        exclude_tickers = DEFAULT_EXCLUDE_TICKERS
    elif isinstance(raw_excludes, str):
        exclude_tickers = [t.strip() for t in raw_excludes.split(",") if t.strip()]
    elif isinstance(raw_excludes, list):
        exclude_tickers = [str(t).strip() for t in raw_excludes if str(t).strip()]
    else:
        exclude_tickers = DEFAULT_EXCLUDE_TICKERS

    try:
        rh_client = RobinhoodClient(session_token=access_token)
        sheets_client = SheetsClient()
        summary = reconcile_portfolio(
            rh_client=rh_client,
            sheets_client=sheets_client,
            exclude_tickers=exclude_tickers,
            account_number=account_number,
            worksheet_name=worksheet_name,
        )
        return jsonify({"status": "success", "summary": summary})
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 401:
            session.pop("rh_access_token", None)
            return (
                jsonify(
                    {
                        "status": "error",
                        "message": "Robinhood session expired. Please sign in again.",
                    }
                ),
                401,
            )
        logger.exception("Robinhood API error during sync")
        return (
            jsonify({"status": "error", "message": f"Robinhood API error: {exc}"}),
            502,
        )
    except Exception as exc:
        logger.exception("Portfolio sync failed")
        return jsonify({"status": "error", "message": str(exc)}), 500


if __name__ == "__main__":
    use_https = os.getenv("USE_HTTPS", "false").lower() == "true"
    ssl_context = "adhoc" if use_https else None
    app.run(host="0.0.0.0", port=5000, debug=False, ssl_context=ssl_context)
