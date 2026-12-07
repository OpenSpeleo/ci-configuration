"""Persistent runner reservations and observed GitHub job history."""

import hmac
import re
import sqlite3
import time
from collections import Counter
from uuid import uuid4

HEARTBEAT_SECONDS = 30

PHASES = ("JobAvailable", "JobAssigned", "JobStarted", "JobCompleted")


class Inventory:
    def __init__(self, path, hosts):
        self.hosts = {}
        self.capacity = Counter()
        self.clients = {}
        self.can_issue = lambda pool: True
        self.stats = {}
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS slots(host TEXT, slot INTEGER, pool TEXT, seen INTEGER DEFAULT 0,
              available INTEGER DEFAULT 0, lease TEXT DEFAULT '', issued INTEGER DEFAULT 0,
              finishing INTEGER DEFAULT 0, confirmed INTEGER DEFAULT 0, PRIMARY KEY(host,slot));
            CREATE TABLE IF NOT EXISTS enrolled_hosts(host TEXT PRIMARY KEY, pool TEXT NOT NULL, slots INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS machines(id TEXT PRIMARY KEY, host TEXT NOT NULL UNIQUE);
            CREATE TABLE IF NOT EXISTS host_epochs(host TEXT PRIMARY KEY, identity TEXT NOT NULL UNIQUE);
            CREATE TABLE IF NOT EXISTS retired_hosts(host TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS host_claims(host TEXT PRIMARY KEY, digest TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS host_updates(host TEXT PRIMARY KEY, owner TEXT NOT NULL, expires INTEGER NOT NULL);
            CREATE TEMP TABLE configured_hosts(host TEXT PRIMARY KEY, slots INTEGER NOT NULL);
            CREATE TEMP VIEW current_slots AS
              SELECT s.* FROM slots s JOIN configured_hosts h ON h.host=s.host
              WHERE s.slot<=h.slots;
            CREATE TABLE IF NOT EXISTS jobs(pool TEXT NOT NULL, request INTEGER NOT NULL, name TEXT NOT NULL,
              repo TEXT NOT NULL, run INTEGER NOT NULL, runner TEXT NOT NULL, phase INTEGER NOT NULL,
              result TEXT NOT NULL, updated INTEGER NOT NULL, PRIMARY KEY(pool,request));
            CREATE INDEX IF NOT EXISTS jobs_phase_time ON jobs(phase,updated DESC);
        """)
        with self.db:
            if "worker_commit" not in {
                r["name"] for r in self.db.execute("PRAGMA table_info(slots)")
            }:
                self.db.execute(
                    "ALTER TABLE slots ADD COLUMN worker_commit TEXT NOT NULL DEFAULT ''"
                )
            self.db.execute("UPDATE slots SET available=0")
        registered = {
            r["host"]: {"pool": r["pool"], "slots": r["slots"]}
            for r in self.db.execute("SELECT * FROM enrolled_hosts")
        }
        retired = {r[0] for r in self.db.execute("SELECT host FROM retired_hosts")}
        for name, host in (hosts | registered).items():
            if name in retired:
                continue
            self.configure(name, host["pool"], host["slots"], persist=False)

    def configure(
        self,
        name,
        pool,
        slots,
        *,
        persist=True,
        claim=None,
        authenticated=False,
        machine=None,
    ):
        if (
            not name
            or pool not in ("ospl-macos-arm64", "ospl-windows-x64")
            or type(slots) is not int
            or not 1 <= slots <= 64
        ):
            raise ValueError("Invalid host inventory")
        old = self.hosts.get(name)
        if claim and old and not authenticated and not self.owns_claim(name, claim):
            raise ValueError(
                "This machine name is already registered on the scheduler. After uninstalling the old worker, remove its offline registration in the dashboard under Worker setup, then retry with the same name."
            )
        if old and old["pool"] != pool:
            raise ValueError("This name is already used on another platform.")
        if (
            old
            and slots < old["slots"]
            and self.db.execute(
                "SELECT 1 FROM current_slots WHERE host=? AND slot>? AND lease<>'' LIMIT 1",
                (name, slots),
            ).fetchone()
        ):
            raise ValueError(
                "Wait for the higher-numbered processes to finish their jobs before reducing the count."
            )
        with self.db:
            if machine:
                self.bind_machine(machine, name, pool)
            if persist:
                self.db.execute("DELETE FROM retired_hosts WHERE host=?", (name,))
            if claim:
                self.db.execute(
                    "INSERT OR REPLACE INTO host_claims VALUES(?,?)", (name, claim)
                )
            if persist:
                self.db.execute(
                    "INSERT OR REPLACE INTO enrolled_hosts VALUES(?,?,?)",
                    (name, pool, slots),
                )
            self.db.execute(
                "INSERT OR REPLACE INTO configured_hosts VALUES(?,?)", (name, slots)
            )
            self.db.executemany(
                "INSERT INTO slots(host,slot,pool) VALUES(?,?,?) ON CONFLICT(host,slot) DO UPDATE SET pool=excluded.pool",
                ((name, i, pool) for i in range(1, slots + 1)),
            )
        self.hosts[name] = {"pool": pool, "slots": slots}
        self.capacity[pool] += slots - (old["slots"] if old else 0)

    def bind_machine(self, machine, host, pool):
        previous = self.db.execute(
            "SELECT id FROM machines WHERE host=?", (host,)
        ).fetchone()
        if pool == "ospl-windows-x64":
            match = re.fullmatch(r"win:([a-f0-9]{64}):([a-f0-9]{64})", machine)
            if not match:
                if previous and previous[0] == machine:
                    return
                raise ValueError(
                    "Download the current Windows Runner ZIP to identify this Windows installation."
                )
            machine = "win:" + match[1]
            legacy = match[2]
        else:
            legacy = None
            if not re.fullmatch(r"[a-f0-9]{64}", machine):
                raise ValueError("Invalid macOS hardware identifier")
        owner = self.db.execute(
            "SELECT host FROM machines WHERE id=?", (machine,)
        ).fetchone()
        if owner and owner[0] != host:
            raise ValueError(
                f"This installation is registered as {owner[0]}, so it cannot also register as {host}."
            )
        if previous and previous[0] != machine:
            if previous[0] != legacy:
                raise ValueError(
                    f"The name {host} belongs to a different installation."
                )
            # Enrollment already verified the existing claim or named certificate;
            # replacement already verified the host's update lease.
            self.db.execute("UPDATE machines SET id=? WHERE host=?", (machine, host))
        else:
            self.db.execute(
                "INSERT OR IGNORE INTO machines VALUES(?,?)", (machine, host)
            )

    def owns_claim(self, host, digest):
        row = self.db.execute(
            "SELECT digest FROM host_claims WHERE host=?", (host,)
        ).fetchone()
        return bool(row and hmac.compare_digest(row[0], digest))

    def certificate_name(self, host):
        row = self.db.execute(
            "SELECT identity FROM host_epochs WHERE host=?", (host,)
        ).fetchone()
        return row[0] if row else host

    def authenticated_host(self, identity):
        if identity in self.hosts:
            return identity if self.certificate_name(identity) == identity else ""
        row = self.db.execute(
            "SELECT host FROM host_epochs WHERE identity=?", (identity,)
        ).fetchone()
        return row[0] if row and row[0] in self.hosts else ""

    def offline_hosts(self):
        return [
            row[0]
            for row in self.db.execute(
                """SELECT host FROM configured_hosts h WHERE NOT EXISTS
            (SELECT 1 FROM slots s WHERE s.host=h.host AND (s.seen>=? OR s.lease<>''))
            AND NOT EXISTS (SELECT 1 FROM host_updates u WHERE u.host=h.host AND u.expires>?)
            ORDER BY host""",
                (time.time() - HEARTBEAT_SECONDS, time.time()),
            )
        ]

    def forget(self, host):
        if host not in self.offline_hosts():
            raise ValueError(
                "Stop the worker and wait for its last heartbeat and job to clear."
            )
        self.unregister(host)

    def unregister(self, host, *, machine=None):
        """Retire a stopped worker and revoke its previous certificate identity."""
        with self.db:
            if (
                machine is not None
                and self.db.execute(
                    "SELECT 1 FROM machines WHERE host=?", (host,)
                ).fetchone()
            ):
                self.bind_machine(machine, host, self.hosts[host]["pool"])
            self._remove_registration(host)
        old = self.hosts.pop(host)
        self.capacity[old["pool"]] -= old["slots"]
        if not self.capacity[old["pool"]]:
            del self.capacity[old["pool"]]

    def _remove_registration(self, host):
        for table in (
            "slots",
            "configured_hosts",
            "enrolled_hosts",
            "host_claims",
            "host_updates",
            "machines",
        ):
            self.db.execute(f"DELETE FROM {table} WHERE host=?", (host,))
        self.db.execute("INSERT OR IGNORE INTO retired_hosts VALUES(?)", (host,))
        # Credentials from the removed installation cannot authenticate as its successor.
        self.db.execute(
            "INSERT OR REPLACE INTO host_epochs VALUES(?,?)",
            (host, f"{uuid4().hex}.worker"),
        )

    def replace_machine(self, host, names, machine, owner, now, *, force=False):
        if host not in names or any(
            name not in self.hosts
            or self.hosts[name]["pool"] != self.hosts[host]["pool"]
            for name in names
        ):
            raise ValueError("Invalid replacement registrations")
        aliases = set(names) - {host}
        with self.db:
            for name in names:
                if not self.db.execute(
                    "SELECT 1 FROM host_updates WHERE host=? AND owner=? AND expires>?",
                    (name, owner, now),
                ).fetchone():
                    raise ValueError(
                        "Each registration must authorize this replacement"
                    )
                if force:
                    # The updater has stopped the old services and confirmed the replacements.
                    self.db.execute(
                        "UPDATE slots SET lease='',issued=0,confirmed=0,finishing=0 WHERE host=?",
                        (name,),
                    )
                elif self.db.execute(
                    "SELECT 1 FROM slots WHERE host=? AND lease<>''", (name,)
                ).fetchone():
                    raise ValueError("A slot is busy")
            self.bind_machine(machine, host, self.hosts[host]["pool"])
            for name in aliases:
                if self.db.execute(
                    "SELECT 1 FROM machines WHERE host=?", (name,)
                ).fetchone():
                    raise ValueError("Another physical machine owns that registration")
                self._remove_registration(name)
        for name in aliases:
            retired = self.hosts.pop(name)
            self.capacity[retired["pool"]] -= retired["slots"]

    def begin_update(self, host, owner, now, *, force=False):
        with self.db:
            self.db.execute("DELETE FROM host_updates WHERE expires<=?", (now,))
            existing = self.db.execute(
                "SELECT owner FROM host_updates WHERE host=?", (host,)
            ).fetchone()
            if existing and existing[0] != owner:
                raise ValueError("An update is already running on this machine.")
            if (
                not force
                and self.db.execute(
                    "SELECT 1 FROM current_slots WHERE host=? AND lease<>''", (host,)
                ).fetchone()
            ):
                raise ValueError(
                    "A worker has a job. Run the updater again when it finishes."
                )
            self.db.execute(
                "INSERT OR REPLACE INTO host_updates VALUES(?,?,?)",
                (host, owner, now + 900),
            )
            self.db.execute("UPDATE slots SET available=0 WHERE host=?", (host,))

    def end_update(self, host, owner):
        with self.db:
            self.db.execute(
                "DELETE FROM host_updates WHERE host=? AND owner=?", (host, owner)
            )

    def ready(self):
        recent = self.db.execute(
            "SELECT DISTINCT pool FROM current_slots WHERE seen>=?",
            (time.time() - HEARTBEAT_SECONDS,),
        )
        return (
            bool(self.capacity)
            and all(self.can_issue(pool) for pool in self.capacity)
            and set(self.capacity) == self.clients.keys() == {r[0] for r in recent}
        )

    def reserve(self, name, report, now):
        """A reservation is committed before asynchronous JIT registration begins."""
        pool = self.hosts[name]["pool"]
        slot, active, available = (
            report["slot"],
            report.get("active", ""),
            report.get("available", False),
        )
        with self.db:
            if self.db.execute(
                "SELECT 1 FROM host_updates WHERE host=? AND expires>?", (name, now)
            ).fetchone():
                available = False
            lease, issued = self.db.execute(
                "SELECT lease,issued FROM slots WHERE host=? AND slot=?", (name, slot)
            ).fetchone()
            if not active and (now - issued > 90 or report.get("finished") == lease):
                lease = ""
            if active and active != lease:
                raise ValueError("Unexpected lease")
            self.db.execute(
                """UPDATE slots SET seen=?,available=?,lease=?,confirmed=?,worker_commit=?,
                finishing=CASE WHEN ?='' THEN 0 ELSE finishing END WHERE host=? AND slot=?""",
                (
                    now,
                    available,
                    lease,
                    bool(active),
                    report.get("commit", ""),
                    lease,
                    name,
                    slot,
                ),
            )
            if (
                lease
                or not available
                or pool not in self.clients
                or not self.can_issue(pool)
            ):
                return None
            occupied = self.db.execute(
                """SELECT count(*) FROM current_slots WHERE pool=? AND lease<>''
                AND finishing=0 AND (confirmed OR issued>=?)""",
                (pool, now - 90),
            ).fetchone()[0]
            if occupied >= self.stats[pool]["totalAssignedJobs"]:
                return None
            chosen = self.db.execute(
                """SELECT host, min(CASE WHEN available AND seen>=? AND lease='' THEN slot END) AS first_free FROM current_slots WHERE pool=? GROUP BY host
                HAVING sum(available AND seen>=? AND lease='')>0
                ORDER BY first_free,1.0*sum(lease<>'')/count(*),max(issued),host LIMIT 1""",
                (now - HEARTBEAT_SECONDS, pool, now - HEARTBEAT_SECONDS),
            ).fetchone()
            if tuple(chosen) != (name, slot):
                return None
            lease = f"{name}-{uuid4()}"
            self.db.execute(
                "UPDATE slots SET lease=?,issued=?,finishing=0 WHERE host=? AND slot=?",
                (lease, now, name, slot),
            )
            return self.clients[pool], lease

    def record(self, pool, events, stats, *, history=None):
        history = history or pool
        now = int(time.time())
        with self.db:
            for event in events:
                kind = event["messageType"]
                if kind not in PHASES:
                    continue
                repo = event.get("repositoryName", "")
                if repo and "/" not in repo and event.get("ownerName"):
                    repo = event["ownerName"] + "/" + repo
                runner = event.get("runnerName", "")
                if kind == "JobCompleted" and runner:
                    self.db.execute(
                        "UPDATE slots SET finishing=1 WHERE lease=?", (runner,)
                    )
                if "runnerRequestId" not in event:
                    continue
                self.db.execute(
                    """INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(pool,request) DO UPDATE SET
                    name=coalesce(nullif(excluded.name,''),jobs.name),
                    repo=coalesce(nullif(excluded.repo,''),jobs.repo),
                    run=coalesce(nullif(excluded.run,0),jobs.run),
                    runner=coalesce(nullif(excluded.runner,''),jobs.runner),
                    phase=excluded.phase,result=excluded.result,updated=excluded.updated
                    WHERE excluded.phase>jobs.phase""",
                    (
                        history,
                        event["runnerRequestId"],
                        event.get("jobDisplayName", ""),
                        repo,
                        event.get("workflowRunId", 0),
                        runner,
                        PHASES.index(kind),
                        event.get("result", ""),
                        now,
                    ),
                )
            if stats is not None:
                running = stats["totalRunningJobs"]
                if not running:
                    self.db.execute(
                        "DELETE FROM jobs WHERE pool=? AND phase=2", (history,)
                    )
                if (
                    stats["totalAssignedJobs"] == running
                    and not stats["totalAvailableJobs"]
                ):
                    self.db.execute(
                        "DELETE FROM jobs WHERE pool=? AND phase<2", (history,)
                    )
            self.db.execute(
                "DELETE FROM jobs WHERE phase=3 AND updated<?", (now - 7 * 86400,)
            )
        if stats is not None:
            self.stats[pool] = stats

    def advertised(self, pool):
        """Count occupied slots and fresh free slots reported by the supervisors."""
        row = self.db.execute(
            """
            SELECT count(*) FROM current_slots WHERE pool=? AND
            (lease<>'' OR (available AND seen>=? AND host NOT IN
            (SELECT host FROM host_updates WHERE expires>?)))
        """,
            (pool, time.time() - HEARTBEAT_SECONDS, time.time()),
        ).fetchone()
        return row[0]

    def snapshot(self):
        pools = []
        for name in sorted(self.capacity):
            stats = self.stats.get(name, {})
            running = stats.get("totalRunningJobs", 0)
            pools.append(
                {
                    "name": name,
                    "live": name in self.clients,
                    "running": running,
                    "queued": max(0, stats.get("totalAssignedJobs", 0) - running),
                    "available": stats.get("totalAvailableJobs", 0),
                    "acquired": stats.get("totalAcquiredJobs", 0),
                    "free": self.db.execute(
                        "SELECT count(*) FROM current_slots WHERE pool=? AND seen>=? AND available AND lease=''",
                        (name, time.time() - HEARTBEAT_SECONDS),
                    ).fetchone()[0],
                }
            )
        slots = []
        for row in self.db.execute("SELECT * FROM current_slots ORDER BY host,slot"):
            slot = dict(row)
            if not slot["seen"]:
                state = "Awaiting host"
            elif time.time() - slot["seen"] > HEARTBEAT_SECONDS:
                state = "Offline"
            elif slot["finishing"]:
                state = "Finishing"
            elif slot["confirmed"]:
                state = "Runner online"
            elif slot["lease"]:
                state = "Starting"
            else:
                state = "Idle" if slot["available"] else "Unavailable"
            slot["state"] = state
            slots.append(slot)
        machines = self.db.execute(
            """SELECT s.host AS name, sum(s.seen>=:cutoff) AS workers, h.slots AS capacity, max(s.seen) AS last_seen,
                      coalesce(group_concat(DISTINCT CASE WHEN s.seen>=:cutoff THEN s.worker_commit END), group_concat(DISTINCT s.worker_commit)) AS commits
               FROM current_slots s JOIN configured_hosts h ON s.host=h.host
               WHERE s.seen>0
               GROUP BY s.host,h.slots ORDER BY s.host""",
            {"cutoff": time.time() - HEARTBEAT_SECONDS},
        )
        return {
            "configured": True,
            "pools": pools,
            "slots": slots,
            "machines": [
                dict(machine, commits=sorted(machine["commits"].split(",")))
                for machine in machines
            ],
        }
