"""Custom company tools for Scout.

These tools let Scout read public pages, check duplicates, save leads and
create Gmail DRAFTS (never send email).

Two storage modes:
- DryRunStore: no Google or Gmail calls. Leads go to leads.csv and drafts print here.
- SheetsStore: gspread with a service account JSON for Sheets, IMAP with a Gmail
  app password for the Drafts folder.
"""

from __future__ import annotations

import asyncio
import csv
import imaplib
import json
import os
import re
import time
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

from agents import RunContextWrapper, function_tool

SHEET_COLUMNS = [
    "date found",
    "business name",
    "business type",
    "area",
    "website",
    "contact email",
    "contact phone",
    "why they fit",
    "score",
    "confidence",
    "email subject",
    "draft created",
]

PAGE_TEXT_LIMIT = 8000
SEARCH_RESULT_LIMIT = 8
TAVILY_URL = "https://api.tavily.com/search"
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993


# ----------------------------------------------------------------- helpers


def norm_domain(url: str) -> str:
    """Turn a website URL into a plain domain name for duplicate checks."""
    value = (url or "").strip().lower()
    if not value:
        return ""
    if "://" not in value:
        value = "https://" + value
    try:
        host = urlparse(value).hostname or ""
    except ValueError:
        return ""
    return host.removeprefix("www.")


def norm_name(name: str) -> str:
    """Normalize a business name for duplicate checks."""
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def fetch_page_text(url: str) -> str:
    """Fetch a public page and return clean text, capped at PAGE_TEXT_LIMIT."""
    url = (url or "").strip()
    if not url:
        return "Error: the URL is empty."
    if "://" not in url:
        url = "https://" + url

    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; ScoutLeadResearch/1.0)",
        "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
    }
    try:
        response = requests.get(url, headers=headers, timeout=15, allow_redirects=True)
    except requests.RequestException as exc:
        return f"Could not read this page: {exc}"

    if response.status_code >= 400:
        return f"Could not read this page: HTTP {response.status_code}."

    content_type = response.headers.get("content-type", "").lower()
    if content_type and "html" not in content_type and "text" not in content_type:
        return f"Skipped: this is not a text page (content type: {content_type})."

    final_path = urlparse(response.url or "").path.lower()
    if any(hint in final_path for hint in ("login", "signin", "sign-in", "sign_in")):
        return "This page needs a login. Skip it. Use only public pages."

    # html.parser is light on memory (good for low-RAM machines).
    soup = BeautifulSoup(response.text, "html.parser")
    if soup.find("input", attrs={"type": "password"}):
        return "This page has a login form and may need a login. Skip it. Use only public pages."

    for tag in soup(
        ["script", "style", "noscript", "svg", "header", "footer", "nav", "form", "iframe"]
    ):
        tag.decompose()

    lines = []
    for line in soup.get_text(separator="\n").splitlines():
        clean = re.sub(r"\s+", " ", line).strip()
        if clean:
            lines.append(clean)
    text = "\n".join(lines)

    if not text:
        return "No readable text found on this page."
    if len(text) > PAGE_TEXT_LIMIT:
        text = text[:PAGE_TEXT_LIMIT].rstrip() + "\n[... text cut at 8000 characters]"
    return text


def _tavily_retry_seconds(response: requests.Response, data: dict) -> int:
    """How long Tavily asks us to wait after a rate limit error."""
    for value in (
        (data or {}).get("retry_after_seconds"),
        response.headers.get("Retry-After"),
    ):
        try:
            seconds = int(float(str(value)))
        except (TypeError, ValueError):
            continue
        if seconds > 0:
            return seconds
    return 60


