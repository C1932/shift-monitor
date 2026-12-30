#!/usr/bin/env python3
"""
PVMG Schedule Shift Monitor - Calendar View version
Triggered every 20 minutes by cron-job.org -> GitHub Actions (see .github/workflows/monitor.yml)

Each run: logs in, opens Calendar View, scans the current month plus the next
MONTHS_AHEAD months, alerts on NEW matching shifts via ntfy.sh (and email),
and saves state. List View is no longer used anywhere.

Alert rules:
  - VP1 or VP2 (exactly - not VPOB), Second, Third: Monday-Friday only
  - Any shift whose type contains "SG" (e.g. "SG Main"): any day
  - Everything else (TZ, TZOB, Day, NOC, Fourth, ...) is ignored

Taking a shift (tap the button on the alert): the primary route uses the site's own
Take Shift button on the advertised-shifts calendar; if that button is greyed out
(e.g. VP shifts) the alert carries the backup route, which takes the shift from the
main calendar instead.
"""

import os
import json
import time
import re
import logging
import requests
import icalendar
import recurring_ical_events
import smtplib
from email.mime.text import MIMEText
from datetime import datetime
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.chrome.options import Options

# ==================== CONFIGURATION ====================
# These come from GitHub Actions "Secrets" - never hardcoded here
WEBSITE_URL = os.environ.get("PVMG_URL", "https://pvmg-schedule.com/#/management/advertised-shifts")
LOGIN_EMAIL = os.environ["PVMG_EMAIL"]
LOGIN_PASSWORD = os.environ["PVMG_PASSWORD"]
NTFY_TOPIC = os.environ["NTFY_TOPIC"]

# How many months AFTER the current month to scan (8 = this month + next 8)
MONTHS_AHEAD = int(os.environ.get("MONTHS_AHEAD", "8"))

# Kill switch: set the AUTO_TAKE_SG secret to "false" to disable auto-taking
# SG shifts. Defaults to on if not set.
AUTO_TAKE_SG = os.environ.get("AUTO_TAKE_SG", "true").strip().lower() == "true"

# DRY RUN switch for ALL shift-taking (the Take Shift notification button AND
# SG auto-take). When on, the script does everything up to the "Confirm Take
# Shift" box, checks it matches, then clicks CANCEL and tells you it worked.
# Safe by default: ONLY the exact text "false" turns dry run off.
TAKE_DRY_RUN = os.environ.get("TAKE_DRY_RUN", "true").strip().lower() != "false"

# Google Calendar conflict check (optional - only runs if GCAL_ICAL_URL is set)
GCAL_ICAL_URL = os.environ.get("GCAL_ICAL_URL", "")

# Email (optional - only sends if EMAIL_FROM and EMAIL_APP_PASSWORD are set)
EMAIL_FROM = os.environ.get("EMAIL_FROM", "")
EMAIL_APP_PASSWORD = os.environ.get("EMAIL_APP_PASSWORD", "")
EMAIL_TO = os.environ.get("EMAIL_TO", "")

# Tap-to-take button (optional - only added to notifications if both are set)
GH_DISPATCH_TOKEN = os.environ.get("GH_DISPATCH_TOKEN", "")
GH_REPO = os.environ.get("GH_REPO", "")  # e.g. "yourusername/shift-monitor"

# State file lives in the repo itself and gets committed back after each run
STATE_FILE = "state.json"

# ==================== LOGGING ====================
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


class ScanError(Exception):
    """The calendar could not be read reliably (e.g. a month never loaded)."""


# ==================== SMALL HELPERS ====================

def safe_click(driver, element):
    """Scroll element into view, then click it. Falls back to a JS click
    if a normal click is blocked by an overlapping element."""
    driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", element)
    time.sleep(0.1)
    try:
        element.click()
    except Exception:
        driver.execute_script("arguments[0].click();", element)

def save_debug(driver):
    try:
        driver.save_screenshot("debug_screenshot.png")
        with open("debug_page.html", "w", encoding="utf-8") as f:
            f.write(driver.page_source)
        logger.warning("Saved debug_screenshot.png and debug_page.html for inspection")
    except Exception:
        pass

# ==================== DATES & FILTER LOGIC ====================

MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July",
               "August", "September", "October", "November", "December"]

DAY_RE = re.compile(r'^\s*(Mon|Tue|Wed|Thu|Fri|Sat|Sun)', re.IGNORECASE)

def normalize_date(date_string):
    """'Mon, Sep 7, 2026' and 'Mon Sep 7 2026' -> 'Mon Sep 7 2026'"""
    return re.sub(r'\s+', ' ', (date_string or '').replace(',', ' ')).strip()

def parse_shift_date(date_string):
    """'Sat Dec 12 2026' -> datetime.date"""
    return datetime.strptime(normalize_date(date_string), "%a %b %d %Y").date()

def norm_provider(provider):
    """'Wang,' / 'Wang, R' / 'Wang' -> comma-free, whitespace-collapsed text"""
    return re.sub(r'\s+', ' ', (provider or '').replace(',', ' ')).strip()

def is_weekday(date_string):
    """True ONLY if the day is positively Mon-Fri. An unreadable date
    returns False (never alert on a date we can't read)."""
    m = DAY_RE.match(date_string or '')
    if not m:
        return False
    return m.group(1).title() in ['Mon', 'Tue', 'Wed', 'Thu', 'Fri']

def should_alert(shift_type, date_string):
    """
    Rules:
    - VP1 or VP2 (exact match, excludes VPOB): Mon-Fri only
    - Second or Third (exact match): Mon-Fri only
    - Any shift containing SG: any day
    """
    t = shift_type.strip()

    if t in ['VP1', 'VP2'] and is_weekday(date_string):
        return True
    if t in ['Second', 'Third'] and is_weekday(date_string):
        return True
    if 'SG' in t:
        return True
    return False

# ==================== STATE (persisted via git commit) ====================

def load_state():
    """Returns (list_of_shifts, total_seen). Accepts the old format (a bare
    list) as well as the new one ({"shifts": [...], "total_seen": N})."""
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, 'r') as f:
                data = json.load(f)
            if isinstance(data, list):
                return data, 0
            return data.get("shifts", []), int(data.get("total_seen", 0))
        except Exception:
            return [], 0
    return [], 0

def save_state(shifts, total_seen):
    with open(STATE_FILE, 'w') as f:
        json.dump({"total_seen": total_seen, "shifts": shifts}, f, indent=2)

def format_shift(shift):
    return f"{normalize_date(shift['date'])}|{shift['hospital']}|{shift['shift_type']}"

