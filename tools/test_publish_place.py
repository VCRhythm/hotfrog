"""Offline tests for publish_place.py: python -m unittest discover -s tools -p "test_*.py" """

from __future__ import annotations

import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import publish_place as pp  # noqa: E402
from test_rbx_binary import PLACE_FILE, place as test_place  # noqa: E402

BUILD = b"<roblox!build"
WANT = (["RS/Shared"], [("RS/Shared", "Folder", ""), ("RS/Shared/A", "ModuleScript", "new")], {})
GOOD = WANT[1] + [("Workspace/Baseplate", "Part", "")]


class Answer:
    def __init__(self, status: int, body: dict | None = None, text: str = ""):
        self.status_code, self.ok, self.text, self._body = status, status < 400, text, body

    def json(self):
        return self._body


class Comparisons(unittest.TestCase):
    def test_missing_extra_stale_duplicate_and_class_are_named(self):
        want = [("a", "Script", "1"), ("b", "Script", "1"), ("c", "Script", "1"), ("d", "Script", "1")]
        got = [("b", "Script", "2"), ("c", "Script (disabled)", "1"), ("d", "Script", "1"), ("d", "Script", "1"),
               ("e", "Script", "1")]
        lines = pp.diff_items(want, got, "missing", "extra")
        self.assertEqual([x.split(" ")[:3] for x in lines], [
            ["missing:", "a", "[Script]"], ["different", "source:", "b"], ["different:", "c", "is"],
            ["different:", "d", "is"], ["extra:", "e", "[Script]"]])
        self.assertEqual(pp.diff_items(want, want, "missing", "extra"), [])

    def test_props(self):
        want = {"p": {"Size": [0.1, 2, 3], "Anchored": True, "Color": [0.85, 0.25, 0.1], "@Sprite": "a/b"}}
        got = {"p": {"Size": [0.10000000149, 2, 3], "Anchored": True, "Color": [0.847, 0.247, 0.098],
                     "@Sprite": "a\\x2Fb"}}
        self.assertEqual(pp.diff_props(want, got), [])
        got["p"] |= {"Anchored": False, "Size": [0.2, 2, 3]}
        self.assertEqual(len(pp.diff_props(want, got)), 2)
        self.assertEqual(len(pp.diff_props(want, {})), 4)

    def test_only_the_ignored_machine_local_file_may_be_dirty(self):
        local = pp.MACHINE_LOCAL
        self.assertEqual(pp.dirty_files(f"!! {local}\0"), [])
        self.assertEqual(pp.dirty_files(f" M {local}\0?? src/new.luau\0!! src/x.rbxl\0"),
                         [local, "src/new.luau", "src/x.rbxl"])

    def test_source_hash_ignores_line_endings_only(self):
        self.assertEqual(pp.source_hash(b"a\r\nb"), pp.source_hash(b"a\nb"))
        self.assertNotEqual(pp.source_hash(b"a\nb"), pp.source_hash(b"a\nb "))


