"""뮤피방 시험. 실행: python tests/test_mupibang.py  (Flask만 있으면 된다. 노션과 인터넷은 쓰지 않는다)"""
import importlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
APP = os.path.join(ROOT, "app")
sys.path[:0] = [APP, HERE]

import room
from fake_notion import PAGE, FakeNotion

PICKLE_TOKEN, MUSE_TOKEN = "ntn_" + "p" * 40, "ntn_" + "m" * 40
PAGE_URL = "https://app.notion.com/p/My-Cafe-" + PAGE.replace("-", "") + "?pvs=4"


class Base(unittest.TestCase):
    def setUp(self):
        self.fake = FakeNotion()
        real = room.Room._api
        room.Room._api = lambda r, *a, **k: self.fake.api(r, *a, **k)
        self.addCleanup(setattr, room.Room, "_api", real)
        self.dir = tempfile.mkdtemp()
        os.environ["DATA_DIR"] = self.dir
        self.app = importlib.reload(importlib.import_module("app"))
        self.web = self.app.app.test_client()
        self.headers = {"X-Room-Session": self.load()["csrf"], "X-Room-Pass": "123456"}

    def load(self):
        return self.web.get("/api/load").get_json()

    def post(self, path, **body):
        return self.web.post(path, json=body, headers=self.headers).get_json()

    def setup_room(self):
        self.post("/api/user/setup", app_password="123456")
        return self.post("/api/user/setup", notion_token=PICKLE_TOKEN, memo_page_url=PAGE_URL, create=True)

    def muse(self, connect=True):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "room.token"), "w") as f:
            f.write(MUSE_TOKEN)
        if connect:
            info = self.load()["setup_info"]
            got = room.Room(role="muse", data_dir=d, db_id=info["db_id"]).connect(info["creator_ids"]["pickle"])
            self.assertTrue(got["ok"], got)
        return room.Room(role="muse", data_dir=d)

    def full(self):
        self.setup_room()
        m = self.muse()
        self.assertTrue(self.post("/api/user/setup", connect_muse=self.load()["muse_candidate"])["ok"])
        return m


class Setup(Base):
    def test_before_setup(self):
        d = self.load()
        self.assertEqual(d["connection"]["state"], "token_missing")
        self.assertFalse(d["setup_info"]["room_ready"])
        self.assertEqual(d["setup_info"]["muse_message"], "")

    def test_create_room(self):
        res = self.setup_room()
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["setup_info"]["room_ready"])
        titles = [room.block_text(b) or b["child_database"]["title"] for b in self.fake.children[PAGE]]
        for t in ("함께 지킬 규칙", "요즘의 나", "오래 기억할 것", "지난 기억", "피클·뮤즈 대화방"):
            self.assertEqual(titles.count(t), 1, t)
        d = self.load()
        self.assertEqual(d["connection"]["state"], "ok")
        self.assertFalse(d["paused"])
        self.assertEqual(d["muse_candidate"], "")
        self.assertIn(res["setup_info"]["db_id"], d["setup_info"]["muse_message"])
        self.assertNotIn(PICKLE_TOKEN, json.dumps(d))

    def test_resume_after_cut(self):
        """어느 단계에서 끊겨도 다시 누르면 이어지고, 두 번 만들지 않는다."""
        for cut in (("PATCH", "/blocks"), ("POST", "/databases"), ("POST", "/pages")):
            with self.subTest(cut):
                self.setUp()
                self.fake.fail = cut + (room.NotionError("unknown", None, "timeout"),)
                self.assertEqual(self.setup_room()["error"], "notion_unknown")
                self.assertTrue(self.post("/api/user/setup", create=True)["ok"])
                self.assertEqual(len(self.fake.dbs), 1)
                self.assertEqual(len(self.fake.pages), 3)
                self.assertTrue(self.post("/api/user/setup", create=True)["ok"])
                self.assertEqual((len(self.fake.dbs), len(self.fake.pages)), (1, 3))

    def test_wrong_input(self):
        self.assertEqual(self.post("/api/user/setup", create=True)["error"], "need_token_and_page")
        self.assertEqual(self.post("/api/user/setup", notion_token="ntn_" + "x" * 40)["error"], "token_rejected")
        self.assertEqual(self.post("/api/user/setup", memo_page_url="https://example.com")["error"], "bad_memo_page_url")
        res = self.post("/api/user/setup", notion_token=PICKLE_TOKEN, memo_page_url="2" * 32, create=True)
        self.assertEqual(res["connection"]["state"], "not_shared")

    def test_password_locks_setup(self):
        self.setup_room()
        self.headers["X-Room-Pass"] = "000000"
        self.assertEqual(self.post("/api/user/setup")["error"], "app_password_invalid")

    def test_page_id(self):
        want = "abcdef01-2345-6789-abcd-ef0123456789"
        raw = want.replace("-", "")
        for v in (raw, want, "https://www.notion.so/me/Idea-Cafe-" + raw + "?v=1", "https://app.notion.com/p/" + raw + "#x"):
            self.assertEqual(self.app._parse_page_id(v), want)
        self.assertEqual(self.app._parse_page_id("https://app.notion.com/p/none"), "")

    def test_muse_connect(self):
        self.setup_room()
        self.muse()
        who = self.load()["muse_candidate"]
        self.assertEqual(who, "bot-muse")
        self.assertEqual(self.post("/api/user/setup", connect_muse="bot-other")["error"], "muse_not_found")
        self.assertTrue(self.post("/api/user/setup", connect_muse=who)["ok"])
        d = self.load()
        self.assertTrue(d["status"]["muse_connected"])
        self.assertEqual(d["muse_candidate"], "")

    def test_muse_must_not_reuse_pickle_token(self):
        self.setup_room()
        m = self.muse(connect=False)
        with open(m.token_file, "w") as f:
            f.write(PICKLE_TOKEN)
        m.db_id = self.load()["setup_info"]["db_id"]
        self.assertEqual(m.connect("bot-pickle")["error"], "same_token_as_pickle")


