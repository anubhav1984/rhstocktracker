# Robinhood Portfolio Updater App

Local Flask web application that authenticates with Robinhood (supporting direct login, mobile app push approval, and SMS/email MFA fallback), fetches brokerage holdings and full-cycle order history for a selected account, and reconciles them non-destructively into a Google Sheet.

## Setup

### 1. (Optional) Create `.env`
You can paste your **Google Sheet URL** directly inside the web dashboard (it is remembered in your browser). If you prefer to pre-fill it from disk, optionally copy `.env.example`:
```bash
cp .env.example .env
```
and set `GOOGLE_SHEET_URL`.

### 2. Connect Google Sheets (choose OAuth **or** Service Account)

#### Option A: Google OAuth 2.0 (Sign in with Google)
1. In [Google Cloud Console](https://console.cloud.google.com/), create or select a project and enable **Google Sheets API** and **Google Drive API**.
2. Go to **APIs & Services → OAuth consent screen**, pick **External**, fill in the app name/email, and add your Google email under **Test users**.
3. Go to **APIs & Services → Credentials → + Create Credentials → OAuth client ID** → choose **Web application**.
4. Under **Authorized redirect URIs**, add:
   - `http://127.0.0.1:5000/auth/google/callback`
   - `http://localhost:5000/auth/google/callback`
   *(If you run on a custom port like `PORT=5050`, add that port's callback URL too.)*
5. Download the JSON file and save it as `client_secret.json` in the project root.
6. Launch the app and click **Sign in with Google** in the dashboard. Your token is saved locally to `.google_token.json` and auto-refreshed automatically.

#### Option B: Google Service Account (`credentials.json`)
Place your Google Service Account key at `credentials.json` in the project root and share your Google Sheet with the service account's `client_email` (Editor access).

## Running Locally

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Then open `http://127.0.0.1:5000` in your browser.
*(On macOS, if AirPlay Receiver is using port 5000, run `PORT=5050 python app.py` instead.)*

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
