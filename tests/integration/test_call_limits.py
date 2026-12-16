import os

from app.call_limits import connect_for_retrieval

DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgres://tax_research:tax_research@localhost:5432/tax_research"
)


def test_retrieval_connection_bounds_every_statement_server_side():
    with connect_for_retrieval(DATABASE_URL) as conn:
        (value,) = conn.execute("SHOW statement_timeout").fetchone()

    assert value == "10s"
