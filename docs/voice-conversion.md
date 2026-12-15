# Voice Conversion Components and Licenses

MeanVC2 is an optional live-input processor. It is installed in a separate
runtime and activated from Studio's voice-conversion settings; the broadcast
engine remains responsible for device capture, playlist state, and output.

The setup script pins the MeanVC2 source revision and the Hugging Face revisions
for each checkpoint. Files are downloaded to the user's Studio storage directory
and checked by expected size or SHA-256 where the source provides a stable
digest. The installer does not include model weights in the Studio Git repo.

The source project is [ASLP-lab/MeanVC2](https://github.com/ASLP-lab/MeanVC2).
The speaker encoder checkpoint is from
[hidoba/wavlm_large_finetune](https://huggingface.co/hidoba/wavlm_large_finetune)
and has CC BY-SA 3.0 terms. Additional checkpoints are fetched from the
upstream repositories named in `tools/download_meanvc2_models.py`; each retains
its own upstream license. Users are responsible for reviewing and complying
with all model and code licenses before use or redistribution.

The isolated voice runtime supports CPU and CUDA PyTorch 2.5.1 wheels. The
installer's `--device cpu` selects CPU-only wheels; `--device cuda` selects
CUDA 12.1 wheels. In Studio, providers can choose Automatic, CPU, or GPU for
inference. Automatic uses CUDA when available and otherwise CPU. The selected
mode is stored in local station settings. CPU inference is supported, but may
not keep up with live audio on every processor; check the runtime factor and
buffered-silence status while testing a station. The normal Studio runtime does
not install or import PyTorch.
