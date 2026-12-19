from contextlib import closing
import csv
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from conversation_store import ConversationStore
from policy_store import load_active_policies


class PolicyStoreTests(unittest.TestCase):
    def setUp(self):
        # 테스트가 실제 클라우드 DB에 샘플 정책을 반영하지 않도록 격리합니다.
        env = patch.dict(os.environ, {"POLICY_DB_BACKEND": "sqlite"})
        env.start()
        self.addCleanup(env.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.csv_path = Path(directory.name) / "policies.csv"
        self.store = ConversationStore(Path(directory.name) / "conversations.sqlite3")
        self.store.initialize()

    def write_snapshot(self, *rows):
        with self.csv_path.open("w", encoding="utf-8-sig", newline="") as file:
            writer = csv.writer(file)
            writer.writerow(["policy_name", "detail_url", "full_text", "status", "last_updated", "source"])
            for code, description, status in rows:
                writer.writerow(["월세지원", f"https://example.org/{code}", description, status,
                                 "2026-11-10 07:49:42", "portal"])

    def load(self):
        return load_active_policies(self.store.path, self.csv_path)

    def test_mysql_without_config_never_saves_policies_to_sqlite(self):
        self.write_snapshot(("a", "기존", "active"))
        with patch.dict(os.environ, {"POLICY_DB_BACKEND": "mysql"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "POLICY_MYSQL_HOST"):
                self.load()
        with closing(sqlite3.connect(self.store.path)) as db:
            self.assertFalse(db.execute("SELECT name FROM sqlite_master WHERE name='policies'").fetchall())

    def test_restarts_and_snapshot_changes_preserve_history(self):
        exchange = self.store.start_exchange("기존 질문")
        self.write_snapshot(("b", "본문, 첫 줄\n둘째 줄", "active"), ("a", "이전", "active"),
                            ("c", "마감", "inactive"))
        first = self.load()
        self.assertEqual([r["full_text"] for r in first], ["본문, 첫 줄\n둘째 줄", "이전"])
        self.store.initialize()
        self.assertEqual(self.load(), first)

        self.write_snapshot(("c", "재개", "active"), ("a", "변경", "active"))
        self.assertEqual([r["full_text"] for r in self.load()], ["재개", "변경"])
        with closing(sqlite3.connect(self.store.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM policies").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT full_text FROM policies WHERE status='inactive'").fetchall(),
                             [("본문, 첫 줄\n둘째 줄",)])
        self.assertEqual(self.store.get_exchange(exchange["record_id"])["query"], "기존 질문")

    def test_unusable_csv_never_replaces_a_valid_snapshot(self):
        with self.assertRaises(RuntimeError):
            self.load()
        self.write_snapshot(("a", "기존", "active"))
        saved = self.load()
        for rows in ([], [("a", "종료", "inactive")], [("a", "변경", "active"), ("a", "중복", "active")],
                     [("b", "유효", "active"), ("c", "", "active")]):
            with self.subTest(rows=rows):
                self.write_snapshot(*rows)
                self.assertEqual(self.load(), saved)
        self.csv_path.unlink()
        self.assertEqual(self.load(), saved)

    def test_failed_import_rolls_back_changes_and_deactivations(self):
        self.write_snapshot(("a", "기존", "active"), ("b", "유지", "active"))
        saved = self.load()
        with closing(sqlite3.connect(self.store.path)) as db:
            db.execute("""
                CREATE TRIGGER reject_new BEFORE INSERT ON policies WHEN NEW.full_text='실패'
                BEGIN SELECT RAISE(ABORT, 'write failed'); END
            """)
        self.write_snapshot(("a", "수정", "active"), ("c", "실패", "active"))
        with self.assertRaises(sqlite3.IntegrityError):
            self.load()
        self.csv_path.unlink()
        self.assertEqual(self.load(), saved)