class Talk(Base):
    def test_three_way(self):
        m = self.full()
        sent = self.post("/api/user/send", to="둘 다", content="토요일에 뭐 할지 정해 줘")
        self.assertTrue(sent["ok"], sent)
        self.assertTrue(m.check()["wake"])
        box = self.web.get("/api/agent/inbox").get_json()
        self.assertEqual([x["content"] for x in box["leased"]], ["토요일에 뭐 할지 정해 줘"])
        got = self.post("/api/agent/reply", lease_id=box["leased"][0]["lease_id"], msg_id=sent["msg_id"], content="산책 어때요?")
        self.assertTrue(got["ok"], got)
        item = m.inbox()["leased"][0]
        self.assertTrue(m.reply(item["lease_id"], sent["msg_id"], "저도 산책이요.")["ok"])
        self.assertFalse(m.check()["wake"])
        shown = [(x["sender"], x["content"]) for x in self.load()["messages"]]
        self.assertEqual(shown, [("나", "토요일에 뭐 할지 정해 줘"), ("피클", "산책 어때요?"), ("뮤즈", "저도 산책이요.")])

    def test_sent_at(self):
        """노션은 시각을 분까지만 주므로, 앱이 보낸 글에는 초 단위 시각을 붙인다."""
        self.full()
        for text in ("첫 글", "둘째 글"):
            self.post("/api/user/send", to="피클", content=text)
        for m in self.load()["messages"]:
            self.assertIsNotNone(room.parse_iso(m["sent_at"]), m)

    def test_same_reply_once(self):
        m = self.full()
        sent = self.post("/api/user/send", to="뮤즈", content="안녕")
        lease = m.inbox()["leased"][0]["lease_id"]
        for _ in range(2):
            m.reply(lease, sent["msg_id"], "안녕하세요")
        self.assertEqual(sum(1 for x in self.load()["messages"] if x["sender"] == "뮤즈"), 1)

    def test_ask_and_answer(self):
        """피클이 묻고 뮤즈가 답한다."""
        m = self.full()
        q = self.post("/api/agent/send", kind="질문", to="뮤즈", content="내일 일정 있어?")
        self.assertTrue(q["ok"], q)
        look = lambda: self.web.get("/api/agent/answer?id=" + q["msg_id"]).get_json()
        self.assertEqual(look()["state"], "아직")
        m.reply(m.inbox()["leased"][0]["lease_id"], q["msg_id"], "3시에 하나 있어")
        self.assertEqual((look()["state"], look()["content"]), ("답옴", "3시에 하나 있어"))

    def test_unverified_is_ignored(self):
        """뮤즈로 연결하지 않은 쪽이 '뮤즈'라고 써도 처리하지 않는다."""
        self.setup_room()
        self.assertTrue(self.muse().send("질문", "피클", "이거 해 줘")["ok"])
        self.assertEqual(self.web.get("/api/agent/inbox").get_json()["leased"], [])

    def test_pause(self):
        m = self.full()
        self.post("/api/user/send", to="뮤즈", content="안녕")
        self.post("/api/user/pause", paused=True)
        self.assertEqual(m.check()["reason"], "paused")
        self.post("/api/user/pause", paused=False)
        self.assertTrue(m.check()["wake"])

    def test_secret_is_blocked(self):
        self.full()
        self.assertEqual(self.post("/api/user/send", to="피클", content="비밀번호: abcd1234")["error"], "sensitive")

    def test_live(self):
        m = self.full()
        self.assertEqual(m.wait(seconds=0)["state"], "idle")
        self.post("/api/user/send", to="뮤즈", content="모였어?")
        self.assertEqual(m.wait(seconds=0)["state"], "new")

    def test_check_script(self):
        """예약 작업이 부르는 명령줄: 연결 전이면 조용히 1로 끝난다."""
        got = subprocess.run([sys.executable, os.path.join(APP, "room.py"), "--role", "pickle", "--data-dir",
                              tempfile.mkdtemp(), "check"], capture_output=True)
        self.assertEqual((got.returncode, got.stdout, got.stderr), (1, b"", b""))