def tavily_search(query: str, limit: int = SEARCH_RESULT_LIMIT) -> str:
    """Search the web with Tavily and return JSON with titles, URLs and snippets."""
    query = (query or "").strip()
    if not query:
        return json.dumps({"error": "query is empty."})

    api_key = os.environ.get("TAVILY_API_KEY", "").strip()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    else:
        # Keyless mode: no account or key needed (lower rate limit).
        headers["X-Tavily-Access-Mode"] = "keyless"

    payload = {
        "query": query,
        "search_depth": "basic",
        "max_results": max(1, min(int(limit), 20)),
    }

    for attempt in range(2):
        try:
            response = requests.post(TAVILY_URL, headers=headers, json=payload, timeout=30)
        except requests.RequestException as exc:
            return json.dumps({"error": f"search failed: {exc}"})

        try:
            data = response.json()
        except ValueError:
            data = {}

        if response.status_code == 429:
            wait = _tavily_retry_seconds(response, data)
            if attempt == 0 and wait <= 60:
                time.sleep(wait + 1)
                continue
            hint = (
                ""
                if api_key
                else " Add a free TAVILY_API_KEY in .env for a higher limit."
            )
            return json.dumps(
                {
                    "error": (
                        f"Tavily rate limit (429). Try again in about {wait} seconds.{hint}"
                    )
                }
            )

        if response.status_code >= 400:
            detail = data.get("detail") or data.get("error") or response.text[:200]
            return json.dumps(
                {"error": f"Tavily search failed: HTTP {response.status_code}: {detail}"}
            )

        results = []
        for item in data.get("results") or []:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            if not url.startswith("http"):
                continue
            results.append(
                {
                    "title": str(item.get("title") or "").strip(),
                    "url": url,
                    "snippet": re.sub(r"\s+", " ", str(item.get("content") or "")).strip()[:400],
                }
            )
        if not results:
            return json.dumps({"results": [], "note": "No results. Try a different query."})
        return json.dumps({"results": results})

    return json.dumps({"error": "Tavily search failed after retry."})


# ------------------------------------------------------------- lead stores


class DryRunStore:
    """Test store: saves leads to a CSV file and prints drafts. No network calls."""

    label = "leads.csv"

    def __init__(self, csv_path: Path) -> None:
        self.csv_path = Path(csv_path)
        self._rows: list[list[str]] = []
        if not self.csv_path.exists():
            return
        with self.csv_path.open("r", encoding="utf-8", newline="") as handle:
            rows = list(csv.reader(handle))
        if not rows:
            return
        header = [cell.strip().lower() for cell in rows[0]]
        expected = [col.lower() for col in SHEET_COLUMNS]
        if header[: len(expected)] != expected:
            raise RuntimeError(
                f"{self.csv_path.name} has different columns than Scout expects.\n"
                f"Found:    {rows[0]}\nExpected: {SHEET_COLUMNS}\n"
                "Move the old file away or fix its header row."
            )
        for row in rows[1:]:
            cells = [cell.strip() for cell in row]
            cells += [""] * (len(SHEET_COLUMNS) - len(cells))
            if any(cells):
                self._rows.append(cells[: len(SHEET_COLUMNS)])

    def _write(self) -> None:
        with self.csv_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(SHEET_COLUMNS)
            writer.writerows(self._rows)

    def load_rows(self) -> list[tuple[int, list[str]]]:
        return [(index + 1, list(row)) for index, row in enumerate(self._rows)]

    def append_lead(self, row: list[str]) -> int:
        if len(row) != len(SHEET_COLUMNS):
            raise ValueError(f"A lead row must have {len(SHEET_COLUMNS)} cells.")
        self._rows.append(list(row))
        self._write()
        return len(self._rows)

    def mark_draft_created(self, row_ref: int, subject: str) -> None:
        self._rows[row_ref - 1][10] = subject
        self._rows[row_ref - 1][11] = "yes"
        self._write()

    def create_draft(self, to: str, subject: str, body: str) -> str:
        print("\n" + "=" * 64, flush=True)
        print("EMAIL DRAFT (dry run - NOT SENT)", flush=True)
        print(f"To: {to}", flush=True)
        print(f"Subject: {subject}", flush=True)
        print("-" * 64, flush=True)
        print(body, flush=True)
        print("=" * 64 + "\n", flush=True)
        return "dry-run-draft"


