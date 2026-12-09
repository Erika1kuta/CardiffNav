#!/usr/bin/env python3
"""Pack a two-file GSS6450 recording into a lossless, self-contained HDF5 file."""

import argparse
import hashlib
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

import h5py
import numpy as np


SCHEMA = "CardiffNav GSS6450 packed RF 1.0"
SYNC = bytes.fromhex("11111111 22222222")
WORD_DTYPE = np.dtype("<u4")
SLOTS = 2
FRAME_BYTES = SLOTS * WORD_DTYPE.itemsize
FRAMES_PER_BLOCK = 64 * 1024**2 // FRAME_BYTES
AGC_COLUMNS = (
    "FPGA A transfer count",
    "AGC 1", "AGC 2", "AGC 3", "AGC 4",
    "RF1 LNA setting", "RF2 LNA setting", "RF3 LNA setting",
)
SIGNAL = re.compile(
    r"<Signal Recorded>\s*(\d+),\s*([^,]+),\s*Bandwidth ([\d.]+) MHz,\s*"
    r"Freq ([\d.]+) MHz,\s*Bits (\d+)",
)


def parse_agc(contents):
    rows = []
    for number, line in enumerate(contents.decode("ascii").splitlines(), 1):
        if re.fullmatch(r"<(-?\d+,){7}-?\d+>", line) is None:
            raise ValueError(f"Malformed AGC record on line {number}: {line!r}")
        rows.append(tuple(int(value) for value in line[1:-1].split(",")))
    return np.asarray(rows, dtype="<i8").reshape(-1, len(AGC_COLUMNS))


def read_framing(source):
    preamble = source.read(64 * 1024)
    end_tag = b"<End of Header>"
    end = preamble.find(end_tag)
    sync = preamble.find(SYNC, end + len(end_tag))
    if not preamble.startswith(b"<Header> GSS6450V4") or end < 0 or sync < 0:
        raise ValueError(f"GSS6450 text header or two-slot sync missing in {source.name}")
    if preamble[end + len(end_tag):sync].strip():
        raise ValueError(f"Unexpected bytes between the text header and sync in {source.name}")
    payload = sync
    while preamble.startswith(SYNC, payload):
        payload += len(SYNC)
    if payload >= len(preamble) or (payload - sync) // len(SYNC) < 2:
        raise ValueError(f"Incomplete sync or payload in {source.name}")
    source.seek(payload)
    return preamble[:payload], preamble[:sync].decode("ascii"), sync


def store_bytes(parent, name, contents):
    dataset = parent.create_dataset(name, data=np.frombuffer(contents, dtype=np.uint8))
    dataset.attrs["sha256"] = hashlib.sha256(contents).hexdigest()
    return dataset


def stream_progress(action, name, index, total, last, interval=20):
    now = time.monotonic()
    if index == total or now - last >= interval:
        print(f"{action} {name} {100 * index / total:.1f}%", flush=True)
        return now
    return last


