"""Reconcile the installation's repository inventory and organization runner group."""

import asyncio
import re
import secrets
import time
from datetime import datetime
from email.utils import parsedate_to_datetime

import aiohttp
import jwt
from yarl import URL

API = URL("https://api.github.com")


class AccessError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class GitHubAccess:
    """Only server-side calls to GitHub. Never include credentials in diagnostics."""

    def __init__(self, http, config, private_key):
        self.http = http
        self.client_id = config["app_client_id"]
        self.installation_id = int(config["app_installation_id"])
        self.private_key = private_key
        self.token = ""
        self.expires = 0
        self.retry_at = 0

    async def request(self, method, path, token, **kwargs):
        if self.retry_at > time.time():
            raise AccessError(
                429,
                f"GitHub rate limit. Retry in {int(self.retry_at - time.time()) + 1}s.",
            )
        try:
            async with self.http.request(
                method,
                API / path,
                allow_redirects=False,
                headers={
                    "Authorization": "Bearer " + token,
                    "Accept": "application/vnd.github+json",
                },
                **kwargs,
            ) as response:
                # GitHub redirects renamed repositories to their immutable ID.
                # Follow only this read-only redirect on the GitHub API origin.
                if (
                    response.status == 301
                    and method == "GET"
                    and path.startswith("repos/")
                ):
                    target = URL(response.headers.get("Location", ""))
                    if (
                        target.is_absolute()
                        and target.origin() == API.origin()
                        and re.fullmatch(r"/repositories/[0-9]+", target.path)
                    ):
                        return await self.request("GET", target.path.lstrip("/"), token)
                if response.status == 204:
                    return None
                if response.status in (200, 201):
                    return await response.json()
                retry = response.headers.get("Retry-After")
                if (
                    retry
                    or response.status == 429
                    or response.headers.get("X-RateLimit-Remaining") == "0"
                ):
                    if retry:
                        self.retry_at = (
                            time.time() + int(retry)
                            if retry.isdecimal()
                            else parsedate_to_datetime(retry).timestamp()
                        )
                    else:
                        self.retry_at = max(
                            time.time() + 60,
                            int(response.headers.get("X-RateLimit-Reset", 0)),
                        )
                request_id = response.headers.get("X-GitHub-Request-Id", "")
                detail = (
                    f"{method} /{path} returned HTTP {response.status} ({request_id})."
                )
                if response.status == 403 and self.retry_at <= time.time():
                    detail += " Check the App permissions and approve the updated installation."
                if self.retry_at > time.time():
                    detail += f" Retry in {int(self.retry_at - time.time()) + 1}s."
                raise AccessError(response.status, detail)
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise AccessError(
                503, f"GitHub unavailable during {method} /{path}."
            ) from exc

    async def app(self, method, path):
        now = int(time.time())
        token = jwt.encode(
            {"iat": now - 60, "exp": now + 480, "iss": self.client_id},
            self.private_key,
            algorithm="RS256",
        )
        return await self.request(method, path, token)

    async def installed(self, method, path, **kwargs):
        for attempt in range(2):
            if self.expires <= time.time() + 60:
                result = await self.app(
                    "POST", f"app/installations/{self.installation_id}/access_tokens"
                )
                self.token = result["token"]
                self.expires = datetime.fromisoformat(result["expires_at"]).timestamp()
            try:
                return await self.request(method, path, self.token, **kwargs)
            except AccessError as exc:
                if exc.status != 401 or attempt:
                    raise
                self.expires = 0

    async def pages(self, path, field):
        rows = {}
        page = 1
        while True:
            data = await self.installed(
                "GET", path, params={"page": page, "per_page": 100}
            )
            items = data[field]
            rows.update((int(item["id"]), item) for item in items)
            if len(items) < 100:
                if len(rows) != data["total_count"]:
                    raise AccessError(
                        503,
                        "GitHub returned an incomplete repository or runner group listing. Refreshing again.",
                    )
                return rows
            page += 1


def ineligible(repo, org_id):
    if not repo:
        return "The App cannot access this repository."
    if repo["owner"]["id"] != org_id:
        return "This repository belongs to a different organization."
    if not repo["private"] or repo.get("visibility", "private") != "private":
        return "Only private repositories may access this fleet."
    if repo["archived"] or repo.get("disabled"):
        return "This repository is archived or disabled."
    return ""


