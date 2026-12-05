#!/usr/bin/env python3
"""Count an author's commits reachable from all accessible GitHub branch heads.

Includes owned, collaborator and organization repositories, forks and private
repositories. Match owner-confirmed GitHub accounts or historical author
emails; names alone are not sufficient. Reject conflicting account identities.
Includes merge commits authored by the user; deduplicates SHAs globally. Excludes
deleted branches, tags alone, local branches and company-hosted Git servers.
Only aggregate counts are written to the README, SVG cards and workflow logs.
Requires GitHub CLI; Actions supplies GH_TOKEN only to the collection step.
"""

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

START = "<!-- PROFILE-STATS:START -->"
END = "<!-- PROFILE-STATS:END -->"
SHA = re.compile(r"[0-9a-f]{40}")
# Historical identities explicitly confirmed by the profile owner. Keep these
# scoped to that account so --username cannot attribute them to another user.
HISTORICAL_AUTHOR_EMAILS = {
    "dahangda": ("yanhang@bobfintech.com.cn", "yanhang@291gmail.com", "yanhang@dinoai.ai"),
}
# Owner-confirmed secondary account yanhangdino. Pin the identity returned by
# GitHub commit metadata rather than trusting an author name or a renamed login.
ADDITIONAL_AUTHOR_IDS = {"dahangda": ("U_kgDOFP_g2w",)}
HISTORY_BATCH_SIZE = 5
HISTORY_FRAGMENT = """
fragment HistoryPage on CommitHistoryConnection {
  nodes { oid author { email user { id } } }
  pageInfo { hasNextPage endCursor }
}
"""


class StatsError(Exception):
    """An error safe to display in a public workflow log."""


class HTTPError(StatsError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"GitHub request failed (HTTP {status}); collection incomplete.")