def copy_stream(parent, path, recorded_signals, scenario_start):
    name = path.suffix[1:]
    group = parent.create_group(name)
    with path.open("rb") as source:
        before = os.fstat(source.fileno())
        prefix, text_header, sync_start = read_framing(source)
        if SIGNAL.findall(text_header) != recorded_signals or scenario_start not in text_header:
            raise ValueError(f"Recording metadata disagrees with the scenario in {path}")
        total_frames, remainder = divmod(before.st_size - len(prefix), FRAME_BYTES)
        if total_frames <= 0 or remainder:
            raise ValueError(f"Incomplete I/Q word pair in {path}")

        group.attrs["source_filename"] = path.name
        group.attrs["source_size_bytes"] = before.st_size
        group.attrs["sync_start_byte_offset"] = sync_start
        group.attrs["payload_start_byte_offset"] = len(prefix)
        store_bytes(group, "Header and Sync", prefix)
        words = group.create_dataset("Packed IQ Words", (total_frames, SLOTS), dtype=WORD_DTYPE)
        words.attrs["dimensions"] = ("word pair index", "word slot index")
        words.attrs["samples_per_word"] = 4
        words.attrs["bit_layout"] = (
            "4-bit two's-complement I/Q. Within a little-endian word, sample order is "
            "bits 31:24, 23:16, 15:8, 7:0. Each sample has I in the low nibble and Q in the high nibble."
        )

        digest = hashlib.sha256(prefix)
        last = 0
        for start in range(0, total_frames, FRAMES_PER_BLOCK):
            stop = min(start + FRAMES_PER_BLOCK, total_frames)
            data = source.read((stop - start) * FRAME_BYTES)
            if len(data) != (stop - start) * FRAME_BYTES:
                raise IOError(f"Unexpected end of {path} at byte {source.tell()}")
            digest.update(data)
            words[start:stop] = np.frombuffer(data, dtype=WORD_DTYPE).reshape(-1, SLOTS)
            last = stream_progress("Copied", path.name, stop, total_frames, last)
        after = os.fstat(source.fileno())
        if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
            raise IOError(f"Source file changed during conversion: {path}")
        group.attrs["source_sha256"] = digest.hexdigest()


def read_iq(stream, slot, start, stop):
    """Read a bounded range of signed [I, Q] samples from one recorded word slot."""
    words = stream["Packed IQ Words"]
    if not 0 <= slot < words.shape[1] or not 0 <= start <= stop <= 4 * len(words):
        raise ValueError("I/Q slot or sample range is out of bounds")
    first, last = start // 4, (stop + 3) // 4
    packed = words[first:last, slot][:, None] >> np.array([24, 16, 8, 0], dtype=np.uint32)
    i = ((packed & 15).astype(np.int8) ^ 8) - 8
    q = (((packed >> 4) & 15).astype(np.int8) ^ 8) - 8
    return np.stack((i, q), axis=-1).reshape(-1, 2)[start - 4 * first:stop - 4 * first]


def verify(path):
    with h5py.File(path, "r") as hdf:
        if hdf.attrs.get("schema") != SCHEMA:
            raise ValueError(f"Unrecognized RF HDF5 schema in {path}")
        rf = hdf["RF Recorder"]
        sidecars = rf["Original Sidecars"]
        for dataset in sidecars.values():
            if hashlib.sha256(dataset[:].tobytes()).hexdigest() != dataset.attrs["sha256"]:
                raise IOError(f"Checksum mismatch for {dataset.name}")
        original_agc = sidecars[rf.attrs["agc_filename"]][:].tobytes()
        if not np.array_equal(rf["Automatic Gain Control"][:], parse_agc(original_agc)):
            raise IOError("Parsed AGC differs from the original text")

        for name in ("com1", "com2"):
            group = rf["Streams"][name]
            prefix = group["Header and Sync"][:].tobytes()
            words = group["Packed IQ Words"]
            if len(prefix) + words.size * WORD_DTYPE.itemsize != group.attrs["source_size_bytes"]:
                raise IOError(f"Source length mismatch for {name}")
            digest = hashlib.sha256(prefix)
            last = 0
            for start in range(0, len(words), FRAMES_PER_BLOCK):
                stop = min(start + FRAMES_PER_BLOCK, len(words))
                digest.update(words[start:stop].astype(WORD_DTYPE, copy=False).data)
                last = stream_progress("Read back", name, stop, len(words), last)
            if digest.hexdigest() != group.attrs["source_sha256"]:
                raise IOError(f"Full source checksum mismatch for {name}")
            print(f"Verified {group.attrs['source_filename']} SHA-256 {digest.hexdigest()}", flush=True)


