#!/usr/bin/env python3
"""Generate the "Community-and-Maintenance" wiki page.

The page lists, per adapter, who contributed to its source files (taken from the
git history) and who volunteered to test changes on real hardware
(``config/testers.json``), followed by the state of the Home Assistant forum
topics in ``config/forums.json``. People are shown by GitHub login, never by
e-mail address. The output contains no wall-clock date, so an unchanged
repository and unchanged forum topics always yield the same page.

Usage: ``python scripts/generate_community_wiki.py --output <file>``
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
import http.client
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from typing import Any
import urllib.error
from urllib.parse import quote
import urllib.request

_LOGGER = logging.getLogger("community_wiki")

PAGE_NAME = "Community-and-Maintenance"
DEFAULT_REPOSITORY = "fredrike/pydaikin"
DEFAULT_BRANCH = "master"
SHARED_GROUP = "Shared code"
ACTIVE_SECONDS = 365 * 24 * 3600
API_URL = "https://api.github.com"
FORUM_URL = "https://community.home-assistant.io"
USER_AGENT = "pydaikin-community-wiki"
TIMEOUT = 10

BOT_NAMES = frozenset(
    {
        "dependabot",
        "dependabot-preview",
        "github-action",
        "github-actions",
        "pre-commit-ci",
        "renovate",
    }
)
TESTER_REQUIRED = ("github", "adapter")
TESTER_OPTIONAL = ("model", "firmware", "region", "note")

LOGIN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")
REPOSITORY_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
NOREPLY_RE = re.compile(
    r"(?:\d+\+)?([A-Za-z0-9][A-Za-z0-9-]{0,38})@users\.noreply\.github\.com",
    re.IGNORECASE,
)
EMAIL_RE = re.compile(r"([^\s@<>]*)@[^\s@<>]+\.[^\s@<>]+")
# Markdown syntax, and the two spellings GitHub turns into a link on its own.
MARKDOWN_RE = re.compile(r"[\\|\[\]<>*_`~]|(?<=www)\.|:(?=//)", re.IGNORECASE)


class WikiError(Exception):
    """The page cannot be generated; the message says why."""


@dataclass(frozen=True)
class Commit:
    """One commit; the e-mail address is only a grouping key and never printed."""

    sha: str
    name: str
    email: str = field(repr=False)
    timestamp: int


@dataclass(frozen=True)
class Account:
    """The GitHub account the API reports as author of a commit."""

    login: str
    is_bot: bool = False


@dataclass(frozen=True)
class Person:
    """A contributor: a GitHub login, or a git author name when it is unknown."""

    label: str
    login: str | None = None

    @property
    def key(self) -> str:
        """Return the key that groups the commits of one person."""
        return self.login.lower() if self.login else f"name:{self.label.lower()}"


@dataclass
class Contributor:
    """One row of a contributor table."""

    person: Person
    commits: int
    last: int
    active: bool


@dataclass
class Platform:
    """An adapter (or the shared code) with its files and their history."""

    name: str
    files: list[str]
    missing: list[str] = field(default_factory=list)
    commits: list[Commit] = field(default_factory=list)


@dataclass(frozen=True)
class Topic:
    """A forum topic; the numbers are None while its state is not known."""

    topic_id: int
    title: str
    posts: int | None = None
    latest_post: int | None = None
    last_activity: str | None = None


Resolver = Callable[[str], Account | None]


@dataclass
class GitHubResolver:
    """Look up the GitHub account behind a commit through the REST API.

    Results are cached per commit sha. The first failure that is not specific to
    one commit (rate limit, bad token, no network) switches the resolver off for
    the rest of the run: the API is not asked again, and ``main`` then leaves the
    page unwritten instead of publishing git author names in place of logins.
    """

    repository: str
    token: str = field(repr=False)
    disabled: bool = False
    _cache: dict[str, Account | None] = field(default_factory=dict, repr=False)

    def __call__(self, sha: str) -> Account | None:
        """Return the account that authored ``sha``, or None if unknown."""
        if sha in self._cache:
            return self._cache[sha]
        if self.disabled:
            return None
        account = self._fetch(sha)
        if not self.disabled:
            self._cache[sha] = account
        return account

    def _fetch(self, sha: str) -> Account | None:
        request = urllib.request.Request(
            f"{API_URL}/repos/{self.repository}/commits/{sha}",
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": USER_AGENT,
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        # Unredirected: urllib would otherwise repeat the token to the target of
        # a redirect.
        request.add_unredirected_header("Authorization", f"Bearer {self.token}")
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                payload = json.load(response)
        except urllib.error.HTTPError as err:
            if err.code not in (404, 422):  # else: commit unknown to this repository
                self._disable(f"HTTP {err.code}")
            return None
        except (OSError, ValueError, RecursionError, http.client.HTTPException) as err:
            self._disable(type(err).__name__)
            return None
        author = payload.get("author") if isinstance(payload, dict) else None
        login = author.get("login") if isinstance(author, dict) else None
        if not isinstance(login, str) or not LOGIN_RE.fullmatch(
            login.removesuffix("[bot]")
        ):
            return None  # e.g. the address is not linked to an account
        return Account(login, author.get("type") == "Bot")

    def _disable(self, reason: str) -> None:
        self.disabled = True
        _LOGGER.warning(
            "GitHub API not usable (%s): not asking it again in this run", reason
        )


def run_git(repo: Path, *args: str) -> str:
    """Run git in ``repo`` and return its output."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.CalledProcessError) as err:
        raise WikiError(f"git {args[0]} failed in {repo}") from err
    return result.stdout


