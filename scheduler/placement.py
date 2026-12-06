"""Listen to the two scale sets in the installation's verified organization group."""

import asyncio
import logging
import time

import aiohttp
from repository_access import AccessError
from scaleset import SETS, RequestFailed, ScaleSet, listed

logger = logging.getLogger(__name__)
POOLS = ("ospl-macos-arm64", "ospl-windows-x64")


class Placement:
    def __init__(self, store, access, http, config, key):
        self.store = store
        self.access = access
        self.http = http
        self.config = config
        self.key = key
        self.errors = {}
        store.db.executescript("""
            CREATE TABLE IF NOT EXISTS organization_pools(
                pool TEXT PRIMARY KEY, target TEXT NOT NULL, group_id INTEGER NOT NULL, set_id INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS acquisitions(target TEXT, set_id INTEGER, request INTEGER, repo TEXT, state TEXT, updated INTEGER, PRIMARY KEY(target,set_id,request));
            DROP TABLE IF EXISTS placement;
            DROP TABLE IF EXISTS placement_sets;
        """)

    def requests(self, repo):
        return [
            dict(r)
            for r in self.store.db.execute(
                """SELECT a.request,a.state,a.updated FROM acquisitions a
                JOIN organization_pools p USING(target,set_id)
                WHERE a.repo=? COLLATE NOCASE AND a.state NOT IN ('JobCompleted','released')
                ORDER BY a.updated DESC""",
                (repo,),
            )
        ]

    def snapshot(self):
        pools = {
            r["pool"]: dict(r)
            for r in self.store.db.execute("""
                SELECT p.*,
                    count(CASE WHEN a.state='available' THEN 1 END) AS available_requests,
                    count(CASE WHEN a.state IN ('pending','unconfirmed') THEN 1 END) AS unconfirmed_requests,
                    count(CASE WHEN a.state='acquired' THEN 1 END) AS acquired_requests,
                    count(CASE WHEN a.state='JobAssigned' THEN 1 END) AS assigned_requests,
                    count(CASE WHEN a.state='JobStarted' THEN 1 END) AS running_requests
                FROM organization_pools p LEFT JOIN acquisitions a USING(target,set_id)
                GROUP BY p.pool
            """)
        }
        return [
            dict(
                pools.get(pool, {}),
                pool=pool,
                connected=pool in self.store.clients,
                error=self.errors.get(pool),
            )
            for pool in POOLS
        ]

    async def resolve(self, client, pool, binding):
        db = self.store.db
        group = binding["group_id"]
        org = binding["organization"]
        known = db.execute(
            "SELECT group_id,set_id,target FROM organization_pools WHERE pool=?",
            (pool,),
        ).fetchone()
        if known and known["group_id"] != group:
            raise ValueError(
                "Saved scale set belongs to another organization runner group"
            )
        await client.verify_org_group(binding["group_name"])
        if not known:
            await self.check_conflicts(client, pool, org, group)
        if not self.access.ready:
            raise ValueError("Waiting for the organization runner group to be verified")
        entry = await client.resolve(known["set_id"] if known else None)
        target = f"https://github.com/{org}"
        with db:
            if known and known["target"] != target:
                # A renamed organization keeps its installation, group and open requests.
                db.execute(
                    "UPDATE acquisitions SET target=? WHERE target=? AND set_id=?",
                    (target, known["target"], known["set_id"]),
                )
            db.execute(
                "INSERT INTO organization_pools VALUES(?,?,?,?) ON CONFLICT(pool) DO UPDATE SET target=excluded.target",
                (pool, target, group, entry["id"]),
            )
        return entry, target

    async def check_conflicts(self, client, pool, org, group):
        # Labels alone can match other organization runners. Inspect the fleet
        # before adopting or provisioning the public name for the first time.
        root = f"orgs/{org}/actions"
        groups = await self.access.api.pages(f"{root}/runner-groups", "runner_groups")
        if group not in groups:
            raise ValueError(
                "The verified runner group is missing from the organization"
            )
        for gid, other in groups.items():
            runtime_id = (
                client.runtime_group_id
                if gid == group
                else (await client.lookup_group(other["name"]))["id"]
            )
            entries = listed(
                await client.admin(
                    "GET", SETS, query={"runnerGroupId": str(runtime_id)}
                )
            )
            for entry in entries:
                if gid == group and entry["name"] == pool:
                    continue
                if entry["name"].casefold() == pool or any(
                    label["name"].casefold() == pool for label in entry["labels"]
                ):
                    raise ValueError(
                        f"Scale set {entry['id']} in organization group {gid} already advertises {pool}"
                    )
        runners = await self.access.api.pages(f"{root}/runners", "runners")
        for runner in runners.values():
            if any(label["name"].casefold() == pool for label in runner["labels"]):
                raise ValueError(
                    f"Organization runner {runner['id']} also advertises {pool}. Check its registration before starting the pool."
                )

    async def serve(self, pool):
        while True:
            client = None
            delay = 2
            try:
                if not self.store.capacity[pool]:
                    self.errors[pool] = "Awaiting worker enrollment."
                elif not self.access.ready:
                    self.errors[pool] = (
                        self.access.error
                        or "Waiting for verified organization runner group."
                    )
                else:
                    binding = self.access.binding
                    client = ScaleSet(
                        self.http,
                        self.config,
                        self.key,
                        pool,
                        binding["organization"],
                        binding["group_id"],
                    )
                    entry, target = await self.resolve(client, pool, binding)
                    await self.consume(client, entry, pool, target)
            except (
                aiohttp.ClientError,
                TimeoutError,
                RequestFailed,
                AccessError,
                KeyError,
                ValueError,
            ) as exc:
                self.errors[pool] = (
                    f"Organization listener: {exc if isinstance(exc, (RequestFailed, AccessError, ValueError)) else type(exc).__name__}. Check registration permissions, group policy and listener connectivity."
                )
                logger.warning("%s %s", pool, self.errors[pool])
                delay = max(20, getattr(exc, "retry_after", 0))
            finally:
                self.store.clients.pop(pool, None)
                if client and client.session:
                    try:
                        async with asyncio.timeout(5):
                            await client.admin("DELETE", client.session_path)
                    except (TimeoutError, aiohttp.ClientError, RequestFailed):
                        logger.warning("%s session close unconfirmed", pool)
            await asyncio.sleep(delay)

    def empty(self, stats, pool):
        return (
            all(
                stats.get(key) == 0
                for key in (
                    "totalAssignedJobs",
                    "totalRunningJobs",
                    "totalAvailableJobs",
                    "totalAcquiredJobs",
                )
            )
            and not self.store.db.execute(
                "SELECT 1 FROM slots WHERE pool=? AND lease<>''", (pool,)
            ).fetchone()
        )

    async def consume(self, client, entry, pool, target):
        db = self.store.db
        set_id = entry["id"]
        stats = await client.open()
        history = f"organization/{set_id}/{pool}"

        def record(_, events, stats):
            self.store.record(pool, events, stats, history=history)
            with db:
                for e in events:
                    kind = e["messageType"]
                    if "runnerRequestId" not in e:
                        continue
                    if kind not in (
                        "JobAvailable",
                        "JobAssigned",
                        "JobStarted",
                        "JobCompleted",
                    ):
                        continue
                    repo = e.get("repositoryName", "")
                    if repo and "/" not in repo and e.get("ownerName"):
                        repo = e["ownerName"] + "/" + repo
                    db.execute(
                        """
                        INSERT INTO acquisitions VALUES(?,?,?,?,?,?) ON CONFLICT(target,set_id,request)
                        DO UPDATE SET repo=coalesce(nullif(excluded.repo,''),acquisitions.repo),
                        state=excluded.state,updated=excluded.updated
                        WHERE excluded.state<>'available' AND acquisitions.state<>'JobCompleted'
                        AND NOT (acquisitions.state='JobStarted' AND excluded.state='JobAssigned')
                    """,
                        (
                            target,
                            set_id,
                            e["runnerRequestId"],
                            repo,
                            "available" if kind == "JobAvailable" else kind,
                            int(time.time()),
                        ),
                    )
                if stats is not None and self.empty(stats, pool):
                    db.execute(
                        "UPDATE acquisitions SET state='released', updated=? WHERE target=? AND set_id=? AND state NOT IN ('JobCompleted','released')",
                        (int(time.time()), target, set_id),
                    )
                db.execute(
                    "DELETE FROM acquisitions WHERE state IN ('JobCompleted','released') AND updated<?",
                    (int(time.time()) - 7 * 86400,),
                )

        def journal(events, ids, acquired):
            accepted = set(acquired or [])
            with db:
                for e in events:
                    request = e.get("runnerRequestId")
                    if request in ids:
                        repo = e.get("repositoryName", "")
                        if repo and "/" not in repo and e.get("ownerName"):
                            repo = e["ownerName"] + "/" + repo
                        status = (
                            "pending"
                            if acquired is None
                            else ("acquired" if request in accepted else "unconfirmed")
                        )
                        db.execute(
                            """INSERT INTO acquisitions VALUES(?,?,?,?,?,?) ON CONFLICT(target,set_id,request)
                        DO UPDATE SET state=excluded.state,updated=excluded.updated WHERE acquisitions.state IN ('available','pending','unconfirmed')""",
                            (
                                target,
                                set_id,
                                request,
                                repo,
                                status,
                                int(time.time()),
                            ),
                        )

        record(pool, [], stats)
        self.store.clients[pool] = client
        self.errors.pop(pool, None)
        await client.consume(
            lambda: self.store.advertised(pool),
            record,
            journal,
            accepting=lambda: self.access.ready,
        )
