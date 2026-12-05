import json
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from scripts.profile_stats import (
    END, START, HISTORICAL_AUTHOR_EMAILS, ADDITIONAL_AUTHOR_IDS, GitHub, HTTPError, StatsError,
    collect, collect_repository, render_card, replace_stats, update,
)


def sha(number):
    return f"{number:040x}"


def commit(number, author=7):
    return {"sha": sha(number), "author": {"id": f"USER_{author}"}}


class FixtureAPI(GitHub):
    def __init__(self, data):
        super().__init__()
        self.data = data
        self.calls = []

    def get(self, endpoint, **params):
        self.calls.append((endpoint, params))
        if endpoint == "user":
            return {"id": 7, "node_id": "USER_7", "login": "dahangda"}
        if params.get("author") in HISTORICAL_AUTHOR_EMAILS["dahangda"]:
            items = self.data.get((endpoint, params.get("sha"), params["author"]), [])
        else:
            items = self.data[(endpoint, params.get("sha"))]
        if isinstance(items, Exception):
            raise items
        offset = (params["page"] - 1) * params["per_page"]
        return items[offset:offset + params["per_page"]]

    def graphql(self, query, variables):
        self.calls.append(("graphql", variables.copy()))
        self.requests += 1
        endpoint = f"repos/{variables['owner']}/{variables['name']}/commits"
        repository = {}
        for key, head in variables.items():
            if not key.endswith("Head"):
                continue
            alias = key[:-4]
            obj = {}
            identities = [key[len(alias):-len("After")] for key in variables
                          if key.startswith(alias) and key.endswith("After")]
            for identity in identities:
                cursor_name = f"{alias}{identity}After"
                if cursor_name not in variables:
                    continue
                if identity == "account":
                    items = self.data[(endpoint, head)]
                elif identity.startswith("account"):
                    items = self.data.get((endpoint, head, variables["user" + identity[len("account"):]]), [])
                else:
                    items = []
                    for email in variables["emails"]:
                        page = self.data.get((endpoint, head, email), [])
                        if isinstance(page, Exception):
                            raise page
                        items.extend(page)
                if isinstance(items, Exception):
                    raise items
                offset = int(variables[cursor_name] or 0)
                nodes = [{"oid": c["sha"], "author": {
                    "user": c.get("author"),
                    "email": ((c.get("commit") or {}).get("author") or {}).get("email"),
                }} for c in items[offset:offset + 100]]
                obj[identity] = {"nodes": nodes, "pageInfo": {
                    "hasNextPage": offset + 100 < len(items), "endCursor": str(offset + 100)}}
            repository[alias] = obj
        return {"repository": repository}


def fixture():
    return FixtureAPI({
        ("user/repos", None): [
            {"id": 1, "full_name": "owner/public", "private": False},
            {"id": 2, "full_name": "org/private", "private": True},
            {"id": 3, "full_name": "owner/fork", "fork": True},
            {"id": 4, "full_name": "owner/empty"},
        ],
        ("repos/owner/public/branches", None): [
            {"name": "main", "commit": {"sha": sha(10)}},
            {"name": "feature/not-merged", "commit": {"sha": sha(11)}},
        ],
        ("repos/org/private/branches", None): [{"commit": {"sha": sha(12)}}],
        ("repos/owner/fork/branches", None): [
            {"commit": {"sha": sha(10)}}, {"commit": {"sha": sha(13)}}],
        ("repos/owner/empty/branches", None): [],
        ("repos/owner/public/commits", sha(10)): [commit(1)],
        ("repos/owner/public/commits", sha(11)): [commit(2), commit(1)],
        ("repos/org/private/commits", sha(12)): [commit(3)],
        ("repos/owner/fork/commits", sha(13)): [commit(4), commit(2), commit(1)],
    })


