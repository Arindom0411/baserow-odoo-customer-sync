import ast
import logging
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests


# Test configuration. No real credentials are loaded.
ODOO_LOOKUP_MAX_ATTEMPTS = 4
REQUEST_TIMEOUT_SECONDS = 30
RETRY_BASE_DELAY_SECONDS = 1
RETRY_MAX_DELAY_SECONDS = 30

logger = logging.getLogger("sync_test")


def load_production_helpers():
    """Load selected real functions without executing the sync script."""
    source_path = Path(__file__).with_name("sync_customers.py")
    source = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(source_path))

    wanted_functions = {
        "post_odoo_search_with_retries",
        "extract_odoo_error_message",
        "classify_odoo_lookup_response",
        "escape_ilike",
        "find_uncertain_creation_match",
        "update_baserow",
        "email_match_has_same_name",
    }

    selected_nodes = []

    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "OdooLookupError":
            selected_nodes.append(node)
        elif isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name)
            and target.id == "EMAIL_NAME_MISMATCH_REASON"
            for target in node.targets
        ):
            selected_nodes.append(node)
        elif (
            isinstance(node, ast.FunctionDef)
            and node.name in wanted_functions
        ):
            selected_nodes.append(node)

    found_functions = {
        node.name
        for node in selected_nodes
        if isinstance(node, ast.FunctionDef)
    }

    if found_functions != wanted_functions:
        raise RuntimeError(
            "Could not find all expected production functions: "
            f"{sorted(wanted_functions - found_functions)}"
        )

    namespace = {
        "requests": requests,
        "time": time,
        "logger": logger,
        "ODOO_LOOKUP_MAX_ATTEMPTS": ODOO_LOOKUP_MAX_ATTEMPTS,
        "REQUEST_TIMEOUT_SECONDS": REQUEST_TIMEOUT_SECONDS,
        "RETRY_BASE_DELAY_SECONDS": RETRY_BASE_DELAY_SECONDS,
        "RETRY_MAX_DELAY_SECONDS": RETRY_MAX_DELAY_SECONDS,
        "ODOO_RPC_URL": "https://example.invalid/jsonrpc",
        "TABLE_ID": "12345",
        "baserow_headers": {"Authorization": "Token fake-test-token"},
        "run_stats": {
            "baserow_update_failures": 0,
        },
        "DRY_RUN": False,
        "column_names": {},
        "SimpleNamespace": SimpleNamespace,
    }

    isolated_module = ast.Module(
        body=selected_nodes,
        type_ignores=[],
    )
    ast.fix_missing_locations(isolated_module)
    exec(compile(isolated_module, str(source_path), "exec"), namespace)

    return namespace


HELPERS = load_production_helpers()
OdooLookupError = HELPERS["OdooLookupError"]
classify_odoo_lookup_response = HELPERS[
    "classify_odoo_lookup_response"
]
post_odoo_search_with_retries = HELPERS[
    "post_odoo_search_with_retries"
]
escape_ilike = HELPERS["escape_ilike"]
update_baserow = HELPERS["update_baserow"]
email_match_has_same_name = HELPERS["email_match_has_same_name"]
find_uncertain_creation_match = HELPERS[
    "find_uncertain_creation_match"
]


def fake_response(status_code=200, body=None):
    response = Mock()
    response.status_code = status_code
    response.headers = {}
    response.json.return_value = (
        {"result": []} if body is None else body
    )

    if status_code >= 400:
        response.raise_for_status.side_effect = (
            requests.exceptions.HTTPError(
                f"HTTP {status_code}"
            )
        )

    return response