# ==================== NOTIFICATIONS ====================

def get_calendar_events_for_date(shift_date_str):
    """shift_date_str like 'Mon Sep 7 2026' -> fetch the calendar and return
    a list of event names occurring that day. Returns None if not configured
    or if something went wrong (so callers can skip the conflict line silently)."""
    if not GCAL_ICAL_URL:
        return None
    try:
        target_date = parse_shift_date(shift_date_str)

        response = requests.get(GCAL_ICAL_URL, timeout=15)
        response.raise_for_status()
        cal = icalendar.Calendar.from_ical(response.text)

        start = datetime.combine(target_date, datetime.min.time())
        end = datetime.combine(target_date, datetime.max.time())
        events = recurring_ical_events.of(cal).between(start, end)

        return [str(event.get("SUMMARY", "Untitled event")) for event in events]
    except Exception as e:
        logger.error(f"Error checking calendar for {shift_date_str}: {e}")
        return None

def format_conflict_line(shift_date_str):
    events = get_calendar_events_for_date(shift_date_str)
    if events is None:
        return ""  # not configured, or the check failed - say nothing rather than guess
    if events:
        return "\n\nYour calendar already has:\n" + "\n".join(f"- {e}" for e in events)
    return "\n\nNo conflicts on your calendar that day."

def build_take_action_header(shift, route="primary"):
    """Build an ntfy 'Actions' header containing a button that, when tapped,
    triggers a GitHub Actions run to take this specific shift. Returns None
    if the required secrets aren't configured.

    route: "primary" (the site's own Take Shift button on the advertised-shifts
    calendar is clickable) or "backup" (that button is greyed out, so the shift
    is taken from the main calendar instead). Decided once, when the alert is
    sent, so tapping the button has nothing left to decide."""
    if not GH_DISPATCH_TOKEN or not GH_REPO:
        return None

    payload = {
        "event_type": "take_shift",
        "client_payload": {
            "date": shift["date"],
            "hospital": shift["hospital"],
            "shift_type": shift["shift_type"],
            "provider": shift["provider"],
            "route": route,
        }
    }
    body_json = json.dumps(payload)
    # Guard against a literal apostrophe breaking out of the single-quoted
    # header value below (none of our real data has one, but just in case)
    body_json_safe = body_json.replace("'", "\\u0027")

    url = f"https://api.github.com/repos/{GH_REPO}/dispatches"
    # ntfy's Actions header separates fields with commas, so the JSON body
    # (which contains commas) must be wrapped in quotes.
    label = "Take Shift - DRY RUN" if TAKE_DRY_RUN else "Take Shift"
    return (
        f"http, {label}, {url}, method=POST, "
        f"headers.Authorization=Bearer {GH_DISPATCH_TOKEN}, "
        f"headers.Accept=application/vnd.github+json, "
        f"body='{body_json_safe}', clear=true"
    )

def send_ntfy(title, message, actions_header=None):
    try:
        url = f"https://ntfy.sh/{NTFY_TOPIC}"
        headers = {"Title": title, "Priority": "high"}
        if actions_header:
            headers["Actions"] = actions_header
        response = requests.post(url, data=message.encode('utf-8'), headers=headers)
        if response.status_code == 200:
            logger.info(f"Push notification sent to ntfy.sh/{NTFY_TOPIC}")
        else:
            logger.error(f"ntfy.sh error: {response.status_code} - {response.text}")
            if actions_header:
                logger.info("Retrying without the Actions header so the notification still gets through")
                retry = requests.post(url, data=message.encode('utf-8'),
                                       headers={"Title": title, "Priority": "high"})
                if retry.status_code == 200:
                    logger.info("Retry without Actions header succeeded")
                else:
                    logger.error(f"Retry also failed: {retry.status_code} - {retry.text}")
    except Exception as e:
        logger.error(f"Error sending push notification: {e}")

def send_email(subject, body):
    if not EMAIL_FROM or not EMAIL_APP_PASSWORD or not EMAIL_TO:
        logger.warning("Email not configured (missing EMAIL_FROM, EMAIL_APP_PASSWORD, or EMAIL_TO) - skipping")
        return
    try:
        msg = MIMEText(body)
        msg["Subject"] = subject
        msg["From"] = EMAIL_FROM
        msg["To"] = EMAIL_TO
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(EMAIL_FROM, EMAIL_APP_PASSWORD)
            server.sendmail(EMAIL_FROM, [EMAIL_TO], msg.as_string())
        logger.info(f"Email sent to {EMAIL_TO}")
    except Exception as e:
        logger.error(f"Error sending email: {e}")

def notify(title, body, actions_header=None):
    """Send a notification through every configured channel. actions_header
    (the tap-to-take button) only applies to ntfy - email has no such concept."""
    send_ntfy(title, body, actions_header=actions_header)
    send_email(title, body)

# ==================== LOGIN ====================

LOGIN_URL = WEBSITE_URL.split("#")[0] + "#/login"

def fill_and_submit_login(driver, email_field):
    """Type the credentials into the login page and submit, then wait until
    the login form is gone (instead of a blind pause)."""
    email_field.send_keys(LOGIN_EMAIL)
    password_field = driver.find_element(By.XPATH, "//input[@placeholder='Enter your password']")
    password_field.send_keys(LOGIN_PASSWORD)
    submit_button = driver.find_element(By.XPATH, "//button[normalize-space(.)='Sign In']")
    safe_click(driver, submit_button)
    logger.info("Submitted login form")
    try:
        WebDriverWait(driver, 15).until(
            EC.invisibility_of_element_located((By.XPATH, "//input[@placeholder='Enter your password']"))
        )
    except Exception:
        logger.warning("Login form still showing after 15s - continuing anyway")

