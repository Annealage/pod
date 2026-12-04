# Host tooling architecture and reference

This document covers host-side implementation and operational details for the `pod` CLI, Python client, and MCP server. For installation, client configuration, and the common workflow, see [the host tooling README](../../src/host/README.md). For end-user USB/IP instructions and recovery, see [How-to: USB/IP](howto.md) and [troubleshooting](troubleshooting.md).

## Components and transport

The host package lives in `src/host/pod`. The `pod` CLI and `pod-mcp` entry point share the `Pod` client library and registry. The MCP server uses stdio; its tools call the same client operations as the CLI. The host connects to the pod's socket REPL (default port 8266), and to the pod's binary flash/read receivers (TCP ports 3333 and 3334) and GDB debug-command server (TCP port 3335). On-pod debug operations are implemented by `annealage_pod.debug`; see [debug stack](debug-stack.md).

The REPL transport uses the `ampremote` fork, pinned as a Git dependency in the root `pyproject.toml`. It provides the socket transport and persistent raw-REPL behavior used by the host client. The fork is not published on PyPI. The `mcp` dependency is pinned below version 2 because the server uses the decorator API removed in 2.x.

`flash_dut` and `read_dut` stream binary data directly to or from the pod; images are not staged in the pod filesystem. Discovery uses mDNS (`_annealage-pod._tcp`). The registry is stored at `~/.config/pod/pods.json`, or under `POD_CONFIG_DIR` when set.

## Persistent sessions

`pod_open` opens the pod's socket REPL; `dut_open` opens the DUT's CDC REPL. The returned session id is passed to `session_send`, `session_read`, and `session_close`. A pod session occupies the pod's single socket-REPL slot. DUT sessions use the DUT tty and can coexist with a pod session. Session state is local to the `pod-mcp` process; it is not a system-wide inventory of other clients' sessions.

Sessions reconnect after transient disconnects by default. A session mount is held on that session's connection and is reapplied on reconnect. Setup options (`mount`, `exec`, `cp`, and `soft_reset`) run before the persistent connection is opened, except that the mount is attached to the session connection. Since setup `exec` is a one-shot command, it must return; start long-running code after connecting with `session_send`. Mounting uses the raw REPL to install its filesystem hook and can interrupt the foreground application. The session-open result reports whether the mount succeeded.

Bringing up the USB/IP link from `dut_open` requires running setup code on the pod and therefore its REPL slot. If another client has an open pod session, bring USB/IP up first or provide the already-attached DUT device. A session listing only shows sessions in the current host process; an empty list does not mean another client has released the pod.

## USB/IP host requirements

USB/IP is only needed when the DUT's native USB is connected to the pod's USB host and must be forwarded to the host. The host needs the standard `usbip` client and Linux `vhci_hcd` kernel module. On Debian/Ubuntu:

```bash
sudo apt install usbip
sudo modprobe vhci-hcd
echo vhci-hcd | sudo tee /etc/modules-load.d/vhci-hcd.conf
```

`usbip attach` and `detach` need permission to write the vhci sysfs attributes. The host CLI calls `sudo -n usbip`, so configure one of these options for unattended attach:

**Option A: scoped passwordless sudo.** This grants permission to run only `usbip` as root:

```bash
echo "$USER ALL=(root) NOPASSWD: /usr/bin/usbip" | sudo tee /etc/sudoers.d/pod-usbip
sudo chmod 0440 /etc/sudoers.d/pod-usbip
sudo visudo -c
```

**Option B: udev rule and usbip group.** Install the repository rule and re-login after adding yourself to the group:

```bash
sudo groupadd -f usbip
sudo usermod -aG usbip "$USER"
sudo install -m 0644 src/host/udev/99-usbip.rules /etc/udev/rules.d/99-usbip.rules
sudo udevadm control --reload
sudo modprobe -r vhci-hcd 2>/dev/null; sudo modprobe vhci-hcd
```

For Option B, set `POD_USBIP_SUDO=0` in the CLI or MCP server environment so it invokes `usbip` without sudo. If the kernel rejects unprivileged attach, use Option A.

The pod's native USB controller changes to host mode when the link is brought up. This is an explicit operation: the pod's Wi-Fi socket REPL remains its management channel. If the DUT re-enumerates and its USB/IP export becomes stale, use `pod dut link <label> reprobe` before attaching again; see [troubleshooting](troubleshooting.md).

## Python client

The public host client is `pod.client.Pod`:

```python
from pod.client import Pod

pod = Pod("192.168.0.121")
pod.exec("print('hello')")
pod.flash_dut("firmware.bin", addr=0)
pod.reset_dut(mode="sysreset")
```

Pass `repl_port=8266` when using a non-default REPL port. The client also exposes file copy/mount operations, streaming read and flash, GDB endpoint setup, persistent sessions, SWD register/memory access, pod log capture, and DUT-facing peripherals. Method details and current signatures are maintained in `src/host/pod/client.py`; peripheral behavior is documented in [DUT-facing peripherals](peripherals.md).

## Development checks

Host unit tests can be run offline from `src/host` with `python -m pytest -q`; they cover discovery parsing, the registry, CLI arguments, and client command construction. Flash/reset/read integration paths require hardware and are not exercised by those unit tests.
