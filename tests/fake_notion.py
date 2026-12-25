"""시험용 가짜 노션. room.Room._api 자리에 끼워 넣는다. 실제 노션에는 아무것도 보내지 않는다.
없는 속성, 목록에 없는 선택지, 모르는 필터를 쓰면 실제 노션처럼 거절해서 DB 모양과 코드가 어긋나면 드러난다."""
import datetime
import itertools

import room

PAGE = "11111111-1111-1111-1111-111111111111"


class FakeNotion:
    def __init__(self):
        self.tokens = {"ntn_" + "p" * 40: "bot-pickle", "ntn_" + "m" * 40: "bot-muse"}
        self.children = {PAGE: []}
        self.blocks = {}
        self.dbs = {}
        self.pages = {}
        self.fail = None  # (method, path 앞부분, NotionError)를 넣으면 한 번 실패한다
        self.calls = []
        self._n = itertools.count(1)

    def _id(self):
        return "%08x-0000-4000-8000-%012x" % (next(self._n), 0)

    def _now(self):
        return room.now_kst().astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (next(self._n) % 1000)

    @staticmethod
    def _bad(why):
        raise room.NotionError("failed", 400, "http_400", why)

    @staticmethod
    def _plain(rich):
        return [{"plain_text": x["text"]["content"]} for x in rich]

    def api(self, r, method, path, body=None, params=None):
        who = self.tokens.get(r._token_value())
        self.calls.append((method, path))
        if not who:
            raise room.NotionError("failed", 401, "http_401")
        if self.fail and self.fail[0] == method and path.startswith(self.fail[1]):
            err, self.fail = self.fail[2], None
            raise err
        part = path.strip("/").split("/")
        if part == ["users", "me"]:
            return {"id": who}
        if part[0] == "blocks" and part[-1] == "children":
            if part[1] not in self.children:
                raise room.NotionError("failed", 404, "http_404")
            if method == "GET":
                return {"results": list(self.children[part[1]]), "has_more": False}
            return {"results": [self._add_block(part[1], b) for b in body["children"]]}
        if part[0] == "blocks":
            block = self.blocks.get(part[1]) or self._bad("없는 블록")
            if method == "DELETE":
                for kids in self.children.values():
                    if block in kids:
                        kids.remove(block)
            else:
                block["paragraph"]["rich_text"] = self._plain(body["paragraph"]["rich_text"])
            return block
        if part == ["databases"]:
            i = self._id()
            self.dbs[i] = body["properties"]
            title = body["title"][0]["text"]["content"]
            self.children[body["parent"]["page_id"]].append(
                {"id": i, "type": "child_database", "child_database": {"title": title}})
            return {"id": i}
        if part[0] == "databases":
            if part[1] not in self.dbs:
                raise room.NotionError("failed", 404, "http_404")
            rows = [p for p in self.pages.values() if p["db"] == part[1] and self._match(p, body.get("filter"))]
            rows.sort(key=lambda p: p["seq"], reverse=(body.get("sorts") or [{}])[0].get("direction") == "descending")
            return {"results": rows[:body["page_size"]], "has_more": len(rows) > body["page_size"], "next_cursor": None}
        if part == ["pages"]:
            db, now = body["parent"]["database_id"], self._now()
            page = {"id": self._id(), "db": db, "seq": next(self._n), "properties": {}, "url": "",
                    "created_time": now, "created_by": {"id": who}}
            self.pages[page["id"]] = page
            return self._write(page, body["properties"], who)
        if part[0] == "pages" and method == "PATCH":
            return self._write(self.pages[part[1]], body["properties"], who)
        self._bad("모르는 요청 %s %s" % (method, path))

    def _add_block(self, parent, b):
        i, kind = self._id(), b["type"]
        block = {"id": i, "type": kind, kind: {"rich_text": self._plain(b[kind]["rich_text"]),
                                               "is_toggleable": b[kind].get("is_toggleable", False)}}
        self.blocks[i] = block
        self.children[i] = []
        self.children[parent].append(block)
        for child in b[kind].get("children") or []:
            self._add_block(i, child)
        return block

    def _write(self, page, props, who):
        schema = self.dbs[page["db"]]
        for name, value in props.items():
            kind = next(iter(value))
            if name not in schema or kind not in schema[name]:
                self._bad("없는 속성 " + name)
            v = value[kind]
            if kind in ("select", "multi_select"):
                names = {o["name"] for o in schema[name][kind]["options"]}
                for o in (v if kind == "multi_select" else [v]):
                    if o["name"] not in names:
                        self._bad("없는 선택지 %s=%s" % (name, o["name"]))
            page["properties"][name] = {kind: self._plain(v) if kind in ("title", "rich_text") else v}
        page["last_edited_time"], page["last_edited_by"] = self._now(), {"id": who}
        return page

    def _match(self, page, f):
        if not f:
            return True
        if "and" in f:
            return all(self._match(page, x) for x in f["and"])
        if "or" in f:
            return any(self._match(page, x) for x in f["or"])
        if "timestamp" in f:
            have, cond = room.parse_iso(page[f["timestamp"]]), f[f["timestamp"]]
            op, want = next(iter(cond.items()))
            want = room.parse_iso(want)
            return {"on_or_after": have >= want, "after": have > want, "before": have < want,
                    "on_or_before": have <= want}[op]
        if f["property"] not in self.dbs[page["db"]]:
            self._bad("없는 속성 " + f["property"])
        kind = next(k for k in f if k != "property")
        value = page["properties"].get(f["property"], {}).get(kind)
        if kind == "select":
            value = (value or {}).get("name")
        elif kind == "rich_text":
            value = "".join(x["plain_text"] for x in value or [])
        elif kind == "checkbox":
            value = bool(value)
        op, want = next(iter(f[kind].items()))
        return {"equals": value == want, "does_not_equal": value != want, "is_empty": not value}[op]
