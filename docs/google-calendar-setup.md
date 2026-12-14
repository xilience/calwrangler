# Google Calendar Setup Guide

CalWrangler supports two ways to authenticate with Google Calendar:

1. **[Option A: Service Account (Recommended)](#option-a-google-service-account-recommended)** — Never expires, requires no interactive browser login, and works great for secondary/shared calendars (`Town`, `Sports`, `Family`).
2. **[Option B: OAuth 2.0 Web Login](#option-b-oauth-20-web-login)** — Best if you want to sync into your personal `primary` calendar without sharing it with a service account.

---

## Step 0: Find Your Destination Google Calendar ID

1. Open [Google Calendar](https://calendar.google.com) on the web.
2. In the left sidebar, create (or pick) your destination calendar—e.g. **Town & School** or **Kids Sports**.
3. Hover over the calendar name → click the **three dots (⋮)** → **Settings and sharing**.
4. Scroll down to **Integrate calendar** and copy the **Calendar ID**:
   - For secondary calendars it looks like: `a1b2c3d4e5f6...@group.calendar.google.com`
   - For your main calendar it is simply: `primary` (or your Gmail address)

---

## Option A: Google Service Account (Recommended)

### 1. Create a Google Cloud Project & Enable the Calendar API
1. Go to [Google Cloud Console](https://console.cloud.google.com/).
2. Create a new project (e.g., `CalWrangler`)—completely free; no billing card is required for Google Calendar API usage.
3. Navigate to **APIs & Services → Library**, search for **Google Calendar API**, and click **Enable**.

### 2. Create a Service Account & Download the JSON Key
1. Navigate to **IAM & Admin → Service Accounts** and click **+ Create Service Account**.
2. Name it `calwrangler-sync`, click **Create and Continue**, then **Done** (no IAM roles are needed).
3. Click the newly created service account → open the **Keys** tab → **Add Key → Create new key → JSON**.
4. Save the downloaded file as `./secrets/google-service-account.json` (make sure this file stays out of git!).
5. Copy the service account's email address—it looks like:
   `calwrangler-sync@your-project-id.iam.gserviceaccount.com`

### 3. Share Your Destination Calendar(s) with the Service Account
1. Back in [Google Calendar](https://calendar.google.com), open **Settings and sharing** for each destination calendar (`Town`, `Sports`, etc.).
2. Scroll to **Share with specific people or groups** → click **+ Add people and groups**.
3. Paste the service account email (`calwrangler-sync@...gserviceaccount.com`).
4. Set Permissions to **Make changes to events** and click **Send**.

### 4. Configure `config.yaml`

```yaml
settings:
  google_auth:
    mode: service_account
    service_account_file: ${GOOGLE_SERVICE_ACCOUNT_FILE:-./secrets/google-service-account.json}

destinations:
  - id: town
    name: Town & School
    type: google_calendar
    calendar_id: your-calendar-id@group.calendar.google.com
```

You're done! Service Account credentials never expire and require zero ongoing maintenance.

---

## Option B: OAuth 2.0 Web Login

Use this method if you want to sync into your `primary` calendar or prefer browser-based sign-in.

### 1. Create OAuth 2.0 Credentials in Google Cloud Console
1. Enable the **Google Calendar API** in your Google Cloud project (same as Option A, Step 1).
2. Go to **APIs & Services → OAuth consent screen**:
   - Choose **External**, fill in App Name (`CalWrangler`) and your email.
   - Add scope `https://www.googleapis.com/auth/calendar`.
   - Under **Test users**, add your own Google email address.
3. Go to **APIs & Services → Credentials → + Create Credentials → OAuth client ID**:
   - Application type: **Web application**
   - Authorized redirect URI: `http://localhost:8080/auth/google/callback` *(replace `localhost:8080` with your actual host/domain if reverse-proxied)*
4. Copy the **Client ID** and **Client Secret** into `.env`:
   ```env
   GOOGLE_OAUTH_CLIENT_ID=1234567890-abc.apps.googleusercontent.com
   GOOGLE_OAUTH_CLIENT_SECRET=GOCSPX-...
   GOOGLE_OAUTH_REDIRECT_URI=http://localhost:8080/auth/google/callback
   ```

### 2. Configure `config.yaml` and Connect via Web UI

```yaml
settings:
  google_auth:
    mode: oauth
    oauth_client_id: ${GOOGLE_OAUTH_CLIENT_ID}
    oauth_client_secret: ${GOOGLE_OAUTH_CLIENT_SECRET}
    oauth_redirect_uri: ${GOOGLE_OAUTH_REDIRECT_URI:-http://localhost:8080/auth/google/callback}
```

Start CalWrangler (`calwrangler serve` or `docker compose up -d`), open the Dashboard, and click **Connect Google Account**. Your refresh token is stored securely in SQLite (`oauth_tokens`) and refreshed automatically.

> **Note on Google OAuth "Testing" status:** Google expires OAuth refresh tokens after 7 days for unverified apps in "Testing" mode. If you don't want to re-authorize weekly, **Option A (Service Account)** avoids this limitation completely.