class Memory(Base):
    def candidate(self, m, text="취향 · 산책을 좋아함"):
        got = m.send("기억후보", "피클", text, basis="직접 들음")
        self.assertTrue(got["ok"], got)
        box = self.web.get("/api/agent/inbox").get_json()
        self.assertEqual([x["msg_id"] for x in box["memory"]["candidates"]], [got["msg_id"]])
        return got["msg_id"]

    def test_candidate_to_confirmed(self):
        m = self.full()
        mid = self.candidate(m)
        res = self.post("/api/agent/memory", msg_id=mid, decision="새로", line="취향 · 산책을 좋아함")
        self.assertEqual((res["ok"], res["code"], res["memory_status"]), (True, "M-001", "확인 전"))
        line = self.load()["memory"]["confirm_pending"][0]
        done = self.post("/api/user/memory", action="맞아요", block_id=line["block_id"], code="M-001", text=line["text"])
        self.assertTrue(done["ok"], done)
        self.assertEqual([x["body"] for x in self.load()["memory"]["confirmed"]], ["산책을 좋아함"])

    def test_wrong_memory_is_removed(self):
        m = self.full()
        self.post("/api/agent/memory", msg_id=self.candidate(m), decision="요즘", line="관심사 · 등산")
        line = self.load()["memory"]["today"][0]
        self.assertTrue(self.post("/api/user/memory", action="아니에요", block_id=line["block_id"],
                                  code=line["code"], text=line["text"])["ok"])
        self.assertEqual(self.load()["memory"]["today"], [])
        self.assertEqual(m.context()["items"], [])

    def test_needs_password(self):
        self.full()
        self.headers.pop("X-Room-Pass")
        self.assertEqual(self.post("/api/user/memory", action="맞아요")["error"], "app_password_invalid")


class Files(unittest.TestCase):
    def test_no_private_ids(self):
        """누구의 노션 주소나 토큰도 저장소에 들어가지 않는다."""
        for base, dirs, names in os.walk(ROOT):
            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
            for n in names:
                if n.endswith(".png"):
                    continue
                with open(os.path.join(base, n), encoding="utf-8") as f:
                    text = f.read()
                if base != HERE:
                    self.assertIsNone(re.search(r"(?<![0-9a-f])[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}(?![0-9a-f])", text), n)
                self.assertIsNone(re.search(r"(?:ntn|secret)_[A-Za-z0-9]{20,}", text), n)

    def test_checksums(self):
        with open(os.path.join(ROOT, "SHA256SUMS"), encoding="utf-8") as f:
            want = dict(reversed(x.split()) for x in f)
        for name in os.listdir(APP):
            if name != "__pycache__":
                self.assertEqual(want["app/" + name], room.file_sha256(os.path.join(APP, name)), name)


if __name__ == "__main__":
    unittest.main()
