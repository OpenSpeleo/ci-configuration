"""GitHub Actions scale-set sessions and single-job runner registration."""

import asyncio
import json
import logging
import math
import time
from email.utils import parsedate_to_datetime

import aiohttp
import jwt
from yarl import URL

logger = logging.getLogger(__name__)

API = URL("https://api.github.com")
SETS = "_apis/runtime/runnerscalesets"


# The runner protocol accepts case-insensitive JSON field names, including in
# the nested JSON string containing the job events.
_FIELDS = {
    name.casefold(): name
    for name in [
        "token",
        "url",
        "value",
        "id",
        "sessionId",
        "statistics",
        "messageQueueUrl",
        "messageQueueAccessToken",
        "encodedJITConfig",
        "messageId",
        "messageType",
        "body",
        "runnerRequestId",
        "jobDisplayName",
        "repositoryName",
        "ownerName",
        "workflowRunId",
        "runnerName",
        "result",
        "totalAssignedJobs",
        "totalAvailableJobs",
        "totalRunningJobs",
        "totalAcquiredJobs",
        "totalRegisteredRunners",
        "runnerGroupId",
        "isDefaultGroup",
        "count",
        "labels",
        "name",
    ]
}


def decode_payload(raw):
    def fields(obj):
        return {_FIELDS.get(key.casefold(), key): value for key, value in obj.items()}

    return json.loads(raw, object_hook=fields)


class RequestFailed(Exception):
    """Report status codes without logging bearer tokens or signed queue URLs."""

    def __init__(
        self, status, retry_after=0, operation="GitHub request", request_id=""
    ):
        self.retry_after = retry_after
        self.status = status
        message = (
            f"{operation} returned HTTP {status}"
            if status
            else f"{operation} could not reach GitHub"
        )
        if request_id:
            message += f" (request {request_id})"
        if retry_after:
            message += f". Retry after {retry_after}s"
        super().__init__(message)


def retry_delay(headers):
    retry = headers.get("Retry-After")
    try:
        if retry is not None:
            return (
                int(retry)
                if retry.isdecimal()
                else max(
                    0, math.ceil(parsedate_to_datetime(retry).timestamp() - time.time())
                )
            )
        if headers.get("X-RateLimit-Remaining") == "0":
            return max(1, math.ceil(int(headers["X-RateLimit-Reset"]) - time.time()))
    except (TypeError, ValueError, OverflowError, KeyError):
        return 60
    return 0


def positive_id(value):
    return type(value) is int and 0 < value <= 2**63 - 1


def listed(response):
    items = response.get("value") if isinstance(response, dict) else None
    if not isinstance(items, list) or response.get("count", len(items)) != len(items):
        raise ValueError("GitHub returned an incomplete or invalid list")
    return items


class GitHubInstallation:
    def __init__(self, http, config, private_key):
        self.http = http
        self.config = config
        self.key = private_key

    async def request(self, method, url, auth, *, operation=None, **kwargs):
        operation = operation or f"{method} {URL(url).path}"
        headers = {"Authorization": auth, **kwargs.pop("headers", {})}
        try:
            async with self.http.request(
                method, url, headers=headers, allow_redirects=False, **kwargs
            ) as response:
                if response.status in (202, 204):
                    return None
                if response.status not in (200, 201):
                    raise RequestFailed(
                        response.status,
                        retry_delay(response.headers),
                        operation,
                        response.headers.get("X-GitHub-Request-Id", ""),
                    )
                try:
                    return await response.json(content_type=None, loads=decode_payload)
                except (ValueError, UnicodeDecodeError):
                    raise ValueError(
                        f"GitHub returned invalid JSON for {operation}"
                    ) from None
        except (aiohttp.ClientError, TimeoutError):
            raise RequestFailed(None, operation=operation) from None

    def target_parts(self):
        cfg = self.config
        target = URL(cfg["github_url"])
        parts = target.path.strip("/").split("/")
        if (
            target.origin() != URL("https://github.com")
            or len(parts) not in (1, 2)
            or not all(parts)
        ):
            raise ValueError("Expected a GitHub organization or repository URL")
        return parts

    async def installation_token(self):
        cfg = self.config
        now = int(time.time())
        signed = jwt.encode(
            {"iat": now - 60, "exp": now + 480, "iss": cfg["app_client_id"]},
            self.key,
            algorithm="RS256",
        )
        install = await self.request(
            "POST",
            API
            / "app"
            / "installations"
            / str(cfg["app_installation_id"])
            / "access_tokens",
            "Bearer " + signed,
        )
        return install["token"]


