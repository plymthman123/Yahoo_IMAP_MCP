import asyncio
import unittest
from unittest.mock import patch

from yahoo_imap_mcp import imap_client, server


class FakeConnection:
    def __init__(self, uids):
        self.uids = uids
        self.criteria = None

    def select(self, folder, readonly=True):
        return "OK", [b"1"]

    def uid(self, command, *args):
        if command == "SEARCH":
            self.criteria = args[1]
            return "OK", [b" ".join(self.uids)]
        raise AssertionError(f"unexpected command: {command}")


class BatchPaginationTests(unittest.TestCase):
    def run_fetch(self, *, since="01-Jan-2026", include_read=True, before_uid=None, limit=2):
        connection = FakeConnection([b"10", b"20", b"30", b"40"])
        envelopes = [
            {"uid": uid.decode(), "subject": uid.decode()}
            for uid in reversed(connection.uids)
            if before_uid is None or int(uid) < int(before_uid)
        ][:limit]
        with patch.object(imap_client, "imap_connection") as connection_factory:
            connection_factory.return_value.__enter__.return_value = connection
            with patch.object(imap_client, "_fetch_envelopes", return_value=envelopes):
                result = imap_client.fetch_envelopes_since(
                    "INBOX", since, limit, include_read, before_uid
                )
        return connection, result

    def test_unread_search_uses_unseen(self):
        connection, result = self.run_fetch(include_read=False)
        self.assertEqual(connection.criteria, "UNSEEN SINCE 01-Jan-2026")
        self.assertEqual([email["uid"] for email in result["emails"]], ["40", "30"])
        self.assertTrue(result["has_more"])
        self.assertEqual(result["next_cursor"], "30")

    def test_cursor_returns_older_messages(self):
        connection, result = self.run_fetch(before_uid="30")
        self.assertEqual(connection.criteria, "SINCE 01-Jan-2026")
        self.assertEqual([email["uid"] for email in result["emails"]], ["20", "10"])
        self.assertFalse(result["has_more"])
        self.assertEqual(result["next_cursor"], "10")

    def test_unqualified_unread_search_covers_all_history(self):
        connection, result = self.run_fetch(since=None, include_read=False)
        self.assertEqual(connection.criteria, "UNSEEN")
        self.assertEqual([email["uid"] for email in result["emails"]], ["40", "30"])
        self.assertTrue(result["has_more"])

    def test_cursor_can_continue_to_older_than_seven_days(self):
        _, first = self.run_fetch(since=None, include_read=False, limit=2)
        _, second = self.run_fetch(
            since=None,
            include_read=False,
            before_uid=first["next_cursor"],
            limit=2,
        )
        self.assertEqual(first["next_cursor"], "30")
        self.assertEqual([email["uid"] for email in second["emails"]], ["20", "10"])

    def test_invalid_cursor_is_rejected(self):
        with self.assertRaises(ValueError):
            self.run_fetch(before_uid="not-a-uid")

    def test_empty_date_limited_unread_result_does_not_create_cycle(self):
        server._unread_review_cycle = None
        with patch.object(server, "_run", return_value={
            "emails": [], "has_more": False, "next_cursor": None, "total": 0,
        }), patch("yahoo_imap_mcp.user_prefs.load_prefs", return_value={}):
            result = asyncio.run(server.analyze_emails(
                days_back=0, include_read=False, limit=50,
            ))
        self.assertIsNone(result["cycle_id"])
        self.assertIsNone(result["pagination"]["next_cursor"])
        self.assertIsNone(server._unread_review_cycle)

    def test_all_history_unread_after_empty_date_result_starts_cycle(self):
        server._unread_review_cycle = None
        email = {
            "uid": "40", "from": "sender@example.com", "subject": "Older",
            "date": "01-Jan-2026", "size_bytes": 1, "is_read": False,
        }
        with patch.object(server, "_run", return_value={
            "emails": [email], "has_more": False, "next_cursor": "40", "total": 1,
        }), patch("yahoo_imap_mcp.user_prefs.load_prefs", return_value={}):
            result = asyncio.run(server.analyze_emails(
                days_back=None, include_read=False, limit=50,
            ))
        self.assertIsNotNone(result["cycle_id"])
        self.assertEqual(result["cycle_id"], server._unread_review_cycle["cycle_id"])

    def test_server_rejects_invalid_paging_cursor_with_recovery(self):
        with self.assertRaisesRegex(ValueError, "Start a new unread review"):
            asyncio.run(server.analyze_emails(
                days_back=None, include_read=False, before_uid="None",
            ))

    def test_bulk_uid_deduplication_preserves_order(self):
        self.assertEqual(
            server._unique_uids(["40", "20", "40", "10", "20"]),
            ["40", "20", "10"],
        )

    def test_latest_batch_requires_exact_unique_count(self):
        with self.assertRaisesRegex(ValueError, "count mismatch"):
            asyncio.run(server.bulk_delete_by_category(
                ["40", "30", "20"],
                scope="latest_batch",
                expected_count=4,
            ))

    def test_latest_batch_requires_expected_count(self):
        with self.assertRaisesRegex(ValueError, "expected_count is required"):
            asyncio.run(server.bulk_delete_by_category(
                ["40"],
                scope="latest_batch",
            ))

    def test_latest_batch_deduplicates_before_count_validation(self):
        with self.assertRaisesRegex(ValueError, "received 2 unique UIDs"):
            asyncio.run(server.bulk_delete_by_category(
                ["40", "30", "40"],
                scope="latest_batch",
                expected_count=3,
            ))

    def test_selected_scope_keeps_category_behavior(self):
        with patch.object(server, "_run", return_value=2):
            result = asyncio.run(server.bulk_delete_by_category(
                ["40", "30"],
                scope="selected",
                dry_run=False,
            ))
        self.assertEqual(result["scope"], "selected")
        self.assertEqual(result["emails_deleted"], 2)

    def test_review_cycle_resolves_all_stored_uids_and_cleans_up(self):
        cycle = server._start_unread_cycle("INBOX", None)
        cycle["uids"] = {"40": {"category": "spam"}, "30": {"category": "keep"}}
        with patch.object(server, "_run", return_value=2):
            result = asyncio.run(server.bulk_delete_by_category(
                scope="review_cycle",
                cycle_id=cycle["cycle_id"],
                dry_run=False,
            ))
        self.assertEqual(result["uids_affected"], ["40", "30"])
        self.assertEqual(cycle["uids"], {})

    def test_review_cycle_rejects_missing_or_expired_cycle(self):
        with self.assertRaisesRegex(ValueError, "cycle_id is required"):
            asyncio.run(server.bulk_delete_by_category(scope="review_cycle"))
        with self.assertRaisesRegex(ValueError, "missing or expired"):
            asyncio.run(server.bulk_delete_by_category(
                scope="review_cycle", cycle_id="missing"
            ))


if __name__ == "__main__":
    unittest.main()
