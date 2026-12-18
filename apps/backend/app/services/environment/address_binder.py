"""Address binder: replace role tokens with leased addresses (Decision H, Requirement 4).

Operationalization keeps ``{{TARGET_<ROLE>_IP}}`` and ``{{TARGET_<ROLE>_<NETWORK_KEY>_IP}}``
symbolic. The environment phase leases the addresses, then :meth:`AddressBinder.bind`
renders the command before abilities are loaded into Caldera.

Rules:

* One ``re.sub`` pass with a function replacer. Inserted values are never rescanned and
  stay literal (backslashes, ``$`` and digits are not interpreted).
* A token is resolved by exact lookup in ``bindings``. It is never split, because role keys
  and network keys may both contain ``_`` (Requirement 4.7).
* Binding an already bound command changes nothing: leased addresses carry no token.
* A role token with no binding is left in the text and reported in ``unresolved``. The
  caller fails the ``bind_addresses`` step when ``unresolved`` is not empty (Requirement 4.4).

Everything here is pure: no I/O, no database, no network.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from pydantic import BaseModel, Field

from app.services.environment.target_plan import TARGET_TOKEN_RE

__all__ = ["AddressBinder", "BindResult"]


class BindResult(BaseModel):
    """Outcome of binding one command."""

    command: str
    # Role tokens still in ``command`` (no binding), in order of first appearance, no duplicates.
    unresolved: list[str] = Field(default_factory=list)
    # Role tokens replaced by this call, in order of first appearance, no duplicates.
    replaced: list[str] = Field(default_factory=list)

    @property
    def complete(self) -> bool:
        """True when no role token is left in the command."""
        return not self.unresolved


class AddressBinder:
    """Binds role tokens to leased addresses. Stateless, so safe to share."""

    @staticmethod
    def bind(command: str, bindings: Mapping[str, str]) -> BindResult:
        """Replace every bound role token of ``command`` with its address.

        ``bindings`` maps an exact token spelling to an address, built by the caller from
        the approved plan's token table and the Address_Leases
        (``token -> lease of (role_key, network_key)``).
        """
        replaced: list[str] = []
        unresolved: list[str] = []

        def _replace(match: re.Match[str]) -> str:
            token = match.group(0)
            address = bindings.get(token)
            if address is None:
                if token not in unresolved:
                    unresolved.append(token)
                return token
            if token not in replaced:
                replaced.append(token)
            return address

        bound = TARGET_TOKEN_RE.sub(_replace, command or "")
        return BindResult(command=bound, unresolved=unresolved, replaced=replaced)
