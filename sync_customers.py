import requests
import msvcrt
from dotenv import load_dotenv
import os
import argparse
import logging
import subprocess
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import SimpleNamespace

def acquire_single_instance_lock(lock_path):
    try:
        lock_file = open(lock_path, "a+b")
    except OSError as e:
        return None, f"Cannot open lock file: {e}"

    try:
        lock_file.seek(0, os.SEEK_END)

        if lock_file.tell() == 0:
            lock_file.write(b"\0")
            lock_file.flush()

        lock_file.seek(0)
        msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)

        return lock_file, None

    except OSError as e:
        lock_file.close()
        return None, f"Cannot acquire lock: {e}"

SCRIPT_DIR = Path(__file__).resolve().parent
load_dotenv(dotenv_path=SCRIPT_DIR / ".env")

# =========================
# CENTRAL CONFIGURATION
# =========================
# Keep credentials in .env; never log or print their values.
BASEROW_TOKEN = os.getenv("BASEROW_TOKEN")
TABLE_ID = os.getenv("BASEROW_TABLE_ID")

ODOO_URL = (os.getenv("ODOO_URL") or "").rstrip("/")
DATABASE = os.getenv("ODOO_DATABASE")
USERNAME = os.getenv("ODOO_USERNAME")
API_KEY = os.getenv("ODOO_API_KEY")

REQUEST_TIMEOUT_SECONDS = int(os.getenv("REQUEST_TIMEOUT_SECONDS", "30"))
ODOO_LOOKUP_MAX_ATTEMPTS = int(os.getenv("ODOO_LOOKUP_MAX_ATTEMPTS", "4"))
RETRY_BASE_DELAY_SECONDS = int(os.getenv("RETRY_BASE_DELAY_SECONDS", "1"))
RETRY_MAX_DELAY_SECONDS = int(os.getenv("RETRY_MAX_DELAY_SECONDS", "30"))
BASEROW_PAGE_SIZE = int(os.getenv("BASEROW_PAGE_SIZE", "200"))
MAX_BASEROW_PAGES = int(os.getenv("MAX_BASEROW_PAGES", "500"))

LOG_DIR = Path(os.getenv("LOG_DIR", str(SCRIPT_DIR / "logs")))
if not LOG_DIR.is_absolute():
    LOG_DIR = SCRIPT_DIR / LOG_DIR
LOG_FILE = os.getenv("LOG_FILE", "sync.log")
LOG_LEVEL_NAME = os.getenv("LOG_LEVEL", "INFO").upper()
LOG_LEVEL = getattr(logging, LOG_LEVEL_NAME, logging.INFO)
LOG_MAX_BYTES = int(os.getenv("LOG_MAX_BYTES", str(5 * 1024 * 1024)))
LOG_BACKUP_COUNT = int(os.getenv("LOG_BACKUP_COUNT", "5"))
LOG_DIR.mkdir(parents=True, exist_ok=True)

