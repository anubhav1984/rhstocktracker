from unittest.mock import MagicMock, patch

import pytest
import requests

import app as flask_app_module
from main import DEFAULT_EXCLUDE_TICKERS, reconcile_portfolio
from robinhood_client import API_BASE, CLIENT_ID, PHOENIX_ACCOUNTS_URL, RobinhoodClient


def _mock_response(json_data, status_code=200):
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status_code
    resp.ok = 200 <= status_code < 300
    resp.json.return_value = json_data
    resp.raise_for_status.side_effect = (
        None if resp.ok else requests.HTTPError(response=resp)
    )
    return resp


# ----------------------------------------------------------------------
# 1. RobinhoodClient Tests
# ----------------------------------------------------------------------
def test_device_token_persistence(tmp_path):
    token_file = tmp_path / ".rh_device_token"
    client1 = RobinhoodClient(device_token_file=str(token_file))
    assert token_file.exists()
    assert len(client1.device_token) == 36

    client2 = RobinhoodClient(device_token_file=str(token_file))
    assert client2.device_token == client1.device_token


def test_headers_exact_fields(tmp_path):
    token_file = tmp_path / ".rh_device_token"
    client = RobinhoodClient(device_token_file=str(token_file))
    headers = client._get_headers()
    assert headers == {
        "Accept": "*/*",
        "Accept-Encoding": "gzip, deflate",
        "Accept-Language": "en;q=1.0",
        "Content-Type": "application/json",
        "X-Robinhood-API-Version": "1.431.4",
        "Connection": "keep-alive",
    }

    client.session_token = "tok_123"
    headers_authed = client._get_headers()
    assert headers_authed["Authorization"] == "Bearer tok_123"


def test_calculate_position_metrics_multi_cycle():
    # Robinhood returns orders newest-first.
    # Cycle 1: Buy 10 @ 100, Sell 10 @ 120 (closed out)
    # Cycle 2: Buy 5 @ 200, Buy 5 @ 220 (avg 210), Sell 4 @ 250, Sell 6 @ 270 (avg sell 262)
    orders_newest_first = [
        {"state": "cancelled", "side": "sell", "cumulative_quantity": "10", "average_price": "999"},
        {"state": "filled", "side": "sell", "cumulative_quantity": "6", "average_price": "270"},
        {"state": "filled", "side": "sell", "cumulative_quantity": "4", "average_price": "250"},
        {"state": "filled", "side": "buy", "cumulative_quantity": "5", "average_price": "220"},
        {"state": "filled", "side": "buy", "cumulative_quantity": "5", "average_price": "200"},
        {"state": "filled", "side": "sell", "cumulative_quantity": "10", "average_price": "120"},
        {"state": "filled", "side": "buy", "cumulative_quantity": "10", "average_price": "100"},
    ]
    metrics = RobinhoodClient._calculate_position_metrics(orders_newest_first)
    assert metrics == {
        "quantity_sold": 10.0,
        "average_sell_price": 262.0,
        "average_buy_price": 210.0,
    }


