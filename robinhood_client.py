import logging
import os
import time
import uuid
from typing import Any, Dict, List, Optional

import requests

logger = logging.getLogger(__name__)

CLIENT_ID = "c82SH0WZOsabOXGP2sxqcj34FxkvfnWRZBKlBjFS"
API_BASE = "https://api.robinhood.com"
PHOENIX_ACCOUNTS_URL = "https://phoenix.robinhood.com/accounts/unified"
DEVICE_TOKEN_FILE = ".rh_device_token"

ACCOUNT_TYPE_MAP = {
    "individual": "Individual",
    "ira_roth": "Roth IRA",
    "ira_traditional": "Traditional IRA",
    "joint_tenants_with_rights_of_survivorship": "Joint Investing",
    "custodial": "Custodial",
}


class RobinhoodClient:
    """Stateless Robinhood API client using requests directly against api.robinhood.com."""

    def __init__(
        self,
        session_token: Optional[str] = None,
        challenge_id: Optional[str] = None,
        inquiries_url: Optional[str] = None,
        device_token_file: str = DEVICE_TOKEN_FILE,
    ) -> None:
        self.session_token = session_token
        self.challenge_id = challenge_id
        self.inquiries_url = inquiries_url
        self.device_token_file = device_token_file
        self.device_token = self._load_or_create_device_token()
        self._instrument_url_to_symbol: Dict[str, str] = {}
        self._symbol_to_instrument_url: Dict[str, str] = {}

    def _load_or_create_device_token(self) -> str:
        """Read persisted UUID4 device token from disk or generate and save a new one."""
        if os.path.isfile(self.device_token_file):
            try:
                with open(self.device_token_file, "r", encoding="utf-8") as f:
                    token = f.read().strip()
                if token:
                    return token
            except OSError as exc:
                logger.warning("Failed reading %s: %s", self.device_token_file, exc)

        token = str(uuid.uuid4())
        try:
            with open(self.device_token_file, "w", encoding="utf-8") as f:
                f.write(token)
        except OSError as exc:
            logger.warning("Failed writing %s: %s", self.device_token_file, exc)
        return token

    def _get_headers(self) -> Dict[str, str]:
        headers = {
            "Accept": "*/*",
            "Accept-Encoding": "gzip, deflate",
            "Accept-Language": "en;q=1.0",
            "Content-Type": "application/json",
            "X-Robinhood-API-Version": "1.431.4",
            "Connection": "keep-alive",
        }
        if self.session_token:
            headers["Authorization"] = f"Bearer {self.session_token}"
        return headers

    @staticmethod
    def _matches_account(record: Dict[str, Any], account_number: Optional[str]) -> bool:
        """Verify that a position or order record belongs to the requested account."""
        if not account_number:
            return True
        if record.get("account_number") == account_number:
            return True
        account_url = str(record.get("account") or "").rstrip("/")
        return account_url.endswith(f"/{account_number}")

    # ------------------------------------------------------------------
    # Call #1: OAuth Login
    # ------------------------------------------------------------------
    def _oauth_token_request(self, username: str, password: str) -> requests.Response:
        payload = {
            "client_id": CLIENT_ID,
            "expires_in": 86400,
            "grant_type": "password",
            "password": password,
            "scope": "internal",
            "username": username,
            "device_token": self.device_token,
            "try_passkeys": False,
        }
        return requests.post(
            f"{API_BASE}/oauth2/token/",
            json=payload,
            headers=self._get_headers(),
            timeout=15,
        )

    def login(self, username: str, password: str) -> Dict[str, Any]:
        """Authenticate with Robinhood. Handles direct token issuance or Pathfinder MFA."""
        resp = self._oauth_token_request(username, password)
        try:
            data = resp.json()
        except ValueError:
            return {
                "status": "error",
                "message": f"Unexpected response from Robinhood (HTTP {resp.status_code}).",
            }

        if data.get("access_token"):
            self.session_token = data["access_token"]
            return {
                "status": "success",
                "access_token": self.session_token,
            }

        workflow = data.get("verification_workflow") or {}
        workflow_id = workflow.get("id")
        if workflow_id:
            return self._init_pathfinder_mfa(workflow_id)

        error_msg = (
            data.get("detail")
            or data.get("error_description")
            or data.get("error")
            or f"Login failed (HTTP {resp.status_code})."
        )
        return {"status": "error", "message": str(error_msg)}

    # ------------------------------------------------------------------
    # Call #2 & Call #3: Pathfinder Machine + Sheriff Challenge Retrieval
    # ------------------------------------------------------------------
    def _init_pathfinder_mfa(self, workflow_id: str) -> Dict[str, Any]:
        machine_payload = {
            "device_id": self.device_token,
            "flow": "suv",
            "input": {"workflow_id": workflow_id},
        }
        machine_resp = requests.post(
            f"{API_BASE}/pathfinder/user_machine/",
            json=machine_payload,
            headers=self._get_headers(),
            timeout=15,
        )
        try:
            machine_data = machine_resp.json()
        except ValueError:
            return {
                "status": "error",
                "message": f"Failed to initialize MFA workflow (HTTP {machine_resp.status_code}).",
            }

        machine_id = machine_data.get("id")
        if not machine_id:
            return {
                "status": "error",
                "message": machine_data.get("detail", "Unable to start Pathfinder verification machine."),
            }

        self.inquiries_url = f"{API_BASE}/pathfinder/inquiries/{machine_id}/user_view/"
        self._last_pathfinder_error: Optional[str] = None
        challenge = self._retrieve_sheriff_challenge()
        if not challenge:
            return {
                "status": "error",
                "message": self._last_pathfinder_error
                or "Timed out waiting for Robinhood MFA challenge.",
            }

        self.challenge_id = challenge.get("id")
        challenge_type = challenge.get("type", "sms")
        challenge_status = challenge.get("status", "issued")

        return {
            "status": "mfa_required",
            "challenge_id": self.challenge_id,
            "challenge_type": challenge_type,
            "challenge_status": challenge_status,
            "inquiries_url": self.inquiries_url,
        }

    @staticmethod
    def _extract_sheriff_challenge(data: Any) -> Optional[Dict[str, Any]]:
        """Extract sheriff_challenge from either context or type_context.context."""
        if not isinstance(data, dict):
            return None
        candidates = [
            (data.get("context") or {}).get("sheriff_challenge")
            if isinstance(data.get("context"), dict)
            else None,
            ((data.get("type_context") or {}).get("context") or {}).get("sheriff_challenge")
            if isinstance(data.get("type_context"), dict)
            and isinstance((data.get("type_context") or {}).get("context"), dict)
            else None,
            data.get("sheriff_challenge"),
        ]
        for candidate in candidates:
            if isinstance(candidate, dict) and candidate.get("id"):
                return candidate
        return None

    def _retrieve_sheriff_challenge(self) -> Optional[Dict[str, Any]]:
        """Poll GET {self.inquiries_url} up to 5 times until sheriff_challenge is present."""
        if not self.inquiries_url:
            return None

        self._last_pathfinder_error = None

        for attempt in range(5):
            resp = requests.get(
                self.inquiries_url,
                headers=self._get_headers(),
                timeout=15,
            )
            if resp.ok:
                try:
                    data = resp.json()
                except ValueError:
                    data = {}
                sheriff_challenge = self._extract_sheriff_challenge(data)
                if sheriff_challenge:
                    return sheriff_challenge

                page = data.get("page")
                ctx = data.get("context")
                tctx = data.get("type_context")
                ctx_keys = list(ctx.keys()) if isinstance(ctx, dict) else ctx
                tctx_keys = list(tctx.keys()) if isinstance(tctx, dict) else tctx
                tctx_inner = (
                    list(tctx["context"].keys())
                    if isinstance(tctx, dict) and isinstance(tctx.get("context"), dict)
                    else None
                )
                logger.warning(
                    "Pathfinder inquiry attempt %d: page=%r type=%r state_name=%r context_keys=%r type_context_keys=%r type_context_inner=%r result=%r",
                    attempt + 1,
                    page,
                    data.get("type"),
                    data.get("state_name"),
                    ctx_keys,
                    tctx_keys,
                    tctx_inner,
                    tctx.get("result") if isinstance(tctx, dict) else None,
                )

                if page == "IdentityVerificationInitiatePage" or (
                    isinstance(ctx, dict) and "document_request_ids" in ctx
                ):
                    self._last_pathfinder_error = (
                        "Robinhood is requesting identity/document verification "
                        "(IdentityVerificationInitiatePage) instead of SMS/push MFA. "
                        "Open the official Robinhood app or robinhood.com to resolve "
                        "any security prompt on your account, then try again."
                    )
                    return None
            else:
                logger.warning(
                    "Pathfinder inquiry attempt %d failed with HTTP %s",
                    attempt + 1,
                    resp.status_code,
                )
            if attempt < 4:
                time.sleep(2)
        return None

    # ------------------------------------------------------------------
    # Call #4: Submit SMS/Email MFA Code
    # ------------------------------------------------------------------
    def submit_mfa(self, mfa_code: str, username: str, password: str) -> Dict[str, Any]:
        """Submit SMS or email MFA code, advance Pathfinder, and fetch OAuth access_token."""
        if not self.challenge_id or not self.inquiries_url:
            return {"status": "error", "message": "No active MFA session. Please log in again."}

        resp = requests.post(
            f"{API_BASE}/challenge/{self.challenge_id}/respond/",
            json={"response": mfa_code.strip()},
            headers=self._get_headers(),
            timeout=15,
        )
        try:
            c_data = resp.json()
        except ValueError:
            return {
                "status": "error",
                "message": f"Invalid MFA verification response (HTTP {resp.status_code}).",
            }

        nested_challenge = c_data.get("challenge") if isinstance(c_data.get("challenge"), dict) else {}
        status = c_data.get("status") or nested_challenge.get("status")
        if status != "validated":
            remaining = c_data.get("remaining_attempts")
            if remaining is None:
                remaining = nested_challenge.get("remaining_attempts")
            detail = c_data.get("detail") or "Invalid verification code."
            if remaining is not None:
                detail = f"{detail} ({remaining} attempts remaining)"
            return {"status": "error", "message": str(detail)}

        return self._continue_pathfinder_and_complete_login(username, password)

    # ------------------------------------------------------------------
    # Call #5: Poll Mobile Push Prompt Status
    # ------------------------------------------------------------------
    def poll_push_challenge(self, username: str, password: str) -> Dict[str, Any]:
        """Poll Robinhood mobile push approval status; complete login once validated."""
        if not self.challenge_id or not self.inquiries_url:
            return {"status": "error", "message": "No active push challenge. Please log in again."}

        resp = requests.get(
            f"{API_BASE}/push/{self.challenge_id}/get_prompts_status/",
            headers=self._get_headers(),
            timeout=15,
        )
        try:
            data = resp.json()
        except ValueError:
            return {
                "status": "error",
                "message": f"Unexpected push status response (HTTP {resp.status_code}).",
            }

        challenge_status = data.get("challenge_status")
        if challenge_status == "validated":
            return self._continue_pathfinder_and_complete_login(username, password)

        if challenge_status in ("failed", "expired", "denied", "cancelled"):
            return {
                "status": "error",
                "message": f"Mobile push approval {challenge_status}. Please try again or use SMS.",
            }

        return {"status": "pending", "challenge_status": challenge_status or "issued"}

    # ------------------------------------------------------------------
    # Call #6: Advance or Fallback Pathfinder Workflow
    # ------------------------------------------------------------------
    def _continue_pathfinder_and_complete_login(self, username: str, password: str) -> Dict[str, Any]:
        """POST continue to inquiries_url, then repeat OAuth token request for access_token."""
        continue_resp = requests.post(
            self.inquiries_url,
            json={"sequence": 0, "user_input": {"status": "continue"}},
            headers=self._get_headers(),
            timeout=15,
        )
        if not continue_resp.ok:
            return {
                "status": "error",
                "message": f"Failed to advance verification workflow (HTTP {continue_resp.status_code}).",
            }

        token_resp = self._oauth_token_request(username, password)
        try:
            token_data = token_resp.json()
        except ValueError:
            return {
                "status": "error",
                "message": f"Failed to obtain access token (HTTP {token_resp.status_code}).",
            }

        if token_data.get("access_token"):
            self.session_token = token_data["access_token"]
            return {
                "status": "success",
                "access_token": self.session_token,
            }

        error_msg = (
            token_data.get("detail")
            or token_data.get("error_description")
            or "Verification succeeded, but failed to retrieve access token."
        )
        return {"status": "error", "message": str(error_msg)}

    def trigger_fallback(self) -> Dict[str, Any]:
        """Switch from mobile push prompt to SMS/email fallback challenge."""
        if not self.inquiries_url:
            return {"status": "error", "message": "No active MFA workflow to fall back from."}

        resp = requests.post(
            self.inquiries_url,
            json={"sequence": 0, "user_input": {"status": "fallback"}},
            headers=self._get_headers(),
            timeout=15,
        )
        try:
            data = resp.json()
        except ValueError:
            return {
                "status": "error",
                "message": f"Failed to trigger MFA fallback (HTTP {resp.status_code}).",
            }

        sheriff_challenge = self._extract_sheriff_challenge(data)
        if not sheriff_challenge:
            sheriff_challenge = self._retrieve_sheriff_challenge()

        if not sheriff_challenge or not sheriff_challenge.get("id"):
            return {
                "status": "error",
                "message": "Unable to retrieve fallback MFA challenge from Robinhood.",
            }

        self.challenge_id = sheriff_challenge["id"]
        challenge_type = sheriff_challenge.get("type", "sms")
        return {
            "status": "success",
            "challenge_id": self.challenge_id,
            "challenge_type": challenge_type,
        }

    # ------------------------------------------------------------------
    # Call #7: Fetch Brokerage Accounts + Phoenix Custom Nicknames
    # ------------------------------------------------------------------
    def _fetch_custom_nicknames(self) -> Dict[str, str]:
        """Fetch optional custom account nicknames from Phoenix unified accounts endpoint."""
        nicknames: Dict[str, str] = {}
        try:
            resp = requests.get(
                PHOENIX_ACCOUNTS_URL,
                headers=self._get_headers(),
                timeout=5,
            )
            if not resp.ok:
                return nicknames
            data = resp.json()
        except (requests.RequestException, ValueError):
            return nicknames

        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            items = data.get("results") or data.get("accounts") or []
        else:
            items = []

        for item in items:
            if not isinstance(item, dict):
                continue
            acc_num = item.get("account_number")
            custom_name = (
                item.get("display_name")
                or item.get("nickname")
                or item.get("account_name")
                or ""
            ).strip()
            if acc_num and custom_name:
                nicknames[str(acc_num)] = custom_name
        return nicknames

    def get_accounts(self) -> List[Dict[str, str]]:
        """Fetch active brokerage accounts with friendly names and optional Phoenix nicknames."""
        if not self.session_token:
            raise ValueError("Not authenticated with Robinhood.")

        nicknames = self._fetch_custom_nicknames()
        accounts: List[Dict[str, str]] = []
        url: Optional[str] = f"{API_BASE}/accounts/?default_to_all_accounts=true"

        while url:
            resp = requests.get(url, headers=self._get_headers(), timeout=15)
            resp.raise_for_status()
            data = resp.json()
            for acc in data.get("results", []):
                if acc.get("deactivated"):
                    continue
                acc_num = acc.get("account_number")
                if not acc_num:
                    continue

                raw_type = str(acc.get("brokerage_account_type") or "individual").lower()
                friendly_type = ACCOUNT_TYPE_MAP.get(
                    raw_type, raw_type.replace("_", " ").title()
                )
                if str(acc.get("management_type") or "").lower() == "managed":
                    friendly_type = f"Managed {friendly_type}"

                custom_name = nicknames.get(str(acc_num), "").strip()
                if custom_name and custom_name.lower() != friendly_type.lower():
                    label = f"{custom_name} - {friendly_type} ({acc_num})"
                else:
                    label = f"{friendly_type} ({acc_num})"

                accounts.append(
                    {
                        "account_number": str(acc_num),
                        "label": label,
                        "type": friendly_type,
                    }
                )
            url = data.get("next")

        return accounts

    # ------------------------------------------------------------------
    # Call #9: Resolve Instrument Symbol / URL
    # ------------------------------------------------------------------
    def _resolve_symbol_from_url(self, instrument_url: str) -> Optional[str]:
        if not instrument_url:
            return None
        if instrument_url in self._instrument_url_to_symbol:
            return self._instrument_url_to_symbol[instrument_url]

        resp = requests.get(instrument_url, headers=self._get_headers(), timeout=15)
        if not resp.ok:
            return None
        data = resp.json()
        symbol = data.get("symbol")
        if symbol:
            symbol = str(symbol).upper()
            self._instrument_url_to_symbol[instrument_url] = symbol
            self._symbol_to_instrument_url[symbol] = instrument_url
        return symbol

    def _resolve_instrument_url_from_symbol(self, ticker: str) -> Optional[str]:
        symbol = ticker.strip().upper()
        if not symbol:
            return None
        if symbol in self._symbol_to_instrument_url:
            return self._symbol_to_instrument_url[symbol]

        resp = requests.get(
            f"{API_BASE}/instruments/",
            params={"symbol": symbol},
            headers=self._get_headers(),
            timeout=15,
        )
        if not resp.ok:
            return None
        data = resp.json()
        results = data.get("results") or []
        if not results:
            return None
        instrument_url = results[0].get("url")
        if instrument_url:
            self._symbol_to_instrument_url[symbol] = instrument_url
            self._instrument_url_to_symbol[instrument_url] = symbol
        return instrument_url

    # ------------------------------------------------------------------
    # Call #8: Fetch Active Positions
    # ------------------------------------------------------------------
    def get_positions(self, account_number: Optional[str] = None) -> Dict[str, Dict[str, float]]:
        """Fetch non-zero holdings for the specified account (or all accounts if omitted)."""
        if not self.session_token:
            raise ValueError("Not authenticated with Robinhood.")

        params: Optional[Dict[str, str]] = {"nonzero": "true"}
        if account_number:
            params["account_number"] = account_number

        holdings: Dict[str, Dict[str, float]] = {}
        url: Optional[str] = f"{API_BASE}/positions/"

        while url:
            resp = requests.get(
                url,
                params=params,
                headers=self._get_headers(),
                timeout=15,
            )
            resp.raise_for_status()
            data = resp.json()
            # Subsequent pages already include query parameters in data["next"]
            params = None

            for record in data.get("results", []):
                if not self._matches_account(record, account_number):
                    continue
                quantity = float(record.get("quantity") or 0)
                if quantity <= 0:
                    continue

                instrument_url = record.get("instrument")
                symbol = self._resolve_symbol_from_url(instrument_url)
                if not symbol:
                    continue

                buy_price = float(record.get("average_buy_price") or 0)
                if symbol in holdings:
                    # Combine if multiple records appear when account_number is omitted
                    existing = holdings[symbol]
                    total_qty = existing["quantity"] + quantity
                    if total_qty > 0 and (existing["buy_price"] > 0 or buy_price > 0):
                        weighted_price = (
                            (existing["quantity"] * existing["buy_price"])
                            + (quantity * buy_price)
                        ) / total_qty
                    else:
                        weighted_price = 0.0
                    holdings[symbol] = {
                        "quantity": round(total_qty, 6),
                        "buy_price": round(weighted_price, 4),
                    }
                else:
                    holdings[symbol] = {
                        "quantity": round(quantity, 6),
                        "buy_price": round(buy_price, 4),
                    }

            url = data.get("next")

        return holdings

    # ------------------------------------------------------------------
    # Call #10 & Cycle-Aware Order Metrics
    # ------------------------------------------------------------------
    @staticmethod
    def _calculate_position_metrics(instrument_orders: List[Dict[str, Any]]) -> Dict[str, float]:
        """Compute full-cycle sold quantity, avg sell price, and avg buy price from newest-first orders."""
        filled_orders = []
        for order in instrument_orders:
            if order.get("state") != "filled":
                continue
            try:
                qty = float(order.get("cumulative_quantity") or 0)
                price = float(order.get("average_price") or 0)
            except (TypeError, ValueError):
                continue
            if qty > 0 and price > 0:
                filled_orders.append(order)

        running_qty = 0.0
        avg_buy_price = 0.0
        cycle_qty_sold = 0.0
        cycle_sell_proceeds = 0.0

        # Robinhood returns orders newest-first; iterate oldest-first to reconstruct cycles
        for order in reversed(filled_orders):
            qty = float(order["cumulative_quantity"])
            price = float(order["average_price"])
            side = order.get("side")

            if side == "buy":
                if running_qty == 0.0:
                    avg_buy_price = price
                    running_qty = qty
                    cycle_qty_sold = 0.0
                    cycle_sell_proceeds = 0.0
                else:
                    avg_buy_price = (
                        (running_qty * avg_buy_price) + (qty * price)
                    ) / (running_qty + qty)
                    running_qty += qty
            elif side == "sell":
                cycle_qty_sold += qty
                cycle_sell_proceeds += qty * price
                running_qty -= qty
                if running_qty < 1e-6:
                    running_qty = 0.0

        avg_sell_price = (
            cycle_sell_proceeds / cycle_qty_sold if cycle_qty_sold > 0 else 0.0
        )

        return {
            "quantity_sold": round(cycle_qty_sold, 6),
            "average_sell_price": round(avg_sell_price, 4),
            "average_buy_price": round(avg_buy_price, 4),
        }

    def _fetch_orders_for_instrument(
        self, instrument_url: str, account_number: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        params: Optional[Dict[str, str]] = {"instrument": instrument_url}
        if account_number:
            params["account_numbers"] = account_number

        orders: List[Dict[str, Any]] = []
        url: Optional[str] = f"{API_BASE}/orders/"

        while url:
            resp = requests.get(
                url,
                params=params,
                headers=self._get_headers(),
                timeout=15,
            )
            resp.raise_for_status()
            data = resp.json()
            params = None

            for order in data.get("results", []):
                if self._matches_account(order, account_number):
                    orders.append(order)

            url = data.get("next")

        return orders

    def get_recent_sell_orders(
        self, ticker: str, account_number: Optional[str] = None
    ) -> Optional[Dict[str, float]]:
        """Fetch full-cycle order metrics for a specific ticker if it has filled sell orders."""
        if not self.session_token:
            raise ValueError("Not authenticated with Robinhood.")

        instrument_url = self._resolve_instrument_url_from_symbol(ticker)
        if not instrument_url:
            return None

        instrument_orders = self._fetch_orders_for_instrument(
            instrument_url, account_number=account_number
        )
        if not instrument_orders:
            return None

        metrics = self._calculate_position_metrics(instrument_orders)
        if metrics["quantity_sold"] <= 0:
            return None
        return metrics

    def get_global_recent_sells(
        self, account_number: Optional[str] = None
    ) -> Dict[str, Dict[str, float]]:
        """Find recently sold tickers globally and compute full-cycle metrics for each."""
        if not self.session_token:
            raise ValueError("Not authenticated with Robinhood.")

        params: Dict[str, str] = {}
        if account_number:
            params["account_numbers"] = account_number

        resp = requests.get(
            f"{API_BASE}/orders/",
            params=params,
            headers=self._get_headers(),
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()

        sold_instrument_urls: List[str] = []
        seen_urls = set()

        for order in data.get("results", []):
            if not self._matches_account(order, account_number):
                continue
            if order.get("side") == "sell" and order.get("state") == "filled":
                i_url = order.get("instrument")
                if i_url and i_url not in seen_urls:
                    seen_urls.add(i_url)
                    sold_instrument_urls.append(i_url)

        results: Dict[str, Dict[str, float]] = {}
        for i_url in sold_instrument_urls:
            symbol = self._resolve_symbol_from_url(i_url)
            if not symbol:
                continue
            instrument_orders = self._fetch_orders_for_instrument(
                i_url, account_number=account_number
            )
            metrics = self._calculate_position_metrics(instrument_orders)
            if metrics["quantity_sold"] > 0:
                results[symbol] = metrics

        return results
