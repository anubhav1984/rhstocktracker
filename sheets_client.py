import logging
import os
from typing import Any, Dict, List, Optional

import gspread
from dotenv import load_dotenv
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials as OAuthCredentials
from google.oauth2.service_account import Credentials
from google_auth_oauthlib.flow import Flow

load_dotenv()

logger = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]
DEFAULT_WORKSHEET_NAME = "testing-agent"
DEFAULT_CREDENTIALS_PATH = "credentials.json"
DEFAULT_CLIENT_SECRET_PATH = "client_secret.json"
DEFAULT_OAUTH_TOKEN_PATH = ".google_token.json"


def load_oauth_credentials(
    token_path: str = DEFAULT_OAUTH_TOKEN_PATH,
    refresh_if_needed: bool = False,
) -> Optional[OAuthCredentials]:
    """Load persisted Google OAuth user credentials, optionally refreshing expired tokens."""
    if not os.path.isfile(token_path):
        return None
    try:
        creds = OAuthCredentials.from_authorized_user_file(token_path, SCOPES)
    except Exception as exc:
        logger.warning("Failed loading OAuth token from '%s': %s", token_path, exc)
        return None

    if refresh_if_needed and creds.expired and creds.refresh_token:
        creds.refresh(GoogleAuthRequest())
        save_oauth_credentials(creds, token_path=token_path)

    return creds


def save_oauth_credentials(
    creds: OAuthCredentials,
    token_path: str = DEFAULT_OAUTH_TOKEN_PATH,
) -> None:
    """Persist Google OAuth user credentials JSON to disk."""
    with open(token_path, "w", encoding="utf-8") as f:
        f.write(creds.to_json())


def clear_oauth_token(token_path: str = DEFAULT_OAUTH_TOKEN_PATH) -> None:
    """Remove persisted Google OAuth token file if present."""
    if os.path.isfile(token_path):
        os.remove(token_path)


def has_valid_oauth_token(token_path: str = DEFAULT_OAUTH_TOKEN_PATH) -> bool:
    """Return True if a valid or refreshable Google OAuth token exists on disk."""
    creds = load_oauth_credentials(token_path=token_path, refresh_if_needed=False)
    if creds is None:
        return False
    return bool(creds.valid or (creds.expired and creds.refresh_token))


def build_oauth_flow(
    redirect_uri: str,
    client_secret_path: str = DEFAULT_CLIENT_SECRET_PATH,
    state: Optional[str] = None,
) -> Flow:
    """Create a Google OAuth 2.0 Flow from client_secret.json (supports web or installed JSON)."""
    if not os.path.isfile(client_secret_path):
        raise FileNotFoundError(
            f"Google OAuth client secrets file not found at '{client_secret_path}'."
        )
    return Flow.from_client_secrets_file(
        client_secret_path,
        scopes=SCOPES,
        state=state,
        redirect_uri=redirect_uri,
    )


def get_google_auth_status(
    credentials_path: str = DEFAULT_CREDENTIALS_PATH,
    client_secret_path: str = DEFAULT_CLIENT_SECRET_PATH,
    token_path: str = DEFAULT_OAUTH_TOKEN_PATH,
) -> Dict[str, Any]:
    """Inspect available Google Sheets auth methods (OAuth 2.0 or Service Account)."""
    has_oauth_client_secret = os.path.isfile(client_secret_path)
    has_oauth_token = has_valid_oauth_token(token_path)
    has_service_account = os.path.isfile(credentials_path)

    if has_oauth_token:
        auth_mode = "oauth"
    elif has_service_account:
        auth_mode = "service_account"
    elif has_oauth_client_secret:
        auth_mode = "oauth_unauthenticated"
    else:
        auth_mode = "none"

    return {
        "google_auth_mode": auth_mode,
        "has_oauth_client_secret": has_oauth_client_secret,
        "has_oauth_token": has_oauth_token,
        "has_service_account": has_service_account,
        "google_connected": has_oauth_token or has_service_account,
    }


class SheetsClient:
    """Google Sheets wrapper supporting Google OAuth 2.0 (.google_token.json) and Service Account (credentials.json)."""

    def __init__(
        self,
        credentials_path: str = DEFAULT_CREDENTIALS_PATH,
        sheet_url: Optional[str] = None,
        token_path: str = DEFAULT_OAUTH_TOKEN_PATH,
    ) -> None:
        self.credentials_path = credentials_path
        self.token_path = token_path
        self.sheet_url = (sheet_url or os.getenv("GOOGLE_SHEET_URL") or "").strip()

        if not self.sheet_url:
            raise ValueError("GOOGLE_SHEET_URL is not configured in .env.")

        creds = self._resolve_credentials()
        self.gc = gspread.authorize(creds)
        self.spreadsheet = self.gc.open_by_url(self.sheet_url)

    def _resolve_credentials(self):
        # Prefer active Google OAuth user token when present
        oauth_creds = load_oauth_credentials(
            token_path=self.token_path, refresh_if_needed=True
        )
        if oauth_creds and oauth_creds.valid:
            return oauth_creds

        # Fall back to Google Service Account credentials.json
        if os.path.isfile(self.credentials_path):
            return Credentials.from_service_account_file(
                self.credentials_path, scopes=SCOPES
            )

        raise FileNotFoundError(
            "Google Sheets is not authenticated. Sign in with Google OAuth "
            f"(using '{DEFAULT_CLIENT_SECRET_PATH}') or provide a Service Account "
            f"key at '{self.credentials_path}'."
        )

    def get_worksheet(self, worksheet_name: Optional[str] = None) -> gspread.Worksheet:
        """Open the requested worksheet (default: 'testing-agent'), falling back to sheet1."""
        target_name = (worksheet_name or "").strip() or DEFAULT_WORKSHEET_NAME
        try:
            return self.spreadsheet.worksheet(target_name)
        except gspread.exceptions.WorksheetNotFound:
            logger.warning(
                "Worksheet '%s' not found; falling back to first worksheet ('%s').",
                target_name,
                self.spreadsheet.sheet1.title,
            )
            return self.spreadsheet.sheet1

    @staticmethod
    def get_all_values_with_formulas(worksheet: gspread.Worksheet) -> List[List[str]]:
        """Read all rows preserving underlying Google Sheets formulas."""
        return worksheet.get_all_values(value_render_option="FORMULA")

    @staticmethod
    def batch_update(
        worksheet: gspread.Worksheet,
        updates_payload: List[Dict[str, Any]],
        required_rows: int = 0,
    ) -> None:
        """Resize worksheet if needed and commit all range updates in a single batch call."""
        if not updates_payload:
            return
        if required_rows > worksheet.row_count:
            worksheet.add_rows(required_rows - worksheet.row_count)
        worksheet.batch_update(updates_payload, value_input_option="USER_ENTERED")