class SheetsStore:
    """Real store: Google Sheets with a service account, Gmail drafts over IMAP."""

    label = "the Google Sheet"

    def __init__(
        self,
        service_account_file: Path,
        spreadsheet_id: str,
        tab_name: str,
        gmail_address: str = "",
        gmail_app_password: str = "",
        drafts_folder: str = "",
    ) -> None:
        self.service_account_file = Path(service_account_file)
        self.gmail_address = gmail_address.strip()
        self.gmail_app_password = gmail_app_password.strip()
        self.drafts_folder = drafts_folder.strip()

        if not self.spreadsheet_id_ok(spreadsheet_id):
            raise RuntimeError("GOOGLE_SHEET_ID is missing in .env.")
        if not self.service_account_file.exists():
            raise RuntimeError(
                f"Service account file not found: {self.service_account_file}. "
                "Download the JSON key from Google Cloud Console and save it with this name."
            )
        if not self.gmail_address or not self.gmail_app_password:
            raise RuntimeError(
                "GMAIL_ADDRESS and GMAIL_APP_PASSWORD must be set in .env "
                "for Gmail drafts over IMAP."
            )

        import gspread  # imported only in real mode to keep dry-run light

        try:
            client = gspread.service_account(filename=str(self.service_account_file))
            book = client.open_by_key(spreadsheet_id.strip())
            worksheet = book.worksheet(tab_name.strip() or "Sheet1")
        except Exception as exc:
            raise RuntimeError(
                "Could not open the Google Sheet. Check GOOGLE_SHEET_ID and "
                "GOOGLE_SHEET_TAB. Also share the sheet with the service account email "
                "(the client_email value in the JSON file) as an Editor. "
                f"Details: {exc}"
            ) from exc
        self._ws = worksheet
        self._ws_name = tab_name.strip() or "Sheet1"

    @staticmethod
    def spreadsheet_id_ok(value: str) -> bool:
        return bool((value or "").strip())

    def ensure_sheet(self) -> None:
        """Write the header row when the sheet is empty. Check it otherwise."""
        header = self._ws.row_values(1)
        header = [str(cell).strip() for cell in header]
        header += [""] * (len(SHEET_COLUMNS) - len(header))

        if not any(header):
            self._ws.update(
                values=[SHEET_COLUMNS],
                range_name=f"A1:{self._last_column()}1",
                value_input_option="USER_ENTERED",
            )
            return

        if [h.lower() for h in header[: len(SHEET_COLUMNS)]] != [
            c.lower() for c in SHEET_COLUMNS
        ]:
            raise RuntimeError(
                "The sheet header row does not match Scout's columns.\n"
                f"Found:    {header[: len(SHEET_COLUMNS)]}\n"
                f"Expected: {SHEET_COLUMNS}\n"
                "Use a new empty sheet or fix row 1."
            )

    @staticmethod
    def _last_column() -> str:
        return "L"  # 12 columns

    def load_rows(self) -> list[tuple[int, list[str]]]:
        values = self._ws.get_all_values()
        rows: list[tuple[int, list[str]]] = []
        for sheet_row, row in enumerate(values[1:], start=2):
            cells = [str(cell).strip() for cell in row]
            cells += [""] * (len(SHEET_COLUMNS) - len(cells))
            if any(cells):
                rows.append((sheet_row, cells[: len(SHEET_COLUMNS)]))
        return rows

    def append_lead(self, row: list[str]) -> int:
        if len(row) != len(SHEET_COLUMNS):
            raise ValueError(f"A lead row must have {len(SHEET_COLUMNS)} cells.")
        response = self._ws.append_row(
            row,
            value_input_option="USER_ENTERED",
            insert_data_option="INSERT_ROWS",
        )
        try:
            updated_range = response["updates"]["updatedRange"]
            match = re.search(r"![A-Z]+(\d+)", str(updated_range))
            if match:
                return int(match.group(1))
        except (KeyError, TypeError):
            pass
        values = self._ws.get_all_values()
        return len(values) + 1

    def mark_draft_created(self, row_ref: int, subject: str) -> None:
        self._ws.update(
            values=[[subject, "yes"]],
            range_name=f"K{row_ref}:L{row_ref}",
            value_input_option="USER_ENTERED",
        )

    # ----------------------------------------------------------------- gmail

    @staticmethod
    def _decode_folder(raw: bytes) -> str:
        name = raw.decode("utf-7" if b"&" in raw else "utf-8", errors="replace")
        if len(name) >= 2 and name[0] == '"' and name[-1] == '"':
            name = name[1:-1]
        return name.replace('\\"', '"')

    def _find_drafts_folder(self, imap: imaplib.IMAP4_SSL) -> str:
        """Find the Drafts mailbox from its special-use flag. Fall back to [Gmail]/Drafts."""
        typ, data = imap.list()
        if typ == "OK" and data:
            for line in data:
                if not isinstance(line, bytes):
                    continue
                match = re.match(
                    rb'\((?P<flags>[^)]*)\)\s+(?P<delim>"[^"]*"|NIL)\s+(?P<name>.*)',
                    line.strip(),
                )
                if not match:
                    continue
                if b"\\Drafts" in match.group("flags"):
                    name = self._decode_folder(match.group("name").strip())
                    if name:
                        return name
        return "[Gmail]/Drafts"

    def create_draft(self, to: str, subject: str, body: str) -> str:
        """Append a message to the Gmail Drafts folder over IMAP. Does not send."""
        message = EmailMessage()
        message["From"] = self.gmail_address
        message["To"] = to
        message["Subject"] = subject
        message["Date"] = formatdate(localtime=True)
        message["Message-ID"] = make_msgid(domain=self.gmail_address.split("@")[-1])
        message.set_content(body)
        raw = message.as_bytes()

        imap = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, timeout=30)
        try:
            imap.login(self.gmail_address, self.gmail_app_password)
            if not self.drafts_folder:
                self.drafts_folder = self._find_drafts_folder(imap)
            folder = '"' + self.drafts_folder.replace('"', '\\"') + '"'
            status, data = imap.append(
                folder,
                r"(\Draft)",
                imaplib.Time2Internaldate(time.time()),
                raw,
            )
            if status != "OK":
                raise RuntimeError(f"IMAP append failed: {data!r}")
            return "imap-draft"
        finally:
            try:
                imap.logout()
            except Exception:
                pass


