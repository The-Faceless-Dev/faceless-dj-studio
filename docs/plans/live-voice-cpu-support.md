# Live Voice CPU Support

Status: Implemented and tested.

## Goal

Let a Studio provider explicitly run live MeanVC2 voice conversion on CPU or
GPU, and verify the full live audio path on CPU without regressing automatic
device selection or the existing GPU path.

## Current State

- The installer can install CPU or CUDA PyTorch wheels.
- The worker accepts `auto`, `cpu`, and `cuda`, and passes the selected device
  to MeanVC2.
- `FACELESS_DJ_MEANVC2_DEVICE` configures the current device preference.
- Studio does not expose that preference in its UI, and the completed live
  conversion smoke test only covered CUDA.

## Approach

1. Add a persisted `Automatic / CPU / GPU` choice to the live voice-conversion
   controls. Keep `auto` as the default and preserve the environment variable
   as the initial default for existing installations. Save the user's choice
   with the other local station settings; disable changes while live input is
   active, matching the existing voice-conversion controls.
2. Pass the selected device through the existing controller-to-worker path.
   Keep explicit GPU selection errors clear when CUDA is unavailable. CPU
   selection must not require a GPU and must work with either the CPU or CUDA
   PyTorch wheel; CPU-only installations continue to use the installer's
   existing `--device cpu` option.
3. Add focused tests for persisted device selection, API validation, and the
   worker's explicit CPU selection while retaining coverage of `auto` and
   `cuda` behavior.
4. Run a real CPU live-conversion smoke test with the pinned MeanVC2 runtime
   and a target reference. Verify that the worker reports `cpu`, returns
   non-silent finite audio, and record its real-time factor. Confirm the GPU
   smoke path remains unchanged.
5. Document CPU setup, runtime selection, and the measured performance caveat.
   CPU functionality does not imply real-time performance on every processor;
   use measured RTF to state whether the tested machine keeps pace with live
   audio.

## Affected Areas

- `src/faceless_dj_studio/config.py`
- `src/faceless_dj_studio/engine.py`
- `src/faceless_dj_studio/app.py`
- `src/faceless_dj_studio/meanvc2.py` and `meanvc2_worker.py` if propagation
  needs adjustment
- `src/faceless_dj_studio/static/index.html`, `app.js`, and relevant styles
- `tests/test_faceless_dj_studio.py`
- `README.md` and `docs/voice-conversion.md`

## Tradeoffs And Risks

- CPU inference may be slower than the incoming audio rate. The UI should show
  the active device and existing RTF/underrun diagnostics rather than promise
  low-latency conversion on arbitrary hardware.
- The setting must remain local to the provider's Studio installation and must
  not change the broadcast behavior when voice conversion is disabled.
- GPU selection must fail visibly if CUDA is unavailable; it must not silently
  fall back to CPU when the user explicitly selected GPU.

## Acceptance Checks

- [x] A provider can select CPU in Studio without editing environment variables.
- [x] The setting survives Studio restart and is applied to the MeanVC2 worker.
- [x] A full CPU live conversion smoke test produces valid converted audio and
  reports the selected device and measured RTF.
- [x] Existing automatic and GPU behavior passes regression tests and smoke test.

## Validation Results

- CPU live-path smoke: 8.07 seconds of output; worker reported `cpu`; final
  chunk RTF 0.87; buffered silence 306 ms; output mean volume -14.3 dBFS.
- GPU live-path regression smoke: 8.12 seconds of output; worker reported
  `cuda`; final chunk RTF 0.717.
- Device-selection, API validation, persistence, and worker-argument tests pass.
- Final full suite: 29 passed. One WebRTC ICE integration test failed during
  an earlier run, then passed both in isolation and in the final full run.
