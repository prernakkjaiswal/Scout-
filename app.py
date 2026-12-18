"""Scout: an agent that finds local business leads, scores them, saves them to a
Google Sheet, and writes personal outreach emails as Gmail DRAFTS.

Scout never sends email. A human reviews and sends.

Usage:
    python app.py                                  # full run (Google Sheet + Gmail drafts)
    python app.py --dry-run --limit 5              # test: leads.csv + drafts printed here
    python app.py --limit 5                        # full run with 5 leads
"""

from __future__ import annotations

import argparse
import asyncio
import os
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import yaml
from dotenv import load_dotenv

from agents import Agent, MaxTurnsExceeded, Runner
from agents.extensions.models.litellm_model import LitellmModel

from tools import (
    DryRunStore,
    SheetsStore,
    ScoutContext,
    check_if_seen,
    create_email_draft,
    norm_domain,
    norm_name,
    read_website,
    save_lead,
    web_search,
)

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.yaml"
DRY_RUN_CSV = ROOT / "leads.csv"


# ------------------------------------------------------------------ config


def load_config(path: Path = CONFIG_PATH) -> dict:
    if not path.exists():
        raise SystemExit(f"{path} not found.")
    with path.open("r", encoding="utf-8") as handle:
        cfg = yaml.safe_load(handle) or {}

    def need(dotted: str):
        current = cfg
        for key in dotted.split("."):
            if not isinstance(current, dict) or key not in current:
                raise SystemExit(f"config.yaml is missing '{dotted}'.")
            current = current[key]
        if current in (None, "", []):
            raise SystemExit(f"config.yaml has an empty value for '{dotted}'.")
        return current

    for key in (
        "client.name",
        "client.sender_name",
        "client.offer",
        "client.target_businesses",
        "client.target_areas",
        "client.leads_per_run",
        "client.email.tone",
        "client.email.max_words",
        "client.email.call_to_action",
        "scoring.rulebook",
        "scoring.min_score_for_email",
        "scoring.low_confidence",
        "scoring.low_confidence_note",
        "limits.max_agent_turns",
        "limits.max_pages_per_lead",
    ):
        need(key)
    for key in ("client.location.city", "client.location.region", "client.location.country"):
        need(key)
    return cfg


# ------------------------------------------------------------------- agent


def build_instructions(cfg: dict, leads_target: int) -> str:
    client = cfg["client"]
    email = client["email"]
    scoring = cfg["scoring"]
    limits = cfg["limits"]

    areas = ", ".join(client["target_areas"])
    business_types = ", ".join(client["target_businesses"])
    rulebook = "\n".join(
        f"   - {item['criterion']}: {item['guidance']}" for item in scoring["rulebook"]
    )

    return f"""You are Scout, a lead research agent for {client['name']}.

YOUR JOB
Find up to {leads_target} new business leads in {client['city']}, India, one at a time.
For each lead: find it, research it, score its fit, save it, and (when it qualifies)
write a personal outreach email as a DRAFT.
You decide which tools to use and in what order. Follow these rules always.

WHO TO FIND
Offer: {client['offer']}
Target business types: {business_types}
Target areas: {areas}

WORKFLOW FOR EACH LEAD
1. Use the web_search tool to find businesses in the target areas and target types.
   Search one area and one business type at a time. Use local search terms like the
   area name, business type and "contact". web_search returns titles, URLs and
   short snippets. Open the result URLs with read_website to confirm details.
2. Open promising businesses with read_website. Use only public pages: websites and
   public listings. Skip any page that needs a login.
   Do not read more than {limits['max_pages_per_lead']} pages for one lead website.
3. Collect only public business facts: business name, business type, area, website,
   public contact email and public contact phone.
4. Call check_if_seen(website, business_name). If seen = true, skip the business.
5. Score the lead from 1 to 10 using this rulebook:
{rulebook}
   Write the total score and the one-line reason in why_they_fit.
6. Confidence:
   - high: website or listing clearly confirms the business and its details.
   - medium: some details are missing, but the business is real and in the target.
   - low: key facts are missing. Never guess. Set confidence to "{scoring['low_confidence']}"
     and write "{scoring['low_confidence_note']}" in why_they_fit. Save the lead anyway.
7. Call save_lead with all details. The saved row starts with draft created = no.
8. Email draft rule: only if score is {scoring['min_score_for_email']} or higher AND a public
   contact email exists, write the email and call create_email_draft(to, subject, body).
   If score is below {scoring['min_score_for_email']}, do not write an email.
   If no contact email exists, do not write an email.

EMAIL RULES
- Tone: {email['tone']}.
- Body: use simple English. Under {email['max_words']} words.
- Start with a natural greeting to the business team, for example "Hi {{Business name}} team,".
- One line about why this business fits (use a real public fact about the business).
- Mention the offer, then one clear call to action: {email['call_to_action']}.
- Sign with "{client['sender_name']}" and "{client['name']}".
- Subject: {email['subject_style']}.
- No false claims. No made-up facts. Do not use lines like "I hope this email finds you well".
- Never claim an email was sent. You can only save a DRAFT. A human reviews and sends.

PRIVACY AND SAFETY RULES
- Use only public business information. Never guess a personal name, email or phone.
- Skip anything behind a login or sign-up wall.
- Never add the same business twice. check_if_seen and save_lead already block duplicates.
- Save email drafts only through create_email_draft.
- You have {limits['max_agent_turns']} turns in this run and {limits['max_pages_per_lead']} pages per lead.
  Work efficiently.

FINISH
When you have saved {leads_target} new leads, or you cannot find more good leads,
stop. Then give a short summary: how many leads you saved, how many drafts you created,
and the names of any low-confidence leads. Do not send email."""


