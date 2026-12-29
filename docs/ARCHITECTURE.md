# Chef OS Architecture

Chef OS is a reproducible x86_64 live Linux image with an agent runtime and desktop UI. This document covers the build pipeline, boot flow, runtime services, agent API, policy model, trust model, and VirtualBox/QEMU usage.

## 1. Build pipeline

| Target | Script | Output |
| --- | --- | --- |
| `make doctor` | `scripts/check_deps.sh` | host check: tools, Limine files, KVM, free disk space |
| `make start` | `scripts/check_deps.sh` + `make run-qemu` | check host, build ISO, boot QEMU |
| `make rootfs` | `scripts/build_rootfs.sh` | `build/rootfs` (Alpine rootfs), `build/kernel/vmlinuz-lts`, `build/module-files.txt`, `build/.rootfs-ready` |
| `make iso` | `scripts/build_iso.sh` | `dist/chef-os.iso`, `build/rootfs.sfs`, `build/initramfs-lts`, `build/iso_root` |
| `make run-qemu` | `scripts/run_qemu.sh` | boots ISO in QEMU, serial to `build/qemu-serial.log` |
| `make verify` | `scripts/verify.sh` | boots headless + runs assertions, artifacts in `build/verify/` |
| `make clean` | Makefile | removes `build/` and `dist/` |

### Rootfs (`scripts/build_rootfs.sh`)

- Downloads fixed bootstrap artifacts (`alpine-minirootfs-3.21.9-x86_64.tar.gz`, `apk-tools-static-2.14.14-r0.apk`) into `build/cache/` if missing, verifies pinned SHA-256 checksums, and installs packages with APK repository/package signature verification enabled (the Alpine signing keys from the minirootfs are used; no `--allow-untrusted`).
- Installs a fixed package set with user-space `apk.static --root build/rootfs --no-scripts` from Alpine `v3.21` main/community: `python3`, `python3-tkinter`, `eudev`, `linux-lts`, `xorg-server`, `xf86-input-libinput`, `xf86-video-vmware`, `xinit`, `openbox`, `xterm`, `xdotool`, `xrandr`, `xsetroot`, `tint2`, `scrot`, `feh`, `font-dejavu`, `font-misc-misc`, `xkeyboard-config`, `imagemagick`, `picom`, `rofi`, `font-jetbrains-mono-nerd`, `papirus-icon-theme`, `fastfetch`, `jq`, `xclip`, `util-linux-misc` (`rfkill` for Wi-Fi/Bluetooth radios), `dillo` (small GUI web browser), plus pinned edge `llama-server=1.2.0-r0`, `llama-cli=1.2.0-r0`, `libssl3=3.5.10-r0`, `libcrypto3=3.5.10-r0` (edge repos used with `--no-cache`).
- Decompresses kernel modules (`.ko.gz` -> `.ko`), runs `depmod`, then prunes the module tree to the dependency closure of `FEATURE_MODULES` (QEMU/VirtualBox display, USB/PS2 input, virtio/e1000 NIC + `af_packet`, ISO loop/SquashFS/overlay storage, plus `ext4`/`vfat`/`fat`/`exfat`/`ntfs3`/NLS and `usb-storage`/`uas` for model disks and USB media). ~68 modules remain (~14 MB instead of ~440 MB).
- Copies `vmlinuz-lts` and kernel config to `build/kernel/`, removes `/boot` and caches from the rootfs, and caches the result. Set `FORCE_ROOTFS=1` to rebuild from scratch.

### ISO (`scripts/build_iso.sh`)

1. Copies `image/overlay/` (init scripts, session launcher, `chef-modeld` supervisor, Openbox charcoal theme/rc/menu, tint2 config, picom, rofi, Papirus/Chef icons, desktop entries, `.Xresources`, UI/daemon wrappers) into the rootfs, chmods the executable scripts, and installs `image/chef-wallpaper.png` as `/usr/share/backgrounds/chef-os.png` (falling back to `scripts/make_wallpaper.py` if the prebuilt wallpaper is absent).
2. Installs `agentd/*.py` to `/usr/local/lib/chef-agent/agentd/` and `ui/*.py` to `/usr/local/lib/chef-os/`.
3. With `CHEF_BAKE_MODEL=1` (default), downloads/verifies pinned `qwen2.5-1.5b-instruct-q4_k_m.gguf` (`build/cache/models/`, SHA-256 checked) and bakes it into `/usr/local/share/chef-models/`; `CHEF_BAKE_MODEL=0` builds a lite ISO without a model (use `CHEF_MODEL_PATH` or attach a model disk).
4. Builds `build/rootfs.sfs` with `mksquashfs -comp zstd -Xcompression-level 3 -all-root -no-xattrs -repro-time 0`.
5. Builds `build/initramfs-lts`: BusyBox, musl loader/libc, `/init`, and the pruned module tree, packed with sorted `cpio --format=newc` and `gzip -9 -n` for reproducible ordering.
6. Assembles `build/iso_root` with kernel, initramfs, `chef/rootfs.sfs`, `boot/limine.conf`, Limine BIOS/UEFI images, and an EFI FAT image containing `EFI/BOOT/BOOTX64.EFI`. Limine is found via `LIMINE_DIR` (dir containing the files) or `CHEF_TOOLS` (`$CHEF_TOOLS/limine/share/limine`, `$CHEF_TOOLS/limine`, `$CHEF_TOOLS/share/limine`).
7. Writes a hybrid ISO with `xorriso -as mkisofs`: El Torito BIOS (`limine-bios-cd.bin` + `limine-bios.sys`) + UEFI boot image (`limine-uefi-cd.bin` from the FAT image) + protective MBR.

