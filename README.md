# Chef OS — Linux Agentic Live

Chef OS is a reproducible, bootable x86_64 **Linux-based Agentic OS** (BIOS + UEFI). It boots into a dark, minimal X11 desktop with a working mouse/keyboard, a Tkinter agent console, and `chef-agentd`: a local LLM agent daemon that can capture the screen, read UI state, run shell commands, edit files, inject input, manage services/packages, and gate risky actions behind explicit user approval.

The previous bare-metal C research kernel is preserved under `archive/baremetal-c/` and is not part of the active build.

## Quick start

```bash
make iso        # build dist/chef-os.iso (hybrid BIOS/UEFI, Limine + Alpine rootfs + agentd + UI)
make run-qemu   # boot in QEMU (GTK/SDL if DISPLAY is set, otherwise headless with serial log)
make verify     # boot headless QEMU and run the end-to-end GUI + input + agent assertions
make clean      # remove build/ and dist/
```

Requirements: Linux x86_64 host, `bash`, `xorriso`, `mtools`, `squashfs-tools`, `cpio`, `gzip`, `curl`, `tar`, `python3`, a QEMU binary with a BIOS/OVMF firmware, and the prebuilt Limine files (`BOOTX64.EFI`, `limine-bios-cd.bin`, `limine-bios.sys`, `limine-uefi-cd.bin`). On this server the user-space toolchain is auto-detected from `$HOME/tools` (`/home/bronsoftlab/tools` here; QEMU, xorriso, mtools, Limine); override with `CHEF_TOOLS=...` or put the tools on `PATH` / `LIMINE_DIR`.

A fresh `make rootfs` / `make iso` downloads fixed Alpine v3.21 bootstrap artifacts into `build/cache/` and installs packages from the Alpine v3.21 repositories (network required once; the rootfs is cached in `build/rootfs`, force a rebuild with `FORCE_ROOTFS=1`). `dist/chef-os.iso` is ~700 MB.

`make verify` takes about 40 s under TCG on this server (no `/dev/kvm` access for the current user; `run_qemu.sh` uses KVM automatically when accessible). Set `VERIFY_SKIP_BUILD=1` to reuse the existing ISO and `QEMU_UEFI=1` to boot through OVMF instead of SeaBIOS (both paths pass verify).

## What is in the image

- **Base**: Alpine Linux v3.21 minirootfs + `linux-lts` 6.12 (`vmlinuz-lts`, built-in ttyS0 serial, pruned module set covering QEMU bochs/virtio-gpu, VirtualBox vmwgfx/vboxvideo, USB tablet/usbhid/evdev/psmouse, virtio-net/e1000/e1000e, af_packet, loop/squashfs/overlay/isofs).
- **Boot**: Limine 12.12.0, hybrid ISO (SeaBIOS + UEFI). Initramfs mounts the ISO's SquashFS root read-only and stacks an ephemeral writable tmpfs overlay so all writes (including `/root`) stay in RAM.
- **Desktop**: Xorg (`modesetting`/`vmware` drivers + `libinput`), Openbox with a riced `ChefDark` theme (Tokyo-night palette, custom menu, Win+T terminal / Win+Return / Win+C dashboard / Win+R menu shortcuts), a floating dark `tint2` panel (`chef-tint2rc`), `xterm` with the Tokyo-night `.Xresources` palette, a deterministic generated wallpaper (`scripts/make_wallpaper.py` -> `/usr/share/backgrounds/chef-os.png`), `scrot`, ImageMagick, and the redesigned **Chef OS Command Center** (`ui/chef_ui.py`, Tkinter): sidebar with desktop actions/quick goals/Autopilot switch, top bar with live kernel/arch/root-uid chips and online status, system card with CPU/memory bars and uptime/load, agent task timeline with per-step arguments/output and results, activity log, approvals card with Approve/Reject, live screenshot preview, and goal composer with **Run** and **Continue** buttons.
- **Agent**: `agentd/` (Python 3 stdlib only):
  - Tools: `capture_screen`, `read_ui_state`, `run_shell`, `file_ops` (`list|read|write|patch|search`), `input_mouse`, `input_keyboard`, `service_ctl`, `pkg_ctl`.
  - Loop: ReAct-style single-JSON-action steps (up to 24 steps by default, `CHEF_MAX_STEPS`), model retry then deterministic heuristic fallback, structured JSON events, SQLite task/step/approval/artifact history (`/run/chef/agent.db`), and policy classes `safe` / `confirm` / `blocked`.
  - Continuation & Autopilot: `POST /continue` resumes/extends the last task with its goal and result context; `POST /autopilot {"enabled": bool}` explicitly opts into auto-approving `confirm` actions in the engine loop (default off, resets on reboot; `blocked` actions are still never executed).
  - Backends: local Ollama (`CHEF_OLLAMA_URL`, default `http://127.0.0.1:11434`; model auto-resolved from `/api/tags` when `CHEF_MODEL` is unset or unavailable, preferring `llama3.2:latest`, longer `CHEF_MODEL_TIMEOUT` default 90 s), optional OpenAI-compatible server (`CHEF_OPENAI_BASE`, `CHEF_OPENAI_API_KEY`, `CHEF_OPENAI_MODEL`), and a deterministic offline fallback planner so the image works with no model server. Select with `--backend auto|ollama|openai|heuristic` or `CHEF_AGENT_BACKEND`.
  - Host Ollama relay (QEMU): `run_qemu.sh` adds `guestfwd=tcp:10.0.2.100:11434-cmd:nc ... 127.0.0.1 11434` when host Ollama is reachable (`QEMU_HOST_OLLAMA=0` disables, `=1` warns if unreachable); `chef-session` probes `http://10.0.2.100:11434/api/tags` and exports `CHEF_OLLAMA_URL` before starting `chef-agentd`. The relay listens only on the VM's private user-net gateway and connects to host `127.0.0.1:11434`.
  - Interfaces: Unix socket `/run/chef/agent.sock` (mode 0600, filesystem-permission auth, newline-delimited JSON) and bearer-token HTTP on `0.0.0.0:8787` inside the guest (guest firewall = none; reachable from the host only through the QEMU/VirtualBox port-forward, which binds `127.0.0.1` by default). The random token is written to `/run/chef/agent.token` and announced on the serial console as `CHEF_AGENT_HTTP_TOKEN=...` for host tooling.