class GitHub:
    def __init__(self):
        self.requests = 0

    def get(self, endpoint, **params):
        return self.request(endpoint, params=params)

    def graphql(self, query, variables):
        result = self.request("graphql", payload={"query": query, "variables": variables})
        # GraphQL may return HTTP 200 with errors and partial data. Never count it.
        if not isinstance(result, dict) or result.get("errors") or not isinstance(result.get("data"), dict):
            raise StatsError("GitHub GraphQL query incomplete; no partial statistics accepted.")
        return result["data"]

    def request(self, endpoint, params=None, payload=None):
        command = ["gh", "api", "--hostname", "github.com", "--include",
                   "--method", "POST" if payload is not None else "GET", endpoint,
                   "-H", "Accept: application/vnd.github+json",
                   "-H", "X-GitHub-Api-Version: 2022-11-28"]
        for key, value in (params or {}).items():
            command.extend(["--raw-field", f"{key}={value}"])
        if payload is not None:
            command.extend(["--input", "-"])
        for attempt in range(3):
            # Count retries too; retain the conservative request budget.
            if self.requests >= 4500:
                raise StatsError("API request budget exceeded; collection incomplete.")
            self.requests += 1
            try:
                result = subprocess.run(command, capture_output=True, text=True,
                                        input=json.dumps(payload) if payload is not None else None,
                                        timeout=90, check=False)
            except OSError:
                raise StatsError("GitHub CLI unavailable.") from None
            except subprocess.TimeoutExpired:
                if attempt == 2:
                    raise StatsError("GitHub request timed out; collection incomplete.") from None
            else:
                if not result.returncode:
                    break
                match = re.search(r"HTTP (\d{3})", result.stderr)
                status = int(match[1]) if match else None
                # All calls here are read-only. Retry transient transport/server
                # failures, never permissions, rate limits or GraphQL data errors.
                retryable = (status in (500, 502, 503, 504) or
                             status is None and result.stderr.strip().lower().endswith("eof"))
                if not retryable or attempt == 2:
                    if status:
                        raise HTTPError(status)
                    raise StatsError("GitHub request failed; collection incomplete.")
            time.sleep(2 ** attempt)
        headers, separator, body = result.stdout.partition("\n\n")
        if not separator:
            raise StatsError("Invalid GitHub response headers.")
        if any(line.lower().startswith("x-github-sso:") and
               "partial-results" in line.lower() for line in headers.splitlines()):
            raise StatsError("Organization SSO returned partial results; authorize the token.")
        try:
            return json.loads(body)
        except ValueError:
            raise StatsError("Invalid GitHub response JSON.") from None

    def pages(self, endpoint, **params):
        page = 1
        while True:
            items = self.get(endpoint, per_page=100, page=page, **params)
            if not isinstance(items, list) or not all(isinstance(x, dict) for x in items):
                raise StatsError("Invalid GitHub list response.")
            yield from items
            if len(items) < 100:
                return
            page += 1

    def histories(self, full_name, heads, user_id, emails, additional_user_ids=()):
        """Batch immutable heads and independently paginate each author filter.

        GitHub's author id takes precedence over emails, so keep them in separate
        aliases. Finished connections are excluded from subsequent requests.
        """
        owner, name = full_name.split("/")
        filters = {"account": ("user", "ID!", "id", user_id)}
        for index, extra_id in enumerate(dict.fromkeys(additional_user_ids), 1):
            if extra_id != user_id:
                filters[f"account{index}"] = (f"user{index}", "ID!", "id", extra_id)
        if emails:
            filters["emails"] = ("emails", "[String!]!", "emails", list(emails))
        states = {}
        for i, head in enumerate(heads):
            state = {"head": head}
            for identity in filters:
                state.update({identity: True, f"{identity}After": None, f"{identity}Seen": set()})
            states[f"h{i}"] = state
        while any(s[identity] for s in states.values() for identity in filters):
            declarations = ["$owner: String!", "$name: String!"]
            variables = {"owner": owner, "name": name}
            for identity, (variable, kind, _, value) in filters.items():
                if any(s[identity] for s in states.values()):
                    declarations.append(f"${variable}: {kind}")
                    variables[variable] = value
            fields = []
            for alias, state in states.items():
                if not any(state[identity] for identity in filters):
                    continue
                declarations.append(f"${alias}Head: GitObjectID!")
                variables[f"{alias}Head"] = state["head"]
                histories = []
                for identity, (variable, _, field, _) in filters.items():
                    # Omitting a completed connection also avoids an unbounded
                    # query when the caller has no historical emails configured.
                    if not state[identity]:
                        continue
                    cursor_name = f"{alias}{identity}After"
                    declarations.append(f"${cursor_name}: String")
                    variables[cursor_name] = state[f"{identity}After"]
                    histories.append(f"{identity}: history(first: 100, after: ${cursor_name}, "
                                     f"author: {{{field}: ${variable}}}) {{ ...HistoryPage }}")
                fields.append(f"{alias}: object(oid: ${alias}Head) {{ ... on Commit {{ "
                              + " ".join(histories) + " } }")
            query = ("query(" + ", ".join(declarations) + ") { repository(owner: $owner, name: $name) { "
                     + " ".join(fields) + " } } " + HISTORY_FRAGMENT)
            data = self.graphql(query, variables)
            repository = data.get("repository")
            if not isinstance(repository, dict):
                raise StatsError("GitHub repository history unavailable; collection incomplete.")
            for alias, state in states.items():
                if not any(state[identity] for identity in filters):
                    continue
                obj = repository.get(alias)
                if not isinstance(obj, dict):
                    raise StatsError("GitHub commit history unavailable; collection incomplete.")
                for identity in filters:
                    if not state[identity]:
                        continue
                    connection = obj.get(identity)
                    if not isinstance(connection, dict):
                        raise StatsError("Invalid GitHub history response.")
                    nodes, page = connection.get("nodes"), connection.get("pageInfo")
                    if (not isinstance(nodes, list) or not all(isinstance(n, dict) for n in nodes)
                            or not isinstance(page, dict) or type(page.get("hasNextPage")) is not bool):
                        raise StatsError("Invalid GitHub history page.")
                    if page["hasNextPage"]:
                        cursor = page.get("endCursor")
                        seen = state[f"{identity}Seen"]
                        if not nodes or not isinstance(cursor, str) or not cursor or cursor in seen:
                            raise StatsError("GitHub history pagination did not advance.")
                        seen.add(cursor)
                        state[f"{identity}After"] = cursor
                    else:
                        state[identity] = False
                    for node in nodes:
                        actor = node.get("author")
                        if not isinstance(actor, dict):
                            raise StatsError("GitHub commit author unavailable; collection incomplete.")
                        yield identity, {"sha": node.get("oid"), "author": actor.get("user"),
                                         "commit": {"author": {"email": actor.get("email")}}}


