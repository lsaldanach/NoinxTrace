"""Tell an unavailable database apart from a defect.

Driver messages can name hosts, SQL and values. Nothing here keeps or returns them.
"""

from asyncpg.exceptions import InvalidCachedStatementError
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

# Listed one by one: the driver's exception types also cover defects, such as a
# program limit (54000) that the same request would hit again.
_UNAVAILABLE_STATES = frozenset(
    {
        # The connection was never made or was lost.
        "08000",
        "08001",
        "08003",
        "08004",
        "08006",
        "08007",
        # The server refuses the application's credentials.
        "28000",
        "28P01",
        # Resources ran out: disk, memory, connections or a configured limit.
        "53000",
        "53100",
        "53200",
        "53300",
        "53400",
        # Shutdown, restart, dropped database or a server-side session timeout.
        "57000",
        "57P01",
        "57P02",
        "57P03",
        "57P04",
        "57P05",
        "25P03",
        # Storage I/O.
        "58000",
        "58030",
        # Degraded to read-only, for example after a failover.
        "25006",
        # Conflicts, locks and statement timeouts that succeed when repeated.
        "40000",
        "40001",
        "40003",
        "40P01",
        "55006",
        "55P03",
        "57014",
    }
)


class DatabaseUnavailable(SQLAlchemyError):
    """The network gave no database connection."""


def is_database_unavailable(error: BaseException) -> bool:
    """Whether the database could not be reached or used.

    A socket error is not enough on its own: the connection pool turns the ones
    raised while connecting into ``DatabaseUnavailable``. Constraint,
    programming, data and program limit errors are defects and answer False.
    """
    if isinstance(error, (DatabaseUnavailable, PoolTimeoutError)):
        return True
    if not isinstance(error, DBAPIError):
        return False
    # A schema change made a prepared statement stale. The next attempt passes.
    if isinstance(getattr(error.orig, "__cause__", None), InvalidCachedStatementError):
        return True
    state = getattr(error.orig, "sqlstate", None)
    if state:
        return state in _UNAVAILABLE_STATES
    # Without a state, only a lost connection counts: the driver also raises for
    # values it cannot encode and for misuse of a connection.
    return error.connection_invalidated
