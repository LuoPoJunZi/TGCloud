"""No real accounts: metadata, authorization, transactions, cursors and input identity."""

from __future__ import annotations

import os
import sqlite3
import stat
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from tests.fixtures.telegram import message
from tests.fixtures.transfer import make_settings
from tgcloud.domain import rules
from tgcloud.domain.planning import fields, name_plan, profile
from tgcloud.listening import account
from tgcloud.persistence.plans import Plans
from tgcloud.persistence.sqlite import TaskDB


class RuleTests(unittest.TestCase):
    def test_new_source_defaults_filter_size_type_and_exclusions(self):
        config = rules.defaults()
        threshold = 50 * 1024**2
        item = rules.facts(message(size=threshold))
        self.assertTrue(rules.evaluate(config, item, source_allowed=True)[0])
        self.assertTrue(rules.evaluate(config, item | {"size": 10 * 1024**3}, source_allowed=True)[0])
        for size in (threshold - 1, 1):
            with self.subTest(size=size):
                self.assertEqual(rules.evaluate(config, item | {"size": size}, source_allowed=True),
                                 (False, "大小不符"))
        for word in ("广告", "内部群", "搜索引擎"):
            for field in ("original", "caption"):
                with self.subTest(word=word, field=field):
                    self.assertEqual(rules.evaluate(config, item | {field: word}, source_allowed=True),
                                     (False, "排除关键词命中"))
        for kind in ("图片", "音频", "文档", "压缩包", "其他文件"):
            with self.subTest(kind=kind):
                self.assertFalse(rules.evaluate(config, item | {"kind": kind}, source_allowed=True)[0])

    def test_new_defaults_do_not_leak_between_sources_or_reinterpret_old_rules(self):
        changed = rules.defaults()
        changed["groups"][0]["types"].append("图片")
        changed["exclude"].clear()
        changed["min_bytes"] = 0
        fresh = rules.defaults()
        self.assertEqual(fresh["groups"][0]["types"], ["视频"])
        self.assertEqual(fresh["exclude"], ["广告", "内部群", "搜索引擎"])
        self.assertEqual(fresh["min_bytes"], 50 * 1024**2)
        self.assertEqual(fresh["max_bytes"], 0)
        self.assertEqual(fresh["scope"], "both")
        self.assertFalse(fresh["all_attachments"])
        # Validation of existing/custom rules does not silently inject new defaults.
        old = rules.validate({"groups": [{"types": ["视频"]}]})
        self.assertEqual(old["exclude"], [])
        self.assertEqual(old["min_bytes"], 0)
        self.assertTrue(rules.evaluate(old, rules.facts(message(caption="广告", size=1)),
                                       source_allowed=True)[0])

    def match(self, config, **changes):
        item = rules.facts(message()) | changes
        return rules.evaluate(config, item, source_allowed=True)

    def test_and_groups_or_and_excludes_are_hard(self):
        cfg = {
            "groups": [
                {
                    "types": ["视频"],
                    "extensions": [".MP4", "mkv"],
                    "keywords": ["物理", "数学"],
                },
                {"extensions": ["pdf"], "keywords": ["讲义"]},
            ],
            "exclude": ["广告"],
            "max_bytes": 1024,
        }
        self.assertTrue(self.match(cfg, caption="物理", original="原名.MP4")[0])
        self.assertTrue(
            self.match(
                cfg, caption="讲义", original="课件.pdf", extension=".pdf", kind="文档"
            )[0]
        )
        for changes in (
            {"caption": "物理 广告"},
            {"caption": "物理", "size": 2048},
            {"caption": "物理", "size": None},
            {"caption": "旅行"},
        ):
            self.assertFalse(self.match(cfg, **changes)[0])

    def test_unicode_keywords_any_all_and_scopes(self):
        cfg = {"groups": [{"keywords": ["물리", "ＡＢＣ"], "keyword_mode": "all"}]}
        self.assertTrue(self.match(cfg, caption="물리 abc")[0])
        self.assertFalse(self.match(cfg, caption="물리")[0])
        self.assertFalse(self.match(cfg | {"scope": "name"}, caption="물리 abc")[0])
        self.assertTrue(
            self.match(
                {"groups": [{"keywords": ["日本語", "旅行"]}]}, caption="日本語"
            )[0]
        )

    def test_all_attachments_requires_confirmation_and_invalid_never_widens(self):
        for cfg in (
            {},
            {"groups": [{}]},
            {"all_attachments": 1},
            {"scope": "unknown"},
            {"groups": [{"regex": ".*"}]},
            {"min_bytes": 5, "max_bytes": 4},
        ):
            with self.subTest(cfg=cfg), self.assertRaises(ValueError):
                rules.validate(cfg)
        self.assertTrue(self.match({"all_attachments": True})[0])
        self.assertFalse(self.match({"all_attachments": True}, attachment=False)[0])

    def test_names_exact_contains_glob_and_multi_extensions(self):
        for mode, value in (
            ("exact", "AB83KD91X.MP4"),
            ("contains", "83kd"),
            ("glob", "Ab*?.mp4"),
        ):
            self.assertTrue(
                self.match({"groups": [{"names": [value], "name_mode": mode}]})[0]
            )
        self.assertTrue(
            self.match(
                {"groups": [{"extensions": ["tar.gz"]}]}, original="课程.tar.gz"
            )[0]
        )
        with self.assertRaises(ValueError):
            rules.validate({"groups": [{"names": ["[ab]*"], "name_mode": "glob"}]})

    def test_protection_metadata_does_not_replace_permissions_or_size_checks(self):
        item = rules.facts(message(protected=None))
        for flag in (None, True, False):
            self.assertTrue(rules.evaluate({"all_attachments": True}, item | {"protected": flag}, source_allowed=True)[0])
        self.assertFalse(
            rules.evaluate(
                {"all_attachments": True},
                item | {"protected": False},
                source_allowed=False,
            )[0]
        )
        for size in (None, 0, -1, True, "100"):
            self.assertFalse(self.match({"all_attachments": True}, size=size)[0])

    def test_metadata_type_uses_mime_not_document_transport(self):
        m = message(kind="document")
        m.file.mime_type = "video/mp4"
        self.assertEqual(rules.facts(m)["kind"], "视频")
        self.assertEqual(rules.facts(message(kind="photo"))["kind"], "图片")


