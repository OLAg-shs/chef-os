# Chef OS — Linux Agentic Live

Chef OS is a reproducible, bootable x86_64 **Linux-based Agentic OS** (BIOS + UEFI). It boots into a dark, minimal X11 desktop with a working mouse/keyboard, a Tkinter agent console, and `chef-agentd`: a local LLM agent daemon that can capture the screen, read UI state, run shell commands, edit files, inject input, manage services/packages, and gate risky actions behind explicit user approval.

The previous bare-metal C research kernel is preserved under `archive/baremetal-c/` and is not part of the active build.

## Quick start

```bash
make iso        # build dist/chef-os.iso (hybrid BIOS/UEFI, Alpine rootfs + embedded llama.cpp + pinned GGUF + agentd + UI)
make run-qemu   # boot in QEMU (GTK/SDL if DISPLAY is set, otherwise headless with serial log)
make verify     # boot headless QEMU and run the end-to-end offline model/GUI/input/agent checks
make clean      # remove build/ and dist/
```

Lite ISO (no model baked in; attach a model disk or set `CHEF_MODEL_PATH`): `CHEF_BAKE_MODEL=0 make iso`. Attach a GGUF disk read-only with `QEMU_MODEL_DISK=/path/to/models.img make run-qemu` (the disk can be ext4/vfat/exfat/ntfs3, formatted as a raw image; the supervisor scans `/dev/vd*` and `/dev/sd*` read-only).

Requirements: Linux x86_64 host, `bash`, `xorriso`, `mtools`, `squashfs-tools`, `cpio`, `gzip`, `curl`, `tar`, `python3`, a QEMU binary with a BIOS/OVMF firmware, and the prebuilt Limine files (`BOOTX64.EFI`, `limine-bios-cd.bin`, `limine-bios.sys`, `limine-uefi-cd.bin`). On this server the user-space toolchain is auto-detected from `$HOME/tools` (`/home/bronsoftlab/tools` here; QEMU, xorriso, mtools, Limine); override with `CHEF_TOOLS=...` or put the tools on `PATH` / `LIMINE_DIR`.

A fresh `make rootfs` / `make iso` downloads fixed Alpine v3.21 bootstrap artifacts and pinned `llama.cpp`/OpenSSL packages from Alpine edge into `build/cache/` (network required once; the rootfs is cached in `build/rootfs`, force a rebuild with `FORCE_ROOTFS=1`). `make iso` also downloads and SHA-256-verifies the pinned `qwen2.5-1.5b-instruct-q4_k_m.gguf` (~1.1 GB) into `build/cache/models/` when `CHEF_BAKE_MODEL=1` (default); the resulting ISO is ~1.9 GB.

`make verify` takes about 4 minutes under TCG on this server (no `/dev/kvm` access for the current user; `run_qemu.sh` uses KVM automatically when accessible). Set `VERIFY_SKIP_BUILD=1` to reuse the existing ISO and `QEMU_UEFI=1` to boot through OVMF instead of SeaBIOS (both paths pass verify).

## What is in the image