def login_to_website(driver):
    """Log in. Fast path: go straight to the login page. If that doesn't
    work for any reason, fall back to the normal route (open the shifts page,
    click 'Sign In to Calendar'). Either way, ends on the shifts page."""
    logger.info("Logging in...")
    fast_path_ok = False
    try:
        driver.get(LOGIN_URL)
        email_field = WebDriverWait(driver, 8).until(
            EC.presence_of_element_located((By.XPATH, "//input[@placeholder='you@example.com']"))
        )
        fill_and_submit_login(driver, email_field)
        fast_path_ok = True
        driver.get(WEBSITE_URL)
    except Exception as e:
        logger.info(f"Direct login page didn't work ({type(e).__name__}) - using the normal sign-in route")

    if not fast_path_ok:
        driver.get(WEBSITE_URL)
        try:
            sign_in_button = WebDriverWait(driver, 10).until(
                EC.element_to_be_clickable((By.XPATH, "//button[contains(text(), 'Sign In to Calendar')]"))
            )
            logger.info("Sign In button found - logging in")
            safe_click(driver, sign_in_button)

            # Clicking navigates to a separate /#/login page
            email_field = WebDriverWait(driver, 10).until(
                EC.presence_of_element_located((By.XPATH, "//input[@placeholder='you@example.com']"))
            )
            fill_and_submit_login(driver, email_field)
            # After login it redirects to homepage - go back to the shifts page
            driver.get(WEBSITE_URL)
        except Exception as e:
            logger.warning(f"Login flow raised an exception (may already be logged in, or a selector is wrong): {e}")
            save_debug(driver)

    try:
        WebDriverWait(driver, 15).until(
            EC.presence_of_element_located((By.XPATH, "//button[contains(., 'Calendar View')]"))
        )
    except Exception as e:
        logger.error(f"Never reached the shifts page: {e}")
        save_debug(driver)
        raise

    # If the sign-in button is STILL there, login did not actually work.
    if driver.find_elements(By.XPATH, "//button[contains(text(), 'Sign In to Calendar')]"):
        save_debug(driver)
        raise RuntimeError("Login did not succeed - the 'Sign In to Calendar' button is still showing")

    logger.info("On advertised shifts page, ready to proceed")

# ==================== CALENDAR VIEW ====================
# Calendar structure on the site (verified live):
#   month heading (text like "December 2026"), buttons titled
#   "Previous month" / "Next month", and a div.grid.grid-cols-7 whose first 7
#   children are the weekday headers and the rest are day cells. Days that
#   belong to the neighbouring months have a "bg-gray-50" class - we IGNORE
#   those, so a shift on e.g. Jan 1 is only ever read from the January grid.
#   Each shift is a div.text-xs.p-2 card with 4 children:
#   [shift type, provider, hospital, button]. A greyed-out button is
#   disabled ("You are not eligible for this shift type").

HEADING_JS = r"""
const re = /^[A-Z][a-z]+ \d{4}$/;
for (const e of document.querySelectorAll('*')) {
  if (e.children.length === 0 && re.test(e.textContent.trim())) return e.textContent.trim();
}
return null;
"""

SCRAPE_JS = r"""
const MONTHS = ['January','February','March','April','May','June','July','August','September','October','November','December'];
const DAYS = ['Sun','Mon','Tue','Wed','Thu','Fri','Sat'];
const MABB = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
const re = /^[A-Z][a-z]+ \d{4}$/;
let heading = null;
for (const e of document.querySelectorAll('*')) {
  if (e.children.length === 0 && re.test(e.textContent.trim())) { heading = e.textContent.trim(); break; }
}
if (!heading) return null;
const parts = heading.split(' ');
const mi = MONTHS.indexOf(parts[0]);
const yr = parseInt(parts[1], 10);
if (mi < 0) return null;
const grid = document.querySelector('div.grid.grid-cols-7');
const cards = [];
if (grid) {
  const cells = Array.from(grid.children).slice(7);
  for (const c of cells) {
    if (c.className.toString().indexOf('bg-gray-50') !== -1) continue;   // not this month
    const day = parseInt(c.children[0].textContent.trim(), 10);
    if (isNaN(day)) continue;
    const d = new Date(Date.UTC(yr, mi, day));
    const dateStr = DAYS[d.getUTCDay()] + ' ' + MABB[mi] + ' ' + day + ' ' + yr;
    for (const card of c.querySelectorAll('div.text-xs.p-2')) {
      const k = Array.from(card.children);
      if (k.length < 3) continue;
      const btn = card.querySelector('button');
      cards.push({
        date: dateStr,
        shift_type: k[0].textContent.trim(),
        provider: k[1].textContent.trim(),
        hospital: k[2].textContent.trim(),
        can_take: !!btn && !btn.disabled
      });
    }
  }
}
return {heading: heading, cards: cards};
"""

FIND_BUTTON_JS = r"""
const day = arguments[0], type = arguments[1], hospital = arguments[2], prov = arguments[3];
const grid = document.querySelector('div.grid.grid-cols-7');
if (!grid) return null;
const cells = Array.from(grid.children).slice(7);
for (const c of cells) {
  if (c.className.toString().indexOf('bg-gray-50') !== -1) continue;
  if (parseInt(c.children[0].textContent.trim(), 10) !== day) continue;
  for (const card of c.querySelectorAll('div.text-xs.p-2')) {
    const k = Array.from(card.children);
    if (k.length < 3) continue;
    const p = k[1].textContent.replace(/,/g, ' ').replace(/\s+/g, ' ').trim().toLowerCase();
    if (k[0].textContent.trim() === type && k[2].textContent.trim() === hospital && p === prov) {
      return card.querySelector('button');
    }
  }
}
return null;
"""

def read_heading(driver):
    return driver.execute_script(HEADING_JS)

def parse_heading(heading):
    """'December 2026' -> (2026, 12)"""
    name, year = heading.split()
    return int(year), MONTH_NAMES.index(name) + 1

def scrape_month(driver):
    """Read the month currently on screen. The site fills in a month's shifts
    a moment AFTER the month heading changes, so wait first, then keep
    reading until three consecutive reads agree.

    Returns None if the calendar has disappeared because the site has no
    advertised shifts in range (it changes the heading first and only then,
    once its data arrives, replaces the whole calendar with 'No advertised
    shifts found')."""
    time.sleep(1.5)
    previous, same, missing = None, 0, 0
    for _ in range(30):
        current = driver.execute_script(SCRAPE_JS)
        if current is None:
            if calendar_is_empty(driver):
                time.sleep(1)               # make sure it isn't a momentary state
                if calendar_is_empty(driver):
                    return None
            missing += 1
            if missing >= 8:
                raise ScanError("Could not find the month heading on the calendar")
            previous, same = None, 0
            time.sleep(0.5)
            continue
        missing = 0
        if previous is not None and current == previous:
            same += 1
            if same >= 2:
                return current
        else:
            same = 0
        previous = current
        time.sleep(0.5)
    return previous

def calendar_is_empty(driver):
    """The site replaces the WHOLE calendar (arrows included) with 'No
    advertised shifts found' when nothing is advertised in the few months
    around the month being viewed."""
    return (bool(driver.find_elements(By.XPATH, "//*[contains(text(), 'No advertised shifts found')]"))
            and not driver.find_elements(By.CSS_SELECTOR, "div.grid.grid-cols-7"))