def test_login_mfa_push_fallback_and_sms(tmp_path):
    token_file = tmp_path / ".rh_device_token"
    client = RobinhoodClient(device_token_file=str(token_file))

    with patch("robinhood_client.requests.post") as mock_post, patch(
        "robinhood_client.requests.get"
    ) as mock_get, patch("robinhood_client.time.sleep") as mock_sleep:
        # Call #1 -> verification_workflow, Call #2 -> user_machine
        mock_post.side_effect = [
            _mock_response({"verification_workflow": {"id": "wf-1"}}),
            _mock_response({"id": "mach-99"}),
        ]
        # Call #3 -> first attempt empty context, second returns sheriff_challenge
        mock_get.side_effect = [
            _mock_response({"context": {}}),
            _mock_response(
                {
                    "context": {
                        "sheriff_challenge": {
                            "id": "chal-push",
                            "type": "prompt",
                            "status": "issued",
                        }
                    }
                }
            ),
        ]

        res = client.login("user@example.com", "secret")
        assert res["status"] == "mfa_required"
        assert res["challenge_id"] == "chal-push"
        assert res["challenge_type"] == "prompt"
        assert res["inquiries_url"] == f"{API_BASE}/pathfinder/inquiries/mach-99/user_view/"
        mock_sleep.assert_called_once_with(2)

        # Verify Call #1 payload
        oauth_call = mock_post.call_args_list[0]
        assert oauth_call.args[0] == f"{API_BASE}/oauth2/token/"
        assert oauth_call.kwargs["json"]["client_id"] == CLIENT_ID
        assert oauth_call.kwargs["json"]["try_passkeys"] is False

        # Trigger fallback (Call #6)
        mock_post.reset_mock()
        mock_post.side_effect = [
            _mock_response(
                {
                    "context": {
                        "sheriff_challenge": {
                            "id": "chal-sms",
                            "type": "sms",
                            "status": "issued",
                        }
                    }
                }
            )
        ]
        fb = client.trigger_fallback()
        assert fb == {"status": "success", "challenge_id": "chal-sms", "challenge_type": "sms"}
        assert mock_post.call_args.kwargs["json"] == {
            "sequence": 0,
            "user_input": {"status": "fallback"},
        }

        # Submit SMS code (Call #4 -> Call #6 continue -> Call #1 token)
        mock_post.reset_mock()
        mock_post.side_effect = [
            _mock_response({"status": "validated"}),
            _mock_response({"status": "ok"}),
            _mock_response({"access_token": "final_tok_abc"}),
        ]
        mfa_res = client.submit_mfa("123456", "user@example.com", "secret")
        assert mfa_res == {"status": "success", "access_token": "final_tok_abc"}
        assert mock_post.call_args_list[0].args[0] == f"{API_BASE}/challenge/chal-sms/respond/"
        assert mock_post.call_args_list[1].kwargs["json"] == {
            "sequence": 0,
            "user_input": {"status": "continue"},
        }
        assert mock_post.call_args_list[2].args[0] == f"{API_BASE}/oauth2/token/"


def test_accounts_formatting_and_phoenix_nicknames(tmp_path):
    token_file = tmp_path / ".rh_device_token"
    client = RobinhoodClient(session_token="tok", device_token_file=str(token_file))

    def fake_get(url, **kwargs):
        if url == PHOENIX_ACCOUNTS_URL:
            return _mock_response(
                {
                    "results": [
                        {"account_number": "111", "display_name": "Main Brokerage"},
                        {"account_number": "222", "nickname": "Roth IRA"},  # same as friendly type
                        {"account_number": "333", "account_name": "Growth Managed"},
                    ]
                }
            )
        if url == f"{API_BASE}/accounts/?default_to_all_accounts=true":
            return _mock_response(
                {
                    "results": [
                        {
                            "account_number": "111",
                            "deactivated": False,
                            "brokerage_account_type": "individual",
                            "management_type": "self_directed",
                        },
                        {
                            "account_number": "222",
                            "deactivated": False,
                            "brokerage_account_type": "ira_roth",
                            "management_type": "self_directed",
                        },
                        {
                            "account_number": "333",
                            "deactivated": False,
                            "brokerage_account_type": "ira_traditional",
                            "management_type": "managed",
                        },
                        {
                            "account_number": "444",
                            "deactivated": True,
                            "brokerage_account_type": "custodial",
                        },
                        {
                            "account_number": "555",
                            "deactivated": False,
                            "brokerage_account_type": "joint_tenants_with_rights_of_survivorship",
                        },
                    ],
                    "next": None,
                }
            )
        raise AssertionError(f"Unexpected URL: {url}")

    with patch("robinhood_client.requests.get", side_effect=fake_get):
        accounts = client.get_accounts()

    assert [a["label"] for a in accounts] == [
        "Main Brokerage - Individual (111)",
        "Roth IRA (222)",
        "Growth Managed - Managed Traditional IRA (333)",
        "Joint Investing (555)",
    ]