Limine (`image/limine.conf`) defaults to the single entry with `protocol: linux`, kernel `boot():/boot/vmlinuz-lts`, module `boot():/boot/initramfs-lts`, and cmdline:

```
console=tty0 console=ttyS0,115200 loglevel=4 chef.agent_http=0.0.0.0:8787
```

`chef.agent_http=` is parsed by `chef-session` to choose the agent HTTP bind; it is present so QEMU/VirtualBox port-forwarding reaches guest port 8787. Without it, `chef-agentd` defaults to `127.0.0.1:8787`.

## 2. Boot flow

```
Limine (BIOS or UEFI)
  -> vmlinuz-lts + initramfs-lts
  -> /init (BusyBox sh):
       mount proc, sysfs, devtmpfs
       modprobe storage/loop/iso9660/squashfs/overlay modules
       locate a block device whose ISO contains /chef/rootfs.sfs (sr0, etc.)
       losetup /dev/loop0 rootfs.sfs; mount -t squashfs -> /lower
       tmpfs /run (2G) with upper/work dirs; mount -t overlay -> /newroot
       move proc/sys/dev/run/cdrom/lower into /newroot
       switch_root /newroot /sbin/init
  -> BusyBox init (/etc/inittab):
       ::sysinit: /etc/init.d/rcS
       tty1: respawn /usr/local/bin/chef-session   (auto root desktop session)
       ttyS0: respawn /bin/sh -l                   (serial root shell for debug)
  -> rcS:
       hostname chef-os, tmpfs /tmp, devpts, udevd + udevadm trigger
       explicit modprobe: DRM drivers (bochs, vmwgfx, vboxvideo, virtio-gpu,
       simpledrm), evdev/psmouse/usbhid/hid-generic/hid-multitouch,
       e1000/e1000e/virtio-net/af_packet, plus storage/filesystem modules
       (virtio_blk, sd_mod, usb-storage, uas, ext4, vfat, fat, exfat, ntfs3,
       nls_cp437/nls_utf8/nls_iso8859_1)
       ifconfig lo up; find first non-lo iface; start udhcpc with
       /usr/local/bin/udhcpc.script
       echo CHEF_OS_BOOT_READY userspace=alpine linux=<ver>
  -> chef-session:
       start chef-modeld early (supervises embedded llama-server; discovers GGUF)
       Xorg :0 -ac -nolisten tcp vt1 (modesetting + libinput, logs in /run/chef/)
       wait for /tmp/.X11-unix/X0; xsetroot #090414
       feh --bg-fill /usr/share/backgrounds/chef-os.png; xrdb -merge /root/.Xresources
       openbox with /root/.config/openbox/rc.xml + menu.xml + ChefDark charcoal/cream/pink theme
       picom --config /root/.config/picom/picom.conf (xrender: rounded, shadows, translucency)
       wait for model.state ready|no-model|error (CHEF_MODEL_WAIT, default 180s);
       on ready export CHEF_LLAMA_URL/URL/MODEL/KEY_FILE from /run/chef/llama.*
       only if explicitly configured, use CHEF_OLLAMA_URL or cmdline
       chef.ollama_url=..., or opt-in chef.detect_host_ollama=1 probe of 10.0.2.100:11434
       chef-agentd (UDS + HTTP + token file + serial announce)
       tint2 -c /root/.config/tint2/chef-tint2rc (floating charcoal / cream / pink top panel + launchers)
       chef-ui (compact Tkinter Chef AI omnibar/dock; --center opens full Command Center)
       chef-lock (full-screen charcoal/cream/pink Tkinter lock screen with live clock)
       echo CHEF_OS: SESSION_READY display=:0 ...
```

`chef-modeld` selects a GGUF from `CHEF_MODEL_PATH` > attached `/dev/vd*`/`/dev/sd*` disks mounted read-only (`nosuid,nodev,noexec`) > `/usr/local/share/chef-models` then `/opt/models`, generates/reuses a 0600 API key in `/run/chef/llama.key`, starts `llama-server` from cwd `/usr/lib` bound to `127.0.0.1:11435` with `--no-webui --api-key-file`, polls `/health`, publishes `/run/chef/model.status.json`, `model.state`, `llama.url`, `llama.model`, restarts with backoff on crash, and unmounts model disks on shutdown.

All writes go to the tmpfs overlay upperdir; the SquashFS root stays read-only and nothing persists after reboot. `/run` (agent DB, artifacts, logs, token, UDS) is tmpfs.

## 3. Desktop and UI

