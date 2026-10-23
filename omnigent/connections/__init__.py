"""Provider-façade base over the generic credential store.

:class:`ConnectionStore` is the per-provider surface the routes talk to: it owns
a :class:`~omnigent.stores.credential_store.CredentialStore` and maps the
generic :class:`~omnigent.entities.ProviderConnection` rows into a typed,
provider-specific entity. Concrete façades (``GithubConnectionStore``,
``DatabricksConnectionStore``) subtype this, set ``_PROVIDER``, implement
``_to_entity``, and add the provider-specific writes (``upsert`` /
``update_tokens``); the uniform reads (``get`` / ``delete`` / ``list_all``) are
shared here. See ``designs/CREDENTIAL_STORE.md``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import ClassVar, Generic, TypeVar

from omnigent.entities import ProviderConnection
from omnigent.stores.credential_store.secret_cipher import SecretCipher
from omnigent.stores.credential_store.sqlalchemy_store import CredentialStore

EntityT = TypeVar("EntityT")


class ConnectionStore(ABC, Generic[EntityT]):
    """Typed per-provider façade over the shared :class:`CredentialStore`.

    :param storage_location: SQLAlchemy database URI (shares the pool).
    :param secret_cipher: Cipher for the secret blob at rest.
    """

    #: Provider key this façade owns, e.g. ``"github"``. Set by each subclass.
    _PROVIDER: ClassVar[str]

    def __init__(self, storage_location: str, secret_cipher: SecretCipher) -> None:
        self._store = CredentialStore(storage_location, secret_cipher)

    @staticmethod
    @abstractmethod
    def _to_entity(conn: ProviderConnection) -> EntityT:
        """Map a generic connection row into this provider's typed entity."""

    def get(self, user_id: str, *, with_tokens: bool = False) -> EntityT | None:
        """Return the user's connection for this provider, or ``None``.

        ``with_tokens=True`` decrypts the secret onto the entity (vend path);
        the default metadata-only view is the safe shape for status endpoints.
        """
        conn = self._store.get(user_id, self._PROVIDER, with_secret=with_tokens)
        return self._to_entity(conn) if conn is not None else None

    def delete(self, user_id: str, *, generation: str | None = None) -> bool:
        """Remove the user's connection for this provider. ``True`` if a row went.

        With *generation*, only that generation goes (see :meth:`generation`).
        """
        return self._store.delete(user_id, self._PROVIDER, generation=generation)

    def generation(self, user_id: str) -> str | None:
        """The connection's generation, fresh per connect, or ``None`` if absent."""
        return self._store.generation(user_id, self._PROVIDER)

    def get_with_generation(self, user_id: str) -> tuple[EntityT, str] | None:
        """The connection with tokens and its generation, read together."""
        conn = self._store.get(user_id, self._PROVIDER, with_secret=True)
        if conn is None:
            return None
        generation = conn.metadata.get("connection_generation")
        return self._to_entity(conn), generation if isinstance(generation, str) else ""

    def fence_refresh(self, user_id: str, *, generation: str) -> str:
        """Stop *generation* refreshing before a revoke (see the store method)."""
        return self._store.fence_refresh(user_id, self._PROVIDER, generation=generation)

    def get_usable(self, user_id: str) -> EntityT | None:
        """The connection with tokens, or ``None`` if absent or flagged for
        reconnect; one read, so a reconnect can't slip between the two checks."""
        conn = self._store.get(user_id, self._PROVIDER, with_secret=True)
        if conn is None or conn.metadata.get("needs_reconnect"):
            return None
        return self._to_entity(conn)

    def get_usable_and_lease(self, user_id: str) -> tuple[EntityT | None, bool]:
        """:meth:`get_usable`, plus whether a refresh holds a live lease, from one read."""
        from omnigent.stores.credential_store.sqlalchemy_store import refresh_lease_live

        conn = self._store.get(user_id, self._PROVIDER, with_secret=True)
        if conn is None or conn.metadata.get("needs_reconnect"):
            return None, False
        return self._to_entity(conn), refresh_lease_live(conn.metadata)

    def get_with_reconnect_flag(self, user_id: str) -> tuple[EntityT | None, bool]:
        """The metadata-only connection and whether it needs a reconnect, from one read."""
        conn = self._store.get(user_id, self._PROVIDER)
        if conn is None:
            return None, False
        return self._to_entity(conn), bool(conn.metadata.get("needs_reconnect"))

    def needs_reconnect(self, user_id: str) -> bool:
        """Whether the provider rejected this connection's refresh token."""
        return self.get_with_reconnect_flag(user_id)[1]

    def acquire_refresh_lease(self, user_id: str, *, holder: str, ttl_s: int) -> bool:
        """Claim the token-refresh lease; see ``CredentialStore.acquire_refresh_lease``."""
        return self._store.acquire_refresh_lease(
            user_id, self._PROVIDER, holder=holder, ttl_s=ttl_s
        )

    def release_refresh_lease(self, user_id: str, *, holder: str) -> bool:
        """Drop *holder*'s lease without writing tokens."""
        return self._store.release_refresh_lease(user_id, self._PROVIDER, holder=holder)

    def mark_needs_reconnect(
        self,
        user_id: str,
        *,
        holder: str | None = None,
        generation: str | None = None,
    ) -> bool:
        """Stop refreshing until the user reconnects (see the store method)."""
        return self._store.mark_needs_reconnect(
            user_id, self._PROVIDER, holder=holder, generation=generation
        )

    def get_under_lease(self, user_id: str, *, holder: str) -> EntityT | None:
        """The connection with tokens, only while *holder* owns its refresh lease."""
        conn = self._store.get_under_lease(user_id, self._PROVIDER, holder=holder)
        return self._to_entity(conn) if conn is not None else None

    def mark_refresh_inflight(self, user_id: str, *, holder: str) -> bool:
        """Record that *holder* is about to call the provider (lease-fenced)."""
        return self._store.mark_refresh_inflight(user_id, self._PROVIDER, holder=holder)

    def list_all(self) -> list[EntityT]:
        """All connections for this provider (metadata only) — tests/admin."""
        return [self._to_entity(c) for c in self._store.list_all(provider=self._PROVIDER)]