class CollectionTests(unittest.TestCase):
    def setUp(self):
        identities = patch.dict(ADDITIONAL_AUTHOR_IDS, {"dahangda": ("USER_8",)})
        identities.start()
        self.addCleanup(identities.stop)

    def test_feature_private_and_fork_commits_count_once(self):
        api = fixture()
        self.assertEqual(collect(api, "dahangda"), {"commits": 4, "repositories": 4, "branches": 5, "unavailable_repositories": 0})
        self.assertIn(("user/repos", {"per_page": 100, "page": 1, "visibility": "all",
                       "affiliation": "owner,collaborator,organization_member",
                       "sort": "full_name", "direction": "asc"}), api.calls)
        requests = [params for path, params in api.calls if path == "graphql"]
        self.assertEqual(len(requests), 3)  # Batch heads and identities; reuse shared fork history.
        self.assertTrue(all(params["user"] == "USER_7" and
                            params["emails"] == list(HISTORICAL_AUTHOR_EMAILS["dahangda"])
                            for params in requests))
        self.assertIn(sha(11), [value for params in requests for key, value in params.items() if key.endswith("Head")])

    def test_historical_emails_include_unlinked_commits_and_deduplicate(self):
        api = fixture()
        company, old_email = HISTORICAL_AUTHOR_EMAILS["dahangda"][:2]
        def historical(number, email, linked=False):
            return {"sha": sha(number), "author": {"id": "USER_7"} if linked else None,
                    "commit": {"author": {"name": "mac", "email": email}}}
        api.data[("repos/owner/public/commits", sha(11), company)] = [
            historical(1, company, linked=True), historical(5, company)]
        api.data[("repos/org/private/commits", sha(12), company)] = [historical(5, company)]
        api.data[("repos/owner/fork/commits", sha(13), old_email)] = [historical(6, old_email)]
        self.assertEqual(collect(api, "dahangda")["commits"], 6)

    def test_historical_email_queries_paginate(self):
        api = fixture()
        email = HISTORICAL_AUTHOR_EMAILS["dahangda"][0]
        api.data[("repos/org/private/commits", sha(12), email)] = [
            {"sha": sha(n), "author": None, "commit": {"author": {"email": email}}}
            for n in range(1000, 1101)]
        self.assertEqual(collect(api, "dahangda")["commits"], 105)

    def test_account_and_email_histories_finish_independently(self):
        api = fixture()
        email = HISTORICAL_AUTHOR_EMAILS["dahangda"][0]
        api.data[("repos/org/private/commits", sha(12))] = [commit(n) for n in range(1000, 1201)]
        api.data[("repos/org/private/commits", sha(12), email)] = [
            {"sha": sha(n), "author": None, "commit": {"author": {"email": email}}}
            for n in range(2000, 2101)]
        self.assertEqual(collect(api, "dahangda")["commits"], 305)
        requests = [params for path, params in api.calls
                    if path == "graphql" and params.get("h0Head") == sha(12)]
        self.assertEqual(len(requests), 3)
        self.assertEqual([("h0accountAfter" in p, "h0emailsAfter" in p) for p in requests],
                         [(True, True), (True, True), (True, False)])

    def test_many_heads_do_not_multiply_requests_by_author_identities(self):
        # The old three-queries-per-head implementation needs 4,503 history
        # requests here, exhausting its 4,500 budget before the scan completes.
        heads = [sha(n) for n in range(1000, 2501)]
        data = {("user/repos", None): [{"id": 1, "full_name": "owner/repo"}],
                ("repos/owner/repo/branches", None): [{"commit": {"sha": h}} for h in heads]}
        data.update({("repos/owner/repo/commits", h): [commit(1)] for h in heads})
        api = FixtureAPI(data)
        self.assertEqual(collect(api, "dahangda")["commits"], 1)
        self.assertEqual(api.requests, 301)

    def test_heads_with_different_history_lengths_finish_independently(self):
        api = fixture()
        email = HISTORICAL_AUTHOR_EMAILS["dahangda"][0]
        api.data[("repos/owner/public/commits", sha(11))] = [commit(n) for n in range(1000, 1201)]
        api.data[("repos/owner/public/commits", sha(10), email)] = [
            {"sha": sha(n), "author": None, "commit": {"author": {"email": email}}}
            for n in range(2000, 2101)]
        self.assertEqual(collect(api, "dahangda")["commits"], 306)
        requests = [params for path, params in api.calls
                    if path == "graphql" and params["name"] == "public"]
        self.assertEqual(len(requests), 3)
        self.assertNotIn("h0accountAfter", requests[1])
        self.assertNotIn("h0Head", requests[2])
        self.assertEqual(requests[2]["h1accountAfter"], "200")

    def test_invalid_historical_identity_or_query_failure_preserves_readme(self):
        email = HISTORICAL_AUTHOR_EMAILS["dahangda"][0]
        bad_results = [
            [{"sha": sha(5), "author": None}],
            [{"sha": sha(5), "author": None, "commit": {
                "author": {"name": "yanhang", "email": "someone@example.com"},
                "committer": {"email": email}}}],
            [{"sha": sha(5), "author": {"id": 8},
              "commit": {"author": {"email": email}}}],
            HTTPError(403),
        ]
        for result in bad_results:
            with self.subTest(result=result), tempfile.TemporaryDirectory() as directory:
                api = fixture()
                api.data[("repos/org/private/commits", sha(12), email)] = result
                readme = Path(directory) / "README.md"
                original = START + "previous valid count" + END
                readme.write_text(original)
                with self.assertRaises(StatsError):
                    update(api, "dahangda", readme)
                self.assertEqual(readme.read_text(), original)

    def test_historical_emails_are_not_used_for_another_account(self):
        api = fixture()
        collect_repository(api, "owner/public", "another-user", "USER_7", set())
        requests = [params for path, params in api.calls if path == "graphql"]
        self.assertTrue(requests)
        self.assertTrue(all("emails" not in params for params in requests))
        self.assertTrue(all("user1" not in params for params in requests))

    def test_secondary_account_and_company_email_deduplicate_across_branches(self):
        api = fixture()
        email = "yanhang@dinoai.ai"
        linked = {**commit(5, author=8), "commit": {"author": {"email": email}}}
        for head in (sha(10), sha(11)):
            api.data[("repos/owner/public/commits", head, "USER_8")] = [linked]
        api.data[("repos/org/private/commits", sha(12), "USER_8")] = [linked]
        api.data[("repos/org/private/commits", sha(12), email)] = [
            linked, {"sha": sha(6), "author": None, "commit": {"author": {"email": email}}}]
        self.assertEqual(collect(api, "dahangda")["commits"], 6)
        requests = [params for path, params in api.calls if path == "graphql"]
        self.assertEqual(len(requests), 3)
        self.assertTrue(all(p["user1"] == "USER_8" for p in requests))

    def test_secondary_account_paginates_after_other_filters_finish(self):
        api = fixture()
        api.data[("repos/org/private/commits", sha(12), "USER_8")] = [
            commit(n, author=8) for n in range(1000, 1201)]
        self.assertEqual(collect(api, "dahangda")["commits"], 205)
        requests = [params for path, params in api.calls
                    if path == "graphql" and params.get("h0Head") == sha(12)]
        self.assertEqual(len(requests), 3)
        self.assertEqual(requests[2]["h0account1After"], "200")
        self.assertNotIn("user", requests[1])
        self.assertNotIn("emails", requests[1])
        self.assertEqual(requests[1]["user1"], "USER_8")

    def test_hidden_secondary_account_requires_confirmed_author_email(self):
        for email in ("yanhang@dinoai.ai", "YANHANG@DINOAI.AI", "someone@example.com", None):
            with self.subTest(email=email):
                api = fixture()
                api.data[("repos/org/private/commits", sha(12), "USER_8")] = [
                    {"sha": sha(5), "author": None, "commit": {"author": {"email": email}}}]
                if email and email.casefold() == "yanhang@dinoai.ai":
                    self.assertEqual(collect(api, "dahangda")["commits"], 5)
                else:
                    with self.assertRaises(StatsError):
                        collect(api, "dahangda")

    def test_unconfirmed_account_with_company_email_preserves_existing_cards(self):
        email = "yanhang@dinoai.ai"
        for identity in ("USER_8", email):
            with self.subTest(identity=identity), tempfile.TemporaryDirectory() as directory:
                readme = Path(directory) / "README.md"
                readme.write_text(START + END)
                update(fixture(), "dahangda", readme)
                paths = [readme, *sorted((readme.parent / "profile").glob("*.svg"))]
                before = [path.read_bytes() for path in paths]
                api = fixture()
                api.data[("repos/org/private/commits", sha(12), identity)] = [
                    {**commit(5, author=9), "commit": {"author": {"email": email}}}]
                with self.assertRaises(StatsError):
                    update(api, "dahangda", readme)
                self.assertEqual([path.read_bytes() for path in paths], before)

    def test_pagination_for_repositories_branches_and_commits(self):
        repos = [{"id": n, "full_name": f"owner/repo{n}"} for n in range(101)]
        data = {("user/repos", None): repos}
        for repo in repos:
            data[(f"repos/{repo['full_name']}/branches", None)] = []
        data[("repos/owner/repo100/branches", None)] = [
            {"commit": {"sha": sha(n)}} for n in range(1000, 1101)]
        for n in range(1000, 1101):
            data[("repos/owner/repo100/commits", sha(n))] = []
        data[("repos/owner/repo100/commits", sha(1100))] = [commit(n) for n in range(201)]
        self.assertEqual(collect(FixtureAPI(data), "dahangda"),
                         {"commits": 201, "repositories": 101, "branches": 101, "unavailable_repositories": 0})

    def test_wrong_owner_and_unverified_author_fail(self):
        with self.assertRaises(StatsError):
            collect(fixture(), "another-user")
        for author in ({"id": 8}, None):
            api = fixture()
            api.data[("repos/org/private/commits", sha(12))] = [{"sha": sha(3), "author": author}]
            with self.assertRaises(StatsError):
                collect(api, "dahangda")

    def test_failure_after_partial_scan_preserves_readme(self):
        api = fixture()
        api.data[("repos/org/private/commits", sha(12))] = StatsError("Request failed")
        with tempfile.TemporaryDirectory() as directory:
            readme = Path(directory) / "README.md"
            original = f"profile\n{START}\nprevious valid count\n{END}\nfooter"
            readme.write_text(original)
            with self.assertRaises(StatsError):
                update(api, "dahangda", readme)
            self.assertEqual(readme.read_text(), original)

    def test_blocked_repo_is_excluded_and_recorded(self):
        api = fixture()
        api.data[("repos/org/private/commits", sha(12))] = HTTPError(451)
        result = collect(api, "dahangda")
        self.assertEqual(result["commits"], 3)
        self.assertEqual(result["unavailable_repositories"], 1)
        text = replace_stats(START + END, result["commits"])
        self.assertIn('alt="GitHub 全分支提交 · 3 次"', text)
        for status in (403, 404, 409, 429, 500):
            api = fixture()
            api.data[("repos/org/private/commits", sha(12))] = HTTPError(status)
            with self.assertRaises(HTTPError):
                collect(api, "dahangda")

    def test_blocked_repo_partial_commits_are_discarded(self):
        api = fixture()
        api.data[("repos/org/private/branches", None)].insert(0, {"commit": {"sha": sha(20)}})
        api.data[("repos/org/private/commits", sha(20))] = [commit(99)]
        api.data[("repos/org/private/commits", sha(12))] = HTTPError(451)
        self.assertEqual(collect(api, "dahangda")["commits"], 3)

    def test_dry_run_and_idempotent_publish(self):
        with tempfile.TemporaryDirectory() as directory:
            readme = Path(directory) / "README.md"
            original = f"profile\n{START}\nold\n{END}\nfooter"
            readme.write_text(original)
            update(fixture(), "dahangda", readme, dry_run=True)
            self.assertEqual(readme.read_text(), original)
            self.assertFalse((readme.parent / "profile").exists())
            update(fixture(), "dahangda", readme)
            published = readme.read_text()
            self.assertIn("全分支提交 · 4 次", published)
            self.assertTrue(published.startswith(f"profile\n{START}"))
            self.assertTrue(published.endswith(f"{END}\nfooter"))
            self.assertNotIn("org/private", published)
            cards = [readme.parent / "profile" / f"commits-{theme}.svg"
                     for theme in ("light", "dark")]
            snapshots = [(card.read_text(), card.stat().st_mtime_ns) for card in cards]
            for svg, _ in snapshots:
                self.assertIn("全分支提交：4 次", svg)
            update(fixture(), "dahangda", readme)
            self.assertEqual(readme.read_text(), published)
            self.assertEqual([(card.read_text(), card.stat().st_mtime_ns) for card in cards], snapshots)

    def test_changed_count_updates_both_cards_and_readme(self):
        with tempfile.TemporaryDirectory() as directory:
            readme = Path(directory) / "README.md"
            readme.write_text(START + END)
            update(fixture(), "dahangda", readme)
            api = fixture()
            api.data[("repos/org/private/commits", sha(12))].append(commit(5))
            update(api, "dahangda", readme)
            self.assertIn('alt="GitHub 全分支提交 · 5 次"', readme.read_text())
            for theme in ("light", "dark"):
                svg = (readme.parent / "profile" / f"commits-{theme}.svg").read_text()
                self.assertIn("全分支提交：5 次", svg)
                self.assertIn(f"commits-{theme}.svg?v=5", readme.read_text())

    def test_scan_failure_preserves_existing_cards(self):
        with tempfile.TemporaryDirectory() as directory:
            readme = Path(directory) / "README.md"
            readme.write_text(START + END)
            update(fixture(), "dahangda", readme)
            paths = [readme, *sorted((readme.parent / "profile").glob("*.svg"))]
            before = [path.read_bytes() for path in paths]
            api = fixture()
            api.data[("repos/org/private/commits", sha(12))] = HTTPError(403)
            with self.assertRaises(StatsError):
                update(api, "dahangda", readme)
            self.assertEqual([path.read_bytes() for path in paths], before)

    def test_invalid_markers_rejected(self):
        for content in ("no markers", END + START, START + START + END):
            with self.assertRaises(StatsError):
                replace_stats(content, 10)