- **Host control**: `scripts/agent_ctl.sh` tails the serial log, discovers the token, pulls state/screenshots/history, sends goals, adds `continue`/`autopilot` controls, injects mouse/keyboard, and probes policy gates.

Full design, API, policy model, trust model and VirtualBox instructions: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## Repo layout

```
Makefile                 make iso|rootfs|run-qemu|verify|clean
scripts/
  build_rootfs.sh        reproducible Alpine rootfs + module pruning
  build_iso.sh           SquashFS + initramfs + wallpaper + Limine hybrid ISO
  make_wallpaper.py      deterministic stdlib PNG wallpaper generator
  run_qemu.sh            QEMU launcher (BIOS/UEFI, headless/GUI, hostfwd, host Ollama relay)
  agent_ctl.sh           host CLI for serial, health, state, goal, continue, autopilot, tool, approvals
  verify.sh              end-to-end headless boot + GUI + input + agent verification
agentd/                  chef-agentd package (server, loop, policy, tools, backends)
ui/chef_ui.py            Chef OS Command Center (Tkinter)
image/
  limine.conf            Limine boot entry
  initramfs/init         live ISO -> SquashFS + overlay -> switch_root
  overlay/               in-image /etc, session launcher, Openbox theme/rc/menu, tint2,
                         Xresources, wrapper scripts
docs/ARCHITECTURE.md     architecture, API, policy, trust model, VirtualBox guide
archive/baremetal-c/     archived legacy bare-metal kernel (inactive)
```

## Verify output

`make verify` writes artifacts to `build/verify/` (`serial.log`, `screenshot.png`, `health.json`, `state.json`, `ui-state.json`, `goal-build.json`, `goal-continue.json`, `goal-file.json`, `file-check.json`, `autopilot-*.json`, `history.json`, policy probe results). Verification forces the offline heuristic backend (`QEMU_HOST_OLLAMA=0`) for determinism. It asserts (10 groups):

1. serial reports initramfs/userspace boot, `Xorg ready on :0`, agent token, `SESSION_READY`;
2. `/health` is OK with live kernel release, `uid=0`, autopilot off, `max_steps >= 20`, and required processes (`Xorg`, `openbox`, `tint2`) plus the dashboard window are present;
3. `capture_screen` returns a non-blank 1280x800 PNG;
4. absolute mouse injection moves the pointer to the requested coordinates;
5. keyboard injection through the focused xterm creates a workspace file;
6. test goals ("Report system status...", "Take a screenshot...") complete with tool steps;
7. a "create a file at /root/chef-workspace/agent-filecheck.txt with text and read it back to verify" goal completes and the file exists on disk with `chef-file-ok` content;
8. a "Continue building Chef OS" goal completes (kernel/memory/disk inspection, workspace plan write, verification, screenshot), `/root/chef-workspace/os-build/PLAN.md` is readable and non-empty, `POST /continue` extends the previous task, and `POST /autopilot` toggles state on/off;
9. policy gates allow safe commands and reject confirm/blocked ones, including credential paths, input-redirection/glob expansion, env-prefix and out-of-workspace cwd attempts;
10. SQLite history/replay contains completed tasks with steps and screenshot artifacts.

## Trust model (prototype live image)

This image is a single-user live/agent prototype: it auto-starts the graphical session as `root` on tty1 and provides a root shell on ttyS0 with no password. The X server is local (`-nolisten tcp`, `-ac` on the local socket). The agent HTTP API requires a per-boot random bearer token, but it is not TLS and the live rootfs has no persistence. Anyone holding the API token or serial/console access is root-equivalent (safe-class keyboard injection into a focused terminal can run commands); do not expose the guest or the forwarded host port to untrusted networks, and do not reuse this trust model for multi-user or network-facing deployments. Risky agent actions are gated by the policy/approval workflow, not by OS-level sandboxing; see `docs/ARCHITECTURE.md`. **Autopilot** is an explicit, default-off opt-in that auto-approves `confirm`-class actions for the running session (still never `blocked`); leave it off for interactive approval, and treat any bearer-token holder as able to enable it. The QEMU host-Ollama relay is bound only to the VM's user-net gateway (`10.0.2.100`) and forwards to `127.0.0.1:11434` on the host; disable it with `QEMU_HOST_OLLAMA=0` when you do not want the guest to reach a host model server. When no model server is reachable, the deterministic heuristic planner covers common goals (terminal, status, disk, screenshot, input, workspace file create/read/list, and the build/continue OS iteration plan) and fails honestly for unsupported goals instead of returning a fake summary; a task that used the offline fallback after a backend error reports `backend_error` and the failed-endpoint detail in `/health`.
