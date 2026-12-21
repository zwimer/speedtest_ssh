from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
import re


@dataclass(kw_only=True)
class Config:
    """A simple config dataclass that holds information used to access a remote client"""

    host: str
    user: str | None
    password: str | None
    port: int | None
    ssh_config: Path | None = None

    def ssh_args(self, *, target: bool = True) -> list[str]:
        """Return OpenSSH options shared by config lookup and transport."""
        args: list[str] = []
        if self.ssh_config is not None:
            args.extend(("-F", str(self.ssh_config.expanduser().absolute())))
        if target:
            if self.user is not None:
                args.extend(("-l", self.user))
            if self.port is not None:
                args.extend(("-p", str(self.port)))
        return args


@contextmanager
def ssh_config_for_transport(config: Config) -> Generator[Config]:
    """Give OpenSSH a shell-safe -F path for its implicit ProxyJump command."""
    if config.ssh_config is None:
        yield config
        return
    path = config.ssh_config.expanduser().absolute()
    if re.fullmatch(r"[a-zA-Z0-9_./-]+", str(path)):
        yield config
        return
    # OpenSSH interpolates -F into its own shell command without quoting it.
    with TemporaryDirectory(prefix="speedtest-ssh-", dir="/tmp") as tmp:
        link = Path(tmp) / "config"
        link.symlink_to(path)
        yield replace(config, ssh_config=link)
