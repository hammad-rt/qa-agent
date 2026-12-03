"""Jira clients against stubs only: no network, no real Jira."""
import asyncio
import json
import types
import unittest

from agent_tester.preflight import jira as J
from agent_tester.preflight.redmine import TaskBundle

ADF = {"type": "doc", "version": 1, "content": [
    {"type": "paragraph", "content": [{"type": "text", "text": "Checkout shows the fee."}]},
    {"type": "bulletList", "content": [{"type": "listItem", "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": "fee is 5%"}]}]}]}]}


def raw_issue(key="PROJ-1", subtasks=(), parent=None, desc=ADF, comments=()):
    f = {"summary": f"Summary {key}", "description": desc, "project": {"key": key.split("-")[0], "name": "P"},
         "issuetype": {"name": "Story"}, "status": {"name": "To Do"}, "priority": {"name": "High"},
         "subtasks": [{"key": k, "fields": {"summary": s}} for k, s in subtasks],
         "attachment": [{"id": "9", "filename": "spec.png", "content": "https://x/att/9", "mimeType": "image/png"}],
         "comment": {"comments": [{"id": str(i), "body": c, "author": {"displayName": "A"}}
                                  for i, c in enumerate(comments)]},
         "issuelinks": [{"type": {"name": "Relates"}, "outwardIssue": {"key": "PROJ-77"}}],
         "customfield_100": "Given a cart, then the fee shows"}
    if parent:
        f["parent"] = {"key": parent}
    return {"key": key, "fields": f, "names": {"customfield_100": "Acceptance Criteria"}}


class Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body, headers or {}

    def json(self):
        if self._body is None:
            raise ValueError
        return self._body


class FakeHTTP:
    def __init__(self, gets=None, posts=None):
        self.gets, self.posts = list(gets or []), list(posts or [])
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append(("GET", url, params, headers))
        return self.gets.pop(0)

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append(("POST", url, json, headers))
        return self.posts.pop(0)


class Normalize(unittest.TestCase):
    def test_redmine_shape(self):
        i = J.normalize(raw_issue(subtasks=[("PROJ-2", "Test Cases - PROJ-1")], parent="PROJ-0", comments=["hi"]))
        self.assertEqual(i["id"], "PROJ-1")
        self.assertEqual(i["subject"], "Summary PROJ-1")
        self.assertIn("Checkout shows the fee.", i["description"])
        self.assertIn("- fee is 5%", i["description"])
        self.assertIn("Acceptance criteria:\nGiven a cart", i["description"])
        self.assertIn("Attachments: spec.png", i["description"])
        self.assertEqual(i["project"]["id"], "PROJ")
        self.assertEqual(i["parent"], {"id": "PROJ-0"})
        self.assertEqual(i["children"], [{"id": "PROJ-2", "subject": "Test Cases - PROJ-1"}])
        self.assertEqual(i["journals"][0]["notes"], "hi")
        self.assertEqual(i["relations"][0]["issue_to_id"], "PROJ-77")

    def test_plain_string_description_server(self):
        self.assertIn("plain", J.normalize(raw_issue(desc="plain text"))["description"])

    def test_text_to_adf_roundtrip(self):
        self.assertEqual(J.adf_to_text(J.text_to_adf("a\nb")).strip(), "a\nb")

    def test_mode(self):
        self.assertEqual(J.resolve_mode("https://acme.atlassian.net"), "mcp")
        self.assertEqual(J.resolve_mode("https://jira.example.org"), "rest")
        self.assertEqual(J.resolve_mode("https://acme.atlassian.net", "cloud-rest"), "cloud-rest")
        with self.assertRaises(J.JiraError):
            J.resolve_mode("x", "soap")


