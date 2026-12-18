# Scout

Scout finds new business leads for a client, researches each one, scores how good
a fit it is, and writes a personal outreach email. It saves each lead to a Google
Sheet and saves each email as a Gmail DRAFT. It never sends email.

Scout is an agent built with the OpenAI Agents SDK and a Gemini model (through
LiteLLM). You give it tools, and it decides which tools to use and in what order.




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
- `limits.max_agent_turns` stops the run if the agent takes too many turns

## Sheet columns

`date found | business name | business type | area | website | contact email | contact phone | why they fit | score | confidence | email subject | draft created`
