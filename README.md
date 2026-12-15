# Faceless DJ Studio

Faceless DJ Studio is a standalone local broadcaster for the Faceless Dancer
radio directory. Providers install it on the computer that owns the audio
library or live input. It plays ordered playlists, standby audio, and live
capture/network input, then sends Opus audio directly to listeners over WebRTC.
The Faceless Dancer site carries station metadata, heartbeats, and WebRTC
signaling; it does not relay the station's audio.

This is its own project and can be cloned and run without the Dance Station or
Autotransition repository.

## Quick Start

Requirements: Windows 10/11 or Linux, Python 3.11, and FFmpeg plus FFprobe.
The Studio control page binds only to loopback and opens at
`http://127.0.0.1:7878`.

### Windows

Install Python 3.11 if needed:

```powershell
winget install --id Python.Python.3.11 --exact
```

In a new PowerShell window, from the cloned project directory:

```powershell
.\install.ps1 -InstallFfmpeg
.\run.ps1
```

`-InstallFfmpeg` installs the Gyan shared FFmpeg build through winget if FFmpeg
or FFprobe is missing. Without that switch, install FFmpeg yourself and make
both executables available on `PATH`.

### Linux

Install Python 3.11 with its `venv` module, Git, and an NVIDIA driver if using
CUDA voice conversion. Then run:

```bash
chmod +x install.sh run.sh
./install.sh
./run.sh
```

The installer uses the system package manager to install FFmpeg if it is
missing (`apt`, `dnf`, or `pacman`); it may ask for `sudo`. For distros that do
not provide Python 3.11 by default, install Python 3.11 and its venv package
before running the installer.

The app environment is isolated in `.venv`. To run the tests from a clone:

```bash
.venv/Scripts/python -m pytest -q   # Windows
.venv/bin/python -m pytest -q       # Linux
```

## Station Registration

Station creation is done in the Faceless Dancer site, not with a private key
inside this app:

