"""Which Claude Code clients are running, without spawning anything (ADR 0004).

Every client on the machine shares the flag cache in ``~/.claude.json``, and the server gives
different clients different flags, so knowing which ones were running explains a flag write
better than the installed version alone. Each client runs its own binary, and the path says which
client and which version: one ``readlink`` of ``/proc/<pid>/exe`` per process.

Inside the service's sandbox (``PrivateTmp``, ``ReadOnlyPaths``) that readlink fails with EACCES
for every process, so the scan falls back to the first word of ``/proc/<pid>/cmdline``, which stays
readable. Desktop starts its binary by full path, so its version survives; the CLI starts as plain
``claude``, so its version does not.
"""

import os
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

_VERSION = r"(\d+\.\d+\.\d+)"
_PATTERNS = (
    ("cli", re.compile(rf"/claude/versions/{_VERSION}$")),
    ("desktop", re.compile(rf"/Claude/claude-code/{_VERSION}/[^/]+/claude$")),
    (
        "vscode",
        re.compile(rf"/anthropic\.claude-code-{_VERSION}-[^/]+/resources/native-binary/claude$"),
    ),
)
#: Linux appends this to the link target when the binary was removed while running, which is what
#: an update does to a client that stays open.
_DELETED = " (deleted)"


#: How the CLI is started: by name, from ``$PATH``.
_CLI_ARGV0 = "claude"


@dataclass(frozen=True)
class Client:
    kind: str
    version: str | None

    def __lt__(self, other: "Client") -> bool:
        # An unknown version sorts first instead of failing to compare with a known one.
        return (self.kind, self.version or "") < (other.kind, other.version or "")


@dataclass(frozen=True)
class ClientScan:
    """What one look at /proc found. ``unreadable`` counts processes that could not be read at all,
    so "none running" is only said when it is known."""

    clients: list[Client] = field(default_factory=list)
    unreadable: int = 0
    error: str | None = None


def classify_exe(path: str) -> Client | None:
    """The client a binary path belongs to, or ``None`` if it is not a Claude Code binary."""
    path = path.removesuffix(_DELETED)
    for kind, pattern in _PATTERNS:
        match = pattern.search(path)
        if match:
            return Client(kind, match.group(1))
    return None


def classify_argv0(argv0: str) -> Client | None:
    """The client a command line's first word belongs to, when the binary path is not readable."""
    if argv0.startswith("/") and (client := classify_exe(argv0)) is not None:
        return client
    # Plain `claude` from $PATH, or the launcher by full path from a script.
    if argv0.rsplit("/", 1)[-1] == _CLI_ARGV0:
        return Client("cli", None)
    return None


def running_clients(proc: Path = Path("/proc"), uid: int | None = None) -> ClientScan:
    """Every Claude Code process of this user, one entry per process.

    Another user's ``exe`` is unreadable but their ``cmdline`` usually is not, so the fallback
    checks the owner first.
    """
    uid = os.getuid() if uid is None else uid
    try:
        entries = list(proc.iterdir())
    except OSError:
        return ClientScan(error="no /proc")
    found: list[Client] = []
    unreadable = 0
    for entry in entries:
        client = _client_of(entry, uid)
        if client is _UNREADABLE:
            unreadable += 1
        elif isinstance(client, Client):
            found.append(client)
    return ClientScan(found, unreadable)


def client_start_times(
    proc: Path = Path("/proc"), uid: int | None = None, hz: int | None = None
) -> list[datetime]:
    """When each Claude Code process of this user started (ADR 0005), from ``/proc/<pid>/stat``.

    ``stat`` stays readable inside the service's sandbox, unlike ``exe``. Anything unreadable is
    left out: an empty list only means no start time is known.
    """
    uid = os.getuid() if uid is None else uid
    hz = os.sysconf("SC_CLK_TCK") if hz is None else hz
    try:
        boot = _boot_time(proc)
        entries = list(proc.iterdir())
    except OSError:
        return []
    if boot is None:
        return []
    starts = []
    for entry in entries:
        if not isinstance(_client_of(entry, uid), Client):
            continue
        try:
            # The command name in field 2 may hold spaces and parentheses; it ends at the last ")".
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
            ticks = int(fields[19])  # field 22, starttime, in clock ticks since boot
        except (OSError, IndexError, ValueError):
            continue
        starts.append(datetime.fromtimestamp(boot + ticks / hz, UTC))
    return starts


_UNREADABLE = object()


def _client_of(entry: Path, uid: int) -> Client | object | None:
    """The client a ``/proc`` entry is, ``None`` if it is none, ``_UNREADABLE`` if unknowable."""
    if not entry.name.isdigit():
        return None
    try:
        return classify_exe(str((entry / "exe").readlink()))
    except OSError:  # EACCES in the sandbox or for another user; ENOENT for kernel threads
        try:
            if entry.stat().st_uid != uid:
                return None
            argv0 = (entry / "cmdline").read_bytes().split(b"\0", 1)[0]
        except FileNotFoundError:  # exited since the listing
            return None
        except OSError:
            return _UNREADABLE
        return classify_argv0(argv0.decode(errors="replace"))


def _boot_time(proc: Path) -> int | None:
    for line in (proc / "stat").read_text().splitlines():
        if line.startswith("btime "):
            return int(line.split()[1])
    return None


def describe_clients(scan: ClientScan) -> str:
    """``clients: cli 2.1.341 x2, desktop 2.1.341``, sorted, for an event's detail."""
    if scan.error:
        return f"clients: unknown ({scan.error})"
    note = ""
    if scan.unreadable:
        noun = "process" if scan.unreadable == 1 else "processes"
        note = f"{scan.unreadable} {noun} unreadable"
    counts = Counter(scan.clients)
    if not counts:
        return f"clients: unknown ({note})" if note else "clients: none running"
    parts = []
    for client in sorted(counts):
        text = f"{client.kind} {client.version or '?'}"
        parts.append(f"{text} x{counts[client]}" if counts[client] > 1 else text)
    return "clients: " + ", ".join(parts) + (f" ({note})" if note else "")


_CLIENT_PART = re.compile(r"^(\w+) (\?|\d+\.\d+\.\d+)(?: x\d+)?$")
_NOTE = re.compile(r" \(\d+ processes? unreadable\)$")


def parse_clients(detail: str | None) -> tuple[Client, ...] | None:
    """The inverse of :func:`describe_clients`, read from a stored event detail (ADR 0006).

    ``None`` when there is no ``clients:`` segment or it says nothing usable (``unknown``,
    ``none running``). A count is not repeated: one entry per distinct client. ``?`` is an unknown
    version.
    """
    if not detail or "clients: " not in detail:
        return None
    text = _NOTE.sub("", detail.split("clients: ", 1)[1].split(";", 1)[0].strip())
    found: list[Client] = []
    for part in text.split(", "):
        match = _CLIENT_PART.match(part.strip())
        if match is None:  # unknown (...), none running, or something we do not know
            return None
        client = Client(match.group(1), None if match.group(2) == "?" else match.group(2))
        if client not in found:
            found.append(client)
    return tuple(found) or None