# ------------------------------------------------------------------ context


@dataclass
class ScoutContext:
    cfg: dict
    store: object
    today: str
    dry_run: bool = False
    seen_domains: set[str] = field(default_factory=set)
    seen_names: set[str] = field(default_factory=set)
    pages_read: dict[str, int] = field(default_factory=dict)
    leads: list[dict] = field(default_factory=list)
    leads_by_email: dict[str, dict] = field(default_factory=dict)

    @property
    def min_score(self) -> int:
        return int(self.cfg["scoring"]["min_score_for_email"])

    @property
    def max_words(self) -> int:
        return int(self.cfg["client"]["email"]["max_words"])

    @property
    def low_confidence(self) -> str:
        return str(self.cfg["scoring"]["low_confidence"]).strip().lower()

    @property
    def low_confidence_note(self) -> str:
        return str(self.cfg["scoring"]["low_confidence_note"]).strip()


# -------------------------------------------------------------------- tools


@function_tool
async def web_search(ctx: RunContextWrapper[ScoutContext], query: str) -> str:
    """Search the public web and return titles, URLs and short snippets.

    The result is JSON: "results" (list of title, url and snippet).
    Use it to find candidate businesses in the target areas and target types.
    Search one area and one business type at a time, for example
    "cold storage Bawana Delhi contact". Then use read_website on promising
    result URLs to confirm public business details.

    Args:
        query: The search query text.
    """
    return await asyncio.to_thread(tavily_search, query)