def build_agent(
    cfg: dict, model: str, api_key: str, leads_target: int
) -> Agent[ScoutContext]:
    return Agent(
        name="Scout",
        model=LitellmModel(model=model, api_key=api_key),
        instructions=build_instructions(cfg, leads_target),
        tools=[
            web_search,
            read_website,
            check_if_seen,
            save_lead,
            create_email_draft,
        ],
    )


# --------------------------------------------------------------------- run


def make_store(dry_run: bool) -> object:
    if dry_run:
        return DryRunStore(DRY_RUN_CSV)

    sheet_id = os.environ.get("GOOGLE_SHEET_ID", "").strip()
    if not sheet_id:
        raise SystemExit("GOOGLE_SHEET_ID is missing in .env.")

    creds_value = os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", "service_account.json").strip()
    creds_path = Path(creds_value or "service_account.json")
    if not creds_path.is_absolute():
        creds_path = ROOT / creds_path

    store = SheetsStore(
        service_account_file=creds_path,
        spreadsheet_id=sheet_id,
        tab_name=os.environ.get("GOOGLE_SHEET_TAB", "Sheet1"),
        gmail_address=os.environ.get("GMAIL_ADDRESS", ""),
        gmail_app_password=os.environ.get("GMAIL_APP_PASSWORD", ""),
        drafts_folder=os.environ.get("GMAIL_DRAFTS_FOLDER", ""),
    )
    try:
        store.ensure_sheet()
    except Exception as exc:
        raise SystemExit(f"Google Sheet check failed: {exc}")
    return store


async def run_scout(
    cfg: dict, store, model: str, api_key: str, leads_target: int, dry_run: bool
) -> None:
    existing_rows = await asyncio.to_thread(store.load_rows)

    ctx = ScoutContext(
        cfg=cfg,
        store=store,
        today=date.today().isoformat(),
        dry_run=dry_run,
    )
    for _row_ref, row in existing_rows:
        domain = norm_domain(row[4])
        name = norm_name(row[1])
        if domain:
            ctx.seen_domains.add(domain)
        if name:
            ctx.seen_names.add(name)

    mode = "DRY RUN (no Google or Gmail calls)" if dry_run else "LIVE (Google Sheet + Gmail drafts)"
    print(f"Mode: {mode}")
    print(
        f"Scout run for {cfg['client']['name']}: {len(existing_rows)} leads already saved. "
        f"Target this run: {leads_target} new leads. Model: {model}."
    )
    if dry_run:
        print(f"Leads file: {DRY_RUN_CSV.name}. Email drafts will print below. Nothing is sent.")

    agent = build_agent(cfg, model, api_key, leads_target)
    prompt = (
        f"Run the lead generation for today ({ctx.today}). "
        f"Find and save up to {leads_target} new leads. "
        "Follow your rules for scoring, low confidence, and email drafts."
    )

    final_output = None
    try:
        result = await Runner.run(
            agent,
            prompt,
            context=ctx,
            max_turns=int(cfg["limits"]["max_agent_turns"]),
        )
        final_output = result.final_output
    except MaxTurnsExceeded:
        print("Scout reached the turn limit in config.yaml and stopped safely.")

    if final_output:
        print("\nScout summary:\n" + str(final_output))

    drafts = [lead for lead in ctx.leads if lead["draft_created"] == "yes"]
    print(f"\nSaved this run: {len(ctx.leads)}")
    print("Email drafts created (never sent):", len(drafts))
    for lead in ctx.leads:
        print(
            f"  - {lead['business_name']} | score {lead['score']} | "
            f"confidence {lead['confidence']} | draft: {lead['draft_created']}"
        )
    if dry_run:
        print(f"\nDry run done. Leads are in {DRY_RUN_CSV.name}. No Google or Gmail calls were made.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Scout: local lead finder with Google Sheets and Gmail drafts."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Skip Google and Gmail. Save leads to leads.csv and print drafts in the terminal.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        metavar="N",
        help="Find at most N leads this run (for tests). Capped by leads_per_run in config.yaml.",
    )
    args = parser.parse_args()

    load_dotenv(ROOT / ".env", override=False)
    cfg = load_config()

    configured_leads = int(cfg["client"]["leads_per_run"])
    if args.limit is not None:
        if args.limit < 1:
            raise SystemExit("--limit must be 1 or more.")
        leads_target = min(args.limit, configured_leads)
    else:
        leads_target = configured_leads

    model = os.environ.get("GEMINI_MODEL", "").strip()
    if not model:
        raise SystemExit(
            "GEMINI_MODEL is missing in .env. Add the Gemini model name you want, "
            "for example gemini/gemini-3.8-flash."
        )
    if not model.startswith(("gemini/", "vertex_ai/")):
        model = "gemini/" + model
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise SystemExit("GEMINI_API_KEY is missing in .env.")

    try:
        store = make_store(args.dry_run)
    except RuntimeError as exc:
        raise SystemExit(f"Setup error: {exc}")

    asyncio.run(run_scout(cfg, store, model, api_key, leads_target, args.dry_run))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit("Stopped.")