def click_month_arrow(driver, title, allow_end=False):
    """Click 'Next month' / 'Previous month' and wait for the heading to change.
    With allow_end=True, returns None if the calendar disappears because there
    are no more advertised shifts in range (that is the end of the data, not
    an error)."""
    before = read_heading(driver)
    button = driver.find_element(By.XPATH, f"//button[@title='{title}']")
    safe_click(driver, button)
    for _ in range(120):
        time.sleep(0.1)
        now = read_heading(driver)
        if now and now != before:
            return now
        if allow_end and calendar_is_empty(driver):
            time.sleep(2)   # make sure it isn't a momentary loading state
            if calendar_is_empty(driver):
                return None
    raise ScanError(f"Clicked '{title}' but the calendar never moved off {before}")

def go_to_month(driver, year, month):
    """Navigate the calendar to the given month, whichever direction is needed."""
    for _ in range(40):
        heading = read_heading(driver)
        if not heading:
            raise ScanError("Lost the calendar while navigating")
        cur = parse_heading(heading)
        if cur == (year, month):
            return
        if click_month_arrow(driver, "Next month" if cur < (year, month) else "Previous month", allow_end=True) is None:
            raise ScanError("The calendar went empty while navigating to the shift's month")
    raise ScanError(f"Could not navigate to {MONTH_NAMES[month-1]} {year}")

def wait_for_calendar(driver):
    """Wait for the calendar grid. Returns False if the site says there are
    no advertised shifts at all (in which case it shows no calendar)."""
    def grid_or_empty(d):
        if d.find_elements(By.CSS_SELECTOR, "div.grid.grid-cols-7"):
            return "grid"
        if d.find_elements(By.XPATH, "//*[contains(text(), 'No advertised shifts found')]"):
            return "empty"
        return False

    try:
        state = WebDriverWait(driver, 20).until(grid_or_empty)
    except Exception:
        save_debug(driver)
        raise ScanError("The calendar never appeared after logging in")

    if state == "empty":
        # could be a momentary loading state - give it a moment and look again
        time.sleep(5)
        if driver.find_elements(By.CSS_SELECTOR, "div.grid.grid-cols-7"):
            return True
        return False
    return True

def recover_skipped_month(driver, expected_ym, landed_heading):
    """The calendar was asked to go to the next month but landed on a LATER
    one (a site bug seen on the 29th-31st: Jan -> Mar). Click 'Previous month'
    until the expected month is showing, then return its heading. Anything
    else (landed earlier, too far away, still wrong after going back) is an
    error - never read the wrong month."""
    year, month = expected_ym
    expected = f"{MONTH_NAMES[month-1]} {year}"
    try:
        landed = parse_heading(landed_heading)
    except Exception:
        landed = None
    if landed is None or landed <= expected_ym or (landed[0] * 12 + landed[1]) - (year * 12 + month) > 3:
        save_debug(driver)
        raise ScanError(f"Expected the calendar to show {expected} but it shows {landed_heading}")
    logger.warning(f"The site skipped {expected} and jumped to {landed_heading} - going back to it")
    heading = landed_heading
    for _ in range(4):
        heading = click_month_arrow(driver, "Previous month")
        if heading == expected:
            logger.info(f"Back on {expected}")
            return heading
        try:
            cur = parse_heading(heading)
        except Exception:
            cur = None
        if cur is None or cur < expected_ym:
            break
    save_debug(driver)
    raise ScanError(f"Expected the calendar to show {expected}; it showed {landed_heading} and going back ended on {heading}")

def scan_calendar(driver, months_ahead):
    """Scan the current month plus `months_ahead` more. Returns a dict:
      cards        every shift card found (all shift types), de-duplicated
      months       how many months were scanned
      ended_early  True if the site ran out of advertised shifts before the
                   horizon (it then hides the calendar - see calendar_is_empty)
      last         (year, month) of the last month actually scanned"""
    if not wait_for_calendar(driver):
        logger.warning("Site says 'No advertised shifts found' - treating as zero shifts")
        return {"cards": [], "months": 0, "ended_early": False, "last": None}

    # Always start from the current month, whatever the page remembered
    today_buttons = driver.find_elements(By.XPATH, "//button[normalize-space(.)='Today']")
    if today_buttons:
        safe_click(driver, today_buttons[0])
        time.sleep(1)

    first = scrape_month(driver)
    if first is None:
        logger.warning("Calendar emptied right after loading - treating as zero shifts")
        return {"cards": [], "months": 0, "ended_early": False, "last": None}
    all_cards = list(first["cards"])
    logger.info(f"Scanned {first['heading']}: {len(first['cards'])} shift(s)")
    year, month = parse_heading(first["heading"])
    months_scanned = 1
    ended_early = False

    for _ in range(months_ahead):
        month += 1
        if month > 12:
            month, year = 1, year + 1
        expected = f"{MONTH_NAMES[month-1]} {year}"
        heading = click_month_arrow(driver, "Next month", allow_end=True)
        if heading is None:
            # Nothing advertised in the months around this one: the site
            # hides the calendar, so there is nothing further to reach.
            month -= 1
            if month < 1:
                month, year = 12, year - 1
            ended_early = True
            logger.info(f"Calendar went empty at {expected} - no more advertised shifts in range; stopping here")
            break
        if heading != expected:
            # The site sometimes jumps past a month (on the 29th-31st its
            # "next month" can overflow, e.g. Jan -> Mar). Step back to the
            # skipped month; if that doesn't work, fail loudly.
            heading = recover_skipped_month(driver, (year, month), heading)
        data = scrape_month(driver)
        if data is None:
            # The heading moved on but the site then hid the calendar: there
            # are no advertised shifts in range from this month onward.
            month -= 1
            if month < 1:
                month, year = 12, year - 1
            ended_early = True
            logger.info(f"Calendar went empty at {expected} - no more advertised shifts in range; stopping here")
            break
        if data["heading"] != expected:
            save_debug(driver)
            raise ScanError(f"Expected {expected} but read {data['heading']}")
        all_cards.extend(data["cards"])
        months_scanned += 1
        logger.info(f"Scanned {data['heading']}: {len(data['cards'])} shift(s)")

    # Belt and braces: drop exact duplicates
    seen, unique = set(), []
    for c in all_cards:
        key = (c["date"], c["hospital"], c["shift_type"], c["provider"])
        if key not in seen:
            seen.add(key)
            unique.append(c)

    logger.info(f"Total months scanned: {months_scanned}; shifts on calendar: {len(unique)}")
    return {"cards": unique, "months": months_scanned, "ended_early": ended_early, "last": (year, month)}

