# Standalone Studio Extraction Plan

## Objective

Package the existing Faceless DJ broadcaster as an independent Windows/Linux repository that a provider can clone, install, configure, and run without the Dance Station source tree.

## Approach

- Move the Studio application package, its focused tests, and the pinned MeanVC2 setup tools into a dedicated `faceless-dj-studio` project.
- Replace all `autotransition` package references with a self-contained `faceless_dj_studio` package and add project-local install/run scripts.
- Document FFmpeg prerequisites, local-only control access, station registration/token handling, direct WebRTC delivery, optional MeanVC2 installation, model licensing, and troubleshooting.
- Add a clean-install CI workflow and validate a fresh clone in a Python 3.11 environment, including API/UI health, registration heartbeat behavior, media playback, and WebRTC integration.
- Remove the migrated Studio package and its entrypoints from Dance Station without disturbing unrelated worktree changes.
- Initialize and commit the standalone Git repository locally; no GitHub remote or production credentials are assumed.

## Boundaries and Risks

- Station creation remains on the authenticated Faceless Dancer site; the local Studio only receives the one-time publish token and sends heartbeats/signaling.
- MeanVC2 stays optional, downloads pinned code/checkpoints on request, and runs in an isolated environment. Model licenses and CUDA requirements are documented rather than bundled.
- WebRTC audio remains direct peer-to-peer; STUN helps traversal but cannot guarantee connectivity through every NAT. The Studio control API stays loopback-only.
- The site repository is not changed by this extraction. Its already-committed registration contract is consumed as-is.

## Validation

- [x] Fresh Python 3.11 app environment installed from this project.
- [x] All 28 Studio and WebRTC tests pass on Windows.
- [x] Wheel build includes the UI HTML, JavaScript, and CSS as package data.
- [x] Live HTTP smoke test returns 200 for the UI, health, static assets, and status endpoints.
- [x] Fresh MeanVC2 source checkout, CUDA 12.1 PyTorch environment, and all five pinned model files install successfully on the local RTX 3080.
- [x] Standalone Studio live-input conversion smoke test succeeds with the fresh model install on CUDA and emits an 8-second MP3.
- [x] Verify the committed project from a clean Git clone: install script succeeds, all 28 tests pass, and the console entry point runs.
