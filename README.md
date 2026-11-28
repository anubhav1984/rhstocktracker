# Robinhood Portfolio Updater App

Local Flask web application that authenticates with Robinhood (supporting direct login, mobile app push approval, and SMS/email MFA fallback), fetches brokerage holdings and full-cycle order history for a selected account, and reconciles them non-destructively into a Google Sheet.

## Setup

1. **Create `.env`** from `.env.example`:
   ```bash
   cp .env.example .env
   ```
   Set `GOOGLE_SHEET_URL` to your Google Spreadsheet URL.

2. **Add Google Service Account Credentials**:
   Place your Google Service Account key at `credentials.json` in the project root and share your Google Sheet with the service account's `client_email` (Editor access).

## Running Locally

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Then open `http://localhost:5000` in your browser.

## Running with Docker

Ensure `.rh_device_token` exists as a file before starting Docker Compose so Docker does not mount a directory:

```bash
touch .rh_device_token
docker compose up --build
```

## Running Tests

```bash
python -m pytest -v
```