# ==================== TAKING A SHIFT ====================

def find_take_button(driver, shift):
    """Find the Take Shift button for this exact shift in the month currently
    on screen. Returns the element or None."""
    d = parse_shift_date(shift["date"])
    return driver.execute_script(
        FIND_BUTTON_JS, d.day, shift["shift_type"], shift["hospital"],
        norm_provider(shift["provider"]).lower()
    )

def find_take_button_settled(driver, shift, timeout=10):
    """Look for the shift, polling quickly. Returns as soon as it appears
    (the site fills the month in a moment after it is shown); gives up after
    `timeout` seconds."""
    end = time.time() + timeout
    while True:
        button = find_take_button(driver, shift)
        if button is not None:
            return button
        if time.time() >= end:
            return None
        time.sleep(0.4)

def shift_still_listed(driver, shift):
    if scrape_month(driver) is None:  # let the month finish loading first
        return False                  # calendar emptied: nothing is advertised any more
    return find_take_button(driver, shift) is not None

def read_modal_shift_details(driver):
    """Read the Date/Hospital/Shift Type/Current Provider fields out of the
    'Confirm Take Shift' box, so we can verify before confirming."""
    full_text = driver.find_element(By.TAG_NAME, "body").text

    def extract(label):
        match = re.search(rf"{re.escape(label)}[ \t]*\n?[ \t]*(.+)", full_text)
        return match.group(1).strip() if match else None

    return {
        "date": extract("Date:"),
        "hospital": extract("Hospital:"),
        "shift_type": extract("Shift Type:"),
        "provider": extract("Current Provider:"),
    }

def provider_matches(modal_provider, shift_provider):
    """The calendar shows 'Wang,' while the box shows 'Wang, R' - compare the
    last name (what the calendar shows) against the start of the full name."""
    m = norm_provider(modal_provider).lower()
    s = norm_provider(shift_provider).lower()
    return bool(s) and (m == s or m.startswith(s + " "))

def modal_matches(details, shift):
    try:
        date_ok = parse_shift_date(details.get("date")) == parse_shift_date(shift["date"])
    except Exception:
        date_ok = False
    return (
        date_ok and
        details.get("hospital") == shift["hospital"] and
        details.get("shift_type") == shift["shift_type"] and
        provider_matches(details.get("provider"), shift["provider"])
    )

def click_modal_button(driver, label):
    button = WebDriverWait(driver, 10).until(
        EC.element_to_be_clickable((By.XPATH, f"//button[normalize-space(.)='{label}']"))
    )
    safe_click(driver, button)

def attempt_auto_take(driver, shift, dry_run=True):
    """Log in, open the shift's month, click its Take Shift button, verify the
    confirmation box matches exactly, then Confirm (or, in dry-run mode,
    Cancel). Returns a status string:
      taken, dry_run_ok, unavailable, mismatch, not_found, unverified, error"""
    logger.info(f"Attempting take (dry_run={dry_run}) for shift: {shift}")
    try:
        login_to_website(driver)
        wait_for_calendar(driver)
        d = parse_shift_date(shift["date"])
        go_to_month(driver, d.year, d.month)

        button = find_take_button_settled(driver, shift)
        if button is None:
            logger.warning("Could not find this shift on the calendar - it may already be taken")
            return "not_found"

        if button.get_attribute("disabled") is not None or not button.is_enabled():
            logger.info("Shift is shown but its button is greyed out (not takeable)")
            return "unavailable"

        safe_click(driver, button)

        WebDriverWait(driver, 10).until(
            EC.presence_of_element_located((By.XPATH, "//*[contains(text(), 'Confirm Take Shift')]"))
        )
        details = read_modal_shift_details(driver)
        logger.info(f"Confirmation box shows: {details}")

        if not modal_matches(details, shift):
            logger.error(f"Box mismatch - expected {shift}, got {details}. Cancelling.")
            save_debug(driver)
            try:
                click_modal_button(driver, "Cancel")
            except Exception:
                pass
            return "mismatch"

        if dry_run:
            click_modal_button(driver, "Cancel")
            logger.info("DRY RUN: reached the Confirm box, everything matched - clicked Cancel")
            return "dry_run_ok"

        click_modal_button(driver, "Confirm")
        logger.info("Clicked Confirm - checking that the shift was really taken")

        try:
            WebDriverWait(driver, 10).until(
                EC.invisibility_of_element_located((By.XPATH, "//*[contains(text(), 'Confirm Take Shift')]"))
            )
        except Exception:
            save_debug(driver)
            return "unverified"

        # Fast check: the card should vanish from the calendar that is already
        # on screen. Require it to be gone on two reads in a row, with the
        # calendar itself still showing (so a half-reloaded page can't fool us).
        gone_reads = 0
        for _ in range(12):
            time.sleep(0.5)
            if read_heading(driver) and driver.find_elements(By.CSS_SELECTOR, "div.grid.grid-cols-7") \
                    and find_take_button(driver, shift) is None:
                gone_reads += 1
                if gone_reads >= 2:
                    logger.info("Shift is gone from the advertised calendar - taken")
                    return "taken"
            else:
                gone_reads = 0

        # Slower fallback: refresh the page data and look again.
        for attempt in range(2):
            try:
                refresh = driver.find_element(By.XPATH, "//button[contains(., 'Refresh')]")
                safe_click(driver, refresh)
                time.sleep(2)
            except Exception:
                pass
            if not wait_for_calendar(driver):
                # The site hides the calendar entirely once nothing is
                # advertised nearby - so the shift is certainly gone.
                logger.info("Calendar is now empty - the shift is gone, so it was taken")
                return "taken"
            go_to_month(driver, d.year, d.month)
            if not shift_still_listed(driver, shift):
                logger.info("Shift is gone from the advertised calendar - taken")
                return "taken"
        save_debug(driver)
        return "unverified"

    except Exception as e:
        logger.error(f"Error during take attempt: {e}")
        save_debug(driver)
        return "error"

# ==================== BACKUP ROUTE (main calendar) ====================
# Used when the site's own Take Shift button on the advertised-shifts calendar
# is greyed out (this is the case for VP shifts). The same shift can still be
# taken from the MAIN calendar: pick the hospital in the dropdown, go to the
# month, click the shift card that has the warning-triangle, then click
# "Take This Shift" in the dialog. There is no second confirmation - that click
# takes the shift - so everything is checked BEFORE it.
#
# Main calendar structure (verified live): h2 month heading ("May 2027"),
# buttons titled "Previous Month" / "Next Month", a hospital <select>, and
# div.grid-cols-7 whose children are the day cells (days of neighbouring
# months have class bg-gray-200 - ignored). A day cell is
# [day-number button, div of shift-card buttons, add-off buttons]. A shift card
# is a button with 2 spans: [type (+ a warning-triangle if advertised), provider].

