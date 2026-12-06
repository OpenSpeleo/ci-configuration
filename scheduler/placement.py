"""Switch one drained pool at a time, with replayable scale-set renames."""

import asyncio
import logging
import time

import aiohttp
from repository_access import AccessError, ineligible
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
        self.transitions = {pool: asyncio.Lock() for pool in POOLS}
        self.legacy = (
            len(
                config.get("github_url", "")
                .removeprefix("https://github.com/")
                .strip("/")
                .split("/")
            )
            == 2
        )
        db = store.db
        db.executescript("""
            CREATE TABLE IF NOT EXISTS placement(pool TEXT PRIMARY KEY, active TEXT NOT NULL, desired TEXT NOT NULL, parking INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS placement_sets(pool TEXT, scope TEXT, target TEXT, group_id INTEGER, set_id INTEGER, PRIMARY KEY(pool,scope));
            CREATE TABLE IF NOT EXISTS acquisitions(target TEXT, set_id INTEGER, request INTEGER, repo TEXT, state TEXT, updated INTEGER, PRIMARY KEY(target,set_id,request));
        """)
        with db:
            initial = "legacy" if self.legacy else "organization"
            db.executemany(
                "INSERT OR IGNORE INTO placement(pool,active,desired) VALUES(?,?,?)",
                [(p, initial, initial) for p in POOLS],
            )

    def state(self, pool):
        return self.store.db.execute(
            "SELECT * FROM placement WHERE pool=?", (pool,)
        ).fetchone()

    async def request(self, pool, desired, expected):
        if pool not in self.transitions:
            raise ValueError("Unknown placement")
        async with self.transitions[pool]:
            await self.change(pool, desired, expected)

    async def change(self, pool, desired, expected):
        row = self.state(pool)
        if (
            row is None
            or desired not in ("legacy", "organization")
            or desired == "legacy"
            and not self.legacy
        ):
            raise ValueError("Unknown placement")
        if row["desired"] == desired:
            return
        if expected != row["desired"]:
            raise ValueError("Placement changed. Refresh and retry.")
        if desired == row["active"]:
            # The inactive set has never acquired this pool's budget. A stalled
            # transition can be cancelled even if its destination is offline.
            with self.store.db:
                self.store.db.execute(
                    "UPDATE placement SET desired=active,parking=0 WHERE pool=?",
                    (pool,),
                )
            return
        if desired == "legacy" and row["active"] == "organization":
            await self.verify_legacy(pool)
        if desired == "organization":
            await self.access.refresh()
            if not self.prepared():
                raise ValueError(
                    "Verify the organization group and legacy repository access first."
                )
            await self.prepare_organization(pool)
        # GitHub calls above can overlap another operator submitting this form.
        row = self.state(pool)
        if row["desired"] == desired:
            return
        if row["desired"] != expected:
            raise ValueError("Placement changed. Refresh and retry.")
        with self.store.db:
            self.store.db.execute(
                "UPDATE placement SET desired=?,parking=0 WHERE pool=?", (desired, pool)
            )

    async def verify_legacy(self, pool):
        # A rollback can remain possible after the org group loses authority.
        # Validate the old repo under this installation, then register at its
        # own scope and look up the previously recorded set by ID.
        binding = self.access.binding
        known = self.store.db.execute(
            "SELECT * FROM placement_sets WHERE pool=? AND scope='legacy'", (pool,)
        ).fetchone()
        if (
            not known
            or not binding.get("legacy_repository_id")
            or known["target"] != self.config["github_url"]
        ):
            raise ValueError(
                "Missing verified repository-scoped placement for rollback"
            )
        api = self.access.api
        install = await api.app("GET", f"app/installations/{api.installation_id}")
        if (
            install["id"] != binding["installation_id"]
            or install["account"]["type"] != "Organization"
            or install["account"]["id"] != binding["organization_id"]
            or install.get("suspended_at")
        ):
            raise ValueError(
                "The legacy repository's GitHub installation changed or is suspended"
            )
        repo = await api.installed(
            "GET",
            "repos/" + known["target"].removeprefix("https://github.com/").strip("/"),
        )
        if repo["id"] != binding["legacy_repository_id"] or ineligible(
            repo, binding["organization_id"]
        ):
            raise ValueError(
                "The legacy placement URL no longer identifies the verified eligible private repository"
            )
        client = ScaleSet(self.http, self.config, self.key, pool, known["group_id"])
        await client.resolve(known["set_id"])

    def prepared(self):
        binding = self.access.binding
        seeded = binding.get("legacy_repository_id")
        selected = any(
            r["id"] == seeded and r["effective"] and r["eligible"]
            for r in self.access.snapshot()["repositories"]
        )
        return (
            self.access.ready
            and binding.get("group_id")
            and (not self.legacy or binding.get("legacy_seeded") and selected)
        )

    async def prepare_organization(self, pool):
        # Verify registration and provision a dormant set before draining a healthy listener.
        binding = self.access.binding
        target = "https://github.com/" + binding["organization"]
        group = binding["group_id"]
        client = ScaleSet(
            self.http, dict(self.config, github_url=target), self.key, pool, group
        )
        known = self.store.db.execute(
            "SELECT * FROM placement_sets WHERE pool=? AND scope='organization'",
            (pool,),
        ).fetchone()
        if known and known["group_id"] != group:
            raise ValueError("Organization group changed since preparation")
        groups = await self.access.api.pages(
            f"orgs/{binding['organization']}/actions/runner-groups", "runner_groups"
        )
        await client.verify_org_group(binding["group_name"])
        # Permanent organization runners can also carry the pool label.
        runners = await self.access.api.pages(
            f"orgs/{binding['organization']}/actions/runners", "runners"
        )
        if any(
            pool.casefold() == label["name"].casefold()
            for runner in runners.values()
            for label in runner["labels"]
        ):
            raise ValueError(
                f"An organization runner already advertises {pool}. Wait for it to drain or resolve the label conflict."
            )
        for gid in groups:
            matches = await client.admin(
                "GET",
                SETS,
                query={"runnerGroupId": str(gid)},
            )
            if any(
                not known or e["id"] != known["set_id"] or gid != group
                for e in listed(matches)
                if e["name"].casefold() == pool.casefold()
                or any(
                    label["name"].casefold() == pool.casefold() for label in e["labels"]
                )
            ):
                raise ValueError(
                    f"Pool name {pool} is already registered in organization group {gid}. Review placement before migrating."
                )
        entry = await client.resolve(known["set_id"] if known else None, standby=True)
        with self.store.db:
            self.store.db.execute(
                "INSERT OR IGNORE INTO placement_sets VALUES(?,?,?,?,?)",
                (pool, "organization", target, group, entry["id"]),
            )

    def empty(self, stats, pool, *, retiring=False):
        if retiring and any(
            key not in stats
            for key in (
                "totalAssignedJobs",
                "totalAvailableJobs",
                "totalRunningJobs",
                "totalAcquiredJobs",
                "totalRegisteredRunners",
            )
        ):
            raise ValueError(
                "GitHub did not report every assignment, acquisition and runner count needed to retire the source safely"
            )
        if any(
            stats[k]
            for k in ("totalAssignedJobs", "totalRunningJobs", "totalAvailableJobs")
        ):
            return False
        return (
            stats.get("totalAcquiredJobs") == 0
            and stats.get("totalRegisteredRunners") == 0
            and not self.store.db.execute(
                "SELECT 1 FROM slots WHERE pool=? AND lease<>''", (pool,)
            ).fetchone()
        )

    def requests(self, repo):
        return [
            dict(r)
            for r in self.store.db.execute(
                "SELECT request,state,updated FROM acquisitions WHERE repo=? COLLATE NOCASE AND state NOT IN ('JobCompleted','released') ORDER BY updated DESC",
                (repo,),
            )
        ]

    def snapshot(self):
        return [
            dict(r, error=self.errors.get(r["pool"]), legacy=self.legacy)
            for r in self.store.db.execute("""
                SELECT p.*,s.target,s.group_id,s.set_id,
                    count(CASE WHEN a.state IN ('available','available (acquisition unknown)') THEN 1 END) AS available_requests,
                    count(CASE WHEN a.state IN ('pending','unconfirmed') THEN 1 END) AS unconfirmed_requests,
                    count(CASE WHEN a.state='acquired' THEN 1 END) AS acquired_requests,
                    count(CASE WHEN a.state='JobAssigned' THEN 1 END) AS assigned_requests,
                    count(CASE WHEN a.state='JobStarted' THEN 1 END) AS running_requests
                FROM placement p LEFT JOIN placement_sets s ON s.pool=p.pool AND s.scope=p.active
                LEFT JOIN acquisitions a ON a.target=s.target AND a.set_id=s.set_id AND a.state NOT IN ('JobCompleted','released')
                GROUP BY p.pool ORDER BY p.pool
            """)
        ]

    async def serve(self, pool):
        db = self.store.db
        while True:
            client = None
            delay = 2
            try:
                state = self.state(pool)
                scope = state["active"]
                if not self.store.capacity[pool]:
                    self.errors[pool] = "Awaiting worker enrollment."
                    await asyncio.sleep(2)
                    continue
                known = db.execute(
                    "SELECT * FROM placement_sets WHERE pool=? AND scope=?",
                    (pool, scope),
                ).fetchone()
                group_id = None
                target = self.config.get("github_url", "")
                if scope == "organization":
                    if not self.access.ready and not (
                        known and state["desired"] == "legacy"
                    ):
                        self.errors[pool] = (
                            "Waiting for verified organization runner group."
                        )
                        await asyncio.sleep(2)
                        continue
                    if not known:
                        await self.prepare_organization(pool)
                        continue
                    group_id = self.access.binding["group_id"]
                    target = "https://github.com/" + self.access.binding["organization"]
                if known and (
                    known["target"].casefold() != target.casefold()
                    or group_id
                    and group_id != known["group_id"]
                ):
                    raise ValueError("Saved scale set belongs to a different placement")
                client = ScaleSet(
                    self.http,
                    dict(self.config, github_url=target),
                    self.key,
                    pool,
                    known["group_id"] if known else group_id,
                )
                entry = await client.resolve(known["set_id"] if known else None)
                set_id = entry["id"]
                with db:
                    db.execute(
                        "INSERT OR IGNORE INTO placement_sets VALUES(?,?,?,?,?)",
                        (pool, scope, target, client.group_id, set_id),
                    )
                if state["parking"]:
                    async with self.transitions[pool]:
                        if not self.state(pool)["parking"]:
                            continue
                        if await self.park(client, entry, pool, scope):
                            continue
                    # A job can be assigned between the final check and the
                    # rename. Keep this set's listener and reservations until
                    # those requests and post-actions finish.
                    await self.consume(
                        client, entry, pool, scope, target, keep_name=True
                    )
                else:
                    if scope == "organization" and state["desired"] != "legacy":
                        await client.verify_org_group(self.access.binding["group_name"])
                    await self.consume(
                        client,
                        entry,
                        pool,
                        scope,
                        target,
                        keep_name=state["desired"] != scope,
                    )
            except (
                aiohttp.ClientError,
                TimeoutError,
                RequestFailed,
                AccessError,
                KeyError,
                ValueError,
            ) as exc:
                self.errors[pool] = (
                    f"{scope} listener: {exc if isinstance(exc, (RequestFailed, AccessError, ValueError)) else type(exc).__name__}. Check registration permissions, group policy and listener connectivity."
                )
                if scope == "organization" and self.state(pool)["desired"] == "legacy":
                    self.errors[pool] += (
                        " Source drain or parking is unconfirmed. Keep the source budget reserved and use the product hosted override until the operation succeeds."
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

    async def park(self, client, entry, pool, scope):
        # The source owns the budget through confirmed removal of its public
        # label, including crash recovery after an unacknowledged PATCH.
        desired = self.state(pool)["desired"]
        if desired == "legacy":
            await self.verify_legacy(pool)
        elif not self.prepared():
            raise ValueError(
                "Organization access changed during migration. Restore policy or cancel the drain."
            )
        if not self.empty(entry["statistics"], pool, retiring=True):
            return False
        parked = f"{pool}-parked-{entry['id']}"
        await client.rename(entry, parked)
        confirmed = await client.admin("GET", client.path)
        client.verify(confirmed, entry["id"])
        if confirmed["name"] != parked:
            raise ValueError(
                "Source label removal is unconfirmed; retaining the current placement"
            )
        if not self.empty(confirmed["statistics"], pool, retiring=True):
            return False
        if desired == "organization" and not self.prepared():
            raise ValueError(
                "Organization access changed after parking. Restore policy or cancel the drain."
            )
        with self.store.db:
            self.store.db.execute(
                "UPDATE placement SET active=desired,parking=0 WHERE pool=? AND active=? AND desired=? AND parking=1",
                (pool, scope, desired),
            )
        return True

    async def consume(self, client, entry, pool, scope, target, *, keep_name=False):
        db = self.store.db
        set_id = entry["id"]
        if not keep_name:
            await client.rename(entry, pool)
        if scope == "legacy":
            # Older schedulers persisted observed phases, without an acquisition journal.
            with db:
                db.execute(
                    """
                    INSERT OR IGNORE INTO acquisitions(target,set_id,request,repo,state,updated)
                    SELECT ?,?,request,repo,CASE phase WHEN 0 THEN 'available (acquisition unknown)'
                    WHEN 1 THEN 'JobAssigned' WHEN 2 THEN 'JobStarted' END,updated
                    FROM jobs WHERE pool=? AND phase BETWEEN 0 AND 2
                """,
                    (target, set_id, pool),
                )
        stats = await client.open()
        history = pool if scope == "legacy" else f"{scope}/{set_id}/{pool}"

        def record(_, events, stats):
            self.store.record(pool, events, stats, history=history)
            with db:
                for e in events:
                    kind = e["messageType"]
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
                    request = e["runnerRequestId"]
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
                        DO UPDATE SET state=excluded.state,updated=excluded.updated WHERE acquisitions.state IN ('available','available (acquisition unknown)','pending','unconfirmed')""",
                            (
                                target,
                                set_id,
                                request,
                                repo,
                                status,
                                int(time.time()),
                            ),
                        )

        def draining():
            return (
                keep_name
                or self.state(pool)["desired"] != scope
                or scope == "organization"
                and not self.access.ready
            )

        def drained():
            return (keep_name and self.state(pool)["desired"] == scope) or self.empty(
                self.store.stats[pool], pool
            )

        record(pool, [], stats)
        self.store.clients[pool] = client
        self.errors.pop(pool, None)
        await client.consume(
            lambda: self.store.advertised(pool),
            record,
            journal,
            draining,
            drained,
        )
        # Re-read the authoritative set after the last long poll before parking.
        fresh = await client.admin("GET", client.path)
        client.verify(fresh, set_id)
        record(pool, [], fresh["statistics"])
        if self.state(pool)["desired"] != scope and drained():
            with db:
                db.execute("UPDATE placement SET parking=1 WHERE pool=?", (pool,))