def test_positions_and_orders_account_filtering(tmp_path):
    token_file = tmp_path / ".rh_device_token"
    client = RobinhoodClient(session_token="tok", device_token_file=str(token_file))

    def fake_get(url, params=None, **kwargs):
        if url == f"{API_BASE}/positions/":
            assert params == {"nonzero": "true", "account_number": "ACC1"}
            return _mock_response(
                {
                    "results": [
                        {
                            "account_number": "ACC1",
                            "quantity": "12.5",
                            "average_buy_price": "150.25",
                            "instrument": "https://api.robinhood.com/instruments/nvda/",
                        },
                        {
                            # Different account should be filtered out in Python
                            "account": "https://api.robinhood.com/accounts/ACC2/",
                            "quantity": "99",
                            "average_buy_price": "10.00",
                            "instrument": "https://api.robinhood.com/instruments/other/",
                        },
                    ],
                    "next": None,
                }
            )
        if url == "https://api.robinhood.com/instruments/nvda/":
            return _mock_response({"symbol": "NVDA"})
        if url == f"{API_BASE}/instruments/" and params == {"symbol": "TSLA"}:
            return _mock_response(
                {"results": [{"url": "https://api.robinhood.com/instruments/tsla/"}]}
            )
        if url == f"{API_BASE}/orders/":
            # Must use plural account_numbers!
            assert params.get("account_numbers") == "ACC1"
            return _mock_response(
                {
                    "results": [
                        {
                            "account": "https://api.robinhood.com/accounts/ACC1/",
                            "side": "sell",
                            "state": "filled",
                            "cumulative_quantity": "5",
                            "average_price": "260.00",
                            "instrument": "https://api.robinhood.com/instruments/tsla/",
                        },
                        {
                            "account": "https://api.robinhood.com/accounts/ACC1/",
                            "side": "buy",
                            "state": "filled",
                            "cumulative_quantity": "5",
                            "average_price": "200.00",
                            "instrument": "https://api.robinhood.com/instruments/tsla/",
                        },
                        {
                            # Wrong account order must be excluded
                            "account": "https://api.robinhood.com/accounts/ACC2/",
                            "side": "sell",
                            "state": "filled",
                            "cumulative_quantity": "100",
                            "average_price": "999.00",
                            "instrument": "https://api.robinhood.com/instruments/tsla/",
                        },
                    ],
                    "next": None,
                }
            )
        raise AssertionError(f"Unexpected GET {url} {params}")

    with patch("robinhood_client.requests.get", side_effect=fake_get):
        positions = client.get_positions(account_number="ACC1")
        assert positions == {"NVDA": {"quantity": 12.5, "buy_price": 150.25}}

        sell_metrics = client.get_recent_sell_orders("TSLA", account_number="ACC1")
        assert sell_metrics == {
            "quantity_sold": 5.0,
            "average_sell_price": 260.0,
            "average_buy_price": 200.0,
        }


# ----------------------------------------------------------------------
# 2. Portfolio Reconciliation Tests
# ----------------------------------------------------------------------
def test_default_exclude_tickers_count_and_contents():
    assert len(DEFAULT_EXCLUDE_TICKERS) == 28
    assert "AAPL" in DEFAULT_EXCLUDE_TICKERS
    assert "WBA^" in DEFAULT_EXCLUDE_TICKERS
    assert "MSFT" in DEFAULT_EXCLUDE_TICKERS