- **Base**: Alpine Linux v3.21 minirootfs + `linux-lts` 6.12 (`vmlinuz-lts`, built-in ttyS0 serial, pruned module set covering QEMU bochs/virtio-gpu, VirtualBox vmwgfx/vboxvideo, USB tablet/usbhid/evdev/psmouse, virtio-net/e1000/e1000e, af_packet, loop/squashfs/overlay/isofs, plus ext4/vfat/exfat/ntfs3/usb-storage/uas for model disks and USB media). Alpine edge `llama.cpp` (`llama-server`/`llama-cli` 1.1.1-r0) and its edge OpenSSL runtime (`libssl3`/`libcrypto3` 3.5.10-r0) are pinned in the rootfs.
- **Boot**: Limine 12.12.0, hybrid ISO (SeaBIOS + UEFI). Initramfs mounts the ISO's SquashFS root read-only and stacks an ephemeral writable tmpfs overlay so all writes (including `/root`) stay in RAM.
- **Desktop**: purple-glass "nebula" rice on Alpine/Xorg (`modesetting`/`vmware` drivers + `libinput`): Openbox `ChefDark` purple theme, handcrafted synthwave moon/aurora/Sakura wallpaper (`image/chef-wallpaper.png`, SVG source `image/chef-wallpaper.svg`; fallback generator `scripts/make_wallpaper.py`), floating translucent rounded `tint2` top panel with Papirus icons and JetBrainsMono Nerd Font, `picom` compositor (xrender backend: rounded corners, soft shadows, translucent windows), `rofi` purple-glass app launcher (`Super+Space`/`Super+D`), `xterm` with the purple-night `.Xresources` palette, `scrot`, ImageMagick, `fastfetch`, and `chef-ui`. A compact always-on-top floating **Chef AI** omnibar/dock sits above the desktop (`ui/chef_ui.py`, Tkinter) with expandable response bubble, health dot, model mode, and an **Open Command Center** button that opens the on-demand full **Chef OS Command Center** dashboard (task timeline, activity, system bars, approvals, live preview, goal composer, **Run**/**Continue**, Autopilot switch). Close the Command Center to return to the dock; `Super+A` focuses the dock, `Super+C` opens the dashboard.
- **Agent**: `agentd/` (Python 3 stdlib only):
  - Tools: `capture_screen`, `read_ui_state`, `run_shell`, `file_ops` (`list|read|write|patch|search`), `input_mouse`, `input_keyboard`, `service_ctl`, `pkg_ctl`.
  - Loop: ReAct-style single-JSON-action steps (up to 24 steps by default, `CHEF_MAX_STEPS`), model retry then deterministic heuristic fallback, structured JSON events, SQLite task/step/approval/artifact history (`/run/chef/agent.db`), and policy classes `safe` / `confirm` / `blocked`.
  - Continuation & Autopilot: `POST /continue` resumes/extends the last task with its goal and result context; `POST /autopilot {"enabled": bool}` explicitly opts into auto-approving `confirm` actions in the engine loop (default off, resets on reboot; `blocked` actions are still never executed).
  - Backends (priority in `auto`): embedded `llama-server` (`CHEF_LLAMA_URL`, default `http://127.0.0.1:11435`; OpenAI-compatible `/v1/chat/completions` with native tool calls, loopback-only and API-key-protected with a per-boot 0600 key at `/run/chef/llama.key`), optional OpenAI-compatible server (`CHEF_OPENAI_BASE`, `CHEF_OPENAI_API_KEY`, `CHEF_OPENAI_MODEL`), optional Ollama (`CHEF_OLLAMA_URL`, model auto-resolved from `/api/tags`), and a deterministic offline fallback planner. Select explicitly with `--backend auto|llama|ollama|openai|heuristic` or `CHEF_AGENT_BACKEND`.
  - Conversation behavior: the pinned `qwen2.5-1.5b-instruct-q4_k_m.gguf` model handles natural general chat (greetings, general knowledge, math, jokes, stories, "what can you do?") in plain chat mode without tools, keeps the last three exchanges as conversation memory, and switches to native tool calls only for live machine inspection or actions. File open/read requests such as `open test.txt` map to `file_ops read` on `/root/chef-workspace/test.txt`; repeated failing calls are broken off and creative-writing goals are not failed for having no tool steps.
  - Embedded model supervisor (`chef-modeld`): starts early from `chef-session`, finds a GGUF in `CHEF_MODEL_PATH` > attached disks mounted read-only (`nosuid,nodev,noexec`) > `/usr/local/share/chef-models` or `/opt/models`, generates/reuses a 0600 API key, launches `llama-server` on `127.0.0.1:11435` with `--no-webui`, polls `/health`, publishes `/run/chef/model.status.json`/`model.state`/`llama.url`/`llama.model`, restarts with backoff, and unmounts model disks on exit. Command Center header shows `MODEL READY`, `EXTERNAL RELAY`, or `OFFLINE RULES`.
  - External Ollama fallback is opt-in only: set `CHEF_OLLAMA_URL` in the guest, pass `chef.ollama_url=http://host:11434` on the kernel cmdline, or enable `chef.detect_host_ollama=1`/`CHEF_DETECT_HOST_OLLAMA=1` with `QEMU_HOST_OLLAMA=1` (`run_qemu.sh` adds the QEMU guestfwd relay to host `127.0.0.1:11434` only when explicitly enabled).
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
ui/chef_ui.py            Chef AI floating omnibar/dock + on-demand Command Center (Tkinter)
image/
  limine.conf            Limine boot entry
  initramfs/init         live ISO -> SquashFS + overlay -> switch_root
  chef-wallpaper.svg/png handcrafted purple synthwave wallpaper used by the ISO
  overlay/               in-image /etc, session launcher, Openbox theme/rc/menu, tint2,
                         picom, rofi, Papirus/Chef icons, .Xresources, wrapper scripts
docs/ARCHITECTURE.md     architecture, API, policy, trust model, VirtualBox guide
archive/baremetal-c/     archived legacy bare-metal kernel (inactive)
```

## Verify output

`make verify` writes artifacts to `build/verify/` (`serial.log`, `screenshot.png`, `health.json`, `state.json`, `ui-state.json`, `goal-hi.json`, `goal-test-txt.json`, `test-txt-check.json`, `goal-build.json`, `goal-continue.json`, `goal-file.json`, `file-check.json`, `autopilot-*.json`, `history.json`, policy probe results). Verification disables the host Ollama relay (`QEMU_HOST_OLLAMA=0`) and asserts the embedded local model is ready and used. It asserts (11 groups):

1. serial reports initramfs/userspace boot, `Xorg ready on :0`, agent token, `SESSION_READY`;
2. `/health` is OK with live kernel release, `uid=0`, autopilot off, `max_steps >= 20`, embedded `llama-server` backend `mode=local` on `127.0.0.1:11435` with supervisor ready and no errors, and required processes (`Xorg`, `openbox`, `picom`, `tint2`) plus a Chef OS window are present;
3. `capture_screen` returns a non-blank 1280x800 PNG;
4. absolute mouse injection moves the pointer to the requested coordinates;
5. keyboard injection through the focused xterm creates a workspace file;
6. `hi` completes via the embedded local model with a non-empty model reply (no offline fallback); `what can you do?` gets a non-empty chat reply with zero tool steps; `what is the spec of this machine?` runs one live read-only shell probe and returns the observed Linux/CPU/memory output; `open test.txt` performs exactly one `file_ops read` on `/root/chef-workspace/test.txt`;
7. `create test.txt in /root/chef-workspace and verify it` completes in >= 2 steps with a `file_ops read` of the exact `/root/chef-workspace/test.txt` path (no `agent-created.txt`), and the file exists with content;
8. test goals ("Report system status...", "Take a screenshot...") complete with tool steps;
9. a "create a file at /root/chef-workspace/agent-filecheck.txt with text and read it back to verify" goal completes and the file exists on disk with `chef-file-ok` content;
10. a "Continue building Chef OS" goal completes (kernel/memory/disk inspection, workspace plan write, verification, screenshot), `/root/chef-workspace/os-build/PLAN.md` is readable and non-empty, `POST /continue` extends the previous task, and `POST /autopilot` toggles state on/off;
11. policy gates allow safe commands and reject confirm/blocked ones, including credential paths, input-redirection/glob expansion, env-prefix and out-of-workspace cwd attempts; SQLite history/replay contains completed tasks with steps and screenshot artifacts.

## Trust model (prototype live image)

This image is a single-user live/agent prototype: it auto-starts the graphical session as `root` on tty1 and provides a root shell on ttyS0 with no password. The X server is local (`-nolisten tcp`, `-ac` on the local socket). The agent HTTP API requires a per-boot random bearer token, but it is not TLS and the live rootfs has no persistence. Anyone holding the API token or serial/console access is root-equivalent (safe-class keyboard injection into a focused terminal can run commands); do not expose the guest or the forwarded host port to untrusted networks, and do not reuse this trust model for multi-user or network-facing deployments. Risky agent actions are gated by the policy/approval workflow, not by OS-level sandboxing; see `docs/ARCHITECTURE.md`. **Autopilot** is an explicit, default-off opt-in that auto-approves `confirm`-class actions for the running session (still never `blocked`); leave it off for interactive approval, and treat any bearer-token holder as able to enable it. The embedded local model runs `llama-server` on `127.0.0.1:11435` (`--no-webui`) with a per-boot random API key in `/run/chef/llama.key` (0600, `/run/chef` 0700). Attached model disks are mounted read-only with `nosuid,nodev,noexec` under `/run/chef/model-disks/`; model files are constrained to the mounted/baked root via realpath checks. External model endpoints are disabled unless explicitly configured. **Autopilot** is an explicit, default-off opt-in that auto-approves `confirm`-class actions for the running session (still never `blocked`); leave it off for interactive approval, and treat any bearer-token holder as able to enable it. The QEMU host-Ollama relay is disabled by default (`QEMU_HOST_OLLAMA=0`); setting `QEMU_HOST_OLLAMA=1` exposes host `127.0.0.1:11434` on the VM's private user-net gateway (`10.0.2.100:11434`), and `chef-session` only uses it with `chef.detect_host_ollama=1` or explicit `CHEF_OLLAMA_URL`/`chef.ollama_url=`. When no local model is available, the deterministic heuristic planner covers common goals (terminal, status, disk, screenshot, input, workspace file create/read/list, and the build/continue OS iteration plan) and fails honestly for unsupported goals instead of returning a fake summary; a task that used the offline fallback after a backend error reports `backend_error` and the failed-endpoint detail in `/health`.