@function_tool
async def read_website(ctx: RunContextWrapper[ScoutContext], url: str) -> str:
    """Fetch a public web page and return its readable text (about 8000 characters max).

    Use it to confirm public business details: name, business type, area,
    contact email and phone. Skip pages that need a login.
    Each lead website can be read only a limited number of times.

    Args:
        url: The public page URL to read.
    """
    sc = ctx.context
    key = norm_domain(url) or url.strip().lower()
    used = sc.pages_read.get(key, 0)
    limit = int(sc.cfg["limits"]["max_pages_per_lead"])
    if used >= limit:
        return (
            f"Page limit reached for '{key}': already read {used} of {limit} pages. "
            "Use the information you have. If key facts are still missing, save the lead "
            f"with confidence '{sc.low_confidence}' and the note '{sc.low_confidence_note}'."
        )
    sc.pages_read[key] = used + 1
    return await asyncio.to_thread(fetch_page_text, url)


@function_tool
async def check_if_seen(
    ctx: RunContextWrapper[ScoutContext], website: str, business_name: str = ""
) -> str:
    """Check the lead store for an existing business so it is never added twice.

    Checks the saved sheet (or leads.csv in dry run) and the leads saved earlier in
    this run. Call this before save_lead. If seen = true, skip the business.

    Args:
        website: The business website or domain.
        business_name: The business name to check too.
    """
    sc = ctx.context
    domain = norm_domain(website)
    name = norm_name(business_name)

    if domain and domain in sc.seen_domains:
        return json.dumps(
            {"seen": True, "reason": f"Website domain '{domain}' is already saved."}
        )
    if name and name in sc.seen_names:
        return json.dumps(
            {"seen": True, "reason": f"Business '{business_name}' is already saved."}
        )
    if not domain and not name:
        return json.dumps(
            {
                "seen": False,
                "reason": "No website or name given, so no duplicate check was possible.",
            }
        )
    return json.dumps({"seen": False, "reason": "Not saved yet."})


@function_tool
async def save_lead(
    ctx: RunContextWrapper[ScoutContext],
    business_name: str,
    business_type: str,
    area: str,
    website: str,
    contact_email: str,
    contact_phone: str,
    why_they_fit: str,
    score: int,
    confidence: str,
    email_subject: str = "",
) -> str:
    """Add one new lead as a row in the lead store (Google Sheet, or leads.csv in dry run).

    Use only public business information. If facts are unknown, leave the field
    empty, set confidence to low and write the human-check note in why_they_fit.
    Call check_if_seen first. A new row starts with draft created = no.

    Args:
        business_name: Public business name.
        business_type: For example Factory, Warehouse, Hospital, Hotel, School.
        area: Area or locality, for example Okhla.
        website: Business website or public listing URL.
        contact_email: Public business email, or empty if not found.
        contact_phone: Public business phone, or empty if not found.
        why_they_fit: One line with the score reason from the rulebook.
        score: Fit score from 1 to 10.
        confidence: high, medium or low.
        email_subject: Planned email subject (only needed when score is high enough for a draft).
    """
    sc = ctx.context
    name = (business_name or "").strip()
    if not name:
        return "Error: business_name is required."

    try:
        score = int(score)
    except (TypeError, ValueError):
        return "Error: score must be a whole number from 1 to 10."
    if not 1 <= score <= 10:
        return "Error: score must be from 1 to 10."

    confidence = (confidence or "").strip().lower()
    if confidence not in {"high", "medium", "low"}:
        return "Error: confidence must be high, medium or low."

    domain = norm_domain(website)
    nname = norm_name(name)
    if domain and domain in sc.seen_domains:
        return f"Error: domain '{domain}' is already saved. Skip this business."
    if nname and nname in sc.seen_names:
        return f"Error: '{name}' is already saved. Skip this business."

    why = (why_they_fit or "").strip()
    if confidence == sc.low_confidence and sc.low_confidence_note.lower() not in why.lower():
        why = f"{why} ({sc.low_confidence_note})".strip()

    email = (contact_email or "").strip()
    phone = (contact_phone or "").strip()
    subject = (email_subject or "").strip()

    row = [
        sc.today,
        name,
        (business_type or "").strip(),
        (area or "").strip(),
        (website or "").strip(),
        email,
        phone,
        why,
        str(score),
        confidence,
        subject,
        "no",
    ]

    try:
        row_ref = await asyncio.to_thread(sc.store.append_lead, row)
    except Exception as exc:
        return f"Error: could not save the lead to {sc.store.label}: {exc}"

    lead = {
        "business_name": name,
        "website": (website or "").strip(),
        "contact_email": email,
        "score": score,
        "confidence": confidence,
        "email_subject": subject,
        "draft_created": "no",
        "row_ref": row_ref,
    }
    sc.leads.append(lead)
    if domain:
        sc.seen_domains.add(domain)
    if nname:
        sc.seen_names.add(nname)
    if email:
        sc.leads_by_email[email.casefold()] = lead

    return json.dumps(
        {
            "saved": True,
            "business_name": name,
            "score": score,
            "row": row_ref,
            "store": sc.store.label,
            "next": (
                f"Score is {score} (>= {sc.min_score}) and an email is available. "
                "Write the email and call create_email_draft."
                if score >= sc.min_score and email
                else "No email draft: score is below the minimum or no contact email."
            ),
        }
    )