def test_reconcile_portfolio_all_four_cases_and_excludes():
    mock_ws = MagicMock()
    mock_ws.title = "testing-agent"
    mock_ws.row_count = 100

    # Sheet layout:
    # Row 1: Header
    # Row 2: NVDA (active holding in sheet, buy_price=0 from RH -> preserve existing Cost Price!)
    # Row 3: AAPL (excluded stock in sheet, not held -> must NOT be modified!)
    # Row 4: TSLA (tracked stock sold, has Cost Price > 0 -> update ONLY B4 and G4:H4)
    # Row 5: AMD (tracked stock sold, Cost Price is 0 -> update B5:C5 and G5:H5)
    # Row 6: Summary formula row (=COUNTA(A2:A5) in Col A -> ignored as stock, not overwritten!)
    sheet_rows = [
        ["Stocks", "Stock Count", "Cost Price", "Live Price", "Value", "Gain", "SELL", "SELL PRICE", "Realized"],
        ["NVDA", "10", "110.50", '=GOOGLEFINANCE(A2,"price")', "=B2*D2", "=E2-B2*C2", "0", "0", "=IF(G2>0,(H2-C2)*G2,0)"],
        ["AAPL", "5", "180.00", '=GOOGLEFINANCE(A3,"price")', "=B3*D3", "=E3-B3*C3", "0", "0", "=IF(G3>0,(H3-C3)*G3,0)"],
        ["TSLA", "8", "210.00", '=GOOGLEFINANCE(A4,"price")', "=B4*D4", "=E4-B4*C4", "0", "0", "=IF(G4>0,(H4-C4)*G4,0)"],
        ["AMD", "4", "0", '=GOOGLEFINANCE(A5,"price")', "=B5*D5", "=E5-B5*C5", "0", "0", "=IF(G5>0,(H5-C5)*G5,0)"],
        ["=COUNTA(A2:A5)", "=SUM(B2:B5)", "", "", "=SUM(E2:E5)", "", "", "", ""],
    ]

    mock_sheets = MagicMock()
    mock_sheets.get_worksheet.return_value = mock_ws
    mock_sheets.get_all_values_with_formulas.return_value = sheet_rows

    mock_rh = MagicMock()
    mock_rh.get_positions.return_value = {
        "NVDA": {"quantity": 15.0, "buy_price": 0.0},  # Case 1 (zero buy price -> preserve 110.50)
        "PLTR": {"quantity": 20.0, "buy_price": 24.5},  # Case 2 (new active holding -> row 7)
        "MSFT": {"quantity": 10.0, "buy_price": 400.0},  # Excluded -> skip!
    }

    def fake_recent_sells(ticker, account_number=None):
        if ticker == "TSLA":
            return {"quantity_sold": 8.0, "average_sell_price": 250.0, "average_buy_price": 205.0}
        if ticker == "AMD":
            return {"quantity_sold": 4.0, "average_sell_price": 175.0, "average_buy_price": 140.0}
        return None

    mock_rh.get_recent_sell_orders.side_effect = fake_recent_sells
    mock_rh.get_global_recent_sells.return_value = {
        "COIN": {"quantity_sold": 3.0, "average_sell_price": 220.0, "average_buy_price": 180.0},  # Case 4 -> row 8
        "META": {"quantity_sold": 2.0, "average_sell_price": 500.0, "average_buy_price": 400.0},  # Excluded -> skip!
        "TSLA": {"quantity_sold": 8.0, "average_sell_price": 250.0, "average_buy_price": 205.0},  # Already in sheet -> skip!
    }

    summary = reconcile_portfolio(
        rh_client=mock_rh,
        sheets_client=mock_sheets,
        account_number="ACC1",
        worksheet_name="testing-agent",
    )

    assert summary["updated_holdings"] == 1
    assert summary["added_holdings"] == 1
    assert summary["marked_sold"] == 2
    assert summary["added_untracked_sells"] == 1
    assert summary["skipped_excluded"] == 3  # MSFT (active), AAPL (sheet), META (global sell)

    mock_sheets.batch_update.assert_called_once()
    _, updates_payload = mock_sheets.batch_update.call_args.args
    by_range = {item["range"]: item["values"] for item in updates_payload}

    # Case 1: NVDA preserves existing Cost Price 110.50 and never touches D:F or I
    assert by_range["A2:C2"] == [["NVDA", 15.0, "110.50"]]
    assert by_range["G2:H2"] == [[0, 0]]

    # Excluded AAPL (row 3) must have ZERO updates
    assert not any("3" in rng for rng in by_range)

    # Case 3a: TSLA had Cost Price 210.00 -> updates ONLY B4 (not C4!) and G4:H4
    assert by_range["B4"] == [[0]]
    assert "B4:C4" not in by_range
    assert by_range["G4:H4"] == [[8.0, 250.0]]

    # Case 3b: AMD had Cost Price 0 -> updates B5:C5 and G5:H5
    assert by_range["B5:C5"] == [[0, 140.0]]
    assert by_range["G5:H5"] == [[4.0, 175.0]]

    # Case 2: PLTR appended at Row 7 with formulas shifted from Row 2 -> Row 7
    assert by_range["A7:I7"] == [
        [
            "PLTR",
            20.0,
            24.5,
            '=GOOGLEFINANCE(A7,"price")',
            "=B7*D7",
            "=E7-B7*C7",
            0,
            0,
            "=IF(G7>0,(H7-C7)*G7,0)",
        ]
    ]

    # Case 4: COIN appended at Row 8 with formulas shifted from Row 2 -> Row 8
    assert by_range["A8:I8"] == [
        [
            "COIN",
            0,
            180.0,
            '=GOOGLEFINANCE(A8,"price")',
            "=B8*D8",
            "=E8-B8*C8",
            3.0,
            220.0,
            "=IF(G8>0,(H8-C8)*G8,0)",
        ]
    ]


