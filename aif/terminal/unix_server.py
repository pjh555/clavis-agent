"""Unix-domain HTTP listener with Linux peer-credential checks."""
from __future__ import annotations

import os
import errno
import socket
import socketserver
import stat
import struct
import threading
from pathlib import Path
from typing import Any

from .request_limit import BoundedThreadingMixIn, RequestDrain

_PEER_CRED = struct.Struct("3i")


def peer_uid(connection: socket.socket) -> int | None:
    if getattr(connection, "family", None) != socket.AF_UNIX:
        return None
    try:
        raw = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                    _PEER_CRED.size)
        _pid, uid, _gid = _PEER_CRED.unpack(raw)
        return int(uid)
    except OSError:
        return None


class UnixHttpServer(BoundedThreadingMixIn, socketserver.UnixStreamServer):

    def __init__(self, path: str | Path, handler: Any, *, router: Any,
                 max_concurrent_requests: int = 16,
                 request_slots: threading.BoundedSemaphore | None = None,
                 drain: RequestDrain | None = None):
        self.router = router
        self.socket_path = Path(path)
        self._socket_identity: tuple[int, int] | None = None
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        self._remove_stale_socket()
        self._init_request_limit(max_concurrent_requests, request_slots, drain)
        super().__init__(str(self.socket_path), handler)
        try:
            os.chmod(self.socket_path, 0o600)
        except OSError:
            super().server_close()
            self.socket_path.unlink(missing_ok=True)
            raise
        info = self.socket_path.stat()
        self._socket_identity = (info.st_dev, info.st_ino)

    def _remove_stale_socket(self) -> None:
        try:
            info = self.socket_path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(info.st_mode):
            raise FileExistsError(
                f"refusing to replace non-socket path: {self.socket_path}")
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.settimeout(0.2)
            probe.connect(str(self.socket_path))
        except OSError as error:
            if error.errno not in (errno.ECONNREFUSED, errno.ENOENT):
                raise
            self.socket_path.unlink(missing_ok=True)
        else:
            raise OSError(errno.EADDRINUSE,
                          f"Unix socket already has a listener: {self.socket_path}")
        finally:
            probe.close()

    def server_close(self) -> None:
        super().server_close()
        try:
            info = self.socket_path.stat()
            identity = (info.st_dev, info.st_ino)
            if self._socket_identity is not None and identity == self._socket_identity:
                self.socket_path.unlink()
        except (FileNotFoundError, OSError):
            pass