@function_tool
async def create_email_draft(
    ctx: RunContextWrapper[ScoutContext], to: str, subject: str, body: str
) -> str:
    """Save a personal outreach email as a Gmail DRAFT (or print it in dry run).

    This NEVER sends email. Call save_lead first. A draft is allowed only for a
    saved lead with score at or above the minimum in config.yaml and with a public
    contact email. The body must be within the word limit in config.yaml.
    On success the lead row is updated to draft created = yes.

    Args:
        to: The saved lead's public contact email.
        subject: Short, specific email subject.
        body: The full email text, below the word limit.
    """
    sc = ctx.context
    recipient = (to or "").strip()
    subject = (subject or "").strip()
    body = (body or "").strip()

    if not EMAIL_PATTERN.match(recipient):
        return "Error: 'to' must be a valid email address."
    if not subject:
        return "Error: subject is required."
    if not body:
        return "Error: body is required."

    lead = sc.leads_by_email.get(recipient.casefold())
    if lead is None:
        return (
            "Error: no lead saved in this run has this contact email. "
            "Call save_lead with the lead first."
        )
    if lead["score"] < sc.min_score:
        return (
            f"Error: this lead has score {lead['score']}. Email drafts are allowed only for "
            f"score {sc.min_score} or higher. Do not write an email for this lead."
        )
    if lead["draft_created"] == "yes":
        return "Error: a draft was already created for this lead in this run."

    words = len(body.split())
    if words > sc.max_words:
        return (
            f"Error: the email body has {words} words. The limit is {sc.max_words}. "
            "Make it shorter and try again."
        )

    try:
        draft_result = await asyncio.to_thread(sc.store.create_draft, recipient, subject, body)
    except Exception as exc:
        return f"Error: could not save the email draft: {exc}"

    lead["draft_created"] = "yes"
    lead["email_subject"] = subject
    sheet_note = "Lead row updated to draft created = yes."
    try:
        await asyncio.to_thread(sc.store.mark_draft_created, lead["row_ref"], subject)
    except Exception as exc:
        sheet_note = f"Draft saved, but the lead row was not updated: {exc}"

    return json.dumps(
        {
            "draft_created": True,
            "draft_id": draft_result,
            "to": recipient,
            "business_name": lead["business_name"],
            "sent": False,
            "note": "Saved as a draft only. NOT sent. A human will review and send. " + sheet_note,
        }
    )
