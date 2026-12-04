import unittest
from tempfile import TemporaryDirectory

import orjson

from app.platform.request_logging import RequestLogStore, _env_prefixes, _path_matches


class RequestLoggingTests(unittest.TestCase):
    def test_request_logs_page_supports_status_filter(self):
        from pathlib import Path

        html = Path("app/statics/admin/request-logs.html").read_text(encoding="utf-8")
        endpoint = Path("app/products/web/admin/__init__.py").read_text(encoding="utf-8")

        self.assertIn('id="status-filter"', html)
        self.assertIn("status: statusFilter", html)
        self.assertIn('"status": status', endpoint)

    def test_request_logs_page_pager_supports_jump_and_page_size(self):
        from pathlib import Path

        html = Path("app/statics/admin/request-logs.html").read_text(encoding="utf-8")

        for marker in ('id="first-page"', 'id="last-page"', 'id="page-jump"', 'id="page-size"', "goToPage("):
            self.assertIn(marker, html)

    def test_request_logs_page_loads_detail_on_demand(self):
        from pathlib import Path

        html = Path("app/statics/admin/request-logs.html").read_text(encoding="utf-8")

        self.assertIn("request-logs/${encodeURIComponent(id)}", html)
        self.assertIn("readUrlState", html)
        self.assertIn("syncUrlState", html)

    def test_request_log_list_rows_drop_bodies(self):
        from app.products.web.admin import _summarize_request_log

        entry = {
            "id": "abc123abc123",
            "log_date": "2026-12-04",
            "created_ts": 1.0,
            "status_code": 200,
            "query_params": {"a": "1"},
            "routing": {"model": "grok-3"},
            "audit": {"operation": "chat"},
            "request": {
                "headers": {"x": "y"},
                "content_type": "application/json",
                "bytes": 12,
                "truncated": False,
                "body": {"messages": []},
            },
            "response": {
                "headers": {"x": "y"},
                "content_type": "text/event-stream",
                "bytes": 2048,
                "truncated": True,
                "body": "data: x\n\n",
            },
        }

        summary = _summarize_request_log(entry)

        self.assertNotIn("headers", summary["request"])
        self.assertNotIn("body", summary["request"])
        self.assertNotIn("body", summary["response"])
        self.assertNotIn("query_params", summary)
        self.assertNotIn("audit", summary)
        self.assertEqual(summary["request"]["bytes"], 12)
        self.assertEqual(summary["response"]["bytes"], 2048)
        self.assertTrue(summary["response"]["truncated"])
        self.assertEqual(summary["routing"], {"model": "grok-3"})

    def test_request_log_store_reads_single_entry_by_id(self):
        with TemporaryDirectory() as tmp:
            from pathlib import Path

            store = RequestLogStore(directory=Path(tmp))
            log_date = store.retained_dates()[0]
            store._write_entry_locked(
                {
                    "id": "abc123abc123",
                    "log_date": log_date,
                    "created_ts": 1.0,
                    "request": {"body": {"messages": []}},
                }
            )
            store._write_entry_locked(
                {"id": "def456def456", "log_date": log_date, "created_ts": 2.0}
            )

            found = store._read_entry_locked("abc123abc123")
            missing = store._read_entry_locked("000000000000")

        self.assertEqual(found["request"]["body"], {"messages": []})
        self.assertIsNone(missing)

    def test_request_logs_page_shows_routing_columns(self):
        from pathlib import Path

        html = Path("app/statics/admin/request-logs.html").read_text(encoding="utf-8")

        self.assertIn("<th>Key后5</th>", html)
        self.assertIn("<th>账号</th>", html)
        self.assertIn("item.routing?.routed_key_tail", html)
        self.assertIn("item.routing?.pool", html)
        self.assertIn('routing.proxy', html)
        self.assertIn('egressIp', html)
        self.assertIn('proxyLabel', html)

    def test_debug_chat_path_is_logged_by_default(self):
        prefixes = _env_prefixes()

        self.assertTrue(_path_matches("/admin/api/debug/chat", prefixes))
        self.assertTrue(_path_matches("/admin/api/debug/chat/", prefixes))

    def test_other_admin_api_paths_are_not_logged_by_default(self):
        prefixes = _env_prefixes()

        self.assertFalse(_path_matches("/admin/api/request-logs", prefixes))
        self.assertFalse(_path_matches("/admin/api/config", prefixes))

    def test_request_log_store_paginates_by_offset(self):
        with TemporaryDirectory() as tmp:
            from pathlib import Path

            store = RequestLogStore(directory=Path(tmp))
            log_date = store.retained_dates()[0]
            path = store._path_for_date(log_date)
            path.parent.mkdir(parents=True, exist_ok=True)
            entries = [
                {"id": str(index), "log_date": log_date, "created_ts": float(index)}
                for index in range(5)
            ]
            path.write_bytes(b"".join(orjson.dumps(entry) + b"\n" for entry in entries))

            page = store._read_items_locked(limit=2, offset=2)

        self.assertEqual([item["id"] for item in page], ["2", "1"])

    def test_request_log_store_filters_status_classes_before_paging(self):
        with TemporaryDirectory() as tmp:
            from pathlib import Path

            store = RequestLogStore(directory=Path(tmp))
            log_date = store.retained_dates()[0]
            path = store._path_for_date(log_date)
            path.parent.mkdir(parents=True, exist_ok=True)
            entries = [
                {"id": "server", "log_date": log_date, "created_ts": 5.0, "status_code": 500},
                {"id": "client-latest", "log_date": log_date, "created_ts": 4.0, "status_code": 404},
                {"id": "client-earlier", "log_date": log_date, "created_ts": 3.0, "status_code": 401},
                {"id": "success", "log_date": log_date, "created_ts": 2.0, "status_code": 200},
            ]
            path.write_bytes(b"".join(orjson.dumps(entry) + b"\n" for entry in entries))

            page = store._read_items_locked(limit=1, offset=1, status_class="4xx")
            total = store._count_locked(status_class="4xx")

        self.assertEqual([item["id"] for item in page], ["client-earlier"])
        self.assertEqual(total, 2)

    def test_request_log_store_keeps_only_the_newest_entries(self):
        with TemporaryDirectory() as tmp:
            from pathlib import Path

            store = RequestLogStore(directory=Path(tmp), max_entries=3)
            log_date = store.retained_dates()[0]
            for index in range(6):
                store._write_entry_locked(
                    {"id": str(index), "log_date": log_date, "created_ts": float(index)}
                )

            page = store._read_items_locked(limit=10)
            total = store._count_locked()

        self.assertEqual([item["id"] for item in page], ["5", "4", "3"])
        self.assertEqual(total, 3)

    def test_request_log_store_drops_the_oldest_day_first(self):
        with TemporaryDirectory() as tmp:
            from pathlib import Path

            store = RequestLogStore(directory=Path(tmp), max_entries=3)
            today, yesterday = store.retained_dates()[0], store.retained_dates()[1]
            for index in range(2):
                store._write_entry_locked(
                    {"id": f"old-{index}", "log_date": yesterday, "created_ts": float(index)}
                )
            for index in range(3):
                store._write_entry_locked(
                    {"id": f"new-{index}", "log_date": today, "created_ts": float(10 + index)}
                )

            page = store._read_items_locked(limit=10)
            old_path = store._path_for_date(yesterday)
            old_exists = old_path.exists()

        self.assertEqual([item["id"] for item in page], ["new-2", "new-1", "new-0"])
        self.assertFalse(old_exists)

    def test_request_log_store_preserves_routing_metadata(self):
        with TemporaryDirectory() as tmp:
            from pathlib import Path

            store = RequestLogStore(directory=Path(tmp))
            entry = {
                "id": "route-test",
                "log_date": store.retained_dates()[0],
                "created_ts": 1.0,
                "routing": {
                    "model": "grok-3",
                    "routed_key": "abcd1234...wxyz9876",
                    "routed_key_tail": "z9876",
                    "pool": "super",
                    "mode_id": 1,
                },
            }

            store._write_entry_locked(entry)
            page = store._read_items_locked(limit=1)

        self.assertEqual(page[0]["routing"]["model"], "grok-3")
        self.assertEqual(page[0]["routing"]["routed_key"], "abcd1234...wxyz9876")
        self.assertEqual(page[0]["routing"]["routed_key_tail"], "z9876")
        self.assertEqual(page[0]["routing"]["pool"], "super")


if __name__ == "__main__":
    unittest.main()
