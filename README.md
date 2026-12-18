# Scout

Scout finds new business leads for a client, researches each one, scores how good
a fit it is, and writes a personal outreach email. It saves each lead to a Google
Sheet and saves each email as a Gmail DRAFT. It never sends email.

Scout is an agent built with the OpenAI Agents SDK and a Gemini model (through
LiteLLM). You give it tools, and it decides which tools to use and in what order.

## Files

- `config.yaml` — client, offer, target areas and types, leads per run, email tone,
  scoring rulebook, and safety limits. Change this file for a new client.
- `.env` — keys and model name. Copy `.env.example` to `.env`.
- `app.py` — the agent, its instructions, and the command line flags.
- `tools.py` — the custom tools and the two lead stores (dry run and live).
- `leads.csv` — dry run output (created when you run with `--dry-run`).

## Setup

1. Install the packages (once). On Windows:

   ```bat
   py -3 -m venv .venv
   .venv\Scripts\python -m pip install -r requirements.txt
   ```

   On Linux or macOS: `python3 -m venv .venv` and `.venv/bin/pip install -r requirements.txt`.

2. Make your Google Sheet. Scout writes the header row if the tab is empty.
   Copy the sheet id from the URL into `.env` as `GOOGLE_SHEET_ID`.

3. Make a Google service account for Sheets:
   - In Google Cloud Console, turn on the **Google Sheets API**.
   - Create a service account and make a JSON key for it.
   - Save the JSON file here as `service_account.json`.
   - Open the JSON and copy the `client_email` value.
   - Share your Google Sheet with that email as an **Editor**.

4. Gmail drafts over IMAP:
   - Turn on 2-Step Verification on the Gmail account.
   - Go to Google Account, Security, App Passwords, and make one for "Mail".
   - Put the Gmail address and the 16 character app password in `.env` as
     `GMAIL_ADDRESS` and `GMAIL_APP_PASSWORD`.
   - IMAP drafts only append a message to the Drafts folder. No send call exists
     in the code. The Drafts folder is found by its IMAP `\Drafts` flag (usually
     `[Gmail]/Drafts`).

5. Copy `.env.example` to `.env` and fill in the values.

## Test first (no Google or Gmail calls)

```bat
.venv\Scripts\python app.py --dry-run --limit 5
```

- `--dry-run` skips Google Sheets and Gmail completely.
- Leads go to `leads.csv` (duplicate checks read the same file).
- Each email draft prints in the terminal with "NOT SENT".
- `--limit 5` stops after 5 leads (it is capped by `leads_per_run` in `config.yaml`).

## Live run

```bat
.venv\Scripts\python app.py
```

The agent reads leads already in the sheet, skips duplicates, saves new leads, and
creates Gmail drafts. Review each draft in Gmail before you send.

## Tools the agent can use

- `web_search(query)` — searches the web with Tavily. It returns titles, URLs and
  short snippets as JSON. It uses `TAVILY_API_KEY` if set, or keyless mode with no
  account (lower rate limit). `GEMINI_API_KEY` is used only for the model.
- `read_website(url)` — reads a public page as clean text, capped at about
  8000 characters. Skips login pages.
- `check_if_seen(website, business_name)` — checks saved leads for duplicates.
- `save_lead(...)` — adds one lead row with `draft created = no`.
- `create_email_draft(to, subject, body)` — saves a Gmail DRAFT and sets
  `draft created = yes` in the row. In dry run it prints the draft instead.

## Rules enforced in code

- A draft needs a saved lead, a score at or above `scoring.min_score_for_email`,
  and a body within `client.email.max_words`.
- There is no send function in the code (no SMTP, no Gmail send endpoint).
- If `confidence` is `low`, `save_lead` adds `need human check` to `why they fit`.
- Duplicate websites and names are blocked.
- `read_website` stops after `limits.max_pages_per_lead` pages per lead website.
- `limits.max_agent_turns` stops the run if the agent takes too many turns.

## Sheet columns

`date found | business name | business type | area | website | contact email | contact phone | why they fit | score | confidence | email subject | draft created`

If your sheet already has a different header row, Scout stops and tells you.

## Low memory tips (i3 laptops)

- The code uses a single agent and the light `html.parser` parser. It reads at
  most 3 pages per lead and keeps each page under 8000 characters.
- The Gemini path needs LiteLLM, which uses more memory than plain OpenAI calls.
  If RAM is tight, close other apps before a run.
- Each run opens one IMAP connection per draft and closes it right away.
- For a low RAM machine, keep `leads_per_run` at 20 or lower, and test with
  `--limit 5` first.
- `GEMINI_MODEL` matters for cost and speed. If a model fails with 429 or 503,
  try `gemini/gemini-3.5-flash-lite` or another Gemini model that supports tool calls.
# Scout-
