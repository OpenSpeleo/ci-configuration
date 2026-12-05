"""GitHub Actions scale-set sessions and single-job runner registration."""

import asyncio
import json
import logging
import time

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
    ]
}


def decode_payload(raw):
    def fields(obj):
        return {_FIELDS.get(key.casefold(), key): value for key, value in obj.items()}

    return json.loads(raw, object_hook=fields)


class RequestFailed(Exception):
    """Report status codes without logging bearer tokens or signed queue URLs."""

    def __init__(self, status):
        self.status = status
        super().__init__(f"GitHub returned HTTP {status}")


class GitHubInstallation:
    def __init__(self, http, config, private_key):
        self.http = http
        self.config = config
        self.key = private_key

    async def request(self, method, url, auth, **kwargs):
        headers = {"Authorization": auth, **kwargs.pop("headers", {})}
        async with self.http.request(
            method, url, headers=headers, allow_redirects=False, **kwargs
        ) as response:
            if response.status in (202, 204):
                return None
            if response.status not in (200, 201):
                raise RequestFailed(response.status)
            return await response.json(content_type=None, loads=decode_payload)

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
    def __init__(self, http, config, private_key, pool):
        super().__init__(http, config, private_key)
        self.pool = pool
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
                    method, url, "Bearer " + connection["token"], **kwargs
                )
            except RequestFailed as exc:
                if exc.status != 401 or attempt:
                    raise
                async with self.refresh_lock:
                    if self.connection is connection:
                        self.connection = {}

    async def open(self):
        sets = await self.admin(
            "GET", SETS, query={"runnerGroupId": "1", "name": self.pool}
        )
        matches = sets["value"]
        if len(matches) > 1:
            raise ValueError("Ambiguous scale-set name")
        entry = (
            matches[0]
            if matches
            else await self.admin(
                "POST",
                SETS,
                json={
                    "name": self.pool,
                    "runnerGroupId": 1,
                    "labels": [{"name": self.pool, "type": "System"}],
                    "RunnerSetting": {"disableUpdate": True},
                },
            )
        )
        self.path = f"{SETS}/{entry['id']}"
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

    async def consume(self, capacity, record):
        last_id = 0
        while True:
            message = await self.queue("GET", last_id=last_id, capacity=capacity())
            if message is None:
                continue
            if message["messageType"] != "RunnerScaleSetJobMessages":
                raise ValueError("Unsupported scale-set message")
            events = decode_payload(message.get("body") or "[]")
            ids = [
                e["runnerRequestId"]
                for e in events
                if e["messageType"] == "JobAvailable"
            ]
            if ids:
                await self.queue("POST", acquire=ids)
            record(self.pool, events, message.get("statistics"))
            await self.queue("DELETE", ack=message["messageId"])
            last_id = message["messageId"]


async def listen(client, store):
    while True:
        if not store.capacity[client.pool]:
            await asyncio.sleep(2)
            continue
        try:
            stats = await client.open()
            store.record(client.pool, [], stats)
            store.clients[client.pool] = client
            await client.consume(lambda: store.capacity[client.pool], store.record)
        except (
            aiohttp.ClientError,
            TimeoutError,
            RequestFailed,
            KeyError,
            ValueError,
        ) as exc:
            logger.warning(
                "%s listener disconnected (%s)",
                client.pool,
                exc if isinstance(exc, RequestFailed) else type(exc).__name__,
            )
        finally:
            store.clients.pop(client.pool, None)
            if client.session:
                try:
                    async with asyncio.timeout(5):
                        await client.admin("DELETE", client.session_path)
                except (TimeoutError, aiohttp.ClientError, RequestFailed) as exc:
                    logger.warning(
                        "%s session cleanup failed (%s)",
                        client.pool,
                        type(exc).__name__,
                    )
                client.session = None
        await asyncio.sleep(20)