def has_history(repo: Path) -> bool:
    """Return True if ``repo`` has at least one commit."""
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", "HEAD"],
        check=False,
        capture_output=True,
    )
    return result.returncode == 0


def file_commits(repo: Path, path: str) -> list[Commit]:
    """Return the commits that touched ``path``, following renames."""
    output = run_git(
        repo,
        "log",
        "--follow",
        "--no-merges",
        "--format=%H%x1f%aN%x1f%aE%x1f%ct",
        "--",
        path,
    )
    commits = []
    for line in filter(None, output.split("\n")):
        # The name is free text and may contain the separator itself.
        sha, rest = line.split("\x1f", 1)
        name, email, timestamp = rest.rsplit("\x1f", 2)
        commits.append(Commit(sha, name, email, int(timestamp)))
    return commits


def collect(repo: Path, groups: dict[str, list[str]]) -> tuple[list[Platform], int]:
    """Read the history of every group; also return the newest commit time."""
    platforms = [Platform(name, files) for name, files in groups.items()]
    if run_git(repo, "rev-parse", "--is-shallow-repository").strip() == "true":
        raise WikiError(
            "the checkout is shallow; the full history is needed (fetch-depth: 0)"
        )
    if not has_history(repo):
        _LOGGER.warning("No commits found in %s", repo)
        return platforms, 0
    for platform in platforms:
        seen: dict[str, Commit] = {}
        for path in platform.files:
            if not (repo / path).is_file():
                _LOGGER.warning("%s is not in the repository", path)
                platform.missing.append(path)
            for commit in file_commits(repo, path):
                seen.setdefault(commit.sha, commit)
        platform.commits = list(seen.values())
    return platforms, int(run_git(repo, "log", "-1", "--format=%ct"))


def is_bot(name: str) -> bool:
    """Return True for the names of well-known automation accounts."""
    lowered = name.strip().lower()
    plain = lowered.removesuffix("[bot]").replace(" ", "-")
    return lowered.endswith("[bot]") or plain.endswith("-bot") or plain in BOT_NAMES


def markdown_text(text: str) -> str:
    """Make free text safe for a table cell.

    E-mail addresses are cut off, any other "@" is dropped, and Markdown syntax
    and link-like text are escaped, so the text can neither break the table nor
    become a link or a mention.
    """
    text = EMAIL_RE.sub(r"\1", text).replace("@", "")
    return MARKDOWN_RE.sub(r"\\\g<0>", " ".join(text.split()))


def author_key(commit: Commit) -> str:
    """Return the internal key for the author of ``commit``."""
    return commit.email.lower() or f"name:{commit.name}"


