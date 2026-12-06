"""GitHub Actions scale-set sessions and single-job runner registration."""

import asyncio
import json
import logging
import math
import re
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
        "runnerGroupName",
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


def decode_events(body):
    if body is not None and not isinstance(body, str):
        raise ValueError("Expected a JSON-encoded scale-set event batch")
    batch = decode_payload(body) if body else None
    if batch is None:
        return []
    if not isinstance(batch, list) or any(
        event is not None and not isinstance(event, dict) for event in batch
    ):
        raise ValueError("Expected an array of scale-set event objects")
    events = []
    for event in batch:
        if event is None:
            continue
        kind = event.get("messageType")
        if kind not in ("JobAvailable", "JobAssigned", "JobStarted", "JobCompleted"):
            continue
        request = event.get("runnerRequestId")
        if kind == "JobAvailable" and not positive_id(request):
            raise ValueError("Invalid JobAvailable acquisition request ID")
        if request is not None and (
            type(request) is not int or not -(2**63) <= request < 2**63
        ):
            raise ValueError(f"Invalid {kind} request ID")
        if request is None or request == 0:
            # A lifecycle notification can identify the runner without a
            # request. Keep the completion signal but never synthesize a DB key.
            event.pop("runnerRequestId", None)
        events.append(event)
    return events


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
    def __init__(self, http, config, private_key, pool, organization, group_id):
        super().__init__(http, config, private_key)
        if not isinstance(organization, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9-]*", organization
        ):
            raise ValueError("Expected the verified GitHub organization login")
        if not positive_id(group_id):
            raise ValueError("Expected the dedicated organization runner group ID")
        self.pool = pool
        self.organization = organization
        self.group_id = group_id
        self.runtime_group_id = None
        self.group_name = None
        self.connection = {}
        self.refresh_lock = asyncio.Lock()
        self.path = None
        self.session = None

    async def authenticate(self):
        token = await self.installation_token()
        registration = await self.request(
            "POST",
            API / "orgs" / self.organization / "actions/runners/registration-token",
            "Bearer " + token,
        )
        self.connection = await self.request(
            "POST",
            API / "actions/runner-registration",
            "RemoteAuth " + registration["token"],
            json={
                "url": f"https://github.com/{self.organization}",
                "runner_event": "register",
            },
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

    async def lookup_group(self, name):
        matches = listed(
            await self.admin(
                "GET", "_apis/runtime/runnergroups/", query={"groupName": name}
            )
        )
        if len(matches) != 1 or not isinstance(matches[0], dict):
            raise ValueError(
                f"Actions Service group identity lookup returned {len(matches)} matches for {name!r}; expected one."
            )
        group = matches[0]
        if (
            not positive_id(group.get("id"))
            or group.get("name") != name
            or not isinstance(group.get("isDefaultGroup", False), bool)
        ):
            raise ValueError(
                f"Actions Service returned an invalid group identity for {name!r}."
            )
        return group

    async def verify_org_group(self, name):
        group = await self.lookup_group(name)
        # The Actions Service may omit a false flag. The REST group is already
        # verified as selected-access, nondefault and owned by this installation.
        if group.get("isDefaultGroup"):
            raise ValueError(
                f"Actions Service group identity for {name!r} is the default group."
            )
        # Like Actions Runner Controller, use the org-scoped service's own ID
        # for scale-set operations. Repository access uses the REST group's ID.
        self.runtime_group_id = group["id"]
        self.group_name = name
        return self.runtime_group_id

    async def resolve(self, known_id=None):
        if self.runtime_group_id is None:
            raise ValueError(
                "Verify the organization group in Actions Service before resolving its scale set"
            )
        if known_id is not None:
            if not positive_id(known_id):
                raise ValueError("Invalid saved scale-set ID")
            path = f"{SETS}/{known_id}"
            entry = await self.admin("GET", path)
            self.verify(entry, known_id)
            self.path = path
            return entry
        name = self.pool
        sets = await self.admin(
            "GET",
            SETS,
            query={"runnerGroupId": str(self.runtime_group_id), "name": name},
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
                    "runnerGroupId": self.runtime_group_id,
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
            or entry["runnerGroupId"] != self.runtime_group_id
            or entry.get("runnerGroupName", self.group_name) != self.group_name
        ):
            raise ValueError("Unexpected scale-set or group ID")
        labels = entry.get("labels")
        if (
            entry.get("name") != self.pool
            or not isinstance(labels, list)
            or len(labels) != 1
            or not isinstance(labels[0], dict)
            or labels[0].get("name") != entry["name"]
        ):
            raise ValueError("Unexpected scale-set name or labels")

    async def open(self):
        if self.path is None:
            raise ValueError(
                "Resolve the organization scale set before opening a session"
            )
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
                if last_id > 0:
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

    async def consume(self, capacity, record, journal=None, *, accepting=lambda: True):
        last_id = 0
        while True:
            message = await self.queue(
                "GET", last_id=last_id, capacity=capacity() if accepting() else 0
            )
            if message is None:
                continue
            if message["messageType"] != "RunnerScaleSetJobMessages":
                raise ValueError("Unsupported scale-set message")
            message_id = message.get("messageId")
            if type(message_id) is not int or not -(2**63) <= message_id < 2**63:
                raise ValueError("Invalid scale-set queue message ID")
            events = decode_events(message.get("body"))
            ids = list(
                dict.fromkeys(
                    e["runnerRequestId"]
                    for e in events
                    if e["messageType"] == "JobAvailable"
                )
            )
            if ids and accepting():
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
            await self.queue("DELETE", ack=message_id)
            last_id = message_id
