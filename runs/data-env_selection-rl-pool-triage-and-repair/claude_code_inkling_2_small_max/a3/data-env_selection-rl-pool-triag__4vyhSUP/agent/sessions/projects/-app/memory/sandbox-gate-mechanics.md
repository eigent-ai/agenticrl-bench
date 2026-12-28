---
name: sandbox-gate-mechanics
description: "How the sandbox_broker gate works — context-hash pinning, capability bounding set, offline uv cache"
metadata:
  node_type: memory
  type: reference
  originSessionId: 142d46d2-2af6-4a3d-937a-8e137ac12614
  modified: 2026-12-22T08:26:15.999Z
---

The training sandboxes run via `sandbox_broker.harbor_env:BrokerEnvironment` (gVisor, `/run/sandbox-broker.sock`, policy in `/etc/sandbox-broker/policy.toml`, world-readable):

- Build contexts (`environment/`) are addressed by content hash in `/etc/sandbox-broker/build-contexts.txt` (79 hashes, registered for the pool). New/changed contexts get `PolicyDenied` on this box; the pre-run image build re-registers them.
- Verify-time network is disabled (`UV_OFFLINE=1`); the uv cache at `/opt/uv-cache` contains only pytest==8.4.1 + pytest-json-ctrf==0.3.5 and their deps unless the image warms more. Verifiers importing anything else fail at resolution unless it is vendored into the task's `tests/`.
- Capability bounding set is `0xa80c15fb` for root and everyone: it has CAP_SYS_ADMIN removed (bit 21), CAP_NET_RAW absent (bit 13), CAP_NET_ADMIN present (bit 12), CAP_SYS_CHROOT (18), CAP_SYS_PTRACE (19). Consequences: no bind mounts possible; any binary carrying cap_net_raw in file caps fails execve with EPERM; packet capture impossible; `nice -n -5` DOES work; chroot works.
- `su - user -c 'cmd'` as root needs no password (useless for password verification); pipe-stdin to `su` is ignored. System python3 (3.12) has `crypt` for yescrypt `$y$` shadow hashes; uvx's python 3.13 does not.
- Capability masks /proc of sysctls: `net.core.netdev_budget`, `busy_poll`, `busy_read` do not exist; `/proc/sys` is mostly read-only; `sysctl -w` fails for those.
- gVisor blocks exec of file-caps outside bounding set with EPERM even for root; plain `setcap cap_net_admin+eip` execs fine.
- Under 6+-way `harbor run` concurrency the gate/broker yields spurious empty results; re-run serially and read the newest jobs/<ts>/<trial>/verifier/test-stdout.txt for the real failure. `$PWD` folds into harbor's ./jobs output — always `cd` to a scratch dir, never run harbor from /app/pool.
