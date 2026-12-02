import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from monitor.classifier import Classifier
from monitor.store import Store


def mail(message_id, *, minute=0, labels=None, subject="普通项目更新", body="请查看本周项目进度。"):
    return {
        "id": message_id,
        "thread_id": "thread-" + message_id,
        "subject": subject,
        "sender": "Google Cloud <sender-5@example.test>",
        "received_at": (datetime(2026, 9, 1, tzinfo=timezone.utc) + timedelta(minutes=minute)).isoformat(),
        "body": body,
        "labels": ["INBOX"] if labels is None else labels,
        "demo": False,
    }


def negative_result():
    return {
        "is_notice": False,
        "priority": None,
        "category": "非相关",
        "reason": "正文仅涉及 API 配置，没有数据中心供电或 TPU 物理维护事件。",
        "needs_review": False,
        "resolved": False,
    }


class MailStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "store.sqlite3"
        self.store = Store(self.path)

    def tearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    def restart(self):
        self.store.db.close()
        self.store = Store(self.path)

    def test_ordinary_and_negative_mail_keep_body_and_decision_reason(self):
        ordinary = mail("ordinary", subject="[Action Required] Enable APIs", body="API 配置通知\n" + "x" * 25000)
        self.store.record(ordinary, None, model_enabled=True)
        pending = self.store.mails_page(classification="pending")
        self.assertEqual(pending["total"], 1)
        self.assertNotIn("body", pending["items"][0])
        self.assertIsNone(pending["items"][0]["event"])
        self.assertEqual(self.store.mail_detail("ordinary")["body"], ordinary["body"])

        verdict = negative_result()
        self.store.model_finish(self.store.model_job(), verdict)
        self.assertEqual(self.store.db.execute("SELECT message FROM model_jobs WHERE id='ordinary'").fetchone()[0], "{}")
        self.restart()
        detail = self.store.mail_detail("ordinary")
        self.assertEqual(detail["decision"], "non_notice")
        self.assertEqual(detail["model_result"], verdict)
        self.assertEqual(detail["model_reason"], verdict["reason"])
        self.assertEqual(detail["body"], ordinary["body"])
        self.assertFalse(detail["rule_hit"])
        self.assertIsNone(detail["rule_result"])
        self.assertIsNone(detail["event"])
        self.assertEqual(self.store.mails_page(classification="non_notice")["total"], 1)

    def test_legacy_completed_job_backfills_mail_without_requeue(self):
        old = mail("legacy", body="原邮件内容仍可读取。")
        # A pre-mail-cache database has durable seen IDs and cleared completed jobs.
        self.store.db.execute("INSERT INTO seen VALUES (?,?)", (old["id"], old["received_at"]))
        self.store.db.execute("INSERT INTO model_jobs (id,message,priority,status) VALUES (?,?,?,?)", (old["id"], "{}", "P3", "done"))
        self.store.db.execute("DROP TABLE mails")
        self.store.db.commit()
        self.restart()
        self.assertFalse(self.store.has_mail(old["id"]))
        self.assertTrue(self.store.has_seen(old["id"]))
        self.assertTrue(self.store.has_model_record(old["id"]))
        self.assertFalse(self.store.record(old, None, model_enabled=True))
        self.assertIsNone(self.store.model_job())
        self.assertEqual(self.store.model_counts(), {"done": 1})
        detail = self.store.mail_detail(old["id"])
        self.assertEqual(detail["body"], old["body"])
        self.assertEqual(detail["decision_label"], "已识别（旧记录）")
        self.assertIsNone(detail["model_result"])
        self.assertEqual(detail["model_reason"], "")

    def test_pagination_covers_more_than_500_in_received_order(self):
        size = 623
        for index in range(size):
            self.store.cache_mail(mail("mail-" + str(index), minute=index))
        first = self.store.mails_page(page=1, page_size=50)
        self.assertEqual(first["total"], size)
        self.assertEqual(first["pages"], 13)
        self.assertEqual(first["items"][0]["id"], "mail-622")
        ids = []
        for page in range(1, first["pages"] + 1):
            result = self.store.mails_page(page=page, page_size=50)
            self.assertTrue(all("body" not in item for item in result["items"]))
            ids.extend(item["id"] for item in result["items"])
        self.assertEqual(ids, ["mail-" + str(index) for index in reversed(range(size))])
        self.assertEqual(len(set(ids)), size)
        clamped = self.store.mails_page(page=999, page_size=50)
        self.assertEqual(clamped["page"], 13)
        self.assertEqual(len(clamped["items"]), 23)

    def test_search_treats_wildcards_and_sql_as_literal_text(self):
        subjects = {
            "percent": "100% ready",
            "not-percent": "100X ready",
            "underscore": "tpu_zone",
            "not-underscore": "tpuXzone",
            "injection": "review ' OR 1=1 -- literal",
        }
        for index, (message_id, subject) in enumerate(subjects.items()):
            self.store.cache_mail(mail(message_id, minute=index, subject=subject))
        for search, wanted in (("100%", "percent"), ("tpu_", "underscore"), ("' OR 1=1 --", "injection")):
            with self.subTest(search=search):
                result = self.store.mails_page(search=search)
                self.assertEqual(result["total"], 1)
                self.assertEqual(result["items"][0]["id"], wanted)
        self.assertEqual(self.store.mails_page(search="'; DROP TABLE mails; --")["total"], 0)
        self.assertEqual(self.store.mail_counts()["total"], len(subjects))

    def test_folders_and_counts_include_spam_archive_sent_draft_and_trash(self):
        fixtures = {
            "inbox": (["INBOX", "UNREAD"], True),
            "sent": (["SENT"], False),
            "draft": (["DRAFT"], False),
            "spam": (["SPAM"], True),
            "trash": (["TRASH"], False),
            "archived": (["Label_customer"], True),
            "self": (["INBOX", "SENT"], True),
        }
        for index, (message_id, (labels, eligible)) in enumerate(fixtures.items()):
            self.store.cache_mail(mail(message_id, minute=index, labels=labels), monitor_eligible=eligible)
        for folder, wanted in {
            "inbox": {"inbox", "self"}, "sent": {"sent", "self"},
            "draft": {"draft"}, "spam": {"spam"}, "trash": {"trash"}, "archived": {"archived"},
        }.items():
            with self.subTest(folder=folder):
                self.assertEqual({item["id"] for item in self.store.mails_page(folder=folder)["items"]}, wanted)
        counts = self.store.mail_counts()
        self.assertEqual(counts, {
            "total": 7, "inbox": 2, "sent": 2, "draft": 1, "spam": 1, "trash": 1,
            "archived": 1, "deleted": 0, "monitor_eligible": 4, "recognition_eligible": 4,
            "scope_filtered": 0, "unread": 1,
        })
        self.assertEqual(self.store.mails_page(classification="not_monitored")["total"], 3)

    def test_received_self_mail_is_eligible_after_label_update(self):
        self.store.cache_mail(mail("self", labels=["SENT"]), monitor_eligible=False)
        self.store.update_mail_labels("self", ["SENT", "INBOX"])
        self.assertTrue(self.store.mail_detail("self")["monitor_eligible"])
        self.store.update_mail_labels("self", ["SENT", "INBOX", "TRASH"])
        self.assertFalse(self.store.mail_detail("self")["monitor_eligible"])
        self.store.update_mail_labels("self", ["SENT", "INBOX", "DRAFT"])
        self.assertFalse(self.store.mail_detail("self")["monitor_eligible"])

    def test_labels_permanent_deletion_and_inventory_survive_restart(self):
        for index, message_id in enumerate(("a", "b", "c", "d")):
            self.store.cache_mail(mail(message_id, minute=index))
        self.store.record(mail("a"), None, model_enabled=True)
        self.store.model_finish(self.store.model_job(), negative_result())
        self.store.update_mail_labels("a", [])
        self.store.update_mail_labels("b", ["SENT"])
        self.store.mark_mail_deleted("c")
        self.assertEqual(self.store.mails_page()["total"], 3)
        self.assertFalse(self.store.mail_detail("c")["present"])
        self.assertTrue(self.store.has_mail("c"))
        self.assertEqual(self.store.mail_counts()["archived"], 1)
        # A successful complete inventory restores c and identifies b/d as gone.
        self.store.reconcile_mail_inventory(["a", "c", "a", "not-yet-cached"])
        self.restart()
        self.assertEqual({item["id"] for item in self.store.mails_page()["items"]}, {"a", "c"})
        self.assertEqual(self.store.mail_counts()["deleted"], 2)
        self.assertEqual(self.store.mail_counts()["total"], 2)
        self.assertFalse(self.store.mail_detail("b")["present"])
        self.assertFalse(self.store.mail_detail("b")["monitor_eligible"])
        self.assertTrue(self.store.has_seen("a"))
        self.assertEqual(self.store.model_counts(), {"done": 1})
        self.assertEqual(self.store.mail_detail("a")["model_result"], negative_result())

    def test_human_exclusion_wins_over_rule_model_and_cancels_unsent_notice(self):
        notice = mail("notice", subject="Google TPU emergency power outage", body="Unexpected loss of power at the data center.")
        rule = Classifier().classify(notice)
        self.store.record(notice, rule, model_enabled=True)
        self.assertEqual(self.store.mail_detail("notice")["rule_result"], rule)
        self.assertEqual(self.store.outbox_counts(), {"pending": 1})
        # A conflicting negative verdict remains reviewable until a human decides.
        job = self.store.model_job()
        self.store.model_finish(job, negative_result())
        self.assertEqual(self.store.mail_detail("notice")["decision"], "review")
        self.assertEqual(self.store.mails_page(classification="notice")["total"], 1)
        self.store.update_status("notice", "excluded", "原邮件是已知误报")
        # Even a replayed positive model response cannot undo explicit exclusion.
        positive = dict(negative_result(), is_notice=True, priority="P0", category="突发停电", reason="模型声称断电")
        self.store.model_finish(job, positive)
        self.restart()
        detail = self.store.mail_detail("notice")
        self.assertEqual(detail["decision"], "non_notice")
        self.assertEqual(detail["decision_label"], "非电力通知")
        self.assertEqual(detail["event"]["status"], "excluded")
        self.assertEqual(self.store.mails_page(classification="notice")["total"], 0)
        self.assertEqual(self.store.mails_page(classification="non_notice")["total"], 1)
        self.assertEqual(self.store.events(), [])
        self.assertEqual(self.store.mails_page(classification="excluded")["total"], 1)
        self.assertEqual(self.store.outbox_counts(), {"cancelled": 1})
        self.assertIsNone(self.store.outbox_job())
        self.assertEqual(self.store.model_counts(), {"done": 1})


if __name__ == "__main__":
    unittest.main()