class Rest(unittest.TestCase):
    def test_server_bearer_v2_and_walker(self):
        http = FakeHTTP(gets=[Resp(200, raw_issue(subtasks=[("PROJ-2", "Test Cases - x")])),
                              Resp(200, raw_issue("PROJ-2", desc="steps", comments=["c2"]))])
        jr = J.JiraRest("https://jira.example.org/", pat="P", session=http)
        b = jr.fetch_task("PROJ-1")
        self.assertIsInstance(b, TaskBundle)
        self.assertEqual(b.test_case_task["id"], "PROJ-2")
        self.assertIn("c2", b.comments)
        m, url, params, headers = http.calls[0]
        self.assertEqual(url, "https://jira.example.org/rest/api/2/issue/PROJ-1")
        self.assertEqual(headers["Authorization"], "Bearer P")
        self.assertTrue(all(c[0] == "GET" for c in http.calls))

    def test_cloud_v3_basic_and_adf_comment(self):
        http = FakeHTTP(posts=[Resp(201, {"id": "1"})])
        jr = J.JiraRest("https://acme.atlassian.net", email="e@x", api_token="t", cloud=True, session=http)
        jr.add_comment("PROJ-1", "line1\nline2")
        m, url, body, headers = http.calls[0]
        self.assertEqual(url, "https://acme.atlassian.net/rest/api/3/issue/PROJ-1/comment")
        self.assertTrue(headers["Authorization"].startswith("Basic "))
        self.assertEqual(body["body"]["type"], "doc")

    def test_get_retries_429_with_retry_after_post_never_retries(self):
        slept = []
        http = FakeHTTP(gets=[Resp(429, None, {"Retry-After": "3"}), Resp(200, {"displayName": "Me"})],
                        posts=[Resp(503)])
        jr = J.JiraRest("https://jira.example.org", pat="P", session=http, sleep=slept.append)
        self.assertIn("Me", jr.test_connection())
        self.assertEqual(slept, [3.0])
        with self.assertRaises(J.JiraError):
            jr.add_comment("PROJ-1", "x")
        self.assertEqual(sum(1 for c in http.calls if c[0] == "POST"), 1)

    def test_errors_are_clear_and_secret_free(self):
        http = FakeHTTP(gets=[Resp(401)])
        jr = J.JiraRest("https://jira.example.org", pat="SECRET-PAT", session=http)
        with self.assertRaises(J.JiraError) as cm:
            jr.issue("PROJ-1")
        self.assertIn("refused access", str(cm.exception))
        self.assertNotIn("SECRET-PAT", str(cm.exception))

    def test_missing_credentials(self):
        with self.assertRaises(J.JiraError):
            J.JiraRest("https://jira.example.org")
        with self.assertRaises(J.JiraError):
            J.JiraRest("https://acme.atlassian.net", cloud=True)


class Content:
    def __init__(self, text):
        self.text = text


class FakeMcpSession:
    def __init__(self, tools, replies):
        self.tools, self.replies, self.calls, self.closed = tools, replies, [], 0

    async def list_tools(self):
        return types.SimpleNamespace(tools=[types.SimpleNamespace(name=n) for n in self.tools])

    async def call_tool(self, name, args):
        self.calls.append((name, args))
        r = self.replies[name if name in self.replies else args.get("name")]
        return types.SimpleNamespace(isError=False, structuredContent=None, content=[Content(json.dumps(r))])


def factory(sess):
    async def f():
        async def close():
            sess.closed += 1
        return sess, close
    return f


