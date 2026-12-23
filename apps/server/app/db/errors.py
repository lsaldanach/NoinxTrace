"""Tell an unavailable database apart from a defect.

Driver messages can name hosts, SQL and values. Nothing here keeps or returns them.
"""

from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

# SQLSTATE classes: connection failure, insufficient resources, operator
# intervention such as a shutdown, and system errors.
_UNAVAILABLE_CLASSES = ("08", "53", "57P", "58")


class DatabaseUnavailable(SQLAlchemyError):
    """The network gave no database connection."""


def is_database_unavailable(error: BaseException) -> bool:
    """Whether the database could not be reached or used.

    A socket error is not enough on its own: the connection pool turns the ones
    raised while connecting into ``DatabaseUnavailable``. Constraint,
    programming and data errors are defects and answer False.
    """
    if isinstance(
        error,
        (DatabaseUnavailable, PoolTimeoutError, OperationalError, InterfaceError),
    ):
        return True
    if not isinstance(error, DBAPIError):
        return False
    state = getattr(error.orig, "sqlstate", None) or ""
    return error.connection_invalidated or state.startswith(_UNAVAILABLE_CLASSES)
