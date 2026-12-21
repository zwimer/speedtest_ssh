# speedtest\_ssh
A simple tool for a quick and easy speedtest between two machines using ssh

# Usage

Both transfer modes use the OpenSSH `ssh` executable to read SSH configuration. By default OpenSSH uses its normal config files, including `~/.ssh/config`. Use `-F` (`--ssh-config`) to select an alternate file. An explicit `--user` or `--port` overrides the corresponding config value.

For example, given an SSH config with these aliases:

```sshconfig
Host bench-jump
    HostName bastion.example.com
    User gateway

Host bench
    HostName target.example.com
    User benchmark
    ProxyJump bench-jump
```

```bash
speedtest-ssh -F ./benchmark.conf bench
speedtest-ssh -F ./benchmark.conf --mode rsync bench
```

SFTP is the default mode. OpenSSH authenticates the jump hosts; Paramiko authenticates and verifies the host key of the final SFTP server. Provision known-hosts entries before running the benchmark. The SFTP connection supports `ProxyJump`, not arbitrary `ProxyCommand` directives. `--ping` is a separate direct ICMP check and does not traverse the jump hosts. Run `speedtest-ssh --help` for all options.

# Notes

1. This will be subject to your disk read/write speed in `/tmp` on both devices
