from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from shutil import which
from subprocess import DEVNULL, Popen, run
from tempfile import TemporaryDirectory
from typing import Any, override
from unittest import TestCase, skipUnless
from unittest.mock import patch
from getpass import getuser
import socket
import time

from speedtest_ssh.config import Config
from speedtest_ssh.data_transfer import Rsync, SFTP
from speedtest_ssh.sftp_wrapper import sftp_wrapper


class SSHConfigTests(TestCase):
    root: Path
    config: Path
    included: Path

    @override
    def setUp(self) -> None:
        directory = self.enterContext(TemporaryDirectory())
        self.root = Path(directory)
        (self.root / "target.invalid").touch()
        self.config = self.root / "ssh config"
        self.included = self.root / "hosts"
        self.config.write_text(f'Include "{self.included}"\n')
        self.included.write_text(
            "Host test-target\n"
            "    HostName target.invalid\n"
            "    User fixture-user\n"
            "    Port 2202\n"
            f'    IdentityFile "{self.root}/%h"\n'
            "    UserKnownHostsFile none\n"
            "    GlobalKnownHostsFile none\n"
        )

    @contextmanager
    def connect(self, *, user: str | None = None, port: int | None = None) -> Generator[dict[str, Any]]:
        with patch("speedtest_ssh.sftp_wrapper.SSHClient", autospec=True) as ssh_client:
            client = ssh_client.return_value.__enter__.return_value
            with sftp_wrapper(Config(ssh_config=self.config, host="test-target", user=user, port=port, password=None)):
                yield client.connect.call_args.kwargs

    def test_included_alias_and_identity_are_used_for_sftp(self) -> None:
        with self.connect() as options:
            self.assertEqual(options["hostname"], "target.invalid")
            self.assertEqual(options["username"], "fixture-user")
            self.assertEqual(options["port"], 2202)
            self.assertIn(str(self.root / "target.invalid"), options["key_filename"])
            self.assertIsNone(options.get("sock"))

    def test_user_and_port_override_the_config(self) -> None:
        with self.connect(user="override-user", port=2229) as options:
            self.assertEqual(options["username"], "override-user")
            self.assertEqual(options["port"], 2229)

    def test_proxyjump_none_uses_direct_transport(self) -> None:
        with self.included.open("a") as file:
            file.write("    ProxyJump none\n")
        with self.connect() as options:
            self.assertIsNone(options.get("sock"))

    @contextmanager
    def ssh_server(self, alias: str) -> Generator[int]:
        sshd = which("sshd")
        if sshd is None:
            self.skipTest("requires OpenSSH server")
        host_key, client_key = self.root / f"{alias}_host_key", self.root / f"{alias}_client_key"
        for key in (host_key, client_key):
            run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True)  # nosec B603 B607
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port: int = sock.getsockname()[1]
        server_config = self.root / f"{alias}_sshd_config"
        server_config.write_text(
            f'HostKey "{host_key}"\nAuthorizedKeysFile "{client_key}.pub"\n'
            f"ListenAddress 127.0.0.1\nPort {port}\nPidFile none\n"
            "StrictModes no\nUsePAM no\nPasswordAuthentication no\nSubsystem sftp internal-sftp\n"
        )
        with Popen([sshd, "-D", "-e", "-f", server_config], stderr=DEVNULL) as process:  # nosec B603
            try:
                for _ in range(100):
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                            break
                    except ConnectionRefusedError:
                        if process.poll() is not None:
                            self.skipTest("sshd cannot run with an unprivileged synthetic configuration")
                        time.sleep(0.02)
                else:
                    self.fail("Synthetic sshd did not start")
                known_hosts = self.root / f"{alias}_known_hosts"
                known_hosts.write_text(f"{alias}-key {host_key.with_suffix('.pub').read_text()}")
                with self.included.open("a") as file:
                    file.write(
                        f"Host {alias}\n    HostName 127.0.0.1\n    HostKeyAlias {alias}-key\n"
                        f'    Port {port}\n    IdentityFile "{client_key}"\n'
                        f'    UserKnownHostsFile "{known_hosts}"\n'
                        "    GlobalKnownHostsFile none\n    StrictHostKeyChecking yes\n"
                        "    IdentitiesOnly yes\n    IdentityAgent none\n    BatchMode yes\n"
                    )
                yield port
            finally:
                process.terminate()

    @skipUnless(which("sshd") and which("ssh-keygen"), "requires OpenSSH server and key generator")
    def test_proxyjump_connects_through_ssh_and_closes_the_socket(self) -> None:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(5)
            port: int = listener.getsockname()[1]
            self.included.write_text(self.included.read_text().replace("HostName target.invalid", "HostName 127.0.0.1"))
            with self.included.open("a") as file:
                file.write(f"    ProxyJump {getuser()}@fixture-jump:{{jump_port}}\n")
            with self.ssh_server("fixture-jump") as jump_port:
                self.included.write_text(self.included.read_text().replace("{jump_port}", str(jump_port)))
                with self.connect(port=port) as options:
                    proxy = options["sock"]
                    peer, _ = listener.accept()
                    with peer:
                        peer.sendall(b"SSH-2.0-fixture\r\n")
                        proxy.settimeout(5)
                        with proxy.makefile("rb") as stream:
                            self.assertEqual(stream.readline(), b"SSH-2.0-fixture\r\n")
                self.assertEqual(proxy.fileno(), -1)

    @skipUnless(which("sshd") and which("ssh-keygen") and which("rsync"), "requires OpenSSH and rsync")
    def test_both_transfer_modes_use_the_configured_jump_chain(self) -> None:
        # The -F filename has spaces, including for OpenSSH's nested command.
        self.included.write_text("Host fixture-target\n    ProxyJump fixture-entry,fixture-jump\n")
        with self.ssh_server("fixture-entry"), self.ssh_server("fixture-jump"), self.ssh_server("fixture-target"):
            config = Config(ssh_config=self.config, host="fixture-target", user=None, port=None, password=None)
            upload, download = self.root / "upload", self.root / "download"
            upload.write_bytes(b"synthetic transfer payload\n")
            for method in (SFTP, Rsync):
                with self.subTest(mode=method.__name__), method(config) as transfer:
                    download.unlink(missing_ok=True)
                    transfer.put(upload)
                    transfer.get(download)
                    self.assertEqual(download.read_bytes(), b"synthetic transfer payload\n")