- **Window manager**: Openbox, riced charcoal/cream/pink `ChefDark` theme (`/root/.themes/ChefDark/openbox-3/themerc`) and `rc.xml` with `focusNew=yes`, charcoal titlebars with pink borders and cream text, Alt-F4/Alt-Tab/Alt-F10 bindings, Win+T / Win+Return terminal shortcut, Win+A focus Chef AI dock, Win+C Command Center, Win+D / Win+Space rofi launcher, Win+S screenshot, Win+L lock screen, Win+R root menu, and a custom `menu.xml`.
- **Compositor**: `picom` (`/root/.config/picom/picom.conf`) using the software-friendly `xrender` backend for rounded window corners, soft shadows and translucent Chef AI/Command Center windows, compatible with QEMU/VirtualBox software rendering.
- **Wallpaper and palette**: charcoal/cream/pink poster wallpaper (`image/chef-wallpaper.png`, 1280x800, generated by `scripts/make_wallpaper.py`) styled after `image/reference-desktop.jpg`: cream moon with a leaping ink silhouette, puffy cream clouds, dusty-pink katakana-style glyphs, tilted cream HAHA letters, equalizer bars, stars and pink scribbles on a charcoal ground; installed as `/usr/share/backgrounds/chef-os.png`. Charcoal-night `.Xresources` palette loaded into the X server; matching Openbox/tint2/picom colors.
- **Panel and launcher**: floating rounded translucent `tint2` panel using `/root/.config/tint2/chef-tint2rc` (charcoal pill with pink border, Papirus-Dark launcher icons for Chef AI, Command Center, Terminal and Launcher, task list, clock); `rofi` (`/root/.config/rofi/config.rasi` + `chef.rasi`) provides a matching charcoal/cream/pink app/command launcher, and desktop entries are installed under `/usr/share/applications`.
- **Terminal**: `xterm` with charcoal-night background/cream foreground, JetBrainsMono Nerd Font and `.Xresources` color theme.
- **Chef AI omnibar/dock** (`ui/chef_ui.py`): default window is a compact always-on-top floating charcoal/cream/pink omnibar anchored above the desktop (`CHARACTER` class `ChefAI`, title `Chef OS · AI`). It shows a glowing Chef orb, `CHEF AI` brand/local-root status, live model health dot/mode, placeholder-prompted goal entry, Send button, Center button, and an expandable response bubble with status, step/tool summary, scrollable result and **Open Command Center** action. It submits goals to `POST /goal` with a 300 s timeout and can focus/raise itself via `--focus`.
- **Chef OS Command Center** (`ui/chef_ui.py --center`): full on-demand dashboard window kept title `Chef OS · Command Center`:
  - top bar: Chef OS brand mark, model chip (`MODEL READY` / `EXTERNAL RELAY` / `OFFLINE RULES` from backend health), live kernel/arch and root-uid chips, `AGENT ONLINE/OFFLINE` indicator, UTC clock;
  - sidebar: desktop actions (Open Terminal, Capture Screen), quick goals (System status, Build / continue OS, Take screenshot, Open a terminal), **Autopilot** on/off toggle (`POST /autopilot`), root/session summary;
  - AGENT TASK: last goal, status pill (`running`, `awaiting_approval`, `completed`, `failed`, `blocked`, `stopped`), step timeline with per-step tool, arguments, pass/fail marks, first stdout line and result summary;
  - ACTIVITY: timestamped log of goals, continue calls, approvals, autopilot changes and results;
  - SYSTEM: uptime, load average, CPU and memory percentage bars, kernel, process count, RAM totals;
  - APPROVALS: pending action, args, reason with Approve/Reject buttons (`POST /approve`);
  - SCREEN PREVIEW: 5-second-refreshed thumbnail via `GET /screenshot` with dimensions/size/non-blank metadata;
  - composer: goal entry (`POST /goal` via Run / Enter), **Continue** button (`POST /continue`), and a hint line.
  - A background poll thread keeps network I/O off the Tk main thread; results are marshalled via a queue.
- **Input stack**: libinput (`40-libinput.conf` from the package) drives the PS/2 mouse/keyboard and the absolute USB tablet exposed by QEMU (`-usb -device usb-tablet`) and VirtualBox (`--mouse usbtablet`). `xdotool` provides XTEST input for agent tools.

## 4. `chef-agentd`

Modules in `agentd/`:

| File | Role |
| --- | --- |
| `policy.py` | `classify(tool, args) -> {level: safe|confirm|blocked, reason}` |
| `tools.py` | tool schemas + implementations (`AgentTools`), screen capture metadata, system stats |
| `backends.py` | `LlamaServerBackend` (embedded local `llama-server`), `OllamaBackend` (optional external), `OpenAIBackend` (optional), `HeuristicBackend` (offline deterministic), retry + fallback |
| `agent.py` | `AgentEngine`: ReAct loop, step limit, policy gates, approval resume, SQLite persistence, events |
| `server.py` | `AgentService.dispatch`, bearer-auth HTTP server, 0600 Unix socket server, signal handling |
| `__main__.py` | CLI entry: `--socket --artifacts --workspace --db --http-bind --token-file --announce --backend` |

Defaults (overridable by flags or env): socket `/run/chef/agent.sock`, artifacts `/run/chef/artifacts`, workspace `/root/chef-workspace`, DB `/run/chef/agent.db`, HTTP `127.0.0.1:8787`, token file `/run/chef/agent.token`. `chef-session` passes `--http-bind` from `chef.agent_http` and `--announce /dev/console`, which appends `CHEF_AGENT_HTTP_TOKEN=<48 hex>` to the serial console for host tooling.

### Backends