def commit_sha(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise StatsError("Invalid commit SHA in GitHub response.")
    return value


def collect(api, username):
    user = api.get("user")
    if (not isinstance(user, dict) or
            str(user.get("login", "")).casefold() != username.casefold()):
        raise StatsError("Statistics token must belong to the profile owner.")
    user_id = user.get("node_id")
    if not isinstance(user_id, str) or not user_id:
        raise StatsError("Missing GitHub author identity.")
    commits, heads, repositories = set(), set(), set()
    branches, skipped = 0, 0
    for repo in api.pages("user/repos", visibility="all",
                          affiliation="owner,collaborator,organization_member",
                          sort="full_name", direction="asc"):
        repo_id, full_name = repo.get("id"), repo.get("full_name")
        if not isinstance(repo_id, int) or not isinstance(full_name, str) or not re.fullmatch(
                r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", full_name):
            raise StatsError("Invalid repository identity in GitHub response.")
        if repo_id in repositories:
            continue
        repositories.add(repo_id)
        try:
            repo_commits, repo_heads, repo_branches = collect_repository(
                api, full_name, username, user_id, heads)
        except HTTPError as error:
            # GitHub can list legally blocked repositories but reject reading
            # them with 451. Exclude the whole repository, log its count,
            # and do not treat permission, rate-limit or server failures as zero.
            if error.status != 451:
                raise
            skipped += 1
            continue
        commits.update(repo_commits)
        heads.update(repo_heads)
        branches += repo_branches
    return {"commits": len(commits), "repositories": len(repositories) - skipped,
            "branches": branches, "unavailable_repositories": skipped}


def collect_repository(api, full_name, username, user_id, completed_heads):
    commits, heads = set(), set()
    branches = 0
    emails = HISTORICAL_AUTHOR_EMAILS.get(username.casefold(), ())
    additional_user_ids = ADDITIONAL_AUTHOR_IDS.get(username.casefold(), ())
    author_ids = {user_id, *additional_user_ids}
    for branch in api.pages(f"repos/{full_name}/branches"):
        head = commit_sha((branch.get("commit") or {}).get("sha"))
        branches += 1
        # Equal heads have identical ancestry, even across forks. Immutable
        # SHAs keep moving branch tips from shifting commit pagination.
        if head in completed_heads or head in heads:
            continue
        heads.add(head)
    ordered_heads = sorted(heads)
    for offset in range(0, len(ordered_heads), HISTORY_BATCH_SIZE):
        batch = ordered_heads[offset:offset + HISTORY_BATCH_SIZE]
        for identity, commit in api.histories(full_name, batch, user_id, emails, additional_user_ids):
            author = commit.get("author")
            # Inspect the raw author email, never the committer or name. GitHub
            # can filter a confirmed account while hiding its GitActor.user;
            # accept that case only with an explicitly confirmed author email.
            email = ((commit.get("commit") or {}).get("author") or {}).get("email")
            confirmed_email = isinstance(email, str) and email.casefold() in emails
            if identity.startswith("account"):
                valid = (isinstance(author, dict) and author.get("id") in author_ids or
                         author is None and confirmed_email)
            else:
                valid = (confirmed_email and
                         (author is None or
                          isinstance(author, dict) and author.get("id") in author_ids))
            if not valid:
                raise StatsError("Author identity could not be verified; collection incomplete.")
            # Account and email queries can overlap, including after an email
            # is linked to GitHub. Deduplicate across queries and repositories.
            commits.add(commit_sha(commit.get("sha")))
    return commits, heads, branches


def render_card(count, theme):
    """Render the same compact card in GitHub's light and dark palettes."""
    palette = {
        "light": ("#ffffff", "#d1d9e0", "#0969da", "#59636e", "#1f2328"),
        "dark": ("#0d1117", "#30363d", "#58a6ff", "#9198a1", "#f0f6fc"),
    }
    background, border, accent, label, number = palette[theme]
    total = f"{count:,}"
    font_size = min(40, 200 // len(total))
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="340" height="128" viewBox="0 0 340 128" role="img" aria-labelledby="title desc">
<title id="title">GitHub Activity</title>
<desc id="desc">GitHub 全分支提交：{total} 次</desc>
<rect x="0.5" y="0.5" width="339" height="127" rx="8" fill="{background}" stroke="{border}"/>
<g font-family="-apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Microsoft YaHei', sans-serif">
<text x="24" y="34" fill="{accent}" font-size="17" font-weight="600">GitHub Activity</text>
<g transform="translate(24 76)" stroke="{accent}" stroke-width="1.6" fill="none" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
<circle cx="4" cy="2" r="2.5"/><circle cx="4" cy="16" r="2.5"/><circle cx="14" cy="3" r="2.5"/>
<path d="M4 4.5v9M14 5.5v1c0 4-10 2-10 7"/>
</g>
<text x="50" y="90" fill="{label}" font-size="14" font-weight="500">全分支提交</text>
<text x="316" y="99" text-anchor="end" fill="{number}" font-size="{font_size}" font-weight="650" letter-spacing="-1">{total}</text>
</g>
</svg>
'''


def replace_stats(content, count):
    if content.count(START) != 1 or content.count(END) != 1 or content.index(START) >= content.index(END):
        raise StatsError("README statistics markers are missing or invalid.")
    before, rest = content.split(START, 1)
    _, after = rest.split(END, 1)
    # Version the image URLs with the count so cached images cannot mask an update.
    section = f'''
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./profile/commits-dark.svg?v={count}">
  <source media="(prefers-color-scheme: light)" srcset="./profile/commits-light.svg?v={count}">
  <img alt="GitHub 全分支提交 · {count:,} 次" src="./profile/commits-light.svg?v={count}" width="340" height="128">
</picture>
'''
    return before + START + section + END + after


def update(api, username, readme, dry_run=False):
    original = readme.read_text(encoding="utf-8")
    replace_stats(original, 0)  # Check markers before any API calls.
    result = collect(api, username)
    content = replace_stats(original, result["commits"])
    cards = {theme: render_card(result["commits"], theme) for theme in ("light", "dark")}
    # A failed or interrupted scan never touches the previous published count.
    if not dry_run:
        if readme.read_text(encoding="utf-8") != original:
            raise StatsError("README changed during collection; refusing to overwrite it.")
        directory = readme.parent / "profile"
        directory.mkdir(exist_ok=True)
        for theme, svg in cards.items():
            path = directory / f"commits-{theme}.svg"
            if not path.exists() or path.read_text(encoding="utf-8") != svg:
                path.write_text(svg, encoding="utf-8")
        if content != original:
            readme.write_text(content, encoding="utf-8")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--username", default="dahangda")
    parser.add_argument("--readme", type=Path, default=Path("README.md"))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    api = GitHub()
    try:
        result = update(api, args.username, args.readme, dry_run=args.dry_run)
    except (StatsError, OSError) as error:
        # Raw CLI output can include private repository identifiers.
        message = str(error) if isinstance(error, StatsError) else "Unable to read or write README."
        print(f"{message} No statistics update was published.", file=sys.stderr)
        return 1
    print(json.dumps({**result, "requests": api.requests, "dry_run": args.dry_run}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
