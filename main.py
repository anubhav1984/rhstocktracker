import logging
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

from robinhood_client import RobinhoodClient
from sheets_client import SheetsClient

logger = logging.getLogger(__name__)

DEFAULT_EXCLUDE_TICKERS: List[str] = [
    "AAPL", "ALK", "BABA", "BAC", "BIDU", "BRZE", "CCL", "CENN",
    "DAL", "GRPN", "HOOD", "KGC", "KTTA", "META", "NAK", "NIO",
    "PLUG", "RCL", "SNDL", "VUZI", "XPEV", "WBA^",
    "MCD", "CVNA", "PSP", "CSAI", "VWAV", "MSFT",
]


def _col_index_to_letter(col_count: int) -> str:
    """Convert 1-based column count (e.g., 1 -> 'A', 14 -> 'N', 27 -> 'AA') to A1 column letter."""
    result = ""
    n = col_count
    while n > 0:
        n, remainder = divmod(n - 1, 26)
        result = chr(65 + remainder) + result
    return result or "A"


def _parse_float(value: Any) -> float:
    """Safely parse numeric strings (including currency formatting like '$123.45')."""
    if value is None:
        return 0.0
    text = str(value).strip()
    if not text or text.startswith("="):
        return 0.0
    cleaned = text.replace("$", "").replace(",", "")
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def _build_new_row(
    template_row: Optional[List[str]],
    template_row_idx: Optional[int],
    new_row_idx: int,
    ticker: str,
    stock_count: float,
    cost_price: float,
    sell_qty: float,
    sell_price: float,
) -> List[Any]:
    """Clone template_row, shift formula references to new_row_idx, and populate trade columns."""
    row_len = max(len(template_row) if template_row else 0, 8)
    new_row: List[Any] = [""] * row_len

    if template_row and template_row_idx is not None:
        pattern = re.compile(r"([A-Za-z]+)" + str(template_row_idx) + r"\b")
        for idx, cell in enumerate(template_row):
            cell_str = str(cell) if cell is not None else ""
            if cell_str.startswith("="):
                new_row[idx] = pattern.sub(
                    lambda match: f"{match.group(1)}{new_row_idx}", cell_str
                )

    new_row[0] = ticker
    new_row[1] = stock_count
    new_row[2] = cost_price
    new_row[6] = sell_qty
    new_row[7] = sell_price
    return new_row


def _find_sheet_structure(
    all_rows: List[List[str]],
) -> Tuple[Dict[str, Dict[str, Any]], Optional[List[str]], Optional[int], int]:
    """
    Parse existing sheet rows (starting after header row 1) to find:
      - tracked valid stock rows (non-empty Column A not starting with '=')
      - best template row and its 1-indexed row number
      - next empty 1-indexed row for safe appending
    """
    sheet_stocks: Dict[str, Dict[str, Any]] = {}
    template_row: Optional[List[str]] = None
    template_row_idx: Optional[int] = None
    template_has_formulas = False
    last_non_empty_row_idx = 1 if all_rows else 0

    for row_idx, row in enumerate(all_rows, start=1):
        if any(str(cell).strip() for cell in row):
            last_non_empty_row_idx = row_idx

        # Skip row 1 (header row)
        if row_idx == 1:
            continue

        ticker_val = str(row[0]).strip() if row else ""
        if not ticker_val or ticker_val.startswith("="):
            continue

        ticker_upper = ticker_val.upper()
        sheet_stocks[ticker_upper] = {
            "row_idx": row_idx,
            "row_data": row,
            "ticker": ticker_val,
        }

        row_has_formulas = any(str(c).strip().startswith("=") for c in row)
        if template_row is None or (row_has_formulas and not template_has_formulas):
            template_row = row
            template_row_idx = row_idx
            template_has_formulas = row_has_formulas

    next_empty_row = max(last_non_empty_row_idx + 1, 2)
    return sheet_stocks, template_row, template_row_idx, next_empty_row


