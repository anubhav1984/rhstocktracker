import logging
import os
from typing import Any, Dict, List, Optional

import gspread
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials

load_dotenv()

logger = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]
DEFAULT_WORKSHEET_NAME = "testing-agent"
DEFAULT_CREDENTIALS_PATH = "credentials.json"


class SheetsClient:
    """Google Sheets wrapper using Service Account credentials and GOOGLE_SHEET_URL."""

    def __init__(
        self,
        credentials_path: str = DEFAULT_CREDENTIALS_PATH,
        sheet_url: Optional[str] = None,
    ) -> None:
        self.credentials_path = credentials_path
        self.sheet_url = (sheet_url or os.getenv("GOOGLE_SHEET_URL") or "").strip()

        if not os.path.isfile(self.credentials_path):
            raise FileNotFoundError(
                f"Google credentials file not found at '{self.credentials_path}'."
            )
        if not self.sheet_url:
            raise ValueError("GOOGLE_SHEET_URL is not configured in .env.")

        creds = Credentials.from_service_account_file(
            self.credentials_path, scopes=SCOPES
        )
        self.gc = gspread.authorize(creds)
        self.spreadsheet = self.gc.open_by_url(self.sheet_url)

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