class TestProductionHelpers(unittest.TestCase):

    def test_lookup_success(self):
        response = fake_response(
            body={"jsonrpc": "2.0", "result": [12, 34]}
        )

        self.assertEqual(
            classify_odoo_lookup_response(response, "test lookup"),
            [12, 34],
        )

    def test_invalid_record_ids_are_rejected(self):
        response = fake_response(
            body={"jsonrpc": "2.0", "result": [0, "bad"]}
        )

        with self.assertRaises(OdooLookupError):
            classify_odoo_lookup_response(response, "test lookup")

    def test_odoo_json_rpc_error_is_rejected(self):
        response = fake_response(
            body={
                "error": {
                    "message": "Server error",
                    "data": {"message": "Access denied"},
                }
            }
        )

        with self.assertRaisesRegex(
            OdooLookupError, "Access denied"
        ):
            classify_odoo_lookup_response(response, "test lookup")

    def test_escape_special_characters(self):
        self.assertEqual(
            escape_ilike("100%_Company"),
            r"100\%\_Company",
        )

    @patch("time.sleep")
    @patch("requests.post")
    def test_timeout_retries_then_succeeds(
        self, mock_post, mock_sleep
    ):
        response = fake_response(
            body={"jsonrpc": "2.0", "result": [42]}
        )
        mock_post.side_effect = [
            requests.exceptions.Timeout(),
            response,
        ]

        result = post_odoo_search_with_retries(
            {"test": True}, "unit test"
        )

        self.assertEqual(result.status_code, 200)
        self.assertEqual(mock_post.call_count, 2)
        mock_sleep.assert_called_once_with(1)

    def test_multiple_email_matches_require_manual_review(self):
        search = Mock(return_value=[101, 102])

        with patch.dict(
            HELPERS, {"search_odoo_customer_ids": search}
        ):
            customer_id, reason = find_uncertain_creation_match(
                "same@example.com", "Acme Ltd", 7
            )

        self.assertIsNone(customer_id)
        self.assertIn("Manual review required", reason)
        self.assertEqual(search.call_count, 1)

    def test_name_match_with_both_emails_requires_manual_review(self):
        search = Mock(side_effect=[[], [202]])
        read_emails = Mock(
            return_value={202: "different@example.com"}
        )

        with patch.dict(
            HELPERS,
            {
                "search_odoo_customer_ids": search,
                "read_odoo_customer_emails": read_emails,
            },
        ):
            customer_id, reason = find_uncertain_creation_match(
                "source@example.com", "Acme Ltd", 8
            )

        self.assertIsNone(customer_id)
        self.assertIn("both records have email addresses", reason)
        read_emails.assert_called_once()

    def test_unique_email_match_returns_existing_customer(self):
        search = Mock(return_value=[303])

        with patch.dict(
            HELPERS, {"search_odoo_customer_ids": search}
        ):
            customer_id, reason = find_uncertain_creation_match(
                "acme@example.com", "Acme Ltd", 9
            )

        self.assertEqual(customer_id, 303)
        self.assertIsNone(reason)
        # Email search, then the email + company-name confirmation search.
        self.assertEqual(search.call_count, 2)

    def test_email_match_with_different_company_name_requires_review(self):
        # Email matches partner 303, but the email + name search finds nothing.
        search = Mock(side_effect=[[303], []])

        with patch.dict(
            HELPERS, {"search_odoo_customer_ids": search}
        ):
            customer_id, reason = find_uncertain_creation_match(
                "shared@example.com", "Other Company Ltd", 12
            )

        self.assertIsNone(customer_id)
        self.assertIn("different company name", reason)
        self.assertEqual(search.call_count, 2)

    def test_email_name_check_searches_id_email_and_name(self):
        search = Mock(return_value=[303])

        with patch.dict(
            HELPERS, {"search_odoo_customer_ids": search}
        ):
            self.assertTrue(
                email_match_has_same_name(
                    303, "acme@example.com", "Acme_Ltd", 9
                )
            )

        domain = search.call_args.args[0]
        self.assertIn(["id", "=", 303], domain)
        self.assertIn(["email", "=ilike", "acme@example.com"], domain)
        self.assertIn(["name", "=ilike", r"Acme\_Ltd"], domain)

    def test_name_match_is_allowed_when_source_email_is_blank(self):
        # Blank email skips the email search, so only the name search runs.
        search = Mock(return_value=[404])
        read_emails = Mock(
            return_value={404: "existing@example.com"}
        )

        with patch.dict(
            HELPERS,
            {
                "search_odoo_customer_ids": search,
                "read_odoo_customer_emails": read_emails,
            },
        ):
            customer_id, reason = find_uncertain_creation_match(
                "", "Acme Ltd", 10
            )

        self.assertEqual(customer_id, 404)
        self.assertIsNone(reason)
        self.assertEqual(search.call_count, 1)

    def test_no_match_after_uncertain_creation_requires_review(self):
        search = Mock(return_value=[])

        with patch.dict(
            HELPERS, {"search_odoo_customer_ids": search}
        ):
            customer_id, reason = find_uncertain_creation_match(
                "new@example.com", "New Company", 11
            )

        self.assertIsNone(customer_id)
        self.assertIn("Do not retry creation", reason)
        self.assertEqual(search.call_count, 2)

    @patch("requests.patch")
    def test_baserow_update_success(self, mock_patch):
        response = Mock()
        response.raise_for_status.return_value = None
        mock_patch.return_value = response

        result = update_baserow(123, {"Sync Status": "Synced"})

        self.assertIs(result, response)
        mock_patch.assert_called_once()
        self.assertEqual(
            mock_patch.call_args.kwargs["params"],
            {"user_field_names": "true"},
        )
        self.assertEqual(
            HELPERS["run_stats"]["baserow_update_failures"], 0
        )

    @patch("requests.patch")
    def test_baserow_update_http_failure(self, mock_patch):
        response = Mock()
        response.raise_for_status.side_effect = (
            requests.exceptions.HTTPError("HTTP 500")
        )
        mock_patch.return_value = response

        with patch.dict(
            HELPERS,
            {"run_stats": {"baserow_update_failures": 0}},
        ):
            result = update_baserow(123, {"Sync Status": "Failed"})

            self.assertIsNone(result)
            self.assertEqual(
                HELPERS["run_stats"]["baserow_update_failures"], 1
            )

    @patch("requests.patch")
    def test_baserow_update_timeout(self, mock_patch):
        mock_patch.side_effect = requests.exceptions.Timeout(
            "Simulated timeout"
        )

        with patch.dict(
            HELPERS,
            {"run_stats": {"baserow_update_failures": 0}},
        ):
            result = update_baserow(123, {"Sync Status": "Failed"})

            self.assertIsNone(result)
            self.assertEqual(
                HELPERS["run_stats"]["baserow_update_failures"], 1
            )

    @patch("requests.patch")
    def test_baserow_update_dry_run_makes_no_request(self, mock_patch):
        with patch.dict(HELPERS, {"DRY_RUN": True}):
            result = update_baserow(123, {"Sync Status": "Synced"})

        mock_patch.assert_not_called()
        self.assertEqual(result.status_code, "dry-run")