class Mcp(unittest.TestCase):
    V2 = ["getJiraIssue", "searchJiraIssuesUsingJql", "createJiraIssue", "execute", "getAccessibleAtlassianResources"]

    def test_issue_via_get_and_comments_via_execute(self):
        s = FakeMcpSession(self.V2, {"getJiraIssue": raw_issue(), "listJiraIssueComments": {"comments": [
            {"id": "1", "body": ADF}]}})
        jm = J.JiraMcp("https://acme.atlassian.net", "e@x", "t", session_factory=factory(s))
        i = jm.issue("PROJ-1")
        self.assertEqual(i["subject"], "Summary PROJ-1")
        self.assertIn("Checkout", i["journals"][0]["notes"])
        self.assertEqual(s.calls[0], ("getJiraIssue", {"cloudId": "https://acme.atlassian.net", "issueIdOrKey": "PROJ-1"}))
        self.assertEqual(s.calls[1][0], "execute")
        self.assertEqual(s.calls[1][1]["name"], "listJiraIssueComments")
        self.assertEqual(s.closed, 1)

    def test_comment_tool_v2_name_and_cloud_id_override(self):
        s = FakeMcpSession(["getJiraIssue", "addOrEditJiraIssueComment"], {"addOrEditJiraIssueComment": {"id": "5"}})
        jm = J.JiraMcp("https://acme.atlassian.net", "e@x", "t", cloud_id="abc-123", session_factory=factory(s))
        jm.add_comment("PROJ-1", "results")
        self.assertEqual(s.calls, [("addOrEditJiraIssueComment",
                                    {"cloudId": "abc-123", "issueIdOrKey": "PROJ-1", "commentBody": "results"})])

    def test_comment_v1_name_still_works(self):
        s = FakeMcpSession(["getJiraIssue", "addCommentToJiraIssue"], {"addCommentToJiraIssue": {"id": "5"}})
        J.JiraMcp("https://acme.atlassian.net", "e@x", "t", session_factory=factory(s)).add_comment("PROJ-1", "r")
        self.assertEqual(s.calls[0][0], "addCommentToJiraIssue")

    def test_never_calls_tools_off_the_allow_list(self):
        s = FakeMcpSession(self.V2, {})
        jm = J.JiraMcp("https://acme.atlassian.net", "e@x", "t", session_factory=factory(s))
        jm.tools = set(self.V2)

        async def go():
            for name, args in (("createJiraIssue", {}), ("execute", {"name": "createJiraIssue"}),
                               ("transitionJiraIssue", {}), ("execute", {"name": "deleteJiraIssue"})):
                with self.assertRaises(J.JiraError):
                    await jm._call(s, name, args)
        asyncio.run(go())
        self.assertEqual(s.calls, [])

    def test_runs_inside_a_running_loop(self):
        s = FakeMcpSession(["getJiraIssue"], {"getJiraIssue": raw_issue()})
        jm = J.JiraMcp("https://acme.atlassian.net", "e@x", "t", session_factory=factory(s))

        async def inside():
            return jm.issue("PROJ-1")
        self.assertEqual(asyncio.run(inside())["id"], "PROJ-1")

    def test_connect_failure_is_one_clear_message(self):
        async def boom():
            raise ConnectionError("x")
        jm = J.JiraMcp("https://acme.atlassian.net", "e@x", "t", session_factory=boom)
        with self.assertRaises(J.JiraError) as cm:
            jm.test_connection()
        self.assertIn("org admin", str(cm.exception))

    def test_make_jira_routes_by_mode(self):
        from agent_tester.config import Settings
        st = types.SimpleNamespace(jira_url="https://acme.atlassian.net", jira_mode="auto", jira_email="e",
                                   jira_api_token="t", jira_pat_token="p", jira_mcp_url=J.MCP_URL, jira_cloud_id="")
        self.assertIsInstance(J.make_jira(st), J.JiraMcp)
        st.jira_url = "https://jira.example.org"
        self.assertIsInstance(J.make_jira(st), J.JiraRest)
        st.jira_mode = "cloud-rest"
        self.assertTrue(J.make_jira(st).cloud)
        st.jira_url = ""
        with self.assertRaises(J.JiraError):
            J.make_jira(st)
        self.assertFalse(Settings.__dataclass_fields__["jira_allow_post"].default)


class Redaction(unittest.TestCase):
    def test_new_secret_names_are_masked(self):
        from agent_tester import redact
        for n in ("JIRA_API_TOKEN", "JIRA_PAT_TOKEN"):
            self.assertTrue(any(h in n for h in redact.SECRET_ENV_HINTS))


if __name__ == "__main__":
    unittest.main()
