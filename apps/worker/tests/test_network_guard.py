import socket

import pytest


def test_non_loopback_connect_is_blocked() -> None:
    # 203.0.113.0/24 is TEST-NET-3; the guard raises before any packet is sent.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        with pytest.raises(RuntimeError, match="network access blocked"):
            sock.connect(("203.0.113.1", 443))
        with pytest.raises(RuntimeError, match="network access blocked"):
            sock.connect_ex(("203.0.113.1", 443))
