from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from socket import socket, socketpair
from subprocess import PIPE, Popen, TimeoutExpired
from typing import TYPE_CHECKING
import os
import re

from paramiko import SSHClient

from .config import Config, ssh_config_for_transport
from .util import find_exe, run_cmd

if TYPE_CHECKING:
    from paramiko import SFTPClient


__all__ = ("sftp_wrapper",)


def _ssh_options(ssh: Path, raw: Config) -> dict[str, list[str]]:
    """Use OpenSSH itself for Host, Include, Match, and option precedence."""
    result = run_cmd(ssh, "-G", "-T", *raw.ssh_args(), "--", raw.host, stdout=PIPE, text=True, check=True)
    options: dict[str, list[str]] = {}
    for line in result.stdout.splitlines():
        name, _, value = line.partition(" ")
        options.setdefault(name, []).append(value)
    return options


@contextmanager
def _jump_socket(ssh: Path, raw: Config, jump: str, host: str, port: int) -> Generator[socket]:
    """Let OpenSSH authenticate the jump hosts and forward the target's SSH stream."""
    chain, _, last = jump.rpartition(",")
    user, _, destination = last.rpartition("@")
    match = re.fullmatch(r"(?:\[([^]]+)\]|([^:]+))(?::([0-9]+))?", destination)
    if match is None:
        raise ValueError("Invalid jump destination returned by OpenSSH")
    bracketed_host, plain_host, jump_port = match.groups()
    args = [str(ssh), *raw.ssh_args(target=False)]
    if chain:
        args.extend(("-J", chain))
    if user:
        args.extend(("-l", user))
    if jump_port:
        args.extend(("-p", jump_port))
    args.extend(("-W", f"[{host}]:{port}", "--", bracketed_host or plain_host))
    local, child = socketpair()
    with local, child:
        with Popen(args, stdin=child.fileno(), stdout=child.fileno()) as proxy:  # nosec B603
            child.close()
            try:
                yield local
            finally:
                proxy.terminate()
                try:
                    proxy.wait(timeout=2)
                except TimeoutExpired:
                    proxy.kill()


def _load_keys(client: SSHClient, options: dict[str, list[str]], host: str, port: int) -> None:
    for option in ("globalknownhostsfile", "userknownhostsfile"):
        for filename in options.get(option, [""])[0].split():
            path = Path(filename).expanduser()
            if filename.lower() != "none" and path.is_file():
                client.load_host_keys(str(path))
    keys = client.get_host_keys()
    destination = host if port == 22 else f"[{host}]:{port}"
    if aliases := options.get("hostkeyalias"):
        # OpenSSH uses HostKeyAlias verbatim, even for a nondefault port.
        alias = aliases[0]
        entries = dict(keys[alias]) if alias in keys else {}
        keys.clear()
        for key_type, key in entries.items():
            keys.add(destination, key_type, key)
    elif destination not in keys and host in keys:
        keys[destination] = keys[host]


@contextmanager
def sftp_wrapper(raw: Config) -> Generator[SFTPClient]:
    """Yield a connected SFTP client using resolved OpenSSH settings."""
    ssh = find_exe("ssh")
    options = _ssh_options(ssh, raw)
    host = options["hostname"][0]
    port = int(options["port"][0])
    user = options["user"][0]
    jump = options.get("proxyjump", ["none"])[0]
    if options.get("proxycommand", ["none"])[0].lower() != "none":
        raise ValueError("The SFTP connection does not support ProxyCommand; use ProxyJump instead")
    tokens = {
        "%": "%",
        "d": str(Path.home()),
        "h": host,
        "n": raw.host,
        "p": str(port),
        "r": user,
        "i": str(os.getuid()),
    }
    identities = []
    for filename in options.get("identityfile", []):
        if filename.lower() == "none":
            continue
        path = Path(re.sub(r"%([%dhnpri])", lambda match: tokens[match[1]], filename)).expanduser()
        # Paramiko treats missing explicit keys as an error rather than skipping them.
        if Path(str(path).removesuffix("-cert.pub")).is_file():
            identities.append(str(path))
    with ExitStack() as stack:
        sock = None
        if jump.lower() != "none":
            transport_config = stack.enter_context(ssh_config_for_transport(raw))
            sock = stack.enter_context(_jump_socket(ssh, transport_config, jump, host, port))
        client = stack.enter_context(SSHClient())
        _load_keys(client, options, host, port)
        client.connect(
            hostname=host,
            port=port,
            username=user,
            password=raw.password,
            key_filename=identities,  # type: ignore[arg-type]  # Paramiko accepts a list.
            look_for_keys=False,
            sock=sock,
        )
        with client.open_sftp() as sftp:
            yield sftp