# ----------------------------------------------------------------------
# 3. Flask API & CSRF Tests
# ----------------------------------------------------------------------
@pytest.fixture
def client():
    flask_app_module.app.config["TESTING"] = True
    with flask_app_module.app.test_client() as test_client:
        yield test_client


def test_index_and_status_and_csrf_protection(client):
    res = client.get("/")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert "Robinhood Portfolio Updater" in html
    assert "rh-account-select" in html
    assert "WBA^" in html

    status_res = client.get("/api/status")
    assert status_res.status_code == 200
    status_data = status_res.get_json()
    assert status_data["default_exclude_tickers"] == DEFAULT_EXCLUDE_TICKERS
    assert status_data["authenticated"] is False

    # POST without CSRF token must be rejected with 400 JSON
    bad_post = client.post("/api/login", json={"username": "a@b.com", "password": "pw"})
    assert bad_post.status_code == 400
    assert bad_post.get_json()["status"] == "error"

    # Fetch CSRF token and test MFA -> Fallback -> MFA -> Accounts -> Sync flow
    csrf_token = client.get("/api/csrf-token").get_json()["csrf_token"]
    headers = {"X-CSRFToken": csrf_token}

    with patch.object(
        RobinhoodClient,
        "login",
        return_value={
            "status": "mfa_required",
            "challenge_id": "c-1",
            "challenge_type": "prompt",
            "inquiries_url": "https://api.robinhood.com/pathfinder/inquiries/m-1/user_view/",
        },
    ):
        login_res = client.post(
            "/api/login",
            json={"username": "u@example.com", "password": "pw"},
            headers=headers,
        )
        assert login_res.status_code == 200
        assert login_res.get_json() == {"status": "mfa_required", "challenge_type": "prompt"}

    with patch.object(
        RobinhoodClient,
        "poll_push_challenge",
        return_value={"status": "pending"},
    ):
        poll_res = client.post(
            "/api/mfa_poll",
            json={"username": "u@example.com", "password": "pw"},
            headers=headers,
        )
        assert poll_res.status_code == 200
        assert poll_res.get_json() == {"status": "pending"}

    with patch.object(
        RobinhoodClient,
        "trigger_fallback",
        return_value={"status": "success", "challenge_id": "c-2", "challenge_type": "sms"},
    ):
        fb_res = client.post("/api/mfa_fallback", json={}, headers=headers)
        assert fb_res.status_code == 200
        assert fb_res.get_json() == {"status": "success", "challenge_type": "sms"}

    with patch.object(
        RobinhoodClient,
        "submit_mfa",
        return_value={"status": "success", "access_token": "tok_xyz"},
    ):
        mfa_res = client.post(
            "/api/mfa",
            json={"code": "654321", "username": "u@example.com", "password": "pw"},
            headers=headers,
        )
        assert mfa_res.status_code == 200
        assert mfa_res.get_json() == {"status": "success"}

    with patch.object(
        RobinhoodClient,
        "get_accounts",
        return_value=[{"account_number": "111", "label": "Individual (111)", "type": "Individual"}],
    ):
        acc_res = client.get("/api/accounts")
        assert acc_res.status_code == 200
        assert acc_res.get_json()["accounts"][0]["account_number"] == "111"

    with patch.object(
        flask_app_module,
        "_check_system_config",
        return_value={"ready": True, "has_sheet_url": False, "has_credentials": True, "missing": []},
    ), patch.object(flask_app_module, "SheetsClient") as mock_sheets_cls, patch.object(
        flask_app_module,
        "reconcile_portfolio",
        return_value={"worksheet": "testing-agent", "updated_holdings": 2},
    ):
        # Missing sheet_url returns 400 when GOOGLE_SHEET_URL env is unset
        missing_url_res = client.post(
            "/api/sync",
            json={"account_number": "111", "worksheet_name": "", "exclude_tickers": ["AAPL"]},
            headers=headers,
        )
        assert missing_url_res.status_code == 400

        # Providing sheet_url directly in JSON body works without .env
        sheet_url = "https://docs.google.com/spreadsheets/d/test123/edit"
        sync_res = client.post(
            "/api/sync",
            json={
                "sheet_url": sheet_url,
                "account_number": "111",
                "worksheet_name": "",
                "exclude_tickers": ["AAPL"],
            },
            headers=headers,
        )
        assert sync_res.status_code == 200
        assert sync_res.get_json()["summary"]["updated_holdings"] == 2
        mock_sheets_cls.assert_called_once_with(sheet_url=sheet_url)


