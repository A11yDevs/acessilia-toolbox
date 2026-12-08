"""Actual REST server with an independent observation of Core's pre-wire intent."""

import json
import os
import sqlite3
from pathlib import Path

from tests.fixtures.durable_http_server import create_test_app as durable_app


def create_test_app():
    app = durable_app()
    directory = Path(os.environ["DURABLE_HTTP_STATE"])

    @app.middleware("http")
    async def observe_intent(request, call_next):
        if request.url.path.endswith(":execute") and request.method == "POST":
            operation_id = request.headers.get("X-Acessilia-Operation-Id")
            if operation_id and request.headers.get("X-Acessilia-Task-Id", "").startswith("core-"):
                with sqlite3.connect(os.environ["DURABLE_HTTP_CORE_JOURNAL"]) as connection:
                    row = connection.execute(
                        "SELECT state, authority, last_attempt_id, submitted_at "
                        "FROM operation_journal WHERE operation_id=?",
                        (operation_id,),
                    ).fetchone()
                assert row[0] in {"submitted", "unresolved", "finished"}
                assert row[1] == request.headers["X-Acessilia-Expected-Authority-Id"]
                assert row[2] == request.headers["X-Acessilia-Attempt-Id"]
                assert row[3] is not None
                with (directory / "intent-observed").open("a") as output:
                    output.write(json.dumps({"operation_id": operation_id, "row": row[:2]}) + "\n")
        return await call_next(request)

    return app