class RepositoryAccess:
    def __init__(self, http, config, private_key, db):
        self.api = GitHubAccess(http, config, private_key)
        self.config = config
        self.db = db
        self.lock = asyncio.Lock()
        self.error = ""
        self._verified = False
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS fleet_binding(
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), installation_id INTEGER NOT NULL,
                organization_id INTEGER NOT NULL, organization TEXT NOT NULL, group_name TEXT NOT NULL,
                group_id INTEGER, legacy_repository_id INTEGER, legacy_seeded INTEGER NOT NULL DEFAULT 0,
                app_permissions_url TEXT NOT NULL, verified_at INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS fleet_repositories(
                id INTEGER PRIMARY KEY, full_name TEXT NOT NULL, visible INTEGER NOT NULL, reason TEXT NOT NULL,
                effective INTEGER NOT NULL, desired INTEGER, pending INTEGER NOT NULL DEFAULT 0,
                revision INTEGER NOT NULL DEFAULT 0
            );
        """)

    @property
    def binding(self):
        row = self.db.execute("SELECT * FROM fleet_binding").fetchone()
        if row is None:
            return {}
        data = dict(row)
        data["installation_settings_url"] = (
            f"https://github.com/organizations/{data['organization']}/settings/installations/{data['installation_id']}"
        )
        return data

    def unsafe_members(self):
        return self.db.execute(
            "SELECT count(*) FROM fleet_repositories WHERE effective AND reason != ''"
        ).fetchone()[0]

    @property
    def ready(self):
        return self._verified and not self.unsafe_members()

    def snapshot(self):
        rows = self.db.execute(
            "SELECT * FROM fleet_repositories WHERE visible OR effective OR pending ORDER BY full_name COLLATE NOCASE"
        )
        return {
            **self.binding,
            "error": self.error
            or (
                "The group includes an ineligible repository. New fleet assignments are paused. Review the enabled repositories and revoke access or restore eligibility."
                if self.unsafe_members()
                else ""
            ),
            "repositories": [dict(r, eligible=not r["reason"]) for r in rows],
        }

    async def _identity(self):
        install = await self.api.app(
            "GET", f"app/installations/{self.api.installation_id}"
        )
        org = install["account"]
        if install["id"] != self.api.installation_id or org["type"] != "Organization":
            raise AccessError(
                409,
                "GitHub returned a different installation or an individual account.",
            )
        old = self.binding
        if old and (
            old["installation_id"] != install["id"]
            or old["organization_id"] != org["id"]
        ):
            raise AccessError(
                409, "Installation identity differs from the saved organization."
            )
        if self.config.get("organization_id", org["id"]) != org["id"]:
            raise AccessError(
                409, "Installation does not belong to the configured organization."
            )
        parts = self._target()
        if (
            not old
            and not self.config.get("organization_id")
            and parts
            and parts[0].casefold() != org["login"].casefold()
        ):
            raise AccessError(
                409,
                "The configured GitHub owner differs from the verified installation organization.",
            )
        if not old:
            app = await self.api.app("GET", "app")
            if app["id"] != install["app_id"]:
                raise AccessError(
                    409, "The installation belongs to a different GitHub App."
                )
            owner = app["owner"]
            settings = (
                f"https://github.com/organizations/{owner['login']}/settings"
                if owner["type"] == "Organization"
                else "https://github.com/settings"
            )
            with self.db:
                self.db.execute(
                    "INSERT INTO fleet_binding(singleton,installation_id,organization_id,organization,group_name,app_permissions_url) VALUES (1,?,?,?,?,?)",
                    (
                        install["id"],
                        org["id"],
                        org["login"],
                        "Native CI " + secrets.token_hex(6),
                        f"{settings}/apps/{app['slug']}/permissions",
                    ),
                )
        else:
            with self.db:
                self.db.execute(
                    "UPDATE fleet_binding SET organization=?", (org["login"],)
                )
        if install.get("suspended_at"):
            raise AccessError(403, "The GitHub App installation is suspended.")
        perms = install["permissions"]
        if (
            perms.get("organization_self_hosted_runners") != "write"
            or perms.get("actions") not in ("read", "write")
            or perms.get("metadata") not in ("read", "write")
        ):
            raise AccessError(
                403,
                "Grant Organization Self-hosted runners write and Repository Actions read and metadata access, then approve the installation update.",
            )
        return self.binding

    def _target(self):
        if not self.config.get("github_url"):
            return []
        url = URL(self.config["github_url"])
        parts = url.path.strip("/").split("/")
        if (
            url.origin() != URL("https://github.com")
            or len(parts) not in (1, 2)
            or not all(parts)
        ):
            raise AccessError(409, "Expected a GitHub organization or repository URL.")
        return parts

    def _validate_group(self, data, binding):
        if (
            data["name"] != binding["group_name"]
            or data["default"]
            or data["inherited"]
            or data["visibility"] != "selected"
            or data["allows_public_repositories"]
            or (binding["group_id"] and binding["group_id"] != data["id"])
        ):
            raise AccessError(
                409,
                "The persisted runner group identity or selected private repository policy changed. Review the organization group.",
            )
        if data["restricted_to_workflows"]:
            raise AccessError(
                409,
                "The runner group restricts access to selected workflows. Review the organization or inherited workflow policy before using these pools.",
            )

    async def _group(self, binding):
        api = self.api
        root = f"orgs/{binding['organization']}/actions/runner-groups"
        if binding["group_id"] is None:
            # The unique group name is a durable create intent. An interrupted
            # POST can be rediscovered without adopting another deployment.
            groups = await api.pages(root, "runner_groups")
            matches = [g for g in groups.values() if g["name"] == binding["group_name"]]
            if len(matches) > 1:
                raise AccessError(
                    409, "Ambiguous scheduler group name in the organization."
                )
            group = (
                matches[0]
                if matches
                else await api.installed(
                    "POST",
                    root,
                    json={
                        "name": binding["group_name"],
                        "visibility": "selected",
                        "allows_public_repositories": False,
                        "selected_repository_ids": [],
                    },
                )
            )
            self._validate_group(group, binding)
            with self.db:
                self.db.execute("UPDATE fleet_binding SET group_id=?", (group["id"],))
            binding = self.binding
        path = root + "/" + str(binding["group_id"])
        self._validate_group(await api.installed("GET", path), binding)
        return path

    async def _read(self):
        binding = await self._identity()
        group = await self._group(binding)
        visible = await self.api.pages("installation/repositories", "repositories")
        selected = await self.api.pages(group + "/repositories", "repositories")
        org_id = binding["organization_id"]
        with self.db:
            existing = {
                r["id"]: r for r in self.db.execute("SELECT * FROM fleet_repositories")
            }
            for rid in set(existing) | set(selected) | set(visible):
                repo = visible.get(rid)
                member = selected.get(rid)
                previous = existing.get(rid)
                if (
                    repo
                    and repo["owner"]["id"] != org_id
                    and not member
                    and not previous
                ):
                    continue
                name = (repo or member or {"full_name": previous["full_name"]})[
                    "full_name"
                ]
                fields = (name, bool(repo), ineligible(repo, org_id), bool(member))
                self.db.execute(
                    """
                    INSERT INTO fleet_repositories(id,full_name,visible,reason,effective) VALUES(?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET full_name=excluded.full_name, visible=excluded.visible,
                    reason=excluded.reason, effective=excluded.effective, revision=revision+1
                    WHERE (full_name,visible,reason,effective) != (excluded.full_name,excluded.visible,excluded.reason,excluded.effective)
                """,
                    (rid, *fields),
                )
            self.db.execute(
                "UPDATE fleet_binding SET verified_at=?", (int(time.time()),)
            )
        return group

    def _row(self, rid):
        return self.db.execute(
            "SELECT * FROM fleet_repositories WHERE id=?", (rid,)
        ).fetchone()

    async def _apply(self, group, rid):
        row = self._row(rid)
        if row["desired"] and row["reason"]:
            with self.db:
                self.db.execute(
                    "UPDATE fleet_repositories SET pending=0,revision=revision+1 WHERE id=?",
                    (rid,),
                )
            raise AccessError(409, row["reason"])
        if row["effective"] != row["desired"]:
            # An inaccessible repository can still appear in GitHub's group
            # membership. Revocation uses the verified group and its stable ID.
            await self.api.installed(
                "PUT" if row["desired"] else "DELETE", f"{group}/repositories/{rid}"
            )
            try:
                await self._read()
            except (AccessError, KeyError, TypeError, ValueError):
                self._verified = False
                raise
            if self._row(rid)["effective"] != row["desired"]:
                raise AccessError(
                    503, "Waiting for GitHub to confirm effective repository access."
                )
        with self.db:
            self.db.execute(
                "UPDATE fleet_repositories SET pending=0,revision=revision+1 WHERE id=?",
                (rid,),
            )

    async def _seed(self, group):
        binding = self.binding
        parts = self._target()
        if binding["legacy_seeded"] or len(parts) != 2:
            return
        rid = binding["legacy_repository_id"]
        if rid is None:
            repo = await self.api.installed("GET", "repos/" + "/".join(parts))
            reason = ineligible(repo, binding["organization_id"])
            rid = repo["id"]
            if reason or not self._row(rid) or self._row(rid)["reason"]:
                raise AccessError(
                    409, f"Cannot migrate the configured legacy repository. {reason}"
                )
            with self.db:
                self.db.execute(
                    "UPDATE fleet_binding SET legacy_repository_id=?", (rid,)
                )
                self.db.execute(
                    "UPDATE fleet_repositories SET desired=1,pending=1,revision=revision+1 WHERE id=?",
                    (rid,),
                )
        await self._apply(group, rid)
        with self.db:
            self.db.execute("UPDATE fleet_binding SET legacy_seeded=1")

    async def _prepare(self):
        try:
            group = await self._read()
            await self._seed(group)
        except (AccessError, KeyError, TypeError, ValueError):
            self._verified = False
            raise
        self._verified = True
        return group

    async def _refresh(self):
        group = await self._prepare()
        failures = []
        for (rid,) in self.db.execute(
            "SELECT id FROM fleet_repositories WHERE pending"
        ).fetchall():
            try:
                await self._apply(group, rid)
            except AccessError as exc:
                failures.append(exc)
        if failures:
            raise failures[0]
        self.error = ""
        return group

    async def refresh(self):
        async with self.lock:
            try:
                await self._refresh()
            except AccessError as exc:
                self.error = str(exc)
                raise
            except (KeyError, ValueError, TypeError) as exc:
                self.error = (
                    "GitHub returned incomplete repository or installation metadata."
                )
                raise AccessError(502, self.error) from exc

    async def _change(self, rid, revision, desired):
        if (
            type(rid) is not int
            or rid <= 0
            or type(revision) is not int
            or revision < 0
        ):
            raise AccessError(400, "Invalid repository or revision.")
        async with self.lock:
            try:
                group = await self._prepare()
                row = self._row(rid)
                if row is None:
                    raise AccessError(404, "Unknown repository.")
                if desired and row["reason"]:
                    raise AccessError(409, row["reason"])
                if row["pending"]:
                    if row["desired"] != desired:
                        raise AccessError(
                            409,
                            "A different change to this repository is in progress. Refresh after GitHub confirms it.",
                        )
                    await self._apply(group, rid)
                    return
                if row["effective"] == desired:
                    return
                if revision != row["revision"]:
                    raise AccessError(
                        409,
                        "Repository access changed. Refresh and confirm the current selection.",
                    )
                with self.db:
                    self.db.execute(
                        "UPDATE fleet_repositories SET desired=?,pending=1,revision=revision+1 WHERE id=?",
                        (desired, rid),
                    )
                await self._apply(group, rid)
                self.error = ""
            except AccessError as exc:
                self.error = str(exc)
                raise
            except (KeyError, ValueError, TypeError) as exc:
                self.error = (
                    "GitHub returned incomplete repository or installation metadata."
                )
                raise AccessError(502, self.error) from exc

    async def add(self, repository_id, revision):
        await self._change(repository_id, revision, True)

    async def remove(self, repository_id, revision):
        await self._change(repository_id, revision, False)

    async def run(self):
        while True:
            try:
                await self.refresh()
            except AccessError:
                pass
            await asyncio.sleep(max(30, self.api.retry_at - time.time()))
