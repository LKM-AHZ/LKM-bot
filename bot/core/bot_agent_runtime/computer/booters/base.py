from typing import Any

from ..olayer import (
    BrowserComponent,
    FileSystemComponent,
    GUIComponent,
    PythonComponent,
    ShellComponent,
)


class ComputerBooter:
    @property
    def fs(self) -> FileSystemComponent:
        raise NotImplementedError

    @property
    def python(self) -> PythonComponent:
        raise NotImplementedError

    @property
    def shell(self) -> ShellComponent:
        raise NotImplementedError

    @property
    def capabilities(self) -> tuple[str, ...] | None:
        """Sandbox capabilities (e.g. ('python', 'shell', 'filesystem', 'browser')).

        Returns None if the booter doesn't support capability introspection
        (backward-compatible default).  Subclasses override after boot.
        """
        return None

    @property
    def browser(self) -> BrowserComponent | None:
        return None

    @property
    def gui(self) -> GUIComponent | None:
        return None

    async def boot(self, session_id: str) -> None: ...

    async def shutdown(self, **kwargs) -> None:
        """Shut down the computer sandbox.

        Subclasses may accept extra keyword arguments for
        type-specific cleanup (e.g. ``delete_sandbox`` for
        ShipyardNeoBooter).  The default implementation ignores
        them.
        """
        ...

    async def upload_file(self, path: str, file_name: str) -> dict:
        """Upload file to the computer.

        Should return a dict with `success` (bool) and `file_path` (str) keys.
        """
        raise NotImplementedError

    async def download_file(self, remote_path: str, local_path: str) -> None:
        """Download file from the computer."""
        ...

    async def available(self) -> bool:
        """Check if the computer is available.

        Defaults to False to preserve the historical implicit ``None`` (falsy)
        result for booters that do not probe availability.
        """
        return False

    async def get_workspace_status(self, session_id: str) -> dict[str, Any]:
        """Return optional session status metadata.

        Args:
            session_id: Session UMO identifier.

        Returns:
            Metadata dict with optional ``profile``, ``sandbox_id``, and ``workspace_id`` keys.
        """
        _ = session_id
        return {}

    async def reset_workspace(self, session_id: str) -> str | None:
        """Delete any persisted workspace for *session_id*.

        Args:
            session_id: Session UMO identifier.

        Returns:
            Removed workspace identifier if one existed, otherwise ``None``.
        """
        _ = session_id
        return None