def identify(
    commits: Iterable[Commit], resolver: Resolver | None
) -> dict[str, Person | None]:
    """Map every author to a person, or to None for bots.

    Only the newest commit of each author is sent to the resolver. Without a
    resolver (or without an answer) the login is taken from a GitHub no-reply
    address if the author used one. An author who is still unknown gets the
    login that the API reported for the same git author name, if there is
    exactly one; otherwise the git author name is shown. This match by name is
    a heuristic: it joins the addresses of one person, and would also join two
    people who use the same author name.
    """
    newest: dict[str, Commit] = {}
    for commit in commits:
        key = author_key(commit)
        if key not in newest or commit.timestamp > newest[key].timestamp:
            newest[key] = commit
    people: dict[str, Person | None] = {}
    logins: dict[str, dict[str, str]] = {}  # git author name -> logins from the API
    asked = resolved = 0
    for key, commit in newest.items():
        if is_bot(commit.name) or "[bot]@" in commit.email:
            people[key] = None
            continue
        asked += 1
        account = resolver(commit.sha) if resolver else None
        noreply = NOREPLY_RE.fullmatch(commit.email)
        resolved += bool(account)
        login = account.login if account else noreply.group(1) if noreply else None
        if account and (account.is_bot or is_bot(account.login)):
            people[key] = None
        elif login:
            people[key] = Person(login, login)
            if account:  # a no-reply address says nothing about other addresses
                logins.setdefault(commit.name, {})[login.lower()] = login
        else:
            people[key] = Person(markdown_text(commit.name) or "unknown")
    for key, commit in newest.items():
        person, known = people[key], list(logins.get(commit.name, {}).values())
        if person and not person.login and len(known) == 1:
            people[key] = Person(known[0], known[0])
    if resolver:
        _LOGGER.info(
            "GitHub logins resolved through the API for %d of %d authors",
            resolved,
            asked,
        )
    return people


def summarise(
    commits: Iterable[Commit], people: dict[str, Person | None], newest: int
) -> list[Contributor]:
    """Return the contributors of one platform, last contribution first."""
    rows: dict[str, Contributor] = {}
    for commit in commits:
        person = people[author_key(commit)]
        if person is None:
            continue
        row = rows.setdefault(person.key, Contributor(person, 0, 0, False))
        row.commits += 1
        row.last = max(row.last, commit.timestamp)
        row.active = newest - row.last <= ACTIVE_SECONDS
    return sorted(
        rows.values(),
        key=lambda row: (-row.last, -row.commits, row.person.label.lower()),
    )


def load_json(path: Path) -> Any:
    """Read a JSON configuration file."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise WikiError(f"cannot read {path.name}: {err}") from err


def load_platforms(path: Path) -> dict[str, list[str]]:
    """Return the adapters and the shared group with their source files."""
    data = load_json(path)
    if not isinstance(data, dict) or not isinstance(data.get("platforms"), dict):
        raise WikiError(f'{path.name}: expected an object with "platforms"')
    groups = dict(data["platforms"])
    if data.get("shared"):
        groups[SHARED_GROUP] = data["shared"]
    for name, files in groups.items():
        valid = isinstance(files, list) and all(
            isinstance(item, str)
            and item
            and not PurePosixPath(item).is_absolute()
            and ".." not in PurePosixPath(item).parts
            for item in files
        )
        if not valid or not files:
            raise WikiError(
                f"{path.name}: {name!r} needs a non-empty list of paths in the repository"
            )
    return groups


def load_testers(path: Path, adapters: Sequence[str]) -> list[dict[str, str]]:
    """Return the validated volunteer testers, sorted by adapter and login."""
    data = load_json(path)
    if not isinstance(data, list):
        raise WikiError(f"{path.name}: expected a list of testers")
    for number, entry in enumerate(data, start=1):
        where = f"{path.name}: entry {number}"
        if not isinstance(entry, dict) or not all(
            isinstance(value, str) for value in entry.values()
        ):
            raise WikiError(f"{where} must be an object with text values")
        unknown = set(entry) - set(TESTER_REQUIRED) - set(TESTER_OPTIONAL)
        if unknown:
            raise WikiError(f"{where} has unknown fields: {sorted(unknown)}")
        if not LOGIN_RE.fullmatch(entry.get("github", "")):
            raise WikiError(f'{where} needs a GitHub login in "github"')
        if entry.get("adapter") not in adapters:
            raise WikiError(f'{where}: "adapter" must be one of {list(adapters)}')
    return sorted(
        data,
        key=lambda entry: (adapters.index(entry["adapter"]), entry["github"].lower()),
    )


def load_forums(path: Path) -> list[Topic]:
    """Return the forum topics to list."""
    data = load_json(path)
    if not isinstance(data, list):
        raise WikiError(f"{path.name}: expected a list of topics")
    topics = []
    for number, entry in enumerate(data, start=1):
        topic_id = entry.get("id") if isinstance(entry, dict) else None
        title = entry.get("title") if isinstance(entry, dict) else None
        valid_id = isinstance(topic_id, int) and not isinstance(topic_id, bool)
        if not valid_id or topic_id <= 0 or not isinstance(title, str):
            raise WikiError(
                f'{path.name}: entry {number} needs a numeric "id" and a "title"'
            )
        topics.append(Topic(topic_id, title))
    return topics


def whole_number(value: Any) -> int:
    """Return ``value`` if it is a count, that is an integer that is not negative."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"not a count: {value!r}")
    return value