# Rotate the log so scheduled runs cannot fill the disk.
logging.basicConfig(
    handlers=[
        RotatingFileHandler(
            LOG_DIR / LOG_FILE,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
    ],
    level=LOG_LEVEL,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger(__name__)

# Set by --dry-run: read from Baserow and Odoo, but write to neither.
DRY_RUN = False

# Process exit codes, so Task Scheduler can tell runs apart.
EXIT_OK = 0
EXIT_RUN_FAILED = 1
EXIT_ROWS_NEED_ATTENTION = 2

BASEROW_URL = (
    f"https://api.baserow.io/api/database/rows/table/{TABLE_ID}/"
)
BASEROW_FIELDS_URL = (
    f"https://api.baserow.io/api/database/fields/table/{TABLE_ID}/"
)
ODOO_RPC_URL = f"{ODOO_URL}/jsonrpc"

# Columns the Baserow table must have. Upper/lower case does not matter.
REQUIRED_COLUMNS = (
    "Company Name",
    "Email",
    "Phone",
    "Street",
    "City",
    "State",
    "Postal Code",
    "Country",
    "Status",
    "Odoo ID",
    "Sync Status",
    "Sync Error",
)
# Options the script relies on in the single select columns.
REQUIRED_OPTIONS = {
    "Status": ("Approved",),
    "Sync Status": ("Synced", "Failed"),
}

# Option name -> option ID, read from the table at the start of each run.
sync_status_option_ids = {}

# Names used in this script -> names as spelled in the Baserow table.
# Filled at the start of each run, e.g. {"Odoo ID": "Odoo Id"}.
column_names = {}
option_names = {}

baserow_headers = {
    "Authorization": f"Token {BASEROW_TOKEN}",
    "Content-Type": "application/json"
}


class OdooLookupError(Exception):
    """A technical failure occurred during an Odoo lookup."""
    pass


class OdooCreateUncertainError(Exception):
    """Odoo's create response could not confirm whether it succeeded."""
    pass


def post_odoo_search_with_retries(
    payload,
    operation_name,
    max_attempts=ODOO_LOOKUP_MAX_ATTEMPTS
):
    """
    Retry safe, read-only Odoo search requests after transient failures.
    Do not use this helper for customer creation.
    """
    for attempt in range(1, max_attempts + 1):
        try:
            response = requests.post(
                ODOO_RPC_URL,
                json=payload,
                timeout=REQUEST_TIMEOUT_SECONDS
            )

        except (
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError
        ) as e:
            if attempt == max_attempts:
                raise OdooLookupError(
                    f"{operation_name} failed after "
                    f"{max_attempts} attempts: "
                    f"{type(e).__name__}"
                ) from e

            delay = min(RETRY_BASE_DELAY_SECONDS * (2 ** (attempt - 1)), RETRY_MAX_DELAY_SECONDS)

            logger.warning(
                f"{operation_name}: {type(e).__name__}; "
                f"retrying in {delay}s "
                f"(attempt {attempt}/{max_attempts})."
            )

            time.sleep(delay)
            continue

        except requests.exceptions.RequestException as e:
            raise OdooLookupError(
                f"{operation_name} request failed: "
                f"{type(e).__name__}"
            ) from e

        if response.status_code == 429 or (
            500 <= response.status_code <= 599
        ):
            if attempt == max_attempts:
                return response

            retry_after = response.headers.get("Retry-After")

            try:
                delay = min(max(int(retry_after), 0), RETRY_MAX_DELAY_SECONDS)
            except (TypeError, ValueError):
                delay = min(RETRY_BASE_DELAY_SECONDS * (2 ** (attempt - 1)), RETRY_MAX_DELAY_SECONDS)

            logger.warning(
                f"{operation_name}: HTTP "
                f"{response.status_code}; retrying in "
                f"{delay}s (attempt {attempt}/{max_attempts})."
            )

            time.sleep(delay)
            continue

        return response


def extract_odoo_error_message(error_info):
    """
    Return a short, readable message from an Odoo JSON-RPC error,
    without the debug traceback.
    """
    error_message = "Unspecified Odoo JSON-RPC error"

    if isinstance(error_info, dict):
        message = error_info.get("message")

        error_data = error_info.get("data")
        data_message = (
            error_data.get("message")
            if isinstance(error_data, dict)
            else None
        )

        if isinstance(data_message, str) and data_message.strip():
            error_message = data_message.strip()
        elif isinstance(message, str) and message.strip():
            error_message = message.strip()

    elif isinstance(error_info, str) and error_info.strip():
        error_message = error_info.strip()

    # Limit the message length and avoid logging the full response.
    return error_message[:500]


def classify_odoo_lookup_response(response, lookup_name):
    """
    Return Odoo search IDs for a successful lookup.
    Raise OdooLookupError for technical or API failures.
    """
    try:
        response.raise_for_status()

    except requests.exceptions.HTTPError as e:
        status = response.status_code
        raise OdooLookupError(
            f"HTTP/API failure during {lookup_name}: "
            f"HTTP {status}"
        ) from e

    try:
        result = response.json()

    except ValueError as e:
        raise OdooLookupError(
            f"Invalid JSON response during {lookup_name}"
        ) from e

    if not isinstance(result, dict):
        raise OdooLookupError(
            f"Unexpected JSON-RPC response during {lookup_name}"
        )

    if "error" in result:
        error_message = extract_odoo_error_message(result.get("error"))

        raise OdooLookupError(
            f"Odoo JSON-RPC error during {lookup_name}: "
            f"{error_message}"
        )

    ids = result.get("result")

    if not isinstance(ids, list):
        raise OdooLookupError(
            f"Unexpected lookup result during {lookup_name}"
        )

    if any(type(item) is not int or item <= 0 for item in ids):
        raise OdooLookupError(
            f"Invalid record IDs during {lookup_name}"
        )

    return ids


def find_odoo_id(model, field, value):
    """Find a record by exact name, ignoring upper/lower case."""

    payload = {
        "jsonrpc": "2.0",
        "method": "call",
        "params": {
            "service": "object",
            "method": "execute_kw",
            "args": [
                DATABASE,
                uid,
                API_KEY,
                model,
                "search",
                [
                    [
                        [field, "=ilike", escape_ilike(str(value).strip())]
                    ]
                ],
                {
                    "limit": 1
                }
            ]
        },
        "id": 99
    }

    lookup_name = f"{model}.{field}={value}"

    try:
        response = post_odoo_search_with_retries(
            payload,
            lookup_name
        )

    except OdooLookupError:
        raise

    ids = classify_odoo_lookup_response(response, lookup_name)

    if ids:
        return ids[0]

    return None


def find_state_id(state_name, country_id):
    """Find a state of one country by exact name, ignoring case."""

    payload = {
        "jsonrpc": "2.0",
        "method": "call",
        "params": {
            "service": "object",
            "method": "execute_kw",
            "args": [
                DATABASE,
                uid,
                API_KEY,
                "res.country.state",
                "search",
                [
                    [
                        ["name", "=ilike",
                         escape_ilike(str(state_name).strip())],
                        ["country_id", "=", country_id]
                    ]
                ],
                {
                    "limit": 1
                }
            ]
        },
        "id": 100
    }

    lookup_name = (
        f"state='{state_name}', country_id={country_id}"
    )

    try:
        response = post_odoo_search_with_retries(
            payload,
            f"State lookup: {state_name}"
        )
    except OdooLookupError:
        raise

    ids = classify_odoo_lookup_response(response, lookup_name)

    if ids:
        return ids[0]

    return None


def escape_ilike(value):
    """Escape LIKE wildcards so =ilike is an exact, case-insensitive match."""
    return (
        value.replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )


def search_odoo_customer_ids(domain, operation_name, row_id):
    """Search res.partner with a domain using the safe retry helper."""
    payload = {
        "jsonrpc": "2.0",
        "method": "call",
        "params": {
            "service": "object",
            "method": "execute_kw",
            "args": [
                DATABASE,
                uid,
                API_KEY,
                "res.partner",
                "search",
                [domain]
            ]
        },
        "id": row_id
    }

    response = post_odoo_search_with_retries(payload, operation_name)
    return classify_odoo_lookup_response(response, operation_name)


EMAIL_NAME_MISMATCH_REASON = (
    "Manual review required: email matches an Odoo customer with a "
    "different company name. No customer was linked or created. "
    "Clear this message to retry."
)


def email_match_has_same_name(match_id, email_value, company_value, row_id):
    """Check that the partner matched by email also has this company name.

    A shared email address alone is not proof that two records are the
    same company, so a name mismatch is sent to manual review.
    """
    same_name_ids = search_odoo_customer_ids(
        [
            ["id", "=", match_id],
            ["email", "=ilike", escape_ilike(email_value)],
            ["name", "=ilike", escape_ilike(company_value)]
        ],
        f"Customer email/name check for row {row_id}",
        row_id
    )
    return same_name_ids == [match_id]


def find_uncertain_creation_match(email_value, company_value, row_id):
    """Find a safe match after a create request's outcome is uncertain.

    Returns (customer_id, None) for a confident match, or (None, reason)
    when manual review is required. It never creates or retries a customer.
    """
    if email_value:
        email_ids = search_odoo_customer_ids(
            [["email", "=ilike", escape_ilike(email_value)]],
            f"Post-timeout customer email recovery for row {row_id}",
            row_id
        )
        if len(email_ids) > 1:
            return None, (
                "Manual review required: multiple Odoo customers match "
                "the email after an uncertain creation request."
            )
        if len(email_ids) == 1:
            if not email_match_has_same_name(
                email_ids[0], email_value, company_value, row_id
            ):
                return None, EMAIL_NAME_MISMATCH_REASON
            return email_ids[0], None

    name_ids = search_odoo_customer_ids(
        [
            ["name", "=ilike", escape_ilike(company_value)],
            ["parent_id", "=", False]
        ],
        f"Post-timeout customer name recovery for row {row_id}",
        row_id
    )

    if len(name_ids) > 1:
        return None, (
            "Manual review required: multiple top-level Odoo partners "
            "match the company name after an uncertain creation request."
        )

    if len(name_ids) == 1:
        matched_id = name_ids[0]
        matched_emails = read_odoo_customer_emails(
            name_ids,
            f"Post-timeout customer email verification for row {row_id}",
            row_id
        )
        odoo_email = matched_emails[matched_id]

        if email_value and odoo_email:
            return None, (
                "Manual review required: a company-name match was found "
                "after an uncertain creation request, but both records "
                "have email addresses. Verify before linking."
            )

        return matched_id, None

    return None, (
        "Manual review required: Odoo customer creation outcome is "
        "uncertain and no matching customer was found. Do not retry "
        "creation until this row has been reviewed."
    )


def read_odoo_customer_emails(customer_ids, operation_name, row_id):
    """Read email fields for matched Odoo partners before name-only linking."""
    payload = {
        "jsonrpc": "2.0",
        "method": "call",
        "params": {
            "service": "object",
            "method": "execute_kw",
            "args": [
                DATABASE,
                uid,
                API_KEY,
                "res.partner",
                "read",
                [customer_ids],
                {"fields": ["id", "email"]}
            ]
        },
        "id": row_id
    }

    response = post_odoo_search_with_retries(payload, operation_name)

    try:
        response.raise_for_status()
    except requests.exceptions.HTTPError as e:
        raise OdooLookupError(
            f"HTTP/API failure during {operation_name}: "
            f"HTTP {response.status_code}"
        ) from e

    try:
        result = response.json()
    except ValueError as e:
        raise OdooLookupError(
            f"Invalid JSON response during {operation_name}"
        ) from e

    if not isinstance(result, dict):
        raise OdooLookupError(
            f"Unexpected JSON-RPC response during {operation_name}"
        )

    if "error" in result:
        raise OdooLookupError(
            f"Odoo JSON-RPC error during {operation_name}"
        )

    records = result.get("result")
    if not isinstance(records, list):
        raise OdooLookupError(
            f"Unexpected record data during {operation_name}"
        )

    emails_by_id = {}
    for record in records:
        if (
            not isinstance(record, dict)
            or type(record.get("id")) is not int
            or record["id"] not in customer_ids
        ):
            raise OdooLookupError(
                f"Invalid record data during {operation_name}"
            )

        email = record.get("email")
        if email is not False and email is not None and not isinstance(email, str):
            raise OdooLookupError(
                f"Invalid email data during {operation_name}"
            )

        emails_by_id[record["id"]] = (
            email.strip() if isinstance(email, str) else ""
        )

    if set(emails_by_id) != set(customer_ids):
        raise OdooLookupError(
            f"Could not read every matched record during {operation_name}"
        )

    return emails_by_id


def find_matching_names(wanted, names):
    """
    Find a name, ignoring upper/lower case and extra spaces.
    An identical name always wins. Several results mean it is ambiguous.
    """
    if wanted in names:
        return [wanted]

    def simplify(name):
        return " ".join(str(name).split()).casefold()

    return [name for name in names if simplify(name) == simplify(wanted)]


def use_script_names(row):
    """Return a Baserow row with the column and option names used here."""
    if not isinstance(row, dict):
        return row

    renamed = dict(row)
    for column, actual_column in column_names.items():
        value = row.get(actual_column)

        if isinstance(value, dict):
            for option, actual_option in option_names.get(column, {}).items():
                if value.get("value") == actual_option:
                    value = {**value, "value": option}
                    break

        renamed[column] = value

    return renamed


def find_table_problems(fields):
    """
    Compare the table's columns with what the script needs.
    Return a list of readable problems; empty means the table is usable.
    """
    fields_by_name = {field["name"]: field for field in fields}
    problems = []

    for column in REQUIRED_COLUMNS:
        matches = find_matching_names(column, list(fields_by_name))

        if not matches:
            problems.append(f"column '{column}' is missing")
            continue

        if len(matches) > 1:
            problems.append(
                f"several columns match '{column}': {', '.join(matches)}"
            )
            continue

        field = fields_by_name[matches[0]]

        if column not in REQUIRED_OPTIONS:
            continue

        if field.get("type") != "single_select":
            problems.append(f"column '{column}' must be a single select")
            continue

        available = {
            option["value"] for option in field.get("select_options") or []
        }
        for option in REQUIRED_OPTIONS[column]:
            matches = find_matching_names(option, available)

            if not matches:
                problems.append(
                    f"column '{column}' has no option '{option}'"
                )
            elif len(matches) > 1:
                problems.append(
                    f"column '{column}' has several options matching "
                    f"'{option}': {', '.join(sorted(matches))}"
                )

    return problems


def load_table_setup():
    """
    Check the Baserow table, then read its column names, option names
    and Sync Status option IDs.
    Return True if the run can continue.
    """
    try:
        response = requests.get(
            BASEROW_FIELDS_URL,
            headers=baserow_headers,
            timeout=REQUEST_TIMEOUT_SECONDS
        )
        response.raise_for_status()
        fields = response.json()
        problems = find_table_problems(fields)

    except requests.exceptions.RequestException as e:
        logger.exception(f"Baserow request failed for table columns: {e}")
        return False

    except (ValueError, KeyError, TypeError) as e:
        logger.exception(f"Invalid Baserow column response: {e}")
        return False

    if problems:
        message = (
            "The Baserow table is not set up correctly: "
            f"{'; '.join(problems)}. "
            "Check the spelling (upper/lower case does not matter); "
            "see Setup in README.md."
        )
        logger.error(message)
        print(message)
        return False

    fields_by_name = {field["name"]: field for field in fields}

    column_names.clear()
    for column in REQUIRED_COLUMNS:
        column_names[column] = find_matching_names(
            column, list(fields_by_name)
        )[0]

    option_names.clear()
    sync_status_option_ids.clear()
    for column, required_options in REQUIRED_OPTIONS.items():
        ids_by_option = {
            option["value"]: option["id"]
            for option in fields_by_name[column_names[column]]["select_options"]
        }
        option_names[column] = {
            option: find_matching_names(option, ids_by_option)[0]
            for option in required_options
        }

        if column == "Sync Status":
            sync_status_option_ids.update(
                (option, ids_by_option[actual_option])
                for option, actual_option in option_names[column].items()
            )

    return True


def update_baserow(row_id, data):

    update_url = (
        f"https://api.baserow.io/api/database/"
        f"rows/table/{TABLE_ID}/{row_id}/"
    )

    # Baserow needs the column names as they are spelled in the table.
    data = {column_names.get(name, name): value for name, value in data.items()}

    if DRY_RUN:
        logger.info(
            f"DRY RUN: would update Baserow row {row_id} "
            f"fields {sorted(data)}"
        )
        return SimpleNamespace(status_code="dry-run")

    try:
        response = requests.patch(
            update_url,
            headers=baserow_headers,
            params={"user_field_names": "true"},
            json=data,
            timeout=REQUEST_TIMEOUT_SECONDS
        )

        response.raise_for_status()

        return response

    except requests.exceptions.RequestException as e:
        if "run_stats" in globals():
            run_stats["baserow_update_failures"] += 1
        logger.exception(
            f"Baserow update failed for row {row_id}: {e}"
        )
        return None

# =========================

def notify_run_failed():
    """
    Show a Windows notification that the run did not complete.
    A notification problem must never change the result of the sync.
    """
    # Fixed text only: no error details, so nothing private is displayed.
    script = """
$null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent('ToastText02')
$text = $xml.GetElementsByTagName('text')
$null = $text.Item(0).AppendChild($xml.CreateTextNode('Customer sync failed'))
$null = $text.Item(1).AppendChild($xml.CreateTextNode('The sync did not complete. Check the sync log for the reason.'))
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show($toast)
"""
    try:
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive",
             "-Command", "$ErrorActionPreference = 'Stop'\n" + script],
            check=True,
            capture_output=True,
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning(f"Could not show the failure notification: {e}")


def main():
    global uid, run_stats

    logger.info("Customer sync script started")

    if not TABLE_ID:
        logger.error("BASEROW_TABLE_ID is not set in .env.")
        return EXIT_RUN_FAILED

    # =========================
    # ODOO AUTHENTICATION
    # =========================

    auth_payload = {
        "jsonrpc": "2.0",
        "method": "call",
        "params": {
            "service": "common",
            "method": "authenticate",
            "args": [
                DATABASE,
                USERNAME,
                API_KEY,
                {}
            ]
        },
        "id": 1
    }

    try:
        auth_response = requests.post(
            ODOO_RPC_URL,
            json=auth_payload,
            timeout=REQUEST_TIMEOUT_SECONDS
        )

        auth_response.raise_for_status()
        auth_result = auth_response.json()

        if isinstance(auth_result, dict) and auth_result.get("error"):
            logger.error(
                "Odoo authentication failed. Odoo said: "
                f"{extract_odoo_error_message(auth_result['error'])}"
            )
            return EXIT_RUN_FAILED

        uid = auth_result["result"]

    except requests.exceptions.RequestException as e:
        logger.exception(f"Odoo authentication request failed: {e}")
        return EXIT_RUN_FAILED

    except (ValueError, KeyError, TypeError) as e:
        logger.exception(f"Invalid Odoo authentication response: {e}")
        return EXIT_RUN_FAILED

    if not uid:
        logger.error(
            "Odoo authentication failed. Odoo rejected the login: check "
            "ODOO_USERNAME and ODOO_API_KEY in .env (API keys can expire)."
        )
        return EXIT_RUN_FAILED

    logger.info("Odoo authentication successful.")

    if not load_table_setup():
        return EXIT_RUN_FAILED

    # GET BASEROW RECORDS
    # =========================

    # Baserow returns rows in pages, so fetch every page before processing.

    baserow_rows = []
    page = 1

    while True:
        try:
            response = requests.get(
                BASEROW_URL,
                headers=baserow_headers,
                params={
                    "page": page,
                    "size": BASEROW_PAGE_SIZE,
                    "user_field_names": "true",
                },
                timeout=REQUEST_TIMEOUT_SECONDS
            )

            response.raise_for_status()

        except requests.exceptions.RequestException as e:
            logger.exception(
                f"Baserow request failed on page {page}: {e}"
            )
            return EXIT_RUN_FAILED

        try:
            data = response.json()

        except ValueError as e:
            logger.exception(
                f"Invalid Baserow response on page {page}: {e}"
            )
            return EXIT_RUN_FAILED

        if not isinstance(data, dict) or not isinstance(
            data.get("results"), list
        ):
            logger.error(
                f"Unexpected Baserow response on page {page}: "
                "'results' list is missing."
            )
            return EXIT_RUN_FAILED

        baserow_rows.extend(use_script_names(row) for row in data["results"])

        if not data.get("next"):
            break

        if page >= MAX_BASEROW_PAGES:
            logger.error(
                f"Stopped after {MAX_BASEROW_PAGES} Baserow pages; "
                "more rows remain unread."
            )
            return EXIT_RUN_FAILED

        page += 1

    logger.info(
        f"Found {len(baserow_rows)} records across {page} page(s)."
    )


    # =========================
    # PROCESS EACH RECORD
    # =========================


    # =========================
    # RUN SUMMARY COUNTERS
    # =========================

    run_stats = {
        "total_fetched": len(baserow_rows),
        "not_approved": 0,
        "already_synced": 0,
        "created": 0,
        "existing_linked": 0,
        "recovered": 0,
        "failed": 0,
        "manual_review": 0,
        "baserow_update_failures": 0,
    }

    for customer in baserow_rows:
        row_id = customer.get("id", "unknown") if isinstance(customer, dict) else "unknown"
        try:

            row_id = customer["id"]

            company_name = customer.get("Company Name")
            # Used in skip messages, where Company Name may still be blank.
            row_label = (
                company_name
                if company_name and str(company_name).strip()
                else f"row {row_id}"
            )

            email = customer.get("Email")
            phone = customer.get("Phone")
            street = customer.get("Street")
            city = customer.get("City")
            state = customer.get("State")
            postal_code = customer.get("Postal Code")
            country = customer.get("Country")

            status = customer.get("Status")
            odoo_id = customer.get("Odoo ID")
            sync_status = customer.get("Sync Status")
            sync_error = customer.get("Sync Error")


            # =========================
            # CHECK APPROVAL
            # =========================

            if not status or status.get("value") != "Approved":

                run_stats["not_approved"] += 1

                logger.info(
                    f"Skipping {row_label}: "
                    f"not approved."
                )

                continue


            # =========================
            # CHECK SYNC STATUS
            # =========================

            if sync_status and sync_status.get("value") == "Synced":

                run_stats["already_synced"] += 1

                logger.info(
                    f"Skipping {row_label}: "
                    f"already synced."
                )

                continue


            # =========================
            # CHECK MANUAL REVIEW
            # =========================

            # Rows flagged for manual review stay skipped until someone
            # clears the error message in Baserow.
            if sync_error and str(sync_error).startswith(
                "Manual review required"
            ):

                run_stats["manual_review"] += 1

                logger.info(
                    f"Skipping {row_label}: "
                    f"awaiting manual review."
                )

                continue


            # =========================
            # VALIDATE REQUIRED FIELDS
            # =========================

            # Checked after the skip rules, so rows that are not approved,
            # already synced or awaiting review are never written to.
            if not company_name or not str(company_name).strip():

                run_stats["failed"] += 1
                error_message = "Company Name is required."

                logger.warning(
                    f"Row {row_id} skipped: {error_message}"
                )

                update_response = update_baserow(
                    row_id,
                    {
                        "Sync Status": sync_status_option_ids["Failed"],
                        "Sync Error": error_message
                    }
                )

                if update_response is not None:
                    logger.info(
                        f"Baserow validation update: "
                        f"{update_response.status_code}"
                    )
                else:
                    logger.error(
                        f"Could not update Baserow for row {row_id}."
                    )

                continue


            logger.info(f"Processing: {company_name}")


            # =========================
            # SEARCH ODOO FOR DUPLICATES
            # =========================

            email_value = str(email).strip() if email is not None else ""
            company_value = str(company_name).strip()
            existing_ids = []

            try:
                # Email is the strongest available matching key when provided.
                # =ilike with escaped wildcards = exact, case-insensitive match.
                if email_value:
                    email_ids = search_odoo_customer_ids(
                        [["email", "=ilike", escape_ilike(email_value)]],
                        f"Customer email search for row {row_id}",
                        row_id
                    )

                    if len(email_ids) > 1:
                        run_stats["manual_review"] += 1
                        error_message = (
                            "Manual review required: multiple Odoo customers "
                            f"match email '{email_value}'. No customer was linked. "
                            "Clear this message to retry."
                        )
                        logger.warning(f"{company_name}: {error_message}")
                        update_response = update_baserow(
                            row_id,
                            {
                                "Sync Status": sync_status_option_ids["Failed"],
                                "Sync Error": error_message
                            }
                        )
                        if update_response is None:
                            logger.error(
                                f"Could not update Baserow for row {row_id} "
                                "after ambiguous email match."
                            )
                        continue

                    if len(email_ids) == 1:
                        if not email_match_has_same_name(
                            email_ids[0], email_value, company_value, row_id
                        ):
                            run_stats["manual_review"] += 1
                            error_message = EMAIL_NAME_MISMATCH_REASON
                            logger.warning(f"{company_name}: {error_message}")
                            update_response = update_baserow(
                                row_id,
                                {
                                    "Sync Status": sync_status_option_ids["Failed"],
                                    "Sync Error": error_message
                                }
                            )
                            if update_response is None:
                                logger.error(
                                    f"Could not update Baserow for row {row_id} "
                                    "after email/company-name mismatch."
                                )
                            continue

                        existing_ids = email_ids

                # If email is missing or unmatched, use an exact company-name
                # match for recovery. One match can be linked; multiple matches
                # require manual review. Only top-level partners are checked.
                if not existing_ids:
                    name_ids = search_odoo_customer_ids(
                        [
                            ["name", "=ilike", escape_ilike(company_value)],
                            ["parent_id", "=", False]
                        ],
                        f"Customer company-name search for row {row_id}",
                        row_id
                    )

                    if len(name_ids) > 1:
                        run_stats["manual_review"] += 1
                        error_message = (
                            "Manual review required: multiple Odoo customers "
                            f"match company name '{company_value}'. "
                            "No customer was linked or created. "
                            "Clear this message to retry."
                        )
                        logger.warning(f"{company_name}: {error_message}")
                        update_response = update_baserow(
                            row_id,
                            {
                                "Sync Status": sync_status_option_ids["Failed"],
                                "Sync Error": error_message
                            }
                        )
                        if update_response is None:
                            logger.error(
                                f"Could not update Baserow for row {row_id} "
                                "after ambiguous company-name match."
                            )
                        continue

                    if len(name_ids) == 1:
                        # A name match alone is not sufficient when both records
                        # have email addresses: they may represent different entities.
                        matched_id = name_ids[0]
                        matched_emails = read_odoo_customer_emails(
                            name_ids,
                            f"Customer email verification for row {row_id}",
                            row_id
                        )
                        odoo_email = matched_emails[matched_id]

                        if email_value and odoo_email:
                            run_stats["manual_review"] += 1
                            error_message = (
                                "Manual review required: company name matches an "
                                "Odoo customer, but both records have email "
                                "addresses. Verify the customer before linking. "
                                "Clear this message to retry."
                            )
                            logger.warning(f"{company_name}: {error_message}")
                            update_response = update_baserow(
                                row_id,
                                {
                                    "Sync Status": sync_status_option_ids["Failed"],
                                    "Sync Error": error_message
                                }
                            )
                            if update_response is None:
                                logger.error(
                                    f"Could not update Baserow for row {row_id} "
                                    "after email-conflict review flag."
                                )
                            continue

                        existing_ids = name_ids

            except OdooLookupError as e:
                run_stats["failed"] += 1
                error_message = f"Customer duplicate lookup failed: {e}"
                logger.error(f"{company_name}: {error_message}")
                update_response = update_baserow(
                    row_id,
                    {
                        "Sync Status": sync_status_option_ids["Failed"],
                        "Sync Error": error_message
                    }
                )
                if update_response is None:
                    logger.error(
                        f"Could not update Baserow for row {row_id} "
                        "after customer duplicate lookup failure."
                    )
                continue


            # =========================
            # EXISTING CUSTOMER
            # =========================

            if existing_ids:

                odoo_customer_id = existing_ids[0]
                run_stats["existing_linked"] += 1

                logger.info(
                    f"Customer already exists "
                    f"in Odoo: {odoo_customer_id}"
                )


            # =========================
            # CREATE NEW CUSTOMER
            # =========================

            else:

                country_id = None

                if country:
                    try:
                        country_id = find_odoo_id(
                            "res.country",
                            "name",
                            country
                        )

                    except OdooLookupError as e:
                        run_stats["failed"] += 1
                        error_message = f"Country lookup failed: {e}"

                        logger.error(
                            f"{company_name}: {error_message}"
                        )

                        update_response = update_baserow(
                            row_id,
                            {
                                "Sync Status": sync_status_option_ids["Failed"],
                                "Sync Error": error_message
                            }
                        )

                        if update_response is None:
                            logger.error(
                                f"Could not update Baserow for row {row_id} "
                                "after country lookup failure."
                            )

                        continue

                logger.info(f"Country ID: {country_id}")

                if country and not country_id:

                    run_stats["failed"] += 1
                    error_message = (
                        f"Country '{country}' was not found in Odoo."
                    )

                    logger.error(error_message)

                    update_response = update_baserow(
                        row_id,
                        {
                            "Sync Status": sync_status_option_ids["Failed"],
                            "Sync Error": error_message
                        }
                    )

                    if update_response is not None:
                        logger.info(
                            f"Baserow failure update: "
                            f"{update_response.status_code}"
                        )
                    else:
                        logger.error(
                            f"Could not update Baserow for row {row_id}."
                        )

                    continue

                state_id = None

                if state and country_id:
                    try:
                        state_id = find_state_id(
                            state,
                            country_id
                        )

                    except OdooLookupError as e:
                        run_stats["failed"] += 1
                        error_message = f"State lookup failed: {e}"

                        logger.error(
                            f"{company_name}: {error_message}"
                        )

                        update_response = update_baserow(
                            row_id,
                            {
                                "Sync Status": sync_status_option_ids["Failed"],
                                "Sync Error": error_message
                            }
                        )

                        if update_response is None:
                            logger.error(
                                f"Could not update Baserow for row {row_id} "
                                "after state lookup failure."
                            )

                        continue

                logger.info(f"State ID: {state_id}")

                if state and not state_id:

                    run_stats["failed"] += 1
                    error_message = (
                        f"State '{state}' was not found "
                        f"for country '{country}'."
                    )

                    logger.error(error_message)

                    update_response = update_baserow(
                        row_id,
                        {
                            "Sync Status": sync_status_option_ids["Failed"],
                            "Sync Error": error_message
                        }
                    )

                    if update_response is not None:
                        logger.info(
                            f"Baserow failure update: "
                            f"{update_response.status_code}"
                        )
                    else:
                        logger.error(
                            f"Could not update Baserow for row {row_id}."
                        )

                    continue

                customer_data = {
                    "name": company_name,
                    "is_company": True,
                    "email": email_value or False,
                    "phone": phone,
                    "street": street,
                    "city": city,
                    "zip": postal_code,
                }

                if country_id:
                    customer_data["country_id"] = country_id

                if state_id:
                    customer_data["state_id"] = state_id

                create_payload = {
                    "jsonrpc": "2.0",
                    "method": "call",
                    "params": {
                        "service": "object",
                        "method": "execute_kw",
                        "args": [
                            DATABASE,
                            uid,
                            API_KEY,
                            "res.partner",
                            "create",
                            [customer_data]
                        ]
                    },
                    "id": row_id
                }

                if DRY_RUN:
                    run_stats["created"] += 1
                    logger.info(
                        f"DRY RUN: would create {company_name} in Odoo "
                        f"with fields {sorted(customer_data)}"
                    )
                    continue

                recovered_after_uncertain_create = False

                try:
                    create_response = requests.post(
                        ODOO_RPC_URL,
                        json=create_payload,
                        timeout=REQUEST_TIMEOUT_SECONDS
                    )

                    create_response.raise_for_status()
                    create_result = create_response.json()

                    # Anything other than an Odoo error or a valid new record
                    # ID means the outcome is unknown; never assume failure.
                    if not isinstance(create_result, dict) or (
                        "error" not in create_result
                        and (
                            type(create_result.get("result")) is not int
                            or create_result["result"] <= 0
                        )
                    ):
                        raise OdooCreateUncertainError(
                            "Malformed Odoo create response"
                        )

                except (
                    requests.exceptions.RequestException,
                    ValueError,
                    OdooCreateUncertainError
                ) as e:
                    logger.error(
                        f"Odoo customer creation request outcome is uncertain "
                        f"for {company_name}: {type(e).__name__}. "
                        "Checking for a customer that may already have been created."
                    )

                    try:
                        recovered_id, review_reason = find_uncertain_creation_match(
                            email_value,
                            company_value,
                            row_id
                        )
                    except OdooLookupError as lookup_error:
                        recovered_id = None
                        review_reason = (
                            "Manual review required: Odoo creation outcome is "
                            "uncertain and recovery lookup failed. "
                            f"Lookup error: {lookup_error}"
                        )

                    if recovered_id is not None:
                        logger.warning(
                            f"Recovered possibly-created Odoo customer "
                            f"{recovered_id} for {company_name}; "
                            "updating Baserow instead of retrying creation."
                        )
                        create_result = {"result": recovered_id}
                        recovered_after_uncertain_create = True
                    else:
                        run_stats["manual_review"] += 1
                        logger.error(f"{company_name}: {review_reason}")
                        update_response = update_baserow(
                            row_id,
                            {
                                "Sync Status": sync_status_option_ids["Failed"],
                                "Sync Error": review_reason
                            }
                        )

                        if update_response is None:
                            logger.error(
                                f"Could not update Baserow for row {row_id} "
                                "after uncertain Odoo creation."
                            )

                        continue

                if "error" in create_result:
                    run_stats["failed"] += 1
                    error_message = (
                        "Odoo customer creation failed: "
                        + extract_odoo_error_message(create_result["error"])
                    )

                    logger.error(f"Failed to create {company_name}")
                    logger.error(error_message)

                    update_response = update_baserow(
                        row_id,
                        {
                            "Sync Status": sync_status_option_ids["Failed"],
                            "Sync Error": error_message
                        }
                    )

                    if update_response is not None:
                        logger.info(
                            f"Baserow failure update: "
                            f"{update_response.status_code}"
                        )
                    else:
                        logger.error(
                            f"Could not update Baserow for row {row_id} "
                            f"after Odoo creation failure."
                        )

                    continue

                odoo_customer_id = create_result["result"]

                if recovered_after_uncertain_create:
                    run_stats["recovered"] += 1

                    logger.info(
                        f"Recovered Odoo customer for {company_name}: "
                        f"{odoo_customer_id}"
                    )
                else:
                    run_stats["created"] += 1

                    logger.info(
                        f"Created {company_name} "
                        f"in Odoo: {odoo_customer_id}"
                    )


            # =========================
            # UPDATE BASEROW
            # =========================

            update_data = {
                "Odoo ID": odoo_customer_id,
                "Sync Status": sync_status_option_ids["Synced"],
                "Sync Error": ""
            }

            update_response = update_baserow(
                row_id,
                update_data
            )

            if update_response is not None:
                logger.info(
                    f"Baserow updated successfully for {company_name}."
                )
            else:
                logger.error(
                    f"Could not update Baserow for row {row_id} "
                    f"after Odoo synchronization."
                )
        except Exception as e:
            run_stats["failed"] += 1

            logger.exception(
                f"Unexpected error while processing Baserow row {row_id}: "
                f"{type(e).__name__}: {e}"
            )
            if isinstance(row_id, int):
                error_message = (
                    "Unexpected processing error: "
                    f"{type(e).__name__}: {e}"
                )[:500]
                update_response = update_baserow(
                    row_id,
                    {
                        "Sync Status": sync_status_option_ids["Failed"],
                        "Sync Error": error_message
                    }
                )
                if update_response is None:
                    logger.error(
                        f"Could not save unexpected-error status "
                        f"to Baserow for row {row_id}."
                    )

    # =========================
    # RUN SUMMARY
    # =========================

    summary_lines = [
        ("Total records fetched", run_stats["total_fetched"]),
        ("Not approved", run_stats["not_approved"]),
        ("Already synced", run_stats["already_synced"]),
        # A dry run changes nothing, so report what it would have done.
        (
            "New customers that would be created" if DRY_RUN
            else "New customers created",
            run_stats["created"]
        ),
        (
            "Existing customers that would be linked" if DRY_RUN
            else "Existing customers linked",
            run_stats["existing_linked"]
        ),
        ("Recovered after uncertain create", run_stats["recovered"]),
        ("Failed records", run_stats["failed"]),
        ("Manual review required", run_stats["manual_review"]),
        ("Baserow update failures", run_stats["baserow_update_failures"]),
    ]

    summary_title = (
        "DRY RUN summary (no changes were made)" if DRY_RUN
        else "Customer sync run summary"
    )
    logger.info(f"{summary_title}:")
    print(f"\n{summary_title}:")
    for label, count in summary_lines:
        logger.info("%s: %s", label, count)
        print(f"{label}: {count}")

    if (
        run_stats["failed"]
        or run_stats["manual_review"]
        or run_stats["baserow_update_failures"]
    ):
        return EXIT_ROWS_NEED_ATTENTION

    return EXIT_OK

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Sync approved Baserow customers to Odoo."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Read Baserow and Odoo and report what would change, "
             "without creating or updating any records.",
    )
    parser.add_argument(
        "--notify",
        action="store_true",
        help="Show a Windows notification if the run does not complete "
             "(exit code 1).",
    )
    args = parser.parse_args()
    DRY_RUN = args.dry_run

    lock_path = Path(__file__).resolve().with_suffix(".lock")
    lock_file, lock_error = acquire_single_instance_lock(lock_path)

    if lock_file is None:
        print(f"Customer sync could not start. {lock_error}")
        logger.error(f"Customer sync could not start. {lock_error}")
        if args.notify:
            notify_run_failed()
        raise SystemExit(EXIT_RUN_FAILED)

    if DRY_RUN:
        logger.info("DRY RUN mode: no Odoo or Baserow records will be changed.")

    try:
        exit_code = main()
    except Exception:
        logger.exception("Customer sync stopped unexpectedly.")
        exit_code = EXIT_RUN_FAILED
    finally:
        lock_file.seek(0)
        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        lock_file.close()

    logger.info(f"Customer sync finished with exit code {exit_code}.")
    if args.notify and exit_code == EXIT_RUN_FAILED:
        notify_run_failed()
    raise SystemExit(exit_code)