def load_sync_module():
    """Import the real script with logs sent to a temporary folder."""
    import importlib.util
    import os
    import tempfile

    source_path = Path(__file__).with_name("sync_customers.py")
    log_dir = tempfile.mkdtemp(prefix="sync_test_logs_")

    with patch.dict(os.environ, {"LOG_DIR": log_dir, "BASEROW_TABLE_ID": "12345"}):
        spec = importlib.util.spec_from_file_location(
            "sync_under_test", source_path
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

    return module


def table_fields():
    """Columns of a correctly set up table, with made-up IDs."""
    options = {
        "Status": ["Approved", "Pending"],
        "Sync Status": ["Not Synced", "Synced", "Failed"],
    }
    names = [
        "Company Name", "Email", "Phone", "Street", "City", "State",
        "Postal Code", "Country", "Status", "Odoo ID", "Sync Status",
        "Sync Error",
    ]
    return [
        {
            "id": number,
            "name": name,
            "type": "single_select" if name in options else "text",
            "select_options": [
                {"id": number * 100 + position, "value": value}
                for position, value in enumerate(options.get(name, []))
            ],
        }
        for number, name in enumerate(names, start=1)
    ]


def baserow_row(row_id, company, status, sync_status=None):
    return {
        "id": row_id,
        "Company Name": company,
        "Status": {"value": status} if status else None,
        "Sync Status": (
            {"value": sync_status} if sync_status else None
        ),
        "Sync Error": "",
    }


@unittest.skipUnless(
    sys.platform == "win32",
    "imports the full script, which needs Windows (msvcrt lock)"
)
class TestRowOrder(unittest.TestCase):
    """Run main() offline to check which rows get written to Baserow."""

    @classmethod
    def setUpClass(cls):
        # Import once: each import opens another log file handle.
        cls.sync = load_sync_module()

    def run_main(self, rows):
        sync = self.sync
        auth = fake_response(body={"jsonrpc": "2.0", "result": 2})
        fields = fake_response(body=table_fields())
        page = fake_response(body={"results": rows, "next": None})

        with patch.object(sync.requests, "post", return_value=auth), \
                patch.object(
                    sync.requests, "get", side_effect=[fields, page]
                ), \
                patch.object(sync.requests, "patch") as mock_patch, \
                patch("builtins.print"):
            exit_code = sync.main()

        patched_rows = [
            call.args[0].rstrip("/").rsplit("/", 1)[-1]
            for call in mock_patch.call_args_list
        ]
        self.patched_data = [
            call.kwargs["json"] for call in mock_patch.call_args_list
        ]
        return exit_code, patched_rows, sync.run_stats

    def test_blank_name_rows_that_are_skipped_are_not_written(self):
        exit_code, patched_rows, stats = self.run_main([
            baserow_row(1, "", "Pending"),
            baserow_row(2, None, "Rejected"),
            baserow_row(3, "", "Approved", sync_status="Synced"),
        ])

        self.assertEqual(patched_rows, [])
        self.assertEqual(stats["not_approved"], 2)
        self.assertEqual(stats["already_synced"], 1)
        self.assertEqual(stats["failed"], 0)
        self.assertEqual(exit_code, 0)

    def test_approved_blank_name_row_is_marked_failed(self):
        exit_code, patched_rows, stats = self.run_main([
            baserow_row(4, "  ", "Approved"),
        ])

        self.assertEqual(patched_rows, ["4"])
        # 1102 is the made-up ID of "Failed" in table_fields().
        self.assertEqual(self.patched_data, [{
            "Sync Status": 1102,
            "Sync Error": "Company Name is required.",
        }])
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(exit_code, 2)


@unittest.skipUnless(
    sys.platform == "win32",
    "imports the full script, which needs Windows (msvcrt lock)"
)
class TestFailureReporting(unittest.TestCase):
    """A failed login must stop the run and say why."""

    @classmethod
    def setUpClass(cls):
        cls.sync = load_sync_module()

    def run_login(self, body):
        sync = self.sync
        with patch.object(
            sync.requests, "post", return_value=fake_response(body=body)
        ), patch.object(sync.requests, "get") as mock_get, \
                self.assertLogs(sync.logger, "ERROR") as logs:
            exit_code = sync.main()

        mock_get.assert_not_called()
        self.assertEqual(exit_code, 1)
        return "\n".join(logs.output)

    def test_rejected_login_points_to_credentials(self):
        output = self.run_login({"jsonrpc": "2.0", "result": False})
        self.assertIn("ODOO_API_KEY", output)

    def test_odoo_error_reason_is_logged(self):
        output = self.run_login({
            "jsonrpc": "2.0",
            "error": {"data": {"message": "database does not exist"}},
        })
        self.assertIn("database does not exist", output)

    def test_notification_problem_is_not_fatal(self):
        sync = self.sync
        with patch.object(
            sync.subprocess, "run", side_effect=OSError("no powershell")
        ), self.assertLogs(sync.logger, "WARNING"):
            sync.notify_run_failed()


@unittest.skipUnless(
    sys.platform == "win32",
    "imports the full script, which needs Windows (msvcrt lock)"
)
class TestCountryAndStateLookup(unittest.TestCase):
    """Names are matched exactly, except for upper/lower case."""

    @classmethod
    def setUpClass(cls):
        cls.sync = load_sync_module()
        cls.sync.uid = 2

    def domain_of(self, lookup, *args):
        response = fake_response(body={"jsonrpc": "2.0", "result": [7]})
        with patch.object(
            self.sync.requests, "post", return_value=response
        ) as mock_post:
            self.assertEqual(lookup(*args), 7)
        return mock_post.call_args.kwargs["json"]["params"]["args"][5][0]

    def test_country_ignores_case_but_not_wildcards(self):
        domain = self.domain_of(
            self.sync.find_odoo_id, "res.country", "name", " ind%a "
        )
        self.assertEqual(domain, [["name", "=ilike", "ind\\%a"]])

    def test_state_ignores_case_within_its_country(self):
        domain = self.domain_of(self.sync.find_state_id, "West bengal", 104)
        self.assertEqual(domain, [
            ["name", "=ilike", "West bengal"],
            ["country_id", "=", 104],
        ])


@unittest.skipUnless(
    sys.platform == "win32",
    "imports the full script, which needs Windows (msvcrt lock)"
)
class TestTableSetup(unittest.TestCase):
    """A table that does not fit must stop the run with a clear message."""

    @classmethod
    def setUpClass(cls):
        cls.sync = load_sync_module()

    def test_correct_table_has_no_problems(self):
        self.assertEqual(self.sync.find_table_problems(table_fields()), [])

    def test_missing_option_and_wrong_type_are_reported(self):
        fields = table_fields()
        for field in fields:
            if field["name"] == "Status":
                field["type"] = "text"
            if field["name"] == "Sync Status":
                field["select_options"].pop()

        self.assertEqual(self.sync.find_table_problems(fields), [
            "column 'Status' must be a single select",
            "column 'Sync Status' has no option 'Failed'",
        ])

    def test_two_columns_differing_only_by_case_are_reported(self):
        fields = table_fields()
        for field in fields:
            if field["name"] == "Email":
                field["name"] = "EMAIL"
        fields.append({"id": 99, "name": "email", "type": "text"})

        self.assertEqual(
            self.sync.find_table_problems(fields),
            ["several columns match 'Email': EMAIL, email"],
        )

    def test_identical_name_wins_over_different_case(self):
        fields = table_fields()
        fields.append({"id": 99, "name": "email", "type": "text"})
        self.assertEqual(self.sync.find_table_problems(fields), [])

    def test_different_case_is_read_and_written_with_table_names(self):
        sync = self.sync
        fields = table_fields()
        for field in fields:
            field["name"] = field["name"].lower()
            for option in field["select_options"]:
                option["value"] = option["value"].upper()

        rows = [
            {"id": 1, "company name": "Done", "status": {"value": "APPROVED"},
             "sync status": {"value": "SYNCED"}, "sync error": ""},
            {"id": 2, "company name": "New", "status": {"value": "APPROVED"},
             "sync status": None, "sync error": ""},
        ]
        posts = [
            fake_response(body={"result": 2}),   # login
            fake_response(body={"result": []}),  # name search: no match
            fake_response(body={"result": 55}),  # create
        ]
        gets = [
            fake_response(body=fields),
            fake_response(body={"results": rows, "next": None}),
        ]

        with patch.object(sync.requests, "post", side_effect=posts), \
                patch.object(sync.requests, "get", side_effect=gets), \
                patch.object(sync.requests, "patch") as mock_patch, \
                patch("builtins.print"):
            exit_code = sync.main()

        self.assertEqual(exit_code, 0)
        self.assertEqual(sync.run_stats["already_synced"], 1)
        self.assertEqual(sync.run_stats["created"], 1)
        # 1101 is the made-up ID of "Synced" in table_fields().
        mock_patch.assert_called_once()
        self.assertEqual(mock_patch.call_args.kwargs["json"], {
            "odoo id": 55, "sync status": 1101, "sync error": "",
        })

    def test_missing_column_stops_run_before_reading_rows(self):
        sync = self.sync
        fields = [f for f in table_fields() if f["name"] != "Status"]
        auth = fake_response(body={"jsonrpc": "2.0", "result": 2})

        with patch.object(sync.requests, "post", return_value=auth), \
                patch.object(
                    sync.requests, "get",
                    return_value=fake_response(body=fields)
                ) as mock_get, \
                patch.object(sync.requests, "patch") as mock_patch, \
                patch("builtins.print"), \
                self.assertLogs(sync.logger, "ERROR") as logs:
            exit_code = sync.main()

        self.assertEqual(exit_code, 1)
        mock_get.assert_called_once()
        mock_patch.assert_not_called()
        self.assertIn("column 'Status' is missing", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main(verbosity=2)