class Publish(unittest.TestCase):
    """The whole command against a pretend Roblox where version 30 is live and 31 is saved."""

    def publish(self, *extra, posts=(), items=None, live_items=None, dirty=(), servers=((),), back=BUILD,
                lands=(), heads=(b"abc123",), lives=(30,)):
        """posts: answers to the upload; lands: numbers of the tries that publish version 32; heads, lives:
        HEAD and the live version at each look before the upload, the last one repeating."""
        state = {"live": 30, "posts": [], "restarts": 0}
        answers, server_pages, heads, lives = list(posts), list(servers), list(heads), list(lives)

        def published(_key):
            if state["posts"]:
                return [state["live"]]
            return [lives.pop(0) if len(lives) > 1 else lives[0]]

        def post(url, **kw):
            if url.endswith(":restartServers"):
                state["restarts"] += 1
                state["restart_body"] = kw["json"]
                return Answer(200, {})
            state["posts"].append(kw["data"])
            if len(state["posts"]) in lands:
                state["live"] = 32
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        def read(_key, version, _wanted):
            return (live_items or GOOD) if version == 30 else (items or GOOD), {}

        def running(_key):
            if isinstance(server_pages[0], Exception):
                raise server_pages[0]
            page = server_pages.pop(0) if len(server_pages) > 1 else server_pages[0]
            return [{"placeVersion": v} for v in page], len(page)

        out = io.StringIO()
        with mock.patch.multiple(
            pp, git=lambda *a, **k: heads.pop(0) if len(heads) > 1 else heads[0], scope_refusals=lambda k: [],
            uncommitted=lambda: list(dirty), published_versions=published, expected=lambda: WANT,
            read_version=read, servers=running,
            download=lambda k, v: back if v == 32 else BUILD,
        ), mock.patch.object(pp.luau_exec, "load_api_key", lambda: "k"), \
                mock.patch.object(pp.requests, "post", post), mock.patch.object(pp.time, "sleep"), \
                mock.patch.object(pp, "RESTART_WAIT", 0), contextlib.redirect_stdout(out):
            state["code"] = pp.main(["--source-version", "31", "--publish", "--confirm", str(pp.PLACE),
                                     "--owner-request", "push live", *extra])
        state["out"] = out.getvalue()
        return state

    def test_publishes_then_restarts_old_servers(self):
        s = self.publish(posts=[Answer(200, {"versionNumber": 32})], lands=[1], servers=([30], [32]))
        self.assertEqual((s["code"], s["posts"], s["restarts"]), (0, [BUILD], 1), s["out"])
        self.assertEqual(s["restart_body"], {"placeIds": [pp.PLACE], "closeAllVersions": False,
                                             "bleedOffServers": False})
        self.assertIn("Previous version: 30", s["out"])

    def test_refusals_upload_nothing(self):
        stale = [("RS/Shared", "Folder", ""), ("RS/Shared/A", "ModuleScript", "old"), GOOD[2]]
        for case in ({"items": stale}, {"dirty": ["src/x.luau"]}, {"items": GOOD[:2]}):
            s = self.publish(**case)
            self.assertEqual((s["code"], s["posts"], s["restarts"]), (1, [], 0), s["out"])
            self.assertIn("Live is still v30", s["out"])

    def test_place_changes_need_a_reason_and_code_changes_cannot_be_accepted(self):
        ok = [Answer(200, {"versionNumber": 32})]
        self.assertEqual(self.publish("--accept-place-changes", "why", items=GOOD[:2], posts=ok, lands=[1])["code"], 0)
        stale = [("RS/Shared", "Folder", "")]
        self.assertEqual(self.publish("--accept-place-changes", "why", items=stale)["posts"], [])

    def test_busy_is_retried_and_a_dropped_try_that_landed_is_not_sent_again(self):
        ok = Answer(200, {"versionNumber": 32})
        s = self.publish(posts=[Answer(503, text="busy"), ok], lands=[2])
        self.assertEqual((s["code"], len(s["posts"])), (0, 2), s["out"])
        s = self.publish(posts=[pp.requests.ConnectionError("dropped")], lands=[1])
        self.assertEqual((s["code"], len(s["posts"])), (0, 1), s["out"])

    def test_a_refused_upload_is_not_retried(self):
        s = self.publish(posts=[Answer(403, text="no")])
        self.assertEqual((s["code"], len(s["posts"]), s["restarts"]), (1, 1, 0))
        self.assertIn("NOT CONFIRMED LIVE", s["out"])

    def test_wrong_bytes_live_stops_before_the_restart(self):
        s = self.publish(posts=[Answer(200, {"versionNumber": 32})], lands=[1], back=b"<roblox!other")
        self.assertEqual((s["code"], s["restarts"]), (1, 0))
        self.assertIn("NOT VERIFIED", s["out"])

    def test_a_server_left_on_the_old_version_fails(self):
        s = self.publish(posts=[Answer(200, {"versionNumber": 32})], lands=[1], servers=([30],))
        self.assertEqual(s["code"], 1)
        self.assertIn("NOT confirmed", s["out"])

    def test_head_or_live_changed_during_the_checks_uploads_nothing(self):
        for case in ({"heads": (b"abc123", b"def456")}, {"lives": (30, 31)}):
            s = self.publish(posts=[Answer(200, {"versionNumber": 32})], lands=[1], **case)
            self.assertEqual((s["code"], s["posts"], s["restarts"]), (1, [], 0), s["out"])
            self.assertIn("changed during the checks", s["out"])

    def test_an_unexpected_error_after_the_upload_still_says_what_is_live(self):
        ok = Answer(200, {"versionNumber": 32})
        s = self.publish(posts=[ValueError("odd")])
        self.assertEqual((s["code"], len(s["posts"])), (1, 1))
        self.assertIn("NOT CONFIRMED LIVE. Before this run v30", s["out"])
        with mock.patch.object(pp, "code_problems", side_effect=[[], KeyError("odd")]):
            s = self.publish(posts=[ok], lands=[1])
        self.assertEqual((s["code"], s["restarts"]), (1, 0))
        self.assertIn("NOT VERIFIED", s["out"])
        s = self.publish(posts=[ok], lands=[1], servers=(KeyError("odd"),))
        self.assertEqual(s["code"], 1)
        self.assertIn(f"NOT confirmed closed. Finish with: {pp.RESTART_COMMAND}", s["out"])

    def test_live_changes_need_the_place_id_and_the_owners_words(self):
        for argv in (["--source-version", "31", "--publish", "--owner-request", "x"],
                     ["--source-version", "31", "--publish", "--confirm", str(pp.PLACE)],
                     ["--publish", "--check-live"], ["--restart-servers"], ["--build-from-live", "--save"],
                     ["--check-live", "--save", "--confirm", str(pp.PLACE)]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                pp.main(argv)


class CheckLive(unittest.TestCase):
    def check(self, items, servers):
        out = io.StringIO()
        with mock.patch.multiple(
            pp, git=lambda *a, **k: b"abc123", published_versions=lambda k: [30], expected=lambda: WANT,
            read_version=lambda *a: (items, {}), servers=mock.Mock(side_effect=servers),
        ), mock.patch.object(pp.luau_exec, "load_api_key", lambda: "k"), contextlib.redirect_stdout(out):
            return pp.main(["--check-live"]), out.getvalue()

    def test_exit_codes(self):
        new, old, unknown = ([([{"placeVersion": v}], 1)] for v in (30, 29, None))
        self.assertEqual(self.check(GOOD, new)[0], 0)
        self.assertEqual(self.check(GOOD, [([], 0)])[0], 0)
        for servers in (old, unknown, pp.PublishError("down"), KeyError("odd"), pp.requests.ConnectionError("x")):
            code, out = self.check(GOOD, servers)
            self.assertEqual(code, 4, out)
            self.assertIn(pp.RESTART_COMMAND, out)
        for servers in (new, old, pp.PublishError("down")):
            self.assertEqual(self.check(GOOD[:1], servers)[0], 3)


class BuildFromLive(unittest.TestCase):
    """--build-from-live against a pretend Roblox where version 30 is live and PLACE_FILE is its content."""

    OLD = [("RS/Shared", "Folder", ""), ("RS/Shared/A", "ModuleScript", pp.source_hash(b"return 1")),
           ("RS/Shared/B", "ModuleScript", pp.source_hash(b"return 2")),
           ("RS/Shared/Main", "Script", pp.source_hash(b"print('other')"))]
    TEXTS = {"RS/Shared/A": b"return 'new'", "RS/Shared/B": b"return 2", "RS/Shared/Main": b"print('other')"}

    def build(self, *argv, head=None, posts=(), lands=(), dirty=(), back=None, publishes=False, newer=None,
              heads=(b"abc123",), meanwhile=None):
        """newer: the bytes of a saved version 31; meanwhile: a version that appears during the checks."""
        want = head or [i if i[1] == "Folder" else (i[0], i[1], pp.source_hash(self.TEXTS[i[0]])) for i in self.OLD]
        s = {"posts": [], "kinds": [], "versions": [(30, True), (29, False)], "files": {30: PLACE_FILE}}
        answers, heads = list(posts), list(heads)
        if newer:
            s["versions"].insert(0, (31, False))
            s["files"][31] = newer

        def expected(texts):
            texts.update(self.TEXTS)
            if meanwhile:
                s["versions"].insert(0, meanwhile)
            return ["RS/Shared"], want, {}

        def post(url, params, data, **_):
            s["posts"].append(data)
            s["kinds"].append(params["versionType"])
            if len(s["posts"]) in lands:
                s["versions"].insert(0, (31, publishes))
                s["files"][31] = back or data
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        out = io.StringIO()
        with mock.patch.multiple(
            pp, git=lambda *a, **k: heads.pop(0) if len(heads) > 1 else heads[0], scope_refusals=lambda k: [],
            uncommitted=lambda: list(dirty), all_versions=lambda k: list(s["versions"]), expected=expected,
            download=lambda k, v: s["files"][v],
            read_version=lambda *a: (self.OLD + [("Workspace/Baseplate", "Part", "")], {}),
        ), mock.patch.object(pp.luau_exec, "load_api_key", lambda: "k"), \
                mock.patch.object(pp.requests, "post", post), mock.patch.object(pp.time, "sleep"), \
                contextlib.redirect_stdout(out):
            s["code"] = pp.main(["--build-from-live", *argv])
        s["out"] = out.getvalue()
        return s

    SAVE = ("--save", "--confirm", str(pp.PLACE))
    OK = Answer(200, {"versionNumber": 31})

    def test_dry_run_names_the_script_and_sends_nothing(self):
        s = self.build()
        self.assertEqual((s["code"], s["posts"]), (0, []), s["out"])
        self.assertIn("would change: 1\n    RS/Shared/A\n", s["out"])

    def test_save_never_publishes(self):
        s = self.build(*self.SAVE, posts=[self.OK], lands=[1])
        self.assertEqual((s["code"], s["kinds"]), (0, ["Saved"]), s["out"])
        self.assertEqual([x.source for x in pp.rbx_binary.scripts(s["posts"][0])],
                         [b"return 'new'", b"return 2", b"print('other')"])
        self.assertIn("--source-version 31", s["out"])

    def test_structural_differences_and_dirty_files_refuse(self):
        folder, a, *rest = self.OLD
        for head in ([folder, *rest], [*self.OLD, ("RS/Shared/New", "ModuleScript", "x")],
                     [folder, (a[0], "Script", a[2]), *rest], [folder, ("RS/Shared/Renamed", *a[1:]), *rest]):
            s = self.build(*self.SAVE, head=head)
            self.assertEqual((s["code"], s["posts"]), (1, []), s["out"])
            self.assertIn("Use the Studio route", s["out"])
        self.assertEqual(self.build(*self.SAVE, dirty=["src/x.luau"])["posts"], [])

    def test_a_newer_version_from_studio_refuses(self):
        for newer in (test_place(second=b"C"), b"<roblox!other"):
            for argv in ((), self.SAVE):
                for head in (None, self.OLD):
                    s = self.build(*argv, newer=newer, head=head)
                    self.assertEqual((s["code"], s["posts"]), (1, []), s["out"])
                    self.assertIn("version 31 is newer than live v30 and this tool did not make it", s["out"])

    def test_a_newer_version_from_this_tool(self):
        path = pp.rbx_binary.scripts(PLACE_FILE)[0].path
        same = pp.rbx_binary.replace_sources(PLACE_FILE, {path: self.TEXTS["RS/Shared/A"]})
        for argv in ((), self.SAVE):
            s = self.build(*argv, newer=same)
            self.assertEqual((s["code"], s["posts"]), (0, []), s["out"])
            self.assertIn("--source-version 31", s["out"])
        older_head = pp.rbx_binary.replace_sources(PLACE_FILE, {path: b"return 'earlier commit'"})
        self.assertEqual(self.build(newer=older_head)["code"], 0)

    def test_a_script_edit_packed_by_roblox_is_not_this_tools(self):
        header, chunks = pp.rbx_binary.split(PLACE_FILE)
        index = pp.rbx_binary.scripts(PLACE_FILE)[0].chunk
        payload = chunks[index].payload().replace(b"return 1", b"return 9")
        packed = pp.rbx_binary._codec("zstd").ZstdCompressor(level=1, write_checksum=True).compress(payload)
        raw = pp.rbx_binary.CHUNK.pack(b"PROP", len(packed), len(payload), 0) + packed
        edited = header + b"".join(raw if i == index else c.raw for i, c in enumerate(chunks))
        self.assertEqual(pp.rbx_binary.scripts(edited)[0].source, b"return 9")
        self.assertFalse(pp.tool_made(PLACE_FILE, edited))

    def test_head_or_versions_changed_during_the_checks_saves_nothing(self):
        for case in ({"heads": (b"abc123", b"def456")}, {"meanwhile": (31, True)}, {"meanwhile": (31, False)}):
            s = self.build(*self.SAVE, posts=[self.OK], **case)
            self.assertEqual((s["code"], s["posts"]), (1, []), s["out"])
            self.assertIn("changed during the checks", s["out"])

    def test_an_unexpected_error_after_the_save_says_what_is_live(self):
        s = self.build(*self.SAVE, posts=[ValueError("odd")])
        self.assertEqual((s["code"], len(s["posts"])), (1, 1))
        self.assertIn("NOT CONFIRMED SAVED. This run publishes nothing; v30 was live", s["out"])
        s = self.build(*self.SAVE, posts=[self.OK])  # accepted, but reading version 31 back is a KeyError
        self.assertEqual(s["code"], 1)
        self.assertIn("NOT VERIFIED", s["out"])

    def test_nothing_to_build(self):
        s = self.build(*self.SAVE, head=self.OLD)
        self.assertEqual((s["code"], s["posts"]), (0, []), s["out"])

    def test_a_dropped_save_that_landed_is_not_sent_again(self):
        s = self.build(*self.SAVE, posts=[pp.requests.ConnectionError("dropped")], lands=[1])
        self.assertEqual((s["code"], len(s["posts"])), (0, 1), s["out"])
        s = self.build(*self.SAVE, posts=[Answer(503, text="busy"), self.OK], lands=[2])
        self.assertEqual((s["code"], len(s["posts"])), (0, 2), s["out"])

    def test_other_bytes_or_a_changed_live_version_is_not_verified(self):
        for case in ({"back": b"<roblox!other"}, {"publishes": True}):
            s = self.build(*self.SAVE, posts=[self.OK], lands=[1], **case)
            self.assertEqual(s["code"], 1)
            self.assertIn("NOT VERIFIED", s["out"])


if __name__ == "__main__":
    unittest.main()