- **auto** (default): embedded local `llama-server` first when `CHEF_LLAMA_URL` is set (the live image's `chef-session` exports it once `chef-modeld` reports ready), then `OpenAIBackend` when `CHEF_OPENAI_BASE` is set, then `OllamaBackend` only when `CHEF_OLLAMA_URL` is set, otherwise `HeuristicBackend`. No implicit Ollama default and no fake backend error when no model is configured.
- **llama**: `LlamaServerBackend` calls OpenAI-compatible `/v1/chat/completions` on `CHEF_LLAMA_URL` (default `http://127.0.0.1:11435`) with native `tools`/tool_calls, model name `CHEF_LLAMA_MODEL` (default `local`), bearer key from `CHEF_LLAMA_API_KEY` or `CHEF_LLAMA_KEY_FILE` (default `/run/chef/llama.key`), `CHEF_MODEL_TIMEOUT` default 90 s, retries transient failures once, and falls back to heuristic on failure. The baked model is `qwen2.5-1.5b-instruct-q4_k_m.gguf` with `ctx-size 4096`. Pure greetings (`hi`, `hello`, ...) are answered by the model without tools. General conversation and general-knowledge questions use the local model in plain chat mode (`LLAMA_CHAT_PROMPT`, `max_tokens=200`, no tools) and carry the last three exchanges (bounded in-memory `_conversation` on the engine) as multi-turn messages. Machine inspection/action goals use the model with native tools (`LLAMA_SYSTEM_PROMPT`, one tool per turn, `max_tokens=200`), and file open/read requests are normalized to `file_ops read` on the exact workspace path. Deterministic safety goals (workspace file requests, build/continue, status/disk/screenshot/terminal/input/list/read) are handled by the deterministic planner and attributed to `heuristic`; creative-writing goals are exempt from the tool-step completion gate. Repeated failing tool calls are short-circuited. `describe()` reports `mode=local` for loopback URLs and checks `/run/chef/model.status.json` (`CHEF_MODEL_STATUS_FILE`), reporting `offline` if the supervisor is not ready.
- **ollama**: optional external Ollama via `/api/chat` (`CHEF_OLLAMA_URL`; model resolved from `CHEF_MODEL` or `/api/tags`, preferring `llama3.2:latest`, `qwen3.5:4b`, `chef-lab-agent:latest`, else first listed; `keep_alive=10m`, `CHEF_MODEL_TIMEOUT` default 90 s, retries once, heuristic fallback). `describe()` reports `mode=relay` when configured/healthy.
- **openai**: OpenAI-compatible `/chat/completions` server, enabled only when `CHEF_OPENAI_BASE` is set or `--backend openai` is chosen. Optional `CHEF_OPENAI_API_KEY`, `CHEF_OPENAI_MODEL`; `describe()` reports `mode=external`.
- **heuristic**: deterministic goal-to-tool planner used for offline verification and fallback. Handles terminal launch, system status, disk space, screenshot, mouse move/click, keyboard text, workspace file create/read/list (including bare filenames like `test.txt` -> `/root/chef-workspace/test.txt`), and a build/continue OS iteration (inspect kernel/memory/disk, write `/root/chef-workspace/os-build/PLAN.md`, verify it, capture a screenshot), and defaults to `uname -a; uptime` then summarizes the last tool result.
- Completion gate: when a goal requests a workspace/tmp file, the task only counts as completed if the file exists; when it also asks to verify/read back/check/confirm, a successful `file_ops read` of that exact path (or a content-reading shell command containing the path) must be present in the task steps.
- **ollama / openai / llama** selections still fall back to heuristic on connection/parse errors.

The model system prompt requires exactly one JSON object per step: `{"thought": "...", "tool": "<name>", "args": {...}}` or `{"thought": "...", "final": "..."}`. Tool names are validated against the schema set. `MAX_STEPS = 24` per task by default (`CHEF_MAX_STEPS`, clamped 1–100); exceeding it ends the task with status `stopped`.

### Tools

| Tool | Args | Notes |
| --- | --- | --- |
| `capture_screen` | `{}` | Writes `/run/chef/artifacts/screen.png` via `scrot` (falls back to `import`), returns path, width, height, size, grayscale stddev, `non_blank`, timestamp. `GET /screenshot` returns the raw PNG. |
| `read_ui_state` | `{}` | Active window title/PID, focused app, visible window list, pointer location (`xdotool`), user-space processes (`/proc`), last 20 `dmesg` lines, display name. |
| `run_shell` | `cmd`, `cwd?`, `timeout?` | `/bin/sh -c` in workspace by default, timeout clamped 1–120 s, returns `ok/code/stdout/stderr`. |
| `file_ops` | `action: list|read|write|patch|search`, `path`, `content?`, `old?`, `new?`, `pattern?` | read/list/write/patch (replace all occurrences)/search (regex, bounded 500 files/50 matches, skips dotfiles and proc/sys/dev/run). |
| `dev_server` | `action: start|stop|list|logs`, `name?`, `dir?`, `cmd?`, `port?`, `cwd?` | Managed background dev servers bound to `127.0.0.1`: `start` with `dir` (default cwd) runs `python3 -m http.server` for a workspace directory; `start` with `cmd` runs `/bin/sh -c <cmd>` with `PORT`/`HOST` set in the environment and cwd defaulting to the workspace (or `/tmp`); port auto-picked when omitted (prefers forwarded ports). Returns `url` (`http://localhost:PORT`), `host_url` when the port is in `CHEF_DEV_FORWARD_PORTS` (default `18000,18080`, from `chef.dev_ports=` or env), `pid`, `log`, `running`, `listening`. `stop` terminates the process group, `logs` returns the log tail, `list` shows running/stopped entries; logs live in `<artifacts>/dev-servers/<name>.log`. |
| `input_mouse` | `x`, `y`, `action?: move|click|doubleclick|mousedown|mouseup`, `button?` | `xdotool mousemove` + click; returns reported pointer location. |
| `input_keyboard` | `text?` or `keys?` | `xdotool type --delay 8 -- <text>` or `xdotool key -- <keys>` (keys restricted to `[A-Za-z0-9_+\- ]`). |
| `service_ctl` | `unit`, `action: status|is-active|start|stop|restart|reload|enable|disable` | Uses `rc-service`, `systemctl`, or `/etc/init.d/<unit>` if present; unit name validated; clear error if no manager/unit exists (the live image uses BusyBox init). |
| `pkg_ctl` | `action: list|search|info|install|remove|upgrade`, `package?` | Uses `/sbin/apk` (or `apt-get` fallback), package names validated for mutating actions, timeout 60 s. |
| `system_info` | `{}` | Live specs: OS, kernel, arch, CPU model/cores, memory, disks, network interfaces, uptime, load. |
| `launch_app` | `app?`, `url?` | Opens `terminal`, `browser` (`dillo` or any installed browser), an installed desktop entry by id/name, or an http(s) URL. |
| `wireless_ctl` | `device: wifi|bluetooth`, `action: status|list|on|off` | `rfkill` when present, `ip link` for Wi-Fi fallback, `bluetoothctl` if installed; reports interfaces/adapters and blocked state. |
| `kernel_module` | `action: list|loaded|info|load|unload`, `module?` | `modprobe`/`rmmod` with validated module names; mutating actions need approval. |
| `analyze_image` | `path?`, `prompt?` | Image metadata, brightness/contrast, dominant colors, optional OCR (`tesseract` if installed), optional vision-model description for a file or the last screenshot (`path: screen`). |

### Agent loop, events, persistence

- `POST /goal` creates a task row, then `AgentEngine._drive` runs synchronously in the request thread: ask backend -> normalize action -> classify policy -> pause for approval (`confirm`) or terminate (`blocked`) or execute tool -> append step -> repeat until `final`, step limit, or policy stop. A blocked tool is recorded as a failed step and the task ends with status `blocked`.
- On `confirm`, the task status becomes `awaiting_approval`, the pending action is stored in memory and in SQLite `approvals`; `POST /approve` resumes the loop with the exact stored action (approved) or records a rejection step and continues (rejected).
- `POST /continue` starts a new task built from the previous task's goal and result (plus an optional `goal` instruction), returning 409 if the previous task is still running/awaiting approval.
- `POST /autopilot {"enabled": bool}` toggles session-wide Autopilot (default off). When on, `_drive` executes `confirm`-class actions directly with `policy.auto_approved=true` and emits `autopilot_approved`; `blocked` actions remain blocked, direct `POST /tool` still refuses `confirm` with 409 (approval-free execution applies only to goal-loop steps), and `/autopilot` requires a JSON boolean.
- Every state change emits a structured event `{seq, ts, kind, task_id, data}` (kinds include `agent_online`, `goal_started`, `approval_required`, `approval_granted`, `approval_rejected`, `tool_started`, `tool_completed`, `artifact_created`, `policy_blocked`, `task_finished`). Events are kept in a bounded in-memory ring (500) and served by `GET /events?since=<seq>`.
- SQLite tables: `tasks(id, goal, status, result, created_at, updated_at)`, `steps(id, task_id, idx, thought, tool, args, policy, result, created_at)`, `approvals(id, task_id, tool, args, reason, status, created_at, resolved_at)`, `artifacts(id, task_id, kind, path, meta, created_at)`. `GET /history?limit=N` returns recent tasks with their steps and artifacts for replay/debugging. The DB lives at `/run/chef/agent.db` (tmpfs overlay; per-boot history).

### Policy model (`agentd/policy.py`)

- **dev_server**: `list`, `logs` and `stop` are `safe`; `start` serving a workspace directory is `safe`; `start` with `cmd` is classified by the shell rules (so custom commands usually need approval); `dir`/`cwd` outside `/root/chef-workspace` or `/tmp` is `confirm`; invalid names, invalid ports, unknown actions and non-workspace directories are `blocked`.
- **safe**: perception/input tools, read-only service/package queries, workspace file reads/list/search, and shell commands whose every segment is on a read-only allowlist (`uname`, `df`, `head`, `grep`, `ls`, `xdotool` without `exec/spawn`, `xterm` without `-e`, etc.), has no command substitution/subshell, uses only safe flags, and redirects only to `/dev/null` or file descriptors.
- **confirm**: everything else — including all mutating commands (`rm`, `find -delete`, `tee`, `cp/mv`, `chmod`, `sed -i`, `python -c`, `sh -c`, `sudo`, redirection to files, expansion/globbing, leading environment assignments, shell `cwd` outside `/root/chef-workspace` or `/tmp`), package install/remove/upgrade, service start/stop/restart/..., and `file_ops write|patch` outside `/root/chef-workspace` and `/tmp` (checked on both `abspath` and `realpath`, so workspace symlinks cannot escape). Direct `/tool` calls for confirm actions are refused with HTTP 409; goals pause in `awaiting_approval` until `POST /approve` carries explicit approval.
- **blocked**: root deletion (`rm` targeting `/` or `/*`, including inside command substitution), filesystem format/wipe (`mkfs*`, `wipefs`, `blkdiscard`, `dd of=/dev/...`, disk partitioning), raw writes/redirects to block devices, remote pipe-to-shell (`curl|sh`), credential path access (`/etc/shadow`, `/etc/shadow-`, `/etc/gshadow`, `~/.ssh`, private keys, `/run/chef/agent.token`, including normalized path variants, symlinks, and shell redirection targets), firewall lockout, fork bombs, invalid package/service/key names, and unknown tools. Blocked actions never execute and return HTTP 403 on `/tool` or end the task `blocked` in a goal. `system_info`, `launch_app` (http/https URLs only), `wireless_ctl status|list`, `kernel_module list|loaded|info` and `analyze_image` are `safe`; `wireless_ctl on|off` and `kernel_module load|unload` are `confirm` (radio/driver state changes, auto-approved only with Autopilot); invalid device/module/app names and non-http(s) URLs are `blocked`.
- **Image analysis**: `analyze_image` always returns local measurements (ImageMagick metadata, brightness/contrast, dominant colors; OCR text when `tesseract` is installed). For a natural-language description set `CHEF_VISION_BASE` to an OpenAI-compatible vision endpoint plus `CHEF_VISION_MODEL` and optional `CHEF_VISION_API_KEY`/`CHEF_VISION_KEY_FILE`; the guest also reads `chef.vision_base=`, `chef.vision_model=`, `chef.vision_key=`, `chef.vision_key_file=` from the kernel cmdline. Image bytes go to that endpoint only; without it the tool reports `"vision": "not_configured"`.

`shortcut:` The shell classifier is a read-only allowlist plus regex blocklist, not an OS sandbox. It is sized for this single-user live prototype; a multi-user or network-exposed deployment should replace it with OS-level isolation (container/sandbox/allowlisted exec).

## 5. HTTP and Unix-socket API

All HTTP endpoints require `Authorization: Bearer <token>` (or `X-Chef-Token`); unauthorized requests get 401. Responses are JSON except `/screenshot` (`image/png`), with `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`. Request bodies are capped at 64 KiB.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/health`, `/healthz` | liveness, version, backend, live kernel/arch/hostname, `uid`/`user`, `autopilot`, `max_steps`, tools, policy modes, paths |
| GET | `/state` | full snapshot: system stats, backend, `autopilot`, active/last task, pending approvals, last screenshot/UI state, recent events |
| GET | `/events?since=N` | structured events after sequence N |
| GET | `/history?limit=N` | SQLite task/step/artifact history |
| GET | `/screenshot` | triggers a fresh capture and returns PNG bytes |
| GET | `/task/<id>` | task with steps (also used by host poller) |
| POST | `/goal` | `{goal}`; runs the agent loop, returns task; may pause `awaiting_approval` |
| POST | `/continue` | `{goal?}`; continues the previous task with its goal/result context, returns task |
| POST | `/autopilot` | `{enabled: bool}`; toggles session auto-approval for `confirm` actions |
| POST | `/approve` | `{approval_id, approve}`; resumes or rejects a pending approval |
| POST | `/capture_screen` | capture tool wrapper returning metadata |
| POST | `/tool` | `{tool, args}`; direct safe-tool invocation only (confirm -> 409, blocked -> 403) |

`POST /shutdown` is intentionally not exposed (403). The Unix socket at `/run/chef/agent.sock` (mode 0600) accepts one JSON object per line `{method, path, query?, body?}` and returns one JSON line (screenshot binary is base64 in `png_base64`); it has no bearer token and relies on filesystem permissions (root-only).

### Host controller (`scripts/agent_ctl.sh`)

A bash wrapper around an embedded Python 3 stdlib client. Token resolution: `--token` > `CHEF_AGENT_TOKEN` > `CHEF_AGENT_TOKEN_FILE` / `/run/chef/agent.token` > last `CHEF_AGENT_HTTP_TOKEN=` line in the serial log. Default URL `http://127.0.0.1:18787` (host port `CHEF_AGENT_PORT`/`QEMU_HTTP_PORT`, guest 8787), serial log `build/qemu-serial.log`.

Subcommands: `serial-tail [-n N] [-f]`, `token`, `health`, `wait --timeout`, `state`, `events [--since]`, `history [--limit]`, `screenshot [path]`, `capture`, `goal <text...> [--wait SECONDS]` (exits 0 only on `completed`), `continue [text...] [--wait]` (waits while running, exits 0 only on `completed`), `autopilot [--off]`, `task <id>`, `approve <id> [--reject]`, `tool <name> [json-args]`, `mouse x y [--action ...] [--button N]`, `keyboard --text ... | --keys ...`, `ui-state`. Global options `--url`, `--token`, `--serial` precede the subcommand.

## 6. QEMU and verification

`scripts/run_qemu.sh` (env: `QEMU_DISPLAY=auto|none|gtk|sdl`, `QEMU_HTTP_PORT=18787`, `QEMU_DEV_PORTS=18000,18080` comma/space list of ports or ranges forwarded host `127.0.0.1:<port>` -> guest `<port>` for `dev_server` (fails early with a clear message if a port is busy on the host), `QEMU_SERIAL_LOG`, `QEMU_MEM=4096`, `QEMU_SMP=4`, `QEMU_ACCEL=auto|tcg|kvm`, `QEMU_UEFI=0|1`, `QEMU_HOST_OLLAMA=0|1|auto` default `0`, `QEMU_MODEL_DISK=path`, `QEMU_EXTRA`):

- machine `pc`, `-vga std`, `-usb -device usb-tablet`, `-device e1000,netdev=net0`, user networking with `hostfwd=tcp:127.0.0.1:18787-:8787` plus one `hostfwd` per `QEMU_DEV_PORTS` port; if you change the default list, also pass the same list in the guest (`CHEF_DEV_FORWARD_PORTS` or kernel cmdline `chef.dev_ports=`) so `dev_server` reports `host_url` for the right ports;
- with `QEMU_HOST_OLLAMA` `1` or `auto` and host Ollama reachable at `127.0.0.1:11434`, appends `guestfwd=tcp:10.0.2.100:11434-cmd:nc -N 127.0.0.1 11434` (fallback `socat`, warning if neither is installed) so the guest reaches the host model server through a fresh relay per connection; default `0` disables the relay and guest external fallback requires explicit configuration;
- `QEMU_MODEL_DISK=/path/model.img` attaches a raw disk read-only over virtio (`if=virtio,readonly=on`), which `chef-modeld` scans for `.gguf` files;
- KVM if `/dev/kvm` is readable/writable and not overridden, otherwise `-accel tcg,thread=multi -cpu max`;
- serial to a file (`-serial file:...`), monitor disabled, `-display none|gtk|sdl` (`auto` picks gtk when a display is present, else none);
- `QEMU_UEFI=1` attaches OVMF code (read-only pflash) + a copied vars pflash; default uses SeaBIOS;
- `-L` picks the QEMU data directory containing `bios.bin` from available prefixes (host/user-space fallback); a harmless `kvmvapic.bin` missing warning may appear with the partial user-space share.

`scripts/verify.sh` boots headless (`QEMU_DISPLAY=none`, TCG by default, `QEMU_HOST_OLLAMA=0` for determinism and to force the embedded model path), waits up to `VERIFY_BOOT_TIMEOUT` (300 s) for `SESSION_READY` in serial, then runs (11 groups): health check including kernel/root-uid/autopilot/max_steps and embedded `llama-server` `mode=local`, supervisor ready, no model errors assertions; compositor/window/process assertions (`Xorg`, `openbox`, `picom`, `tint2`, a Chef OS window); non-blank PNG capture (dimensions, size, stddev); absolute mouse move (`317,241`) verified via UI state; opening a terminal through a goal and typing `echo CHEFOS_KEY_INPUT_OK > /root/chef-workspace/input_check.txt` via `input_keyboard` plus `Return`, verified by reading the file through `run_shell`; `hi` answered by the embedded local model (no offline fallback); `create test.txt in /root/chef-workspace and verify it` asserting a `file_ops read` step on the exact path and readback content with no `agent-created.txt`; chat/capability (`what can you do?` -> 0 steps), live machine specs (`what is the spec of this machine?` -> 1 run_shell step returning live Linux/CPU/memory), and `open test.txt` (1 `file_ops read` on `/root/chef-workspace/test.txt`) goals with generous model timeouts (`--wait 120 --timeout 300` for chat under TCG); two test goals asserting `completed`; a file-creation goal (`/root/chef-workspace/agent-filecheck.txt` with content `chef-file-ok`, read back to verify) asserting `completed`, `steps_count >= 2`, and the on-disk file/content; build/continue goals asserting a completed build iteration, the agent-created `PLAN.md`, `POST /continue`, and `POST /autopilot` on/off state; a `dev_server` hosting check (start static server in the workspace, assert `url`/`host_url`, fetch a workspace file over HTTP, stop and list); policy probes (safe `df -h /` ok, `rm -rf /tmp/...` gets approval gate, `rm -rf /` blocked, unlisted `find -delete`, credential path with `/./`, glob and input-redirection expansion, env-prefix assignment, out-of-workspace cwd, token-file read, recursive search not leaking credential files); SQLite history presence and screenshot artifact; final state snapshot. QEMU is killed on exit via trap.

## 7. VirtualBox guide

Tested design target is VirtualBox 7.x with either BIOS or UEFI firmware (Secure Boot off; Limine is unsigned). The kernel module closure includes `vmwgfx`, `vboxvideo`, `e1000`, `e1000e`, `usbhid`, `xhci-pci`, `ehci-pci`, `uhci-hcd`, `psmouse`, `evdev`, and `af_packet`.

```bash
VBoxManage createvm --name "Chef OS" --ostype Linux26_64 --register
VBoxManage modifyvm "Chef OS" \
  --memory 4096 --cpus 4 --vram 128 --graphicscontroller vmsvga \
  --firmware efi \                # or omit / --firmware bios
  --ioapic on --mouse usbtablet --keyboard ps2 \
  --nic1 nat --nictype1 82540EM --cableconnected1 on \
  --boot1 dvd --boot2 none --boot3 none --boot4 none \
  --audio-enabled off
VBoxManage modifyvm "Chef OS" --natpf1 "agent,tcp,127.0.0.1,18787,,8787"
VBoxManage storagectl "Chef OS" --name SATA --add sata --controller IntelAhci
VBoxManage storageattach "Chef OS" --storagectl SATA --port 0 --device 0 \
  --type dvddrive --medium "$PWD/dist/chef-os.iso"
# Optional serial log for host tooling (UART1 = COM1 0x3F8 IRQ4):
VBoxManage modifyvm "Chef OS" --uart1 0x3F8 4 --uartmode1 file /tmp/chef-os-serial.log
VBoxManage startvm "Chef OS" --type gui
# or: VBoxManage startvm "Chef OS" --type headless
```

Then from the host:

```bash
QEMU_SERIAL_LOG=/tmp/chef-os-serial.log scripts/agent_ctl.sh --serial /tmp/chef-os-serial.log wait --timeout 120
scripts/agent_ctl.sh health
scripts/agent_ctl.sh screenshot /tmp/vbox-screen.png
```

Notes and troubleshooting:

- **Black screen / Xorg fails**: ensure `--graphicscontroller vmsvga` (preferred; `vboxvideo` module also exists). From the guest serial shell or saved serial log, inspect `/run/chef/xorg.log` and `/run/chef/xorg.out`; check `/dev/dri/card0` exists and `bochs`/`vmwgfx`/`vboxvideo` loaded (`lsmod`). If UEFI GOP leaves no framebuffer, switch `--graphicscontroller vmsvga` or run BIOS firmware.
- **Mouse/keyboard unusable**: set `--mouse usbtablet`; keep `--keyboard ps2`. Verify `libinput` sees devices with `grep -i libinput /run/chef/xorg.log` and `xdotool getmouselocation`. Tint2/Openbox focus follows the pointer (`focusNew=yes`).
- **HTTP unreachable from host**: check the NAT port-forward rule exists (`VBoxManage showvminfo "Chef OS" | grep natpf1`), the guest got a DHCP lease (`ifconfig eth0` in serial shell; QEMU/VBox NAT default is 10.0.2.15), and the token was announced in serial (`CHEF_AGENT_HTTP_TOKEN=`). `agent_ctl.sh` discovers the token from the serial log automatically. Binding `0.0.0.0:8787` is inside the guest only; the NAT rule binds host `127.0.0.1`.
- **Network missing**: QEMU/VBox user-mode NAT uses DHCP; the image runs `udhcpc` on the first non-loopback interface in `rcS` (requires `af_packet` module, included). If you change the emulated NIC type, add the matching kernel module to `FEATURE_MODULES` and rebuild the rootfs.
- **UEFI boot**: disable Secure Boot (unsigned Limine), enable EFI, attach the same hybrid ISO; `BOOTX64.EFI` under `/EFI/BOOT` is used. 32-bit UEFI is not supported.
- **No persistence**: the live root is read-only SquashFS with a RAM overlay; reboot discards files, task history and installed packages.
- **Performance**: enable nested virtualization/KVM in the host if available; otherwise TCG is slow but boots in tens of seconds on a modern CPU.

## 8. Security notes and known limits

- **Single-user prototype trust model**: automatic root GUI login (`tty1`), passwordless root serial shell (`ttyS0`), no display manager auth, Xorg local socket with `-ac` on `-nolisten tcp`. Anyone with console/serial access is root. Not suitable as-is for multi-user or exposed hosts.
- **Agent API**: random 192-bit bearer token per boot, written 0600 in tmpfs and announced on serial for host tooling. HTTP is plaintext and bound to `0.0.0.0:8787` inside the guest so NAT port-forwarding works; host forwarding defaults to `127.0.0.1:18787`. Do not expose the guest or forwarded port beyond the host. The Unix socket is root-only (0600) and has no token. The serial log itself contains the token; `run_qemu.sh`/`verify.sh` use `umask 077` and pre-create the serial log mode `0600`, and `verify.sh` keeps `build/verify` mode `0700` with freshly recreated artifacts mode `0600`. Treat the serial log and any API token as root-equivalent secrets.
- **Policy is not a sandbox**: shell execution runs as root, and the classifier is a read-only allowlist (fail-closed to `confirm`) plus blocklist regexes. `input_mouse`/`input_keyboard` are safe-class perception/input actions by design, so typing or clicking inside a focused terminal can execute commands without an approval prompt; the bearer token holder is therefore effectively root-equivalent inside the guest, just as a console user is. Approval prompts are a guardrail for routine agent autonomy, not a boundary against a malicious token holder or model. **Autopilot** (`POST /autopilot`) is an explicit session-level opt-in, default off, that auto-approves `confirm`-class actions while never executing `blocked` ones; it resets on reboot and any token holder can enable it. A motivated model/user can still find legitimate shell/mutating paths to approve; explicit user approval (or deliberate Autopilot) is the control for mutating actions, and blocked patterns are best-effort guardrails. SSH/Tailscale/remote model endpoints are optional and disabled unless configured; do not enable them on untrusted networks without adding OS-level isolation. If an OpenAI-compatible remote backend is configured, the goal and tool observations (including shell output and UI metadata; screenshots stay local unless the backend request includes them—it currently sends text only) leave the guest to that endpoint; local Ollama, the QEMU host Ollama relay (guest -> host loopback only), or heuristic keeps data local to the host/VM.
- **Host Ollama relay (opt-in)**: `run_qemu.sh` defaults `QEMU_HOST_OLLAMA=0`; only `QEMU_HOST_OLLAMA=1` (or `auto`) enables `guestfwd` when host `127.0.0.1:11434` is reachable. The relay target is fixed to host loopback `127.0.0.1:11434`, so the guest cannot reach other host services through it. The relay exposes the host's local Ollama HTTP API (not only `/api/chat`, but also model listing/pull/delete endpoints), so leave `QEMU_HOST_OLLAMA=0` unless needed; in the guest, use explicit `CHEF_OLLAMA_URL`/`chef.ollama_url=` or opt-in `chef.detect_host_ollama=1` (`CHEF_DETECT_HOST_OLLAMA=1`). The `nc`/`socat` relay command is a host-side process spawned by QEMU per guest connection; the guest model endpoint sees the goal text and tool observations sent to Ollama, same as a local Ollama server.
- **Embedded local model**: `chef-modeld` launches `llama-server` on `127.0.0.1:11435` only, with `--no-webui` and an API key generated per boot (or `CHEF_LLAMA_API_KEY`) stored 0600 in `/run/chef/llama.key` inside a 0700 `/run/chef`; `/v1/chat/completions` requires the bearer key. Model discovery rejects symlinks escaping the model root via realpath checks; attached model disks are mounted read-only with `nosuid,nodev,noexec` under `/run/chef/model-disks` and unmounted on supervisor exit. The GGUF itself is parsed by `llama.cpp`, so a maliciously crafted model file is untrusted input to the local inference runtime; attach only models you trust. The pinned baked model is downloaded at build time from Hugging Face and verified against a fixed SHA-256 before inclusion.
- **Heuristic fallback** is deterministic and limited to common demo/verification goals; the embedded local model or an explicitly configured Ollama/OpenAI-compatible endpoint handles general reasoning. Model calls are retried once then fall back.
- **Rootfs package scripts skipped**: `apk --no-scripts` avoids post-install script execution requirements during unprivileged builds; the session/init scripts perform the needed runtime setup. ImageMagic, fontconfig and udev caches generate at boot into the writable overlay.
- **Not implemented by design (kept minimal)**: persistence, multi-user accounts, SSH/Tailscale packages, GUI session manager, sandboxed tool execution, 32-bit UEFI, Secure Boot signing.
