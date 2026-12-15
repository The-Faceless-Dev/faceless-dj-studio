from __future__ import annotations

import argparse
import json
import struct
import sys
from pathlib import Path

import numpy as np
import torch


def _read_exact(stream, count: int) -> bytes | None:
    chunks = bytearray()
    while len(chunks) < count:
        block = stream.read(count - len(chunks))
        if not block:
            return None if not chunks else bytes(chunks)
        chunks.extend(block)
    return bytes(chunks)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--target", required=True, type=Path)
    parser.add_argument("--device", choices=("auto", "cpu", "cuda"), default="auto")
    args = parser.parse_args()
    protocol_out = sys.stdout.buffer
    sys.stdout = sys.stderr
    try:
        root = args.root.resolve()
        sys.path.insert(0, str(root / "runtime"))
        from run_rt import VCRunner

        if args.device == "cuda" and not torch.cuda.is_available():
            raise RuntimeError("CUDA was requested for MeanVC2, but PyTorch cannot see a CUDA device.")
        device = "cuda" if args.device == "cuda" or (args.device == "auto" and torch.cuda.is_available()) else "cpu"
        runner = VCRunner(str(args.target), device=device, model="40ms")
        runner._init_cache()
        protocol_out.write((json.dumps({"type": "ready", "device": device}) + "\n").encode("utf-8"))
        protocol_out.flush()
        while True:
            header = _read_exact(sys.stdin.buffer, 4)
            if header is None:
                return 0
            if len(header) != 4:
                raise RuntimeError("Studio sent a truncated MeanVC2 input frame header.")
            byte_count = struct.unpack("<I", header)[0]
            if byte_count != 2_560 * 4:
                raise RuntimeError(f"Expected a 2560-sample input chunk, received {byte_count} bytes.")
            payload = _read_exact(sys.stdin.buffer, byte_count)
            if payload is None or len(payload) != byte_count:
                raise RuntimeError("Studio closed the MeanVC2 input stream mid-chunk.")
            converted = runner.process_chunk(np.frombuffer(payload, dtype="<f4").copy())
            if converted is None:
                converted = np.empty(0, dtype=np.float32)
            output = np.asarray(converted, dtype="<f4").reshape(-1)
            protocol_out.write(struct.pack("<I", output.size))
            protocol_out.write(output.tobytes())
            protocol_out.flush()
    except Exception as exc:
        sys.stderr.write(f"MeanVC2 worker error: {type(exc).__name__}: {exc}\n")
        try:
            protocol_out.write((json.dumps({"type": "error", "error": str(exc)}) + "\n").encode("utf-8"))
            protocol_out.flush()
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