class ScaleSet(GitHubInstallation):
    def __init__(self, http, config, private_key, pool, group_id=None):
        super().__init__(http, config, private_key)
        self.pool = pool
        self.group_id = group_id
        self.connection = {}
        self.refresh_lock = asyncio.Lock()
        self.path = None
        self.session = None

    async def authenticate(self):
        parts = self.target_parts()
        target = self.config["github_url"]
        token = await self.installation_token()
        scope = API / ("orgs" if len(parts) == 1 else "repos")
        for part in parts:
            scope = scope / part
        registration = await self.request(
            "POST",
            scope / "actions/runners/registration-token",
            "Bearer " + token,
        )
        self.connection = await self.request(
            "POST",
            API / "actions/runner-registration",
            "RemoteAuth " + registration["token"],
            json={"url": str(target), "runner_event": "register"},
        )

    def service_url(self, path):
        return (URL(self.connection["url"]) / path).update_query(
            {"api-version": "6.0-preview"}
        )

    async def admin(self, method, path, *, query=None, **kwargs):
        for attempt in range(2):
            async with self.refresh_lock:
                if not self.connection:
                    await self.authenticate()
                connection = self.connection
                url = self.service_url(path).update_query(query or {})
            try:
                return await self.request(
                    method,
                    url,
                    "Bearer " + connection["token"],
                    operation=f"{method} {path}",
                    **kwargs,
                )
            except RequestFailed as exc:
                if exc.status != 401 or attempt:
                    raise
                async with self.refresh_lock:
                    if self.connection is connection:
                        self.connection = {}

    async def verify_org_group(self, name):
        if len(self.target_parts()) != 1 or not positive_id(self.group_id):
            raise ValueError("Expected a verified organization and runner group")
        matches = listed(
            await self.admin(
                "GET", "_apis/runtime/runnergroups/", query={"groupName": name}
            )
        )
        if (
            len(matches) != 1
            or not isinstance(matches[0], dict)
            or not positive_id(matches[0].get("id"))
            or matches[0]["id"] != self.group_id
            or matches[0].get("name") != name
            or matches[0].get("isDefaultGroup") is not False
        ):
            raise ValueError(
                "Actions Service group identity differs from the GitHub organization runner group"
            )

    async def resolve(self, known_id=None, *, standby=False):
        if self.group_id is None:
            if len(self.target_parts()) != 2:
                raise ValueError(
                    "Organization placement requires a verified runner group ID"
                )
            # The default group can be renamed. Select its flag in the full
            # repository-scoped list. Older services require the name filter.
            try:
                groups = listed(await self.admin("GET", "_apis/runtime/runnergroups/"))
            except RequestFailed as exc:
                if exc.status != 400:
                    raise
                groups = []
            if not groups:
                groups = listed(
                    await self.admin(
                        "GET",
                        "_apis/runtime/runnergroups/",
                        query={"groupName": "Default"},
                    )
                )
            defaults = [
                g
                for g in groups
                if isinstance(g, dict) and g.get("isDefaultGroup") is True
            ]
            if len(defaults) != 1 or not positive_id(defaults[0].get("id")):
                raise ValueError(
                    "GitHub did not identify exactly one legacy default runner group"
                )
            self.group_id = defaults[0]["id"]
        if not positive_id(self.group_id):
            raise ValueError("Invalid GitHub runner group ID")
        if known_id:
            self.path = f"{SETS}/{known_id}"
            entry = await self.admin("GET", self.path)
            self.verify(entry, known_id)
            return entry
        name = f"{self.pool}-standby-{self.group_id}" if standby else self.pool
        sets = await self.admin(
            "GET", SETS, query={"runnerGroupId": str(self.group_id), "name": name}
        )
        matches = listed(sets)
        if len(matches) > 1:
            raise ValueError("Ambiguous scale-set name")
        entry = (
            matches[0]
            if matches
            else await self.admin(
                "POST",
                SETS,
                json={
                    "name": name,
                    "runnerGroupId": self.group_id,
                    "labels": [{"name": name, "type": "System"}],
                    "RunnerSetting": {"disableUpdate": True},
                },
            )
        )
        if not isinstance(entry, dict) or entry.get("name") != name:
            raise ValueError(
                "GitHub returned a different scale set for the requested name"
            )
        self.verify(entry, entry.get("id"))
        self.path = f"{SETS}/{entry['id']}"
        return entry

    def verify(self, entry, set_id):
        if (
            not positive_id(set_id)
            or not isinstance(entry, dict)
            or not positive_id(entry.get("id"))
            or not positive_id(entry.get("runnerGroupId"))
            or entry["id"] != set_id
            or entry["runnerGroupId"] != self.group_id
        ):
            raise ValueError("Unexpected scale-set or group ID")
        names = {
            self.pool,
            f"{self.pool}-standby-{self.group_id}",
            f"{self.pool}-parked-{set_id}",
        }
        labels = entry.get("labels")
        if (
            entry.get("name") not in names
            or not isinstance(labels, list)
            or len(labels) != 1
            or not isinstance(labels[0], dict)
            or labels[0].get("name") != entry["name"]
        ):
            raise ValueError("Unexpected scale-set name or labels")

    async def rename(self, entry, name):
        if entry["name"] == name:
            return
        changed = await self.admin(
            "PATCH",
            self.path,
            json={
                "name": name,
                "runnerGroupId": self.group_id,
                "labels": [{"name": name, "type": "System"}],
                "RunnerSetting": {"disableUpdate": True},
            },
        )
        self.verify(changed, entry["id"])
        if changed["name"] != name:
            raise ValueError("GitHub did not confirm scale-set rename")

    async def open(self):
        if self.path is None:
            await self.resolve()
        self.session = await self.admin(
            "POST", self.path + "/sessions", json={"ownerName": "ospl-scheduler"}
        )
        return self.session["statistics"]

    @property
    def session_path(self):
        return f"{self.path}/sessions/{self.session['sessionId']}"

    async def queue(self, method, *, last_id=0, capacity=None, acquire=None, ack=None):
        for attempt in range(2):
            url = URL(self.session["messageQueueUrl"])
            options = {}
            if acquire is not None:
                url = self.service_url(self.path + "/acquirejobs")
                options["json"] = acquire
            elif ack is not None:
                url = url.with_path(
                    url.path.rstrip("/") + "/" + str(ack), keep_query=True
                )
            else:
                if last_id:
                    url = url.update_query(lastMessageId=str(last_id))
                options["headers"] = {
                    "X-ScaleSetMaxCapacity": str(capacity),
                    "Accept": "application/json; api-version=6.0-preview",
                }
                options["timeout"] = aiohttp.ClientTimeout(total=120)
            try:
                return await self.request(
                    method,
                    url,
                    "Bearer " + self.session["messageQueueAccessToken"],
                    operation=f"{method} scale-set "
                    + (
                        "acquire requests"
                        if acquire is not None
                        else "acknowledge message"
                        if ack is not None
                        else "poll messages"
                    ),
                    **options,
                )
            except RequestFailed as exc:
                if exc.status != 401 or attempt:
                    raise
                self.session = await self.admin("PATCH", self.session_path)

    async def jit(self, name):
        result = await self.admin(
            "POST",
            self.path + "/generatejitconfig",
            json={"name": name, "workFolder": "_work"},
        )
        return result["encodedJITConfig"]

    async def consume(
        self,
        capacity,
        record,
        journal=None,
        draining=lambda: False,
        drained=lambda: False,
    ):
        last_id = 0
        while True:
            if draining() and drained():
                return
            message = await self.queue(
                "GET", last_id=last_id, capacity=0 if draining() else capacity()
            )
            if message is None:
                if draining():
                    # Runner deregistration and released assignments can change
                    # totals without generating another job event.
                    current = await self.admin("GET", self.path)
                    self.verify(current, int(self.path.rsplit("/", 1)[-1]))
                    record(self.pool, [], current["statistics"])
                continue
            if message["messageType"] != "RunnerScaleSetJobMessages":
                raise ValueError("Unsupported scale-set message")
            events = decode_payload(message.get("body") or "[]")
            if (
                not isinstance(events, list)
                or any(
                    not isinstance(e, dict) or not positive_id(e.get("runnerRequestId"))
                    for e in events
                )
                or not positive_id(message.get("messageId"))
            ):
                raise ValueError("Invalid scale-set message or request ID")
            ids = list(
                dict.fromkeys(
                    e["runnerRequestId"]
                    for e in events
                    if e["messageType"] == "JobAvailable"
                )
            )
            if ids and not draining():
                if journal:
                    journal(events, ids, None)
                acquired = listed(await self.queue("POST", acquire=ids))
                if any(not positive_id(r) or r not in ids for r in acquired) or len(
                    set(acquired)
                ) != len(acquired):
                    raise ValueError("Unexpected acquired request IDs")
                if journal:
                    journal(events, ids, acquired)
            record(self.pool, events, message.get("statistics"))
            await self.queue("DELETE", ack=message["messageId"])
            last_id = message["messageId"]
