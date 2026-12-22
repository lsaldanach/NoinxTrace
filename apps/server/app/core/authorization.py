"""The action matrix from the security design, as data.

Each action lists the credential classes and project roles that may perform it.
An ingest key carries no role and may only append spans. A browser session
carries a role per project. Anything not listed is denied.
"""

from dataclasses import dataclass
from enum import StrEnum


class Credential(StrEnum):
    INGEST_KEY = "ingest_key"
    SESSION = "session"


class Role(StrEnum):
    VIEWER = "viewer"
    OPERATOR = "operator"
    ADMIN = "admin"


class Action(StrEnum):
    APPEND_SPANS = "append_spans"
    READ_SUMMARIES = "read_summaries"
    READ_CONTENT = "read_content"
    CREATE_DATASET = "create_dataset"
    REQUEST_REPLAY = "request_replay"
    RUN_EVALUATION = "run_evaluation"
    MANAGE_KEYS = "manage_keys"
    MANAGE_MEMBERS = "manage_members"
    PURGE_DATA = "purge_data"


@dataclass(frozen=True, slots=True)
class Rule:
    credential: Credential
    roles: frozenset[Role]
    # Some actions need a further check the matrix cannot express: a content
    # policy or an explicit grant. The caller states that it holds.
    needs_condition: bool = False


_ANY_ROLE = frozenset(Role)
_OPERATORS = frozenset({Role.OPERATOR, Role.ADMIN})
_ADMINS = frozenset({Role.ADMIN})

RULES: dict[Action, Rule] = {
    Action.APPEND_SPANS: Rule(Credential.INGEST_KEY, frozenset()),
    Action.READ_SUMMARIES: Rule(Credential.SESSION, _ANY_ROLE),
    Action.READ_CONTENT: Rule(Credential.SESSION, _OPERATORS, needs_condition=True),
    Action.CREATE_DATASET: Rule(Credential.SESSION, _OPERATORS),
    Action.REQUEST_REPLAY: Rule(Credential.SESSION, _OPERATORS, needs_condition=True),
    Action.RUN_EVALUATION: Rule(Credential.SESSION, _OPERATORS),
    Action.MANAGE_KEYS: Rule(Credential.SESSION, _ADMINS),
    Action.MANAGE_MEMBERS: Rule(Credential.SESSION, _ADMINS),
    Action.PURGE_DATA: Rule(Credential.SESSION, _ADMINS),
}


def is_allowed(
    action: Action,
    credential: Credential,
    role: Role | None = None,
    *,
    condition_met: bool = False,
) -> bool:
    """Return whether the credential and role may perform the action.

    A session without a role in the project, and any ingest key outside
    ``APPEND_SPANS``, is denied. Actions with a further condition stay denied
    until the caller reports that the condition holds.
    """
    rule = RULES.get(action)
    if rule is None or rule.credential is not credential:
        return False
    if credential is Credential.SESSION and role not in rule.roles:
        return False
    return condition_met or not rule.needs_condition