def test_push_poll_validated_and_global_recent_sells(tmp_path):
    token_file = tmp_path / ".rh_device_token"
    client = RobinhoodClient(
        challenge_id="push-1",
        inquiries_url=f"{API_BASE}/pathfinder/inquiries/m-1/user_view/",
        device_token_file=str(token_file),
    )

    with patch("robinhood_client.requests.get") as mock_get, patch(
        "robinhood_client.requests.post"
    ) as mock_post:
        mock_get.return_value = _mock_response({"challenge_status": "validated"})
        mock_post.side_effect = [
            _mock_response({"status": "ok"}),
            _mock_response({"access_token": "push_tok_999"}),
        ]
        res = client.poll_push_challenge("u@example.com", "pw")
        assert res == {"status": "success", "access_token": "push_tok_999"}
        assert mock_get.call_args.args[0] == f"{API_BASE}/push/push-1/get_prompts_status/"

    # Test get_global_recent_sells with plural account_numbers and full-cycle fetch
    def fake_get(url, params=None, **kwargs):
        if url == f"{API_BASE}/orders/" and params == {"account_numbers": "ACC1"}:
            return _mock_response(
                {
                    "results": [
                        {
                            "account_number": "ACC1",
                            "side": "sell",
                            "state": "filled",
                            "instrument": "https://api.robinhood.com/instruments/shop/",
                        },
                        {
                            "account_number": "ACC1",
                            "side": "sell",
                            "state": "filled",
                            "instrument": "https://api.robinhood.com/instruments/shop/",
                        },
                        {
                            "account_number": "ACC2",
                            "side": "sell",
                            "state": "filled",
                            "instrument": "https://api.robinhood.com/instruments/other/",
                        },
                    ]
                }
            )
        if url == "https://api.robinhood.com/instruments/shop/":
            return _mock_response({"symbol": "SHOP"})
        if url == f"{API_BASE}/orders/" and params == {
            "instrument": "https://api.robinhood.com/instruments/shop/",
            "account_numbers": "ACC1",
        }:
            return _mock_response(
                {
                    "results": [
                        {
                            "account_number": "ACC1",
                            "side": "sell",
                            "state": "filled",
                            "cumulative_quantity": "2",
                            "average_price": "95.0",
                        },
                        {
                            "account_number": "ACC1",
                            "side": "buy",
                            "state": "filled",
                            "cumulative_quantity": "2",
                            "average_price": "75.0",
                        },
                    ],
                    "next": None,
                }
            )
        raise AssertionError(f"Unexpected GET {url} {params}")

    with patch("robinhood_client.requests.get", side_effect=fake_get):
        sells = client.get_global_recent_sells(account_number="ACC1")
    assert sells == {
        "SHOP": {
            "quantity_sold": 2.0,
            "average_sell_price": 95.0,
            "average_buy_price": 75.0,
        }
    }


