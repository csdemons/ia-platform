import os
import re

from psycopg.conninfo import make_conninfo
import uvicorn


def run() -> None:
    if "ORCH_POSTGRES_DSN" not in os.environ:
        schema = os.environ.get("ORCH_PG_SCHEMA", "ia_docs")
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", schema, flags=re.ASCII):
            raise SystemExit("Invalid ORCH_PG_SCHEMA")
        connection = {
            "host": os.environ["ORCH_PG_HOST"],
            "port": os.environ.get("ORCH_PG_PORT", "5432"),
            "dbname": os.environ["ORCH_PG_DATABASE"],
            "user": os.environ["ORCH_PG_USER"],
            "password": os.environ.pop("ORCH_POSTGRES_PASSWORD"),
            "sslmode": "verify-full",
            "sslrootcert": os.environ["ORCH_CA_FILE"],
            "connect_timeout": "5",
            "options": f"-c search_path={schema}",
        }
        if hostaddr := os.environ.get("ORCH_PG_HOSTADDR"):
            connection["hostaddr"] = hostaddr
        os.environ["ORCH_POSTGRES_DSN"] = make_conninfo(**connection)

    uvicorn.run("orchestrator.app.main:app", host="0.0.0.0", port=8002)


if __name__ == "__main__":
    run()