def convert(scenario, output, config):
    sources = [scenario.with_suffix(extension) for extension in (".com1", ".com2")]
    agc = scenario.with_suffix(".agc")
    sidecar_paths = [scenario, agc] + ([config] if config else [])
    source_bytes = sum(path.stat().st_size for path in sources + sidecar_paths)
    if output.exists():
        raise FileExistsError(output)
    if shutil.disk_usage(output.parent).free < source_bytes + 8 * 1024**2:
        raise OSError(f"Insufficient free space in {output.parent} for {source_bytes:,} source bytes")

    sidecars = {path.name: path.read_bytes() for path in sidecar_paths}
    scenario_text = sidecars[scenario.name].decode("ascii")
    recorded_signals = SIGNAL.findall(scenario_text)
    if not recorded_signals or any(bits != "4" for _, _, _, _, bits in recorded_signals):
        raise ValueError("This converter requires the four-bit GSS6450 capture format")
    start = re.search(r"^<Start Time>[^\r\n]+", scenario_text, flags=re.MULTILINE)
    local_start = re.search(r"^<Local Start Time>[^\r\n]+", scenario_text, flags=re.MULTILINE)
    stop = re.search(r"^<Stop Time>\s*(\S[^\r\n]+)", scenario_text, flags=re.MULTILINE)
    if not (start and local_start and stop):
        raise ValueError("Recording times missing from the scenario")

    handle, stage_name = tempfile.mkstemp(prefix=f".{output.name}.", suffix=".partial", dir=output.parent)
    os.close(handle)
    stage = Path(stage_name)
    try:
        with h5py.File(stage, "w") as hdf:
            hdf.attrs["schema"] = SCHEMA
            rf = hdf.create_group("RF Recorder")
            rf.attrs["agc_filename"] = agc.name
            rf.attrs["recorder_reported_start"] = start[0].split(">", 1)[1].strip()
            rf.attrs["recorder_reported_local_start"] = local_start[0].split(">", 1)[1].strip()
            rf.attrs["recorder_reported_stop"] = stop[1].strip()
            rf.attrs["utc_alignment"] = "Unverified. Times above are verbatim from the recorder."
            rf.attrs["stream_alignment"] = "Each stream retains its own sample index."
            rf.attrs["signal_mapping"] = "Frequency metadata lists configured signals. Slot mapping and exact sample rates are unverified."
            signal_dtype = np.dtype([
                ("number", "<i4"), ("name", h5py.string_dtype("utf-8")),
                ("nominal_bandwidth_hz", "<f8"), ("center_frequency_hz", "<f8"), ("bit_depth", "u1"),
            ])
            signal_data = [(int(i), name, float(bw) * 1e6, float(freq) * 1e6, int(bits))
                           for i, name, bw, freq, bits in recorded_signals]
            rf.create_dataset("Recorded Signals", data=np.asarray(signal_data, dtype=signal_dtype))
            group = rf.create_group("Original Sidecars")
            for name, contents in sidecars.items():
                store_bytes(group, name, contents)
            parsed_agc = rf.create_dataset("Automatic Gain Control", data=parse_agc(sidecars[agc.name]))
            parsed_agc.attrs["columns"] = AGC_COLUMNS
            streams = rf.create_group("Streams")
            for path in sources:
                copy_stream(streams, path, recorded_signals, start[0].rstrip())
        verify(stage)
        os.link(stage, output)
        print(f"Wrote and verified {output}", flush=True)
    finally:
        stage.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("convert", help="Convert adjacent .com1, .com2 and .agc files")
    build.add_argument("scenario", type=Path, help="Original .scn file")
    build.add_argument("output", type=Path, help="New HDF5 file path")
    build.add_argument("--config", type=Path, help="Original .rc sidecar to include")
    check = commands.add_parser("verify", help="Reconstruct and validate both original source hashes")
    check.add_argument("hdf5", type=Path)
    args = parser.parse_args()
    if args.command == "convert":
        convert(args.scenario, args.output, args.config)
    else:
        verify(args.hdf5)


if __name__ == "__main__":
    main()