class CardTests(unittest.TestCase):
    def test_cards_are_valid_accessible_svg_with_matching_counts(self):
        ns = {"svg": "http://www.w3.org/2000/svg"}
        for count in (0, 763, 123456):
            for theme, background in (("light", "#ffffff"), ("dark", "#0d1117")):
                with self.subTest(count=count, theme=theme):
                    root = ET.fromstring(render_card(count, theme))
                    self.assertEqual(root.attrib["viewBox"], "0 0 340 128")
                    self.assertEqual(root.attrib["role"], "img")
                    self.assertEqual(root.find("svg:desc", ns).text,
                                     f"GitHub 全分支提交：{count:,} 次")
                    self.assertEqual(root.find("svg:rect", ns).attrib["fill"], background)
                    self.assertEqual(root.findall(".//svg:text", ns)[-1].text, f"{count:,}")
                    self.assertIsNone(root.find(".//svg:script", ns))


class TransportTests(unittest.TestCase):
    @patch("scripts.profile_stats.time.sleep")
    @patch("scripts.profile_stats.subprocess.run")
    def test_transient_failures_retry_same_query_and_count_attempts(self, run, sleep):
        run.side_effect = [
            subprocess.CompletedProcess([], 1, '', 'Post "https://api.github.com/graphql": EOF\n'),
            subprocess.CompletedProcess([], 1, '', 'gh: unavailable (HTTP 502)'),
            subprocess.CompletedProcess([], 0, 'HTTP/2.0 200 OK\n\n{"data": {}}', ''),
        ]
        api = GitHub()
        self.assertEqual(api.graphql("query { viewer { id } }", {}), {})
        self.assertEqual(api.requests, 3)
        self.assertEqual(run.call_args_list[0], run.call_args_list[2])
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 2])

    @patch("scripts.profile_stats.time.sleep")
    @patch("scripts.profile_stats.subprocess.run")
    def test_repeated_timeouts_stop_after_three_attempts(self, run, sleep):
        run.side_effect = subprocess.TimeoutExpired('gh', 90)
        api = GitHub()
        with self.assertRaises(StatsError):
            api.get("user")
        self.assertEqual(api.requests, 3)
        self.assertEqual(sleep.call_count, 2)

    @patch("scripts.profile_stats.time.sleep")
    @patch("scripts.profile_stats.subprocess.run")
    def test_permission_errors_do_not_retry(self, run, sleep):
        run.return_value = subprocess.CompletedProcess([], 1, '', 'gh: denied (HTTP 403)')
        with self.assertRaises(HTTPError):
            GitHub().get("user/repos")
        self.assertEqual(run.call_count, 1)
        sleep.assert_not_called()

    @patch("scripts.profile_stats.subprocess.run")
    def test_graphql_uses_post_with_structured_variables(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, 'HTTP/2.0 200 OK\n\n{"data": {}}', '')
        variables = {"emails": ["old@example.com"], "after": None, "active": False}
        self.assertEqual(GitHub().graphql("query { viewer { id } }", variables), {})
        command = run.call_args.args[0]
        self.assertIn("POST", command)
        self.assertEqual(command[-2:], ["--input", "-"])
        self.assertEqual(json.loads(run.call_args.kwargs["input"])["variables"], variables)

    @patch("scripts.profile_stats.subprocess.run")
    def test_graphql_partial_errors_are_rejected_without_exposing_details(self, run):
        body = {"data": {"repository": None}, "errors": [{"message": "private-org/private-repo denied"}]}
        run.return_value = subprocess.CompletedProcess([], 0, 'HTTP/2.0 200 OK\n\n' + json.dumps(body), '')
        with self.assertRaises(StatsError) as error:
            GitHub().graphql("query { viewer { id } }", {})
        self.assertNotIn("private-org", str(error.exception))

    def test_incomplete_history_and_stuck_cursor_are_rejected(self):
        node = {"oid": sha(1), "author": {"user": {"id": "USER_7"}, "email": None}}
        bad_objects = [None, {}, {"account": {"nodes": None, "pageInfo": {}}},
                       {"account": {"nodes": [node], "pageInfo": {"hasNextPage": True, "endCursor": None}}},
                       {"account": {"nodes": [node], "pageInfo": {"hasNextPage": True, "endCursor": "same"}}}]
        for obj in bad_objects:
            api = GitHub()
            with self.subTest(obj=obj), patch.object(api, "graphql", return_value={"repository": {"h0": obj}}):
                with self.assertRaises(StatsError):
                    list(api.histories("owner/repo", [sha(10)], "USER_7", ()))

    @patch("scripts.profile_stats.subprocess.run")
    def test_request_budget_applies_to_graphql_too(self, run):
        api = GitHub()
        api.requests = 4500
        with self.assertRaises(StatsError):
            api.graphql("query { viewer { id } }", {})
        run.assert_not_called()

    @patch("scripts.profile_stats.subprocess.run")
    def test_cli_headers_and_query(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, 'HTTP/2.0 200 OK\nContent-Type: application/json\n\n[]', '')
        self.assertEqual(GitHub().get("repos/owner/repo/commits", sha=sha(1), author="dahangda"), [])
        command = run.call_args.args[0]
        self.assertIn("author=dahangda", command)
        self.assertIn(f"sha={sha(1)}", command)

    @patch("scripts.profile_stats.subprocess.run")
    def test_errors_do_not_expose_private_identifiers(self, run):
        run.return_value = subprocess.CompletedProcess([], 1, '', 'gh: private-org/private-repo unavailable (HTTP 403)')
        with self.assertRaises(StatsError) as error:
            GitHub().get("user/repos")
        self.assertIn("HTTP 403", str(error.exception))
        self.assertNotIn("private", str(error.exception))

    @patch("scripts.profile_stats.subprocess.run")
    def test_partial_sso_results_are_not_published(self, run):
        run.return_value = subprocess.CompletedProcess([], 0,
            'HTTP/2.0 200 OK\nX-GitHub-SSO: partial-results; organizations=123\n\n[]', '')
        with self.assertRaises(StatsError):
            GitHub().get("user/repos")


if __name__ == "__main__":
    unittest.main()