def fetch_topic(topic: Topic) -> Topic:
    """Add the current state of a topic from the public Discourse JSON.

    Any failure is logged and leaves the topic without numbers, so that it is
    still listed (as "not available") and the job does not fail.
    """
    request = urllib.request.Request(
        f"{FORUM_URL}/t/{topic.topic_id}.json",
        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            data = json.load(response)
        return replace(
            topic,
            posts=whole_number(data["posts_count"]),
            latest_post=whole_number(data["highest_post_number"]),
            last_activity=datetime.fromisoformat(data["last_posted_at"])
            .astimezone(UTC)
            .date()
            .isoformat(),
        )
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        ArithmeticError,
        RecursionError,
        http.client.HTTPException,
    ) as err:
        _LOGGER.warning(
            "Forum topic %d is not available (%s)", topic.topic_id, type(err).__name__
        )
        return topic


def profile_link(login: str) -> str:
    """Return a Markdown link to a GitHub profile (without an @-mention)."""
    return f"[{login}](https://github.com/{login})"


def render_platform(
    platform: Platform, rows: Sequence[Contributor], blob_url: str
) -> list[str]:
    """Render the section of one platform."""
    sources = [
        f"`{path}` (not in the repository)"
        if path in platform.missing
        else f"[`{path}`]({blob_url}/{quote(path)})"
        for path in platform.files
    ]
    lines = [f"### {platform.name}", "", f"Source: {', '.join(sources)}", ""]
    if not rows:
        return [*lines, "_No commits found._", ""]
    lines += [
        "| Contributor | Commits | Last contribution | Active |",
        "| --- | ---: | --- | :---: |",
    ]
    for row in rows:
        person = row.person
        who = profile_link(person.login) if person.login else person.label
        last = datetime.fromtimestamp(row.last, UTC).date().isoformat()
        lines.append(
            f"| {who} | {row.commits} | {last} | {'yes' if row.active else ''} |"
        )
    return [*lines, ""]