MAIN_URL = os.environ.get("PVMG_MAIN_URL") or WEBSITE_URL.split("#")[0]

MAIN_HEADING_JS = r"""
for (const h of document.querySelectorAll('h2')) {
  const t = h.textContent.trim();
  if (/^[A-Za-z]+ \d{4}$/.test(t)) return t;
}
return null;
"""

MAIN_SELECT_HOSPITAL_JS = r"""
const want = arguments[0].trim().toLowerCase();
for (const pass of [0, 1]) {
  for (const s of document.querySelectorAll('select')) {
    const opt = Array.from(s.options).find(o => {
      const t = o.text.trim().toLowerCase();
      return pass === 0 ? t === want : (t && (t.indexOf(want) !== -1 || want.indexOf(t) !== -1));
    });
    if (!opt) continue;
    if (s.value === opt.value) return 'already';
    s.value = opt.value;
    s.dispatchEvent(new Event('input', {bubbles: true}));
    s.dispatchEvent(new Event('change', {bubbles: true}));
    return 'changed';
  }
}
return null;
"""

# args: day number, shift type, provider (lower case, comma-free, as in the alert)
MAIN_FIND_JS = r"""
document.querySelectorAll('[data-sm-target]').forEach(e => e.removeAttribute('data-sm-target'));
const norm = x => x.replace(/,/g, ' ').replace(/\s+/g, ' ').trim().toLowerCase();
const want = arguments[2];
let fallback = null, fallbackEl = null;
for (const g of document.querySelectorAll('div.grid-cols-7')) {
  for (const cell of g.children) {
    const nb = cell.querySelector('button[title="Add shift to this day"]');
    if (!nb) continue;
    if (cell.className.toString().indexOf('bg-gray-200') !== -1) continue;
    if (parseInt(nb.textContent.trim(), 10) !== arguments[0]) continue;
    for (const card of cell.querySelectorAll('button')) {
      const k = card.children;
      if (k.length < 2) continue;
      const t = (k[0].querySelector('span.truncate') || k[0]).textContent.trim();
      if (t !== arguments[1]) continue;
      const p = norm(k[1].textContent);
      const info = {adv: k[0].textContent.indexOf('⚠') !== -1,
                    prov: k[1].textContent.trim(),
                    provOk: (p === want || p.indexOf(want + ' ') === 0)};
      if (info.adv && info.provOk) { card.setAttribute('data-sm-target', '1'); return info; }
      if (!fallback) { fallback = info; fallbackEl = card; }
    }
  }
}
if (fallbackEl) fallbackEl.setAttribute('data-sm-target', '1');
return fallback;
"""

MAIN_DIALOG_JS = r"""
document.querySelectorAll('[data-sm-take]').forEach(e => e.removeAttribute('data-sm-take'));
for (const o of document.querySelectorAll('div.fixed')) {
  if (o.textContent.indexOf('Shift Details') === -1) continue;
  const h = o.querySelector('h2');
  let date = '';
  for (const p of o.querySelectorAll('p')) {
    if (/^[A-Za-z]+ [A-Za-z]+ \d{1,2} \d{4}$/.test(p.textContent.trim())) { date = p.textContent.trim(); break; }
  }
  const btn = Array.from(o.querySelectorAll('button')).find(b => /^(Take|Request) This Shift$/i.test(b.textContent.trim()));
  if (btn) btn.setAttribute('data-sm-take', '1');
  return {type: h ? h.textContent.trim() : '', date: date,
          label: btn ? btn.textContent.trim() : '', disabled: btn ? !!btn.disabled : null};
}
return null;
"""

MAIN_CLOSE_JS = r"""
for (const o of document.querySelectorAll('div.fixed')) {
  if (o.textContent.indexOf('Shift Details') === -1) continue;
  const b = Array.from(o.querySelectorAll('button')).find(x => x.textContent.trim() === 'Close');
  if (b) return b;
}
return null;
"""

def main_read_heading(driver):
    return driver.execute_script(MAIN_HEADING_JS)

def main_ready(driver):
    return bool(driver.find_elements(By.CSS_SELECTOR, "button[title='Next Month']"))

def login_for_main_calendar(driver):
    """Log in and land on the main calendar. Fast path: straight to the login
    page, then the main calendar. If anything about that fails, fall back to
    the normal login route."""
    try:
        driver.get(LOGIN_URL)
        email_field = WebDriverWait(driver, 8).until(
            EC.presence_of_element_located((By.XPATH, "//input[@placeholder='you@example.com']"))
        )
        fill_and_submit_login(driver, email_field)
        driver.get(MAIN_URL)
        WebDriverWait(driver, 15).until(main_ready)
        return
    except Exception as e:
        logger.info(f"Direct route to the main calendar didn't work ({type(e).__name__}) - using the normal login route")
    login_to_website(driver)
    driver.get(MAIN_URL)
    WebDriverWait(driver, 20).until(main_ready)

def main_click_arrow(driver, title):
    before = main_read_heading(driver)
    button = driver.find_element(By.CSS_SELECTOR, f"button[title='{title}']")
    safe_click(driver, button)
    for _ in range(100):
        time.sleep(0.1)
        now = main_read_heading(driver)
        if now and now != before:
            return now
    raise ScanError(f"Clicked '{title}' but the main calendar never moved off {before}")

def main_go_to_month(driver, year, month):
    missing = 0
    for _ in range(60):
        heading = main_read_heading(driver)
        if not heading:
            missing += 1
            if missing > 20:
                raise ScanError("Could not read the month heading on the main calendar")
            time.sleep(0.3)
            continue
        missing = 0
        cur = parse_heading(heading)
        if cur == (year, month):
            return
        main_click_arrow(driver, "Next Month" if cur < (year, month) else "Previous Month")
    raise ScanError(f"Could not navigate to {MONTH_NAMES[month-1]} {year} on the main calendar")

def main_find_card(driver, shift):
    d = parse_shift_date(shift["date"])
    return driver.execute_script(
        MAIN_FIND_JS, d.day, shift["shift_type"], norm_provider(shift["provider"]).lower()
    )