1. Sign in to [Dance Station](https://facelessdancer.com), verify the wallet
that will own the station, then open **Faceless DJ**.
2. Choose **New station**, enter the public metadata and visibility, and
   register it. No public stream URL is needed for the Studio's WebRTC output.
3. Copy the Directory API URL, Station ID, and one-time publish token shown by
   the site. Treat the token as a password. If it is lost, rotate it in the
   site's station details; the old token stops working.
4. In Studio, open **Settings → Station Presence** and enter those three
   values. Use the exact API URL copied from the site (production is normally
   `https://facelessdancer.com/api/dj/v1`).
5. Start a playlist or live source. Studio sends authenticated heartbeats while
   broadcasting. The site marks the station online when a valid heartbeat
   confirms the WebRTC publisher is ready.

The publish token is saved with the operating system credential store and is
never written to the Studio settings JSON or logs. If the OS has no usable
credential backend, Studio warns that the token is only held for the current
session; set up the platform credential service or re-enter the token after a
restart.

The local Studio does not need the user's wallet key. It never requests,
receives, or stores wallet signing material. Wallet verification and station
ownership remain on the site.

## What It Does

- Maintains a local audio library and an ordered playlist with repeat modes.
- Plays a standby track when the playlist is empty or finished.
- Switches to a local capture device or FFmpeg-supported network source without
  restarting the broadcast encoder.
- Supports intro/outro effects, optional audio spacers, seek, skip, and live
  voice conversion for the live input.
- Publishes directly to listeners over WebRTC/Opus. Listeners do not fetch
  audio files from the Studio computer.
- Reconnects directory heartbeats with backoff and displays connection errors
  in the Studio UI.

The control API is intentionally restricted to `127.0.0.1`, `localhost`, or
`::1`; do not expose port 7878 to the public internet. WebRTC is direct
peer-to-peer and uses STUN for NAT traversal. Some network pairs block direct
WebRTC; a heartbeat cannot guarantee every listener can connect. The site may
also offer a provider-hosted HTTPS/HLS endpoint as a fallback, but Studio does
not run a public relay.

## Optional Live Voice Conversion

Voice conversion is optional. It uses a separate MeanVC2 runtime so the normal
Studio environment stays lightweight. On Windows:

```powershell
.\install.ps1 -WithVoiceConversion -VoiceDevice cuda -InstallFfmpeg
```

On Linux:

```bash
./install.sh --with-voice-conversion --voice-device=cuda
```

Use `cpu` in place of `cuda` to install the CPU runtime. CUDA requires a
working NVIDIA driver; the setup installs the pinned CUDA 12.1 PyTorch wheels
into a separate Python 3.11 environment. First setup downloads multiple
gigabytes of runtime/model data and may take a while. It reports download
progress and verifies pinned model files. Re-running setup reuses the existing
runtime and verifies/downloads missing files rather than deleting it.

To set up the model without reinstalling the Studio, run:

```powershell
.\.venv\Scripts\python.exe tools\setup_meanvc2.py --device cuda
```

```bash
.venv/bin/python tools/setup_meanvc2.py --device cuda
```

MeanVC2 code and checkpoints are fetched from their pinned upstream revisions;
they are not included in this repository. The speaker encoder checkpoint has
separate CC BY-SA 3.0 terms. Review the upstream licenses and attribution
notices before redistributing downloaded model files. See
[`docs/voice-conversion.md`](docs/voice-conversion.md).

Choose `Automatic`, `CPU`, or `GPU` in the live voice-conversion controls.
Automatic uses CUDA when available and otherwise CPU. The choice is saved with
local station settings; choosing CPU does not require reinstalling the runtime.
For a machine without an NVIDIA GPU, install with `-VoiceDevice cpu` on Windows
or `--voice-device=cpu` on Linux. CPU conversion can be slower than real time;
check the displayed RTF and buffered-silence status on the target computer.

## Configuration

Defaults work without an `.env` file. Set environment variables before launch
only when changing a default:

| Variable | Default | Purpose |
| --- | --- | --- |
| `FACELESS_DJ_HOST` | `127.0.0.1` | Loopback control API bind address; external binds are rejected. |
| `FACELESS_DJ_PORT` | `7878` | Local control UI/API port. |
| `FACELESS_DJ_STORAGE_DIR` | `~/.faceless-dj-studio` | Local tracks, settings, and voice references. |
| `FACELESS_DJ_BITRATE` | `128k` | MP3 output bitrate; allowed: `96k`, `128k`, `192k`, `256k`. |
| `FACELESS_DJ_MAX_UPLOAD_MB` | `512` | Maximum single audio upload. |
| `FFMPEG_BINARY` | `ffmpeg` | FFmpeg executable or absolute path. |
| `FFPROBE_BINARY` | `ffprobe` | FFprobe executable or absolute path. |
| `FACELESS_DJ_MEANVC2_ROOT` | `<storage>/runtime/MeanVC2` | Optional isolated voice-conversion runtime. |
| `FACELESS_DJ_MEANVC2_PYTHON` | `<root>/venv/.../python` | Override its Python interpreter. |
| `FACELESS_DJ_MEANVC2_DEVICE` | `auto` | Initial voice-conversion device preference (`auto`, `cuda`, or `cpu`); a saved Studio selection takes precedence. |

No site API secret is needed in the environment. The publish token is entered
in Settings and stored in the OS credential store.

## Troubleshooting

- **Studio will not start:** verify `python --version` is 3.11 and both
  `ffmpeg -version` and `ffprobe -version` work in the same terminal.
- **Station remains offline:** check **Settings → Station Presence** for the
  last heartbeat error, confirm the API URL/Station ID/token match the site,
  and leave a broadcast active. A valid token is required for heartbeats.
- **Token is requested again after restart:** the OS credential store is
  unavailable to the current user/session. Re-enter the token or configure
  the Windows Credential Manager / Linux Secret Service backend.
- **Listener cannot connect:** verify outbound UDP is permitted and the
  listener session is not behind a network that blocks direct WebRTC. This is
  a network-path limitation, not a station-registration failure.
- **Voice conversion is unavailable:** open Studio's voice-conversion status
  panel and inspect its missing model files, device choice, and last error.
  The playlist/live broadcast continues without conversion if inference fails.

## Development

```bash
python -m pip install -e '.[dev]'
python -m pytest -q
faceless-dj-studio --help
```

The source is under `src/faceless_dj_studio/`; the UI ships as package data in
`src/faceless_dj_studio/static/`. Model code/checkpoints and user audio are
never committed to the repository.