class NamingPlanTests(unittest.TestCase):
    def test_compatible_preserves_semantic_name_and_caption_modes_preserve_numbers(
        self,
    ):
        p = name_plan(
            "The Last Journey.mp4", "城市旅行 第03集", "fallback.mp4", kind="视频"
        )
        self.assertEqual(p["file_name"], "The Last Journey.mp4")
        p = name_plan(
            "光学实验 第02讲.mp4",
            "光学实验",
            "fallback.mp4",
            kind="视频",
            options={"mode": "caption"},
        )
        self.assertIn("第02讲", p["file_name"])

    def test_template_extracts_only_real_fields(self):
        p = name_plan(
            "Ab83Kd91X.mp4",
            "城市漫游 第2季 第03集 1080P",
            "fallback.mp4",
            kind="视频",
            options={"mode": "template", "template": "{title} {episode}"},
        )
        self.assertIn("S02E03", p["file_name"])
        self.assertNotIn("1080P", p["file_name"])
        self.assertEqual(fields("没有季集的标题")["episode"], "")
        for language in (
            "今日の旅",
            "오늘의 여행",
            "The Last Journey",
            "Café de Paris",
        ):
            self.assertIn(
                language.split()[0],
                name_plan("123456789.mp4", language, "fallback.mp4", kind="视频")[
                    "file_name"
                ],
            )

    def test_missing_template_fields_keep_chapter_without_empty_separators(self):
        p = name_plan(
            "光学实验 第02讲.mp4",
            "光学实验 第02讲",
            "fallback.mp4",
            options={"mode": "template", "template": "{title} - {year} - {episode}"},
        )
        self.assertIn("第02讲", p["file_name"])
        self.assertNotIn("- -", p["file_name"])

    def test_source_prefix_rules_do_not_change_global_naming(self):
        result = name_plan(
            "本期推荐光学实验.mp4",
            "",
            "fallback.mp4",
            options={"prefixes": ["本期推荐"]},
        )
        self.assertEqual(result["file_name"], "光学实验.mp4")
        self.assertIn(
            "本期推荐",
            name_plan("本期推荐光学实验.mp4", "", "fallback.mp4")["file_name"],
        )
        with self.assertRaises(ValueError):
            profile({"template": "{unknown}"})
        for invalid in ([], ["bad"], True, "caption", 1):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                profile(invalid)

    def test_extension_paths_and_utf8_safety(self):
        p = name_plan(
            "1234.mp4",
            "标题.exe\nhttps://example.com @channel",
            "fallback.mp4",
            kind="视频",
            options={"mode": "caption"},
        )
        self.assertTrue(p["file_name"].endswith(".mp4"))
        p = name_plan("1234.mp4", "标题" * 500, "fallback.mp4", kind="视频")
        self.assertLessEqual(len(p["file_name"].encode()), 180)
        self.assertNotIn(
            "/", name_plan("../../escape.mp4", "", "fallback.mp4")["file_name"]
        )


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.settings = make_settings(self.root)
        self.db = TaskDB(self.root / "tasks.db")
        self.addCleanup(self.db.close)
        zone = patch.dict(os.environ, {"TZ": "UTC"})
        zone.start()
        self.addCleanup(zone.stop)
        self.admin = self.settings.allowed_user_id
        self.repo = Plans(self.db, self.admin)
        record = self.db.family_users(self.admin)
        self.db.change_family_user(
            self.admin,
            {"action": "add", "id": 2, "name": "家人", "revision": record["revision"]},
        )

    def plan(self, actor=None, mid=1, **kwargs):
        m = message(mid, chat=self.admin if actor is None else actor)
        item = rules.facts(m)
        naming = name_plan(
            item["original"],
            item["caption"],
            "fallback.mp4",
            kind="视频",
            options=kwargs.pop("options", None),
        )
        return self.repo.create(
            actor or self.admin,
            item,
            naming,
            target_base=self.settings.cd2_target,
            **kwargs,
        )[0]

    def source(self):
        s = self.repo.save_source(
            self.admin,
            account=42,
            chat=-1001,
            title="合成课程",
            cursor=100,
            config={"rules": {"groups": [{"types": ["视频"]}]}},
        )
        self.repo.change_source(self.admin, s["id"], s["revision"], enabled=True)
        return self.repo.source(self.admin, s["id"])

    def test_creating_plans_only_expires_owner_without_history_cleanup(self):
        own = self.plan(mid=1)
        other = self.plan(actor=2, mid=1)
        self.db._conn.execute("UPDATE transfer_plans SET expires=0")
        statements = []
        self.db._conn.set_trace_callback(statements.append)
        try:
            self.plan(mid=2)
        finally:
            self.db._conn.set_trace_callback(None)
        self.assertFalse(any(sql.lstrip().upper().startswith("DELETE") for sql in statements))
        self.assertEqual(self.db._conn.execute("SELECT status FROM transfer_plans WHERE id=?", (own["id"],)).fetchone()[0], "expired")
        self.assertEqual(self.db._conn.execute("SELECT status FROM transfer_plans WHERE id=?", (other["id"],)).fetchone()[0], "pending")
        # Live validation still rejects another owner's expired plan before maintenance.
        self.assertEqual(self.repo.pending(2), [])
        with self.assertRaises(ValueError):
            self.repo.submit(2, other["id"], other["revision"])
        with self.assertRaises(ValueError):
            self.repo.edit(2, other["id"], other["revision"], name="expired")
        self.assertEqual(self.db.counts(), {})

    def test_expired_pending_records_do_not_consume_admission_limit(self):
        first = self.plan()
        c = self.db._conn
        row = c.execute("SELECT * FROM transfer_plans WHERE id=?", (first["id"],)).fetchone()
        c.executemany(
            "INSERT INTO transfer_plans(owner,identity,chat,message,batch,payload,status,created,expires) "
            "VALUES(?,'bot',?,?,'',?,'pending',0,0)",
            ((self.admin, self.admin, mid, row["payload"]) for mid in range(2, 201)),
        )
        c.execute("UPDATE transfer_plans SET expires=0")
        new = self.plan(mid=201)
        self.assertEqual([p["id"] for p in self.repo.pending(self.admin)], [new["id"]])
        self.assertEqual(c.execute("SELECT COUNT(*) FROM transfer_plans WHERE status='expired'").fetchone()[0], 200)

    def test_large_maintenance_is_bounded_and_eventually_finishes(self):
        from tgcloud.persistence.plans import MAINTENANCE_BATCH
        source = self.source()
        c = self.db._conn
        total = 10001
        c.execute("BEGIN IMMEDIATE")
        c.executemany(
            "INSERT INTO transfer_plans(id,owner,identity,chat,message,batch,payload,status,created,expires) "
            "VALUES(?,?,'bot',1,?,'','{}','ignored',0,0)",
            ((i, self.admin, i) for i in range(1, total + 1)),
        )
        c.executemany(
            "INSERT INTO listener_events(account,chat,message,source,result,plan,created) "
            "VALUES(42,-1001,?,?,'synthetic',?,0)",
            ((i, source["id"], i) for i in range(1, total + 1)),
        )
        c.execute("COMMIT")
        previous = total
        for _ in range(total // MAINTENANCE_BATCH + 2):
            with self.repo.transaction(self.admin, admin=True):
                backlog = self.repo.expire()
            events = c.execute("SELECT COUNT(*) FROM listener_events").fetchone()[0]
            plans = c.execute("SELECT COUNT(*) FROM transfer_plans").fetchone()[0]
            self.assertLessEqual(previous - events, MAINTENANCE_BATCH)
            self.assertGreater(previous - events, 0)
            self.assertEqual(events, plans)
            previous = events
            if not backlog:
                break
        self.assertEqual(previous, 0)
        self.assertEqual(c.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_maintenance_rollback_restores_all_tables(self):
        source = self.source()
        plan = self.plan()
        c = self.db._conn
        c.execute("UPDATE transfer_plans SET created=0,expires=0")
        c.execute("INSERT INTO listener_events(account,chat,message,source,result,plan,created) "
                  "VALUES(42,-1001,1,?,'synthetic',?,0)", (source["id"], plan["id"]))
        before = list(c.iterdump())
        with self.assertRaisesRegex(RuntimeError, "synthetic"), self.repo.transaction(self.admin, admin=True):
            self.repo.expire()
            raise RuntimeError("synthetic interruption")
        self.assertEqual(before, list(c.iterdump()))
        self.assertFalse(c.in_transaction)

    def test_batched_expiration_and_feedback_keep_retention_rules(self):
        from tgcloud.persistence.plans import MAINTENANCE_BATCH
        c = self.db._conn
        c.executemany(
            "INSERT INTO transfer_plans(owner,identity,chat,message,batch,payload,status,created,expires) "
            "VALUES(?,'bot',1,?,'','{}','pending',0,0)",
            ((self.admin, i) for i in range(1, MAINTENANCE_BATCH + 2)),
        )
        c.executemany(
            "INSERT INTO naming_feedback(owner,plan,before_name,after_name,operation,created) "
            "VALUES(?,1,'before','after','synthetic',?)",
            ((self.admin, time.time()) for _ in range(2600)),
        )
        with self.repo.transaction(self.admin, admin=True):
            self.assertTrue(self.repo.expire())
        self.assertEqual(c.execute("SELECT COUNT(*) FROM transfer_plans WHERE status='pending'").fetchone()[0], 1)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM naming_feedback").fetchone()[0], 2100)
        for _ in range(2):
            with self.repo.transaction(self.admin, admin=True):
                self.repo.expire()
        self.assertEqual(c.execute("SELECT COUNT(*) FROM transfer_plans").fetchone()[0], 0)
        self.assertEqual(c.execute("SELECT MIN(id),COUNT(*) FROM naming_feedback").fetchone()[:], (601, 2000))

    def test_new_maintenance_indexes_are_additive_and_recreated(self):
        c = self.db._conn
        expected = {"idx_listener_events_plan", "idx_plans_expiry", "idx_plans_retention"}
        task = self.db.create_task(chat_id=1, message_id=1, sender_id=self.admin,
                                   file_name="retained.mp4", file_size=100)[0]
        for name in expected:
            c.execute("DROP INDEX " + name)
        self.db.close()
        self.db = TaskDB(self.root / "tasks.db")
        self.addCleanup(self.db.close)
        self.assertEqual(self.db.get(task["id"])["file_name"], "retained.mp4")
        self.assertEqual(self.db._conn.execute("PRAGMA user_version").fetchone()[0], 4)
        names = {row[0] for row in self.db._conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertLessEqual(expected, names)

    def test_full_maintenance_keeps_referenced_pending_and_recent_history(self):
        source = self.source()
        keep = self.plan(mid=1)
        remove = self.plan(mid=2)
        recent = self.plan(mid=3)
        old = time.time() - 40 * 86400
        c = self.db._conn
        c.execute("UPDATE transfer_plans SET created=?", (old,))
        c.execute("UPDATE transfer_plans SET status='ignored' WHERE id IN (?,?)", (remove["id"], recent["id"]))
        for mid, plan, created in ((1, keep["id"], old), (2, remove["id"], old), (3, recent["id"], time.time()), (4, None, old)):
            c.execute("INSERT INTO listener_events(account,chat,message,source,result,plan,created) VALUES(42,-1001,?,?,'synthetic',?,?)",
                      (mid, source["id"], plan, created))
        with self.repo.transaction(self.admin, admin=True):
            self.repo.expire()
        self.assertEqual([r[0] for r in c.execute("SELECT message FROM listener_events ORDER BY message")], [1, 3])
        self.assertEqual([r[0] for r in c.execute("SELECT id FROM transfer_plans ORDER BY id")], [keep["id"], recent["id"]])

    def test_migration_keeps_history_identity_and_unknown_schema_rejected(self):
        task = self.db.create_task(
            chat_id=1, message_id=1, sender_id=1, file_name="old.mp4", file_size=100
        )[0]
        self.assertEqual(task["read_identity"], "bot")
        self.assertEqual(self.db._conn.execute("PRAGMA user_version").fetchone()[0], 4)
        self.db.close()
        self.db = TaskDB(self.root / "tasks.db")
        self.addCleanup(self.db.close)
        self.assertEqual(self.db.get(task["id"])["file_name"], "old.mp4")
        self.db._conn.execute("PRAGMA user_version=999")
        with self.assertRaises(RuntimeError):
            TaskDB(self.root / "tasks.db")

    def test_duplicate_submit_concurrent_is_one_task_and_one_reservation(self):
        p = self.plan()
        with ThreadPoolExecutor(max_workers=4) as pool:
            tasks = list(
                pool.map(
                    lambda _: self.repo.submit(self.admin, p["id"], p["revision"]),
                    range(8),
                )
            )
        self.assertEqual(len({t[0]["id"] for t in tasks}), 1)
        self.assertEqual(sum(created for _, created in tasks), 1)
        self.assertEqual(
            self.db._conn.execute("SELECT count(*) FROM quota_ledger").fetchone()[0], 1
        )

    def test_crash_between_task_and_plan_rolls_back_both(self):
        p = self.plan()
        self.db._conn.execute(
            "CREATE TRIGGER fail_plan BEFORE UPDATE ON transfer_plans WHEN NEW.status='submitted' BEGIN SELECT RAISE(ABORT,'synthetic interruption'); END"
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.repo.submit(self.admin, p["id"], p["revision"])
        self.assertEqual(self.db.counts(), {})
        self.assertEqual(self.repo.get(self.admin, p["id"])["status"], "pending")
        self.assertEqual(
            self.db._conn.execute("SELECT count(*) FROM quota_ledger").fetchone()[0], 0
        )

    def test_pending_restarts_and_does_not_reserve(self):
        p = self.plan()
        self.assertEqual(self.db.counts(), {})
        self.db.close()
        self.db = TaskDB(self.root / "tasks.db")
        self.addCleanup(self.db.close)
        repo = Plans(self.db, self.admin)
        self.assertEqual(repo.pending(self.admin)[0]["id"], p["id"])
        self.assertEqual(repo.pending(2), [])
        with self.assertRaises(PermissionError):
            repo.get(2, p["id"])

    def test_listener_rules_and_tasks_cannot_be_used_by_member(self):
        s = self.source()
        p = self.plan(mid=2)
        for fn in (
            lambda: self.repo.sources(2),
            lambda: self.repo.source(2, s["id"]),
            lambda: self.repo.save_source(
                2, account=42, chat=-2, title="x", cursor=1, config={}
            ),
            lambda: self.repo.create(
                2,
                rules.facts(message()),
                name_plan("", "title", "f.mp4"),
                identity="listener:42",
                source=s["id"],
            ),
        ):
            with self.assertRaises(PermissionError):
                fn()
        with self.assertRaises(PermissionError):
            self.repo.edit(2, p["id"], p["revision"], name="mine")

    def test_revoked_family_cannot_continue_old_plans(self):
        p = self.plan(actor=2)
        record = self.db.family_users(self.admin)
        self.db.change_family_user(
            self.admin, {"action": "disable", "id": 2, "revision": record["revision"]}
        )
        with self.assertRaises(PermissionError):
            self.repo.submit(2, p["id"], p["revision"])

    def test_directories_are_allowlisted_paths_and_snapshots_frozen(self):
        for path in ("../escape", "/absolute", "a/%2e%2e", "a\\b", "a//b"):
            with self.assertRaises(ValueError):
                self.repo.set_directory(self.admin, "课程", path, [2])
        self.repo.set_directory(self.admin, "课程", "课程/光学", [2])
        p = self.plan(actor=2, directory_alias="课程")
        task, _ = self.repo.submit(2, p["id"], p["revision"])
        self.repo.set_directory(self.admin, "课程", "课程/数学", [])
        self.assertEqual(self.db.get(task["id"])["target_directory"], "课程/光学")
        with self.assertRaises(ValueError):
            self.repo.directory(2, "课程")

    def test_feedback_is_local_until_explicit_save_and_history_retained(self):
        s = self.source()
        item = rules.facts(message())
        item["original"] = "本期推荐光学实验.mp4"
        naming = name_plan(item["original"], "", "fallback.mp4")
        p = self.repo.create(
            self.admin, item, naming, identity="listener:42", source=s["id"]
        )[0]
        self.repo.edit(self.admin, p["id"], p["revision"], name="光学实验")
        self.assertEqual(
            self.repo.source(self.admin, s["id"])["config"]["profile"]["prefixes"], []
        )
        feedback = self.repo.feedback(self.admin)[0]
        self.repo.apply_feedback(self.admin, feedback["id"], s["revision"])
        self.assertIn(
            "本期推荐",
            self.repo.source(self.admin, s["id"])["config"]["profile"]["prefixes"],
        )
        self.assertTrue(self.repo.source_history(self.admin, s["id"]))

    def test_expired_old_revision_and_submitted_cannot_rename(self):
        p = self.plan()
        changed = self.repo.edit(self.admin, p["id"], p["revision"], name="new")
        with self.assertRaises(ValueError):
            self.repo.submit(self.admin, p["id"], p["revision"])
        self.repo.submit(self.admin, changed["id"], changed["revision"])
        with self.assertRaises(ValueError):
            self.repo.edit(self.admin, changed["id"], changed["revision"], name="bad")
        q = self.plan(mid=2)
        self.db._conn.execute(
            "UPDATE transfer_plans SET expires=0 WHERE id=?", (q["id"],)
        )
        with self.assertRaises(ValueError):
            self.repo.submit(self.admin, q["id"], q["revision"])

    def test_source_cas_delete_keeps_task_and_rejects_old_buttons(self):
        s = self.source()
        with self.assertRaises(ValueError):
            self.repo.change_source(
                self.admin, s["id"], s["revision"] - 1, enabled=False
            )
        self.repo.change_source(self.admin, s["id"], s["revision"], delete=True)
        self.assertEqual(self.repo.sources(self.admin), [])
        self.assertTrue(self.repo.source(self.admin, s["id"])["deleted"])

    def test_classification_and_rule_snapshot_frozen_before_approval(self):
        from tgcloud.persistence import features

        prefs = self.db.feature_settings()
        features.change(self.db._conn, prefs["revision"], {"classification": "type"})
        p = self.plan()
        features.change(
            self.db._conn,
            self.db.feature_settings()["revision"],
            {"classification": "year"},
        )
        task, _ = self.repo.submit(self.admin, p["id"], p["revision"])
        self.assertEqual(task["target_directory"], "视频")
        self.assertEqual(task["created_at"], p["payload"]["created_at"])

    def test_v2_database_and_personal_session_remain_intact(self):
        self.db.create_task(
            chat_id=88,
            message_id=88,
            sender_id=self.admin,
            file_name="历史任务.mp4",
            file_size=10,
        )
        self.db._conn.execute("PRAGMA user_version=2")
        self.db._conn.execute("ALTER TABLE tasks DROP COLUMN read_identity")
        self.db._conn.execute("ALTER TABLE tasks DROP COLUMN source_id")
        self.db._conn.execute("ALTER TABLE tasks DROP COLUMN retained_upload_attempts")
        self.db.close()
        self.db = TaskDB(self.root / "tasks.db")
        self.addCleanup(self.db.close)
        self.assertEqual(self.db.get(1)["file_name"], "历史任务.mp4")
        self.assertEqual(self.db.get(1)["read_identity"], "bot")
        self.assertEqual(self.db._conn.execute("PRAGMA user_version").fetchone()[0], 4)


class AccountPermissionsTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "fcntl and UID permissions require Linux")
    def test_session_lock_permissions_and_independent_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "bot.session").write_bytes(b"existing-bot-session")
            settings = NS(data_dir=root)
            with account.session_lock(settings) as personal:
                self.assertEqual(personal.name, "personal")
                with self.assertRaises(BlockingIOError), account.session_lock(settings):
                    pass
                self.assertEqual(stat.S_IMODE(personal.parent.stat().st_mode), 0o700)
            self.assertEqual(
                (root / "bot.session").read_bytes(), b"existing-bot-session"
            )
            p = root / "listener/personal.session"
            p.write_bytes(b"synthetic")
            p.chmod(0o644)
            with self.assertRaises(ValueError), account.session_lock(settings):
                pass
            p.unlink()
            p.symlink_to(root / "bot.session")
            with self.assertRaises(ValueError), account.session_lock(settings):
                pass



if __name__ == "__main__":
    unittest.main()