def main_find_card_settled(driver, shift, timeout=10):
    """Find the shift's card, polling until it appears and reads the same twice
    in a row (the site fills a month in a moment after it is shown)."""
    end = time.time() + timeout
    previous = None
    while True:
        info = main_find_card(driver, shift)
        if info is not None and info == previous:
            return info
        previous = info
        if time.time() >= end:
            return info
        time.sleep(0.4)

def dialog_date_matches(text, shift):
    """'Saturday May 15 2027' vs the alert's 'Sat May 15 2027'"""
    try:
        want = parse_shift_date(shift["date"])
        parts = (text or "").split()
        if len(parts) == 4:
            parts = parts[1:]
        for fmt in ("%B %d %Y", "%b %d %Y"):
            try:
                return datetime.strptime(" ".join(parts), fmt).date() == want
            except ValueError:
                continue
    except Exception:
        pass
    return False

def close_main_dialog(driver):
    try:
        button = driver.execute_script(MAIN_CLOSE_JS)
        if button is not None:
            safe_click(driver, button)
    except Exception:
        pass

def attempt_backup_take(driver, shift, dry_run=True, already_logged_in=False):
    """Take a shift from the MAIN calendar. Returns the same statuses as
    attempt_auto_take:  taken, dry_run_ok, unavailable, mismatch, not_found,
    unverified, error.
    Nothing is clicked unless: the hospital is in the dropdown, the shift's
    card is there with the warning triangle, the provider on the card matches
    the alert, and the dialog shows the right date and shift type with an
    enabled 'Take This Shift' button."""
    logger.info(f"Attempting BACKUP-route take (dry_run={dry_run}) for shift: {shift}")
    try:
        if already_logged_in:
            driver.get(MAIN_URL)
            WebDriverWait(driver, 20).until(main_ready)
        else:
            login_for_main_calendar(driver)

        d = parse_shift_date(shift["date"])
        picked = driver.execute_script(MAIN_SELECT_HOSPITAL_JS, shift["hospital"])
        if picked is None:
            logger.error(f"Hospital '{shift['hospital']}' is not in the main calendar's dropdown")
            save_debug(driver)
            return "mismatch"
        if picked == "changed":
            time.sleep(1.5)   # let the old hospital's data be replaced before reading
        main_go_to_month(driver, d.year, d.month)

        info = main_find_card_settled(driver, shift)
        if info is None:
            logger.warning("Could not find this shift on the main calendar - it may already be taken")
            return "not_found"
        logger.info(f"Card found: {info}")
        if not info["adv"]:
            logger.warning("The card has no advertised-triangle any more - it was probably taken")
            return "not_found"
        if not info["provOk"]:
            logger.warning(f"The card's provider ({info['prov']}) is not the one in the alert - the shift changed")
            return "not_found"

        card = driver.find_element(By.CSS_SELECTOR, "[data-sm-target='1']")
        safe_click(driver, card)

        details = None
        for _ in range(25):
            details = driver.execute_script(MAIN_DIALOG_JS)
            if details and details.get("label"):
                break
            time.sleep(0.4)
        if not details:
            logger.error("The shift dialog never opened")
            save_debug(driver)
            return "error"
        logger.info(f"Dialog shows: {details}")

        if details.get("type") != shift["shift_type"] or not dialog_date_matches(details.get("date"), shift):
            logger.error(f"Dialog mismatch - expected {shift['shift_type']} {shift['date']}, got {details}")
            save_debug(driver)
            close_main_dialog(driver)
            return "mismatch"

        if not details.get("label", "").lower().startswith("take") or details.get("disabled"):
            logger.info("The dialog has no usable 'Take This Shift' button - not takeable")
            close_main_dialog(driver)
            return "unavailable"

        if dry_run:
            close_main_dialog(driver)
            logger.info("DRY RUN: reached the 'Take This Shift' dialog, everything matched - closed it without clicking")
            return "dry_run_ok"

        take_button = driver.find_element(By.CSS_SELECTOR, "[data-sm-take='1']")
        safe_click(driver, take_button)
        logger.info("Clicked 'Take This Shift' - checking that it was really taken")

        # Taken = the card no longer has the triangle AND its provider changed
        # (it should now be you). Require two reads in a row.
        good = 0
        for _ in range(30):
            time.sleep(0.4)
            after = main_find_card(driver, shift)
            if after is not None and not after["adv"] and after["prov"] != info["prov"]:
                good += 1
                if good >= 2:
                    logger.info(f"Card now shows {after['prov']} with no triangle - taken")
                    return "taken"
            else:
                good = 0
        save_debug(driver)
        return "unverified"

    except Exception as e:
        logger.error(f"Error during backup-route take attempt: {e}")
        save_debug(driver)
        return "error"

def attempt_take(driver, shift, route="primary", dry_run=True):
    """Take a shift by the route chosen when the alert was sent.
    Returns (status, route_actually_used). A primary-route take whose button
    turns out to be greyed out by now falls back to the backup route."""
    if route == "backup":
        return attempt_backup_take(driver, shift, dry_run=dry_run), "backup"
    result = attempt_auto_take(driver, shift, dry_run=dry_run)
    if result == "unavailable":
        logger.info("Primary route's button is greyed out - switching to the backup route")
        return attempt_backup_take(driver, shift, dry_run=dry_run, already_logged_in=True), "backup"
    return result, "primary"

def build_result_notification(shift, result, route="primary"):
    t = shift['shift_type']
    details = f"Date: {shift['date']}\nHospital: {shift['hospital']}\nProvider: {norm_provider(shift['provider'])}"
    title = {
        "taken": f"Taken - {t}",
        "dry_run_ok": f"Dry Run OK - {t}",
        "unavailable": f"Not Available - {t}",
        "mismatch": f"Verification Failed - {t}",
        "not_found": f"Could Not Find Shift - {t}",
        "unverified": f"Check Manually - {t}",
        "error": f"Error Taking Shift - {t}",
    }.get(result, f"Take Result - {t}")
    body = {
        "taken": f"Successfully took the shift.\n{details}",
        "dry_run_ok": (("DRY RUN: I logged in, found the shift, opened its 'Take This Shift' dialog, and "
                        "everything matched. I closed it without clicking, so the shift was NOT taken. "
                        if route == "backup" else
                        "DRY RUN: I logged in, found the shift, opened the Confirm box, and everything "
                        "matched. I clicked Cancel, so the shift was NOT taken. ") +
                       f"Set the TAKE_DRY_RUN secret to false to take shifts for real.\n{details}"),
        "unavailable": (f"The shift is still listed but it can't be taken (no usable Take button, even in the backup route).\n{details}"
                        if route == "backup" else
                        f"The shift is still listed but its Take button is greyed out, so it can't be taken.\n{details}"),
        "mismatch": f"Found the shift but what the site showed didn't match - backed out without taking it. Check manually.\n{details}",
        "not_found": f"Could not find this shift as advertised with that provider - it may already be taken or changed.\n{details}",
        "unverified": f"I clicked {'Take This Shift' if route == 'backup' else 'Confirm'} but could not verify the shift was taken. Please check the site.\n{details}",
        "error": f"An error occurred trying to take this shift. Check manually.\n{details}",
    }.get(result, str(result))
    return title, body