def reconcile_portfolio(
    rh_client: RobinhoodClient,
    sheets_client: SheetsClient,
    exclude_tickers: Optional[Iterable[str]] = None,
    account_number: Optional[str] = None,
    worksheet_name: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Non-destructively reconcile Robinhood holdings and sell history into a Google Sheet.
    Preserves formula columns D:F and I:N as well as excluded tickers.
    """
    raw_excludes = (
        DEFAULT_EXCLUDE_TICKERS if exclude_tickers is None else exclude_tickers
    )
    exclude_set = {
        str(t).strip().upper() for t in raw_excludes if str(t).strip()
    }

    worksheet = sheets_client.get_worksheet(worksheet_name)
    all_rows = sheets_client.get_all_values_with_formulas(worksheet)
    sheet_stocks, template_row, template_row_idx, next_empty_row = (
        _find_sheet_structure(all_rows)
    )

    active_holdings_raw = rh_client.get_positions(account_number=account_number)
    active_holdings = {
        str(k).strip().upper(): v for k, v in active_holdings_raw.items()
    }

    updates_payload: List[Dict[str, Any]] = []
    stats = {
        "worksheet": worksheet.title,
        "updated_holdings": 0,
        "added_holdings": 0,
        "marked_sold": 0,
        "added_untracked_sells": 0,
        "skipped_excluded": 0,
    }

    # ------------------------------------------------------------------
    # Case 1 & Case 2: Active Robinhood Holdings
    # ------------------------------------------------------------------
    for ticker, holding in active_holdings.items():
        if ticker in exclude_set:
            stats["skipped_excluded"] += 1
            continue

        quantity = round(float(holding.get("quantity") or 0), 6)
        rh_buy_price = round(float(holding.get("buy_price") or 0), 4)

        if ticker in sheet_stocks:
            # Case 1: Active holding already in sheet
            entry = sheet_stocks[ticker]
            row_idx = entry["row_idx"]
            row_data = entry["row_data"]
            existing_cost = row_data[2] if len(row_data) > 2 else ""

            final_buy_price: Any = (
                rh_buy_price if rh_buy_price > 0 else existing_cost
            )
            updates_payload.append(
                {
                    "range": f"A{row_idx}:C{row_idx}",
                    "values": [[ticker, quantity, final_buy_price]],
                }
            )
            updates_payload.append(
                {
                    "range": f"G{row_idx}:H{row_idx}",
                    "values": [[0, 0]],
                }
            )
            stats["updated_holdings"] += 1
        else:
            # Case 2: New active holding not in sheet
            new_row_idx = next_empty_row
            next_empty_row += 1
            new_row = _build_new_row(
                template_row=template_row,
                template_row_idx=template_row_idx,
                new_row_idx=new_row_idx,
                ticker=ticker,
                stock_count=quantity,
                cost_price=rh_buy_price,
                sell_qty=0,
                sell_price=0,
            )
            end_col = _col_index_to_letter(len(new_row))
            updates_payload.append(
                {
                    "range": f"A{new_row_idx}:{end_col}{new_row_idx}",
                    "values": [new_row],
                }
            )
            stats["added_holdings"] += 1

    # ------------------------------------------------------------------
    # Case 3: Tracked Sheet Stocks no longer held (Sold)
    # ------------------------------------------------------------------
    for ticker, entry in sheet_stocks.items():
        if ticker in exclude_set:
            stats["skipped_excluded"] += 1
            continue
        if ticker in active_holdings:
            continue

        row_idx = entry["row_idx"]
        row_data = entry["row_data"]
        sell_details = rh_client.get_recent_sell_orders(
            ticker, account_number=account_number
        )

        existing_cost_str = str(row_data[2]).strip() if len(row_data) > 2 else ""
        has_existing_cost = (
            existing_cost_str.startswith("=")
            or _parse_float(existing_cost_str) > 0
        )

        if sell_details and sell_details.get("quantity_sold", 0) > 0:
            if has_existing_cost:
                updates_payload.append(
                    {
                        "range": f"B{row_idx}",
                        "values": [[0]],
                    }
                )
            else:
                updates_payload.append(
                    {
                        "range": f"B{row_idx}:C{row_idx}",
                        "values": [[0, sell_details["average_buy_price"]]],
                    }
                )

            updates_payload.append(
                {
                    "range": f"G{row_idx}:H{row_idx}",
                    "values": [
                        [
                            sell_details["quantity_sold"],
                            sell_details["average_sell_price"],
                        ]
                    ],
                }
            )
            stats["marked_sold"] += 1
        else:
            # No sell orders found; if sheet still shows non-zero count, zero B only
            existing_qty = _parse_float(row_data[1] if len(row_data) > 1 else 0)
            if existing_qty > 0:
                updates_payload.append(
                    {
                        "range": f"B{row_idx}",
                        "values": [[0]],
                    }
                )
                stats["marked_sold"] += 1

    # ------------------------------------------------------------------
    # Case 4: Untracked Global Sold Stocks
    # ------------------------------------------------------------------
    global_sells = rh_client.get_global_recent_sells(
        account_number=account_number
    )
    for ticker_raw, sell_details in global_sells.items():
        ticker = str(ticker_raw).strip().upper()
        if ticker in exclude_set:
            stats["skipped_excluded"] += 1
            continue
        if ticker in sheet_stocks or ticker in active_holdings:
            continue
        if sell_details.get("quantity_sold", 0) <= 0:
            continue

        new_row_idx = next_empty_row
        next_empty_row += 1
        new_row = _build_new_row(
            template_row=template_row,
            template_row_idx=template_row_idx,
            new_row_idx=new_row_idx,
            ticker=ticker,
            stock_count=0,
            cost_price=sell_details["average_buy_price"],
            sell_qty=sell_details["quantity_sold"],
            sell_price=sell_details["average_sell_price"],
        )
        end_col = _col_index_to_letter(len(new_row))
        updates_payload.append(
            {
                "range": f"A{new_row_idx}:{end_col}{new_row_idx}",
                "values": [new_row],
            }
        )
        stats["added_untracked_sells"] += 1

    # Commit all updates in one atomic batch_update call
    sheets_client.batch_update(
        worksheet,
        updates_payload,
        required_rows=next_empty_row - 1,
    )
    stats["total_range_updates"] = len(updates_payload)
    return stats