def test_sheets_client_worksheet_fallback_and_batch_update(tmp_path):
    import gspread
    from sheets_client import SheetsClient

    creds_file = tmp_path / "credentials.json"
    creds_file.write_text("{}", encoding="utf-8")

    mock_spreadsheet = MagicMock()
    mock_sheet1 = MagicMock()
    mock_sheet1.title = "Sheet1"
    mock_sheet1.row_count = 10
    mock_spreadsheet.sheet1 = mock_sheet1
    mock_spreadsheet.worksheet.side_effect = gspread.exceptions.WorksheetNotFound("missing")

    mock_gc = MagicMock()
    mock_gc.open_by_url.return_value = mock_spreadsheet

    with patch("sheets_client.Credentials.from_service_account_file"), patch(
        "sheets_client.gspread.authorize", return_value=mock_gc
    ):
        sc = SheetsClient(
            credentials_path=str(creds_file),
            sheet_url="https://docs.google.com/spreadsheets/d/abc/edit",
        )
        ws = sc.get_worksheet("")
        mock_spreadsheet.worksheet.assert_called_once_with("testing-agent")
        assert ws is mock_sheet1

        payload = [{"range": "A12:C12", "values": [["PLTR", 10, 25.0]]}]
        sc.batch_update(ws, payload, required_rows=12)
        ws.add_rows.assert_called_once_with(2)
        ws.batch_update.assert_called_once_with(
            payload, value_input_option="USER_ENTERED"
        )


def test_sheets_client_oauth_refresh_and_auth(tmp_path):
    from sheets_client import SheetsClient

    token_file = tmp_path / ".google_token.json"
    token_file.write_text('{"token": "old"}', encoding="utf-8")

    mock_creds = MagicMock()
    mock_creds.expired = True
    mock_creds.refresh_token = "refresh_123"
    mock_creds.valid = True
    mock_creds.to_json.return_value = '{"token": "refreshed", "refresh_token": "refresh_123"}'

    mock_spreadsheet = MagicMock()
    mock_gc = MagicMock()
    mock_gc.open_by_url.return_value = mock_spreadsheet

    with patch(
        "sheets_client.OAuthCredentials.from_authorized_user_file",
        return_value=mock_creds,
    ), patch("sheets_client.gspread.authorize", return_value=mock_gc) as mock_auth:
        sc = SheetsClient(
            credentials_path=str(tmp_path / "missing_service_account.json"),
            sheet_url="https://docs.google.com/spreadsheets/d/abc/edit",
            token_path=str(token_file),
        )
        assert sc.spreadsheet is mock_spreadsheet
        mock_creds.refresh.assert_called_once()
        mock_auth.assert_called_once_with(mock_creds)
        assert '"refreshed"' in token_file.read_text(encoding="utf-8")