# ==================== MAIN (single run) ====================

def make_driver():
    chrome_options = Options()
    chrome_options.add_argument("--headless=new")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")
    chrome_options.add_argument("--window-size=1600,1200")
    # Return from page loads as soon as the page structure is ready (we wait
    # for the specific elements we need anyway), and skip images.
    chrome_options.page_load_strategy = "eager"
    chrome_options.add_argument("--blink-settings=imagesEnabled=false")
    chrome_options.add_argument("--disable-blink-features=AutomationControlled")
    driver = webdriver.Chrome(options=chrome_options)
    driver.set_page_load_timeout(30)
    return driver

def run_check():
    driver = make_driver()
    try:
        logger.info("=" * 60)
        logger.info("Starting shift check")

        login_to_website(driver)
        scan = scan_calendar(driver, MONTHS_AHEAD)
        cards = scan["cards"]
        total_seen = len(cards)

        current_shifts = []
        for c in cards:
            if should_alert(c["shift_type"], c["date"]):
                shift = {
                    "date": c["date"],
                    "hospital": c["hospital"],
                    "shift_type": c["shift_type"],
                    "provider": norm_provider(c["provider"]),
                    "can_take": c["can_take"],
                }
                current_shifts.append(shift)
                logger.info(f"Matched: {shift['shift_type']} on {shift['date']} at {shift['hospital']}"
                            f" ({'takeable' if shift['can_take'] else 'not takeable'})")
        logger.info(f"Total matching shifts this run: {len(current_shifts)}")

        previous_shifts, previous_total = load_state()
        previous_ids = set(format_shift(s) for s in previous_shifts)
        new_shifts = [s for s in current_shifts if format_shift(s) not in previous_ids]

        # Sanity check: a calendar that was full last time and is suddenly
        # completely empty usually means a login/session problem, not reality.
        if total_seen == 0 and previous_total >= 5:
            warn = (f"The calendar showed ZERO shifts, but the last run saw {previous_total}. "
                    "This is usually a login or website problem. Check the site.")
            logger.warning(warn)
            notify("Shift Monitor Warning", warn)

        if new_shifts:
            logger.info(f"Found {len(new_shifts)} NEW shifts - sending alerts")
            for shift in new_shifts:
                is_sg = 'SG' in shift['shift_type']
                will_auto_take = is_sg and AUTO_TAKE_SG and shift['can_take']

                title = f"Alert - {shift['shift_type']}"
                body = (
                    f"Date: {shift['date']}\n"
                    f"Hospital: {shift['hospital']}\n"
                    f"Provider: {shift['provider']}"
                    f"{format_conflict_line(shift['date'])}"
                )
                action_header = None
                if not will_auto_take:
                    # The site's own Take button clickable -> primary route.
                    # Greyed out (e.g. VP shifts) -> backup route via the main calendar.
                    route = "primary" if shift['can_take'] else "backup"
                    action_header = build_take_action_header(shift, route)
                    if action_header and TAKE_DRY_RUN:
                        body += "\n\nDRY RUN MODE: tapping the button will NOT take this shift (test only)."
                elif TAKE_DRY_RUN:
                    body += "\n\nDRY RUN MODE: I will NOT auto-take this one (test only)."
                notify(title, body, actions_header=action_header)

            sg_new = [s for s in new_shifts if 'SG' in s['shift_type'] and s['can_take']]
            if sg_new and not AUTO_TAKE_SG:
                logger.info(f"AUTO_TAKE_SG is disabled - skipping auto-take for {len(sg_new)} SG shift(s)")
            elif sg_new:
                for shift in sg_new:
                    result = attempt_auto_take(driver, shift, dry_run=TAKE_DRY_RUN)
                    result_title, result_body = build_result_notification(shift, result)
                    notify(result_title, result_body)
        else:
            logger.info("No new shifts detected")

        state_shifts = [{k: v for k, v in s.items() if k != "can_take"} for s in current_shifts]
        if scan["ended_early"] and scan["last"]:
            # We could not see months past where the site hid the calendar, so
            # keep what we already knew about those months (otherwise they
            # would be re-announced as "new" if they reappear later).
            current_ids = set(format_shift(s) for s in state_shifts)
            for s in previous_shifts:
                try:
                    d = parse_shift_date(s["date"])
                except Exception:
                    continue
                if (d.year, d.month) > scan["last"] and format_shift(s) not in current_ids:
                    state_shifts.append(s)
        save_state(state_shifts, total_seen)
        logger.info("State saved")

    finally:
        driver.quit()

def run_take_single_shift():
    """Standalone mode: take exactly one specific shift, identified by the
    TAKE_SHIFT_* environment variables set by the button-tap workflow.
    Does not scan the site or touch state.json at all."""
    shift = {
        "date": os.environ.get("TAKE_SHIFT_DATE", ""),
        "hospital": os.environ.get("TAKE_SHIFT_HOSPITAL", ""),
        "shift_type": os.environ.get("TAKE_SHIFT_TYPE", ""),
        "provider": os.environ.get("TAKE_SHIFT_PROVIDER", ""),
    }
    route = os.environ.get("TAKE_SHIFT_ROUTE", "").strip().lower()
    if route != "backup":
        route = "primary"
    logger.info(f"Take-single-shift mode triggered for: {shift} (route: {route}, dry run: {TAKE_DRY_RUN})")

    driver = make_driver()
    try:
        result, route_used = attempt_take(driver, shift, route=route, dry_run=TAKE_DRY_RUN)
    finally:
        driver.quit()

    title, body = build_result_notification(shift, result, route_used)
    notify(title, body)

if __name__ == "__main__":
    try:
        if os.environ.get("TAKE_SHIFT_DATE"):
            run_take_single_shift()
        else:
            run_check()
    except Exception as e:
        error_msg = f"The shift monitor crashed and stopped early: {e}"
        logger.error(error_msg)
        try:
            notify("Shift Monitor Error", error_msg)
        except Exception:
            pass  # don't let a failed notification hide the original error
        raise  # still mark this run as failed in GitHub, so the Actions log shows it too