def render_testers(testers: Sequence[dict[str, str]], blob_url: str) -> list[str]:
    """Render the section with the volunteer testers."""
    lines = [
        "## Volunteer testers",
        "",
        "Having contributed to an adapter does not mean owning one. The people "
        "listed here own the adapter and agreed to be asked to test a change on "
        "real hardware.",
        "",
    ]
    if testers:
        lines += [
            "| Adapter | Tester | Model | Firmware | Region | Note |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for entry in testers:
            cells = [entry["adapter"], profile_link(entry["github"])]
            cells += [markdown_text(entry.get(key, "")) for key in TESTER_OPTIONAL]
            lines.append(f"| {' | '.join(cells)} |")
    else:
        lines.append("_Nobody has volunteered yet._")
    return [
        *lines,
        "",
        "To add yourself, open a pull request that adds an entry with your GitHub "
        f"login and adapter type to [`config/testers.json`]({blob_url}/config/"
        "testers.json); model, firmware, region and a note are optional. Remove "
        "the entry the same way if you no longer want to be asked.",
        "",
    ]


def render_forums(topics: Sequence[Topic], blob_url: str) -> list[str]:
    """Render the section with the forum topics; nothing without topics."""
    if not topics:
        return []
    lines = [
        "## Home Assistant community",
        "",
        "Topics in the Home Assistant forum about the adapters and the "
        f"integration; the list is [`config/forums.json`]({blob_url}/config/"
        "forums.json).",
        "",
        "| Topic | Posts | Last activity | Latest post |",
        "| --- | ---: | --- | --- |",
    ]
    for topic in topics:
        url = f"{FORUM_URL}/t/{topic.topic_id}"
        cells = ["not available", "", ""]
        if topic.posts is not None:
            cells = [
                str(topic.posts),
                str(topic.last_activity),
                f"[#{topic.latest_post}]({url}/{topic.latest_post})",
            ]
        lines.append(f"| [{markdown_text(topic.title)}]({url}) | {' | '.join(cells)} |")
    return [*lines, ""]


def render_page(
    platforms: Sequence[Platform],
    tables: Sequence[Sequence[Contributor]],
    testers: Sequence[dict[str, str]],
    topics: Sequence[Topic],
    repository: str,
) -> str:
    """Render the whole page."""
    repo_url = f"https://github.com/{repository}"
    blob_url = f"{repo_url}/blob/{DEFAULT_BRANCH}"
    lines = [
        "This page is generated by [`scripts/generate_community_wiki.py`]"
        f"({blob_url}/scripts/generate_community_wiki.py) from the git history of "
        f"[{repository}]({repo_url}), the files in [`config/`]({repo_url}/tree/"
        f"{DEFAULT_BRANCH}/config) and the public data of the Home Assistant "
        "forum. Do not edit it here: the next run overwrites it.",
        "",
        "## Contributors per adapter",
        "",
        "Authors of the commits to the listed source files, last contribution "
        'first. "Active" marks a commit within the 12 months before the newest '
        "commit in the repository. People are shown by GitHub login; a name "
        "without a link is a git author name that could not be matched to an "
        "account.",
        "",
    ]
    for platform, rows in zip(platforms, tables, strict=True):
        lines += render_platform(platform, rows, blob_url)
    lines += render_testers(testers, blob_url)
    lines += render_forums(topics, blob_url)
    return "\n".join(lines)


def build_page(
    repo: Path,
    config: Path,
    repository: str,
    resolver: Resolver | None = None,
    fetch: Callable[[Topic], Topic] | None = None,
) -> str:
    """Read the configuration and the history and return the page.

    Without ``resolver`` and ``fetch`` nothing is requested from the network.
    """
    groups = load_platforms(config / "platforms.json")
    adapters = [name for name in groups if name != SHARED_GROUP]
    testers = load_testers(config / "testers.json", adapters)
    topics = load_forums(config / "forums.json")
    platforms, newest = collect(repo, groups)
    people = identify(
        (commit for platform in platforms for commit in platform.commits), resolver
    )
    tables = [summarise(platform.commits, people, newest) for platform in platforms]
    if fetch:
        topics = [fetch(topic) for topic in topics]
    return render_page(platforms, tables, testers, topics, repository)


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    """Parse the command line."""
    root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description=f"Generate the {PAGE_NAME} page.")
    parser.add_argument("--output", required=True, type=Path, help="file to write")
    parser.add_argument("--repo-dir", type=Path, default=root, help="git checkout")
    parser.add_argument("--config-dir", type=Path, help="default: <repo-dir>/config")
    parser.add_argument(
        "--repository",
        default=os.environ.get("GITHUB_REPOSITORY") or DEFAULT_REPOSITORY,
        help="GitHub repository as owner/name",
    )
    parser.add_argument("--offline", action="store_true", help="do not use the network")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Generate the page; return the process exit code."""
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    try:
        if not REPOSITORY_RE.fullmatch(args.repository):
            raise WikiError("--repository must look like owner/name")
        resolver = None
        if token and not args.offline:
            resolver = GitHubResolver(args.repository, token)
        else:
            _LOGGER.info("Offline or no token: not asking the GitHub API for logins")
        page = build_page(
            args.repo_dir,
            args.config_dir or args.repo_dir / "config",
            args.repository,
            resolver,
            None if args.offline else fetch_topic,
        )
    except WikiError as err:
        _LOGGER.error("%s", err)
        return 1
    if getattr(resolver, "disabled", False):
        _LOGGER.warning(
            "Not writing %s: without the GitHub API the page would show git author "
            "names instead of logins. Run again later, or pass --offline.",
            args.output,
        )
        return 0
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(page, encoding="utf-8")
    _LOGGER.info("Wrote %s", args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