def test_google_oauth_flask_routes(client):
    mock_flow = MagicMock()
    mock_flow.authorization_url.return_value = (
        "https://accounts.google.com/o/oauth2/auth?state=state123",
        "state123",
    )
    mock_flow.code_verifier = "pkce_verifier_1"
    mock_flow.credentials = MagicMock()

    # 1. Start OAuth login -> stores state & verifier in session and redirects to Google
    with patch.object(flask_app_module, "build_oauth_flow", return_value=mock_flow):
        login_res = client.get("/auth/google/login")
        assert login_res.status_code == 302
        assert "accounts.google.com" in login_res.headers["Location"]

    # 2. Invalid state rejected cleanly
    bad_cb = client.get("/auth/google/callback?state=wrong_state&code=abc")
    assert bad_cb.status_code == 302
    assert "google_auth=error" in bad_cb.headers["Location"]

    # 3. Valid state callback fetches token & saves credentials
    with patch.object(flask_app_module, "build_oauth_flow", return_value=mock_flow), patch.object(
        flask_app_module, "save_oauth_credentials"
    ) as mock_save:
        # Re-seed session state via /auth/google/login
        client.get("/auth/google/login")
        cb_res = client.get("/auth/google/callback?state=state123&code=auth_code_99")
        assert cb_res.status_code == 302
        assert "google_auth=success" in cb_res.headers["Location"]
        mock_flow.fetch_token.assert_called_once()
        mock_save.assert_called_once_with(mock_flow.credentials)

    # 4. Disconnect endpoint removes OAuth token (requires CSRF)
    csrf_token = client.get("/api/csrf-token").get_json()["csrf_token"]
    with patch.object(flask_app_module, "clear_oauth_token") as mock_clear:
        disc_res = client.post(
            "/api/google/disconnect",
            json={},
            headers={"X-CSRFToken": csrf_token},
        )
        assert disc_res.status_code == 200
        assert disc_res.get_json() == {"status": "success"}
        mock_clear.assert_called_once()


def test_pathfinder_type_context_sheriff_challenge(tmp_path):
    token_file = tmp_path / ".rh_device_token"
    client = RobinhoodClient(device_token_file=str(token_file))

    with patch("robinhood_client.requests.post") as mock_post, patch(
        "robinhood_client.requests.get"
    ) as mock_get:
        mock_post.side_effect = [
            _mock_response({"verification_workflow": {"id": "wf-tc"}}),
            _mock_response({"id": "mach-tc"}),
        ]
        # Newer Robinhood Pathfinder format wraps context inside type_context
        mock_get.return_value = _mock_response(
            {
                "type_context": {
                    "context": {
                        "sheriff_challenge": {
                            "id": "chal-tc-1",
                            "type": "prompt",
                            "status": "issued",
                        }
                    }
                }
            }
        )
        res = client.login("user@example.com", "secret")
        assert res["status"] == "mfa_required"
        assert res["challenge_id"] == "chal-tc-1"
        assert res["challenge_type"] == "prompt"


def test_pathfinder_identity_verification_error(tmp_path):
    token_file = tmp_path / ".rh_device_token"
    client = RobinhoodClient(device_token_file=str(token_file))

    with patch("robinhood_client.requests.post") as mock_post, patch(
        "robinhood_client.requests.get"
    ) as mock_get, patch("robinhood_client.time.sleep") as mock_sleep:
        mock_post.side_effect = [
            _mock_response({"verification_workflow": {"id": "wf-idv"}}),
            _mock_response({"id": "mach-idv"}),
        ]
        mock_get.return_value = _mock_response(
            {
                "page": "IdentityVerificationInitiatePage",
                "type": "page",
                "state_name": "IdentityVerificationInitiatePage",
                "context": {"document_request_ids": ["doc-1"]},
                "type_context": {"page": "IdentityVerificationInitiatePage", "context": {"document_request_ids": ["doc-1"]}},
            }
        )
        res = client.login("user@example.com", "secret")
        assert res["status"] == "error"
        assert "IdentityVerificationInitiatePage" in res["message"]
        # Fails fast without sleeping/retrying 5 times
        mock_sleep.assert_not_called()




