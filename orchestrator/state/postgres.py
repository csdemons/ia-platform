from psycopg_pool import AsyncConnectionPool


SCHEMA = """
CREATE TABLE IF NOT EXISTS orchestrator_runs (
    id uuid PRIMARY KEY,
    tenant text NOT NULL,
    status text NOT NULL DEFAULT 'running',
    mode text,
    model_alias text,
    signals text[] NOT NULL DEFAULT '{}',
    reason text,
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz
);
CREATE TABLE IF NOT EXISTS orchestrator_steps (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES orchestrator_runs(id) ON DELETE CASCADE,
    name text NOT NULL,
    status text NOT NULL,
    elapsed_ms integer NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS orchestrator_steps_by_run ON orchestrator_steps(run_id, id);
"""


class RunStore:
    def __init__(self, pool: AsyncConnectionPool):
        self.pool = pool

    async def setup(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(SCHEMA)

    async def start(self, run_id: str, tenant: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO orchestrator_runs (id, tenant) VALUES (%s, %s)", (run_id, tenant),
            )

    async def record(self, run_id: str, step: str, status: str, elapsed_ms: int) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                """INSERT INTO orchestrator_steps (run_id, name, status, elapsed_ms)
                   VALUES (%s, %s, %s, %s)""",
                (run_id, step, status, elapsed_ms),
            )

    async def finish(
        self, run_id: str, status: str, *, mode=None, alias=None, signals=None, reason=None,
    ) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                """UPDATE orchestrator_runs
                   SET status=%s, mode=%s, model_alias=%s, signals=%s, reason=%s, finished_at=now()
                   WHERE id=%s AND finished_at IS NULL""",
                (status, mode, alias, signals or [], reason, run_id),
            )

    async def lookup(self, run_id: str, tenant: str) -> dict | None:
        async with self.pool.connection() as conn:
            run = await (await conn.execute(
                """SELECT id, status, mode, model_alias, signals, reason, started_at, finished_at
                   FROM orchestrator_runs WHERE id=%s AND tenant=%s""",
                (run_id, tenant),
            )).fetchone()
            if run is None:
                return None
            run["steps"] = await (await conn.execute(
                """SELECT name, status, elapsed_ms, recorded_at
                   FROM orchestrator_steps WHERE run_id=%s ORDER BY id""",
                (run_id,),
            )).fetchall()
            return run
