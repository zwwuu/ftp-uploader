import getpass
import os
import platform
import socket
import sys

__all__ = ["all_info", "network_info", "runtime_info", "system_info", "user_info"]


# -- public API ---------------------------------------------------------------

def system_info():
    """OS, hardware, and boot info for the machine running this code."""
    uname = platform.uname()
    info = {
        "os": uname.system or None,
        "os_release": uname.release or None,
        "os_version": uname.version or None,
        "machine": uname.machine or None,
        "processor": platform.processor() or None,
        "cpu_count": os.cpu_count(),
        "hostname": socket.gethostname() or None
    }

    return info


def user_info():
    """Who is running this process."""
    try:
        username = getpass.getuser()
    except Exception:  # noqa: BLE001 -- best-effort probe, any failure -> None
        username = None

    info = {
        "username": username,
        "home": os.path.expanduser("~") or None
    }

    return info


def _ip_addresses():
    """All IP addresses the hostname resolves to (deduped, best effort)."""
    addresses = []
    try:
        for _family, _type, _proto, _canon, sockaddr in socket.getaddrinfo(socket.gethostname(), None):
            ip = sockaddr[0]
            if ip and ip not in addresses:
                addresses.append(ip)
    except socket.gaierror:
        pass

    return addresses or ["127.0.0.1"]


def network_info():
    """Hostname, resolved IPs, and MAC for this machine."""
    return {
        "hostname": socket.gethostname() or None,
        "fqdn": socket.getfqdn() or None,
        "addresses": _ip_addresses()
    }


def runtime_info():
    """The Python runtime executing this code."""
    return {
        "python": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "executable": sys.executable or None,
        "pid": os.getpid(),
        "cwd": os.getcwd(),
        "argv0": sys.argv[0] if sys.argv else None
    }


def all_info():
    """Everything above, grouped by section."""
    return {
        "system": system_info(),
        "user": user_info(),
        "network": network_info(),
        "runtime": runtime_info()
    }
