# Maintenance Tools

- `setup_meanvc2.py` creates/reuses the isolated Python 3.11 MeanVC2 runtime.
- `download_meanvc2_models.py` downloads and verifies its pinned model files.
- `smoke_test_meanvc2.py` checks local runtime readiness without starting a
  broadcast or modifying station registration.

Install the Studio from the repository root with `install.ps1` or
`install.sh`. Do not install the Dance Station dependency stack into the
Studio environment.
