"""Liệt kê các nốt có trong một file âm thanh và khoảng thời gian mỗi nốt được đánh.

Dùng đúng pipeline của rhythm service:
  1. librosa.pyin lấy f0 theo từng frame (SAMPLE_RATE=22050, HOP_LENGTH=512 -> ~23 ms/frame)
  2. Mỗi frame có tiếng đổi sang MIDI (làm tròn tới nửa cung gần nhất)
  3. Gom các frame liên tiếp cùng MIDI thành một nốt (giống extract_note_events)
  4. Bỏ nốt ngắn hơn --min-note-sec (mặc định 0.15 s, bằng MIN_NOTE_SEC của service)

Ví dụ (chạy trong thư mục BVC-Ryhthm-Service):
  uv run python scripts/extract_notes.py path/to/audio.wav --instrument DTR103
  uv run python scripts/extract_notes.py audio.mp3 --fmin 98 --fmax 1568 --csv notes.csv
  uv run python scripts/extract_notes.py audio.wav --instrument DSA103 --merge-gap-sec 0.05 --json notes.json
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

SERVICE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVICE_ROOT))

from app.evaluation.evaluator import HOP_LENGTH, SAMPLE_RATE, _extract_f0  # noqa: E402
from app.evaluation.notes import hz_to_midi_float, midi_to_name  # noqa: E402
from app.feedback.technique.events import MIN_NOTE_SEC  # noqa: E402

# Dải tần lấy theo seed của backend (BVC-BE/prisma/seed/seed.ts)
INSTRUMENT_PRESETS: dict[str, tuple[str, float, float]] = {
    "DTR103": ("Đàn tranh", 98.0, 1568.0),
    "DBA103": ("Đàn bầu", 65.0, 1047.0),
    "DSA103": ("Sáo trúc", 261.0, 2093.0),
    "DTB103": ("Tỳ bà", 110.0, 1760.0),
    "DNH103": ("Đàn nhị", 293.0, 1760.0),
}


@dataclass
class Note:
    note: str
    midi: int
    startTime: float
    endTime: float
    duration: float
    medianHz: float
    centsOffset: float  # lệch trung vị so với tần số chuẩn của nốt (+ cao, - thấp)
    startFrame: int
    endFrame: int  # frame cuối, tính cả frame này


def frame_to_seconds(frame: int) -> float:
    return frame * HOP_LENGTH / SAMPLE_RATE


def raw_runs(f0: np.ndarray) -> list[tuple[int | None, int, int]]:
    """Chuỗi (midi hoặc None nếu im lặng, frame đầu, frame sau cuối) liên tiếp không chồng nhau."""
    midis = [None if not np.isfinite(hz) or hz <= 0 else round(hz_to_midi_float(float(hz))) for hz in f0]
    runs: list[tuple[int | None, int, int]] = []
    start = 0
    for index in range(1, len(midis) + 1):
        if index == len(midis) or midis[index] != midis[start]:
            runs.append((midis[start], start, index))
            start = index
    return runs


def merge_runs(runs: list[tuple[int | None, int, int]], max_gap_frames: int) -> list[tuple[int, int, int]]:
    """Nối hai đoạn cùng nốt nếu bị ngắt bởi một khoảng (im lặng/nốt nhiễu) không dài quá max_gap_frames."""
    voiced = [run for run in runs if run[0] is not None]
    merged: list[list[int]] = []
    for midi, start, end in voiced:
        if merged and merged[-1][0] == midi and start - merged[-1][2] <= max_gap_frames:
            merged[-1][2] = end
        else:
            merged.append([midi, start, end])
    return [(midi, start, end) for midi, start, end in merged]


def extract_notes(f0: np.ndarray, min_note_sec: float, merge_gap_sec: float) -> list[Note]:
    min_frames = max(1, round(min_note_sec * SAMPLE_RATE / HOP_LENGTH))
    gap_frames = max(0, round(merge_gap_sec * SAMPLE_RATE / HOP_LENGTH))
    runs = raw_runs(f0)
    candidates = merge_runs(runs, gap_frames) if gap_frames else [r for r in runs if r[0] is not None]

    notes: list[Note] = []
    for midi, start, end in candidates:
        if end - start < min_frames:
            continue
        segment = f0[start:end]
        voiced_hz = segment[np.isfinite(segment)]
        median_hz = float(np.median(voiced_hz))
        notes.append(Note(
            note=midi_to_name(midi),
            midi=midi,
            startTime=round(frame_to_seconds(start), 3),
            endTime=round(frame_to_seconds(end), 3),
            duration=round(frame_to_seconds(end - start), 3),
            medianHz=round(median_hz, 2),
            centsOffset=round(100.0 * (hz_to_midi_float(median_hz) - midi), 1),
            startFrame=start,
            endFrame=end - 1,
        ))
    return notes


def format_time(seconds: float) -> str:
    minutes, rest = divmod(seconds, 60.0)
    return f"{int(minutes):02d}:{rest:06.3f}"


def print_table(notes: list[Note], audio: Path, fmin: float, fmax: float, total_sec: float) -> None:
    print(f"File       : {audio}")
    print(f"Dải tần    : {fmin:g} - {fmax:g} Hz | độ dài ~{total_sec:.2f} s | {len(notes)} nốt")
    print()
    header = f"{'#':>4}  {'Nốt':<6} {'MIDI':>4}  {'Bắt đầu':>9}  {'Kết thúc':>9}  {'Dài (s)':>7}  {'Hz':>8}  {'Lệch (c)':>8}"
    print(header)
    print("-" * len(header))
    for index, note in enumerate(notes, start=1):
        print(f"{index:>4}  {note.note:<6} {note.midi:>4}  {format_time(note.startTime):>9}  "
              f"{format_time(note.endTime):>9}  {note.duration:>7.3f}  {note.medianHz:>8.2f}  {note.centsOffset:>+8.1f}")

    if notes:
        print()
        print("Tổng hợp theo nốt:")
        summary: dict[int, list[Note]] = {}
        for note in notes:
            summary.setdefault(note.midi, []).append(note)
        for midi in sorted(summary):
            items = summary[midi]
            total = sum(item.duration for item in items)
            print(f"  {midi_to_name(midi):<6} xuất hiện {len(items):>3} lần, tổng {total:6.2f} s")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Xuất danh sách nốt và thời điểm đánh từ một file âm thanh.")
    parser.add_argument("audio", type=Path, help="File âm thanh (wav, mp3, ...)")
    parser.add_argument("--instrument", choices=sorted(INSTRUMENT_PRESETS),
                        help="Mã nhạc cụ để lấy dải tần (mặc định DTR103 nếu không truyền --fmin/--fmax)")
    parser.add_argument("--fmin", type=float, help="Tần số thấp nhất (Hz), ghi đè preset")
    parser.add_argument("--fmax", type=float, help="Tần số cao nhất (Hz), ghi đè preset")
    parser.add_argument("--min-note-sec", type=float, default=MIN_NOTE_SEC,
                        help=f"Bỏ nốt ngắn hơn ngưỡng này (mặc định {MIN_NOTE_SEC} s như service)")
    parser.add_argument("--merge-gap-sec", type=float, default=0.0,
                        help="Nối hai đoạn cùng nốt bị ngắt quãng ngắn hơn ngưỡng này (mặc định 0 = giống service)")
    parser.add_argument("--json", type=Path, help="Ghi kết quả ra file JSON")
    parser.add_argument("--csv", type=Path, help="Ghi kết quả ra file CSV")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if not args.audio.is_file():
        print(f"Không tìm thấy file: {args.audio}", file=sys.stderr)
        return 1

    _, preset_fmin, preset_fmax = INSTRUMENT_PRESETS[args.instrument or "DTR103"]
    fmin = args.fmin if args.fmin is not None else preset_fmin
    fmax = args.fmax if args.fmax is not None else preset_fmax
    if fmin >= fmax:
        print("--fmin phải nhỏ hơn --fmax", file=sys.stderr)
        return 1

    f0 = _extract_f0(args.audio, fmin, fmax)
    notes = extract_notes(f0, args.min_note_sec, args.merge_gap_sec)
    print_table(notes, args.audio, fmin, fmax, frame_to_seconds(len(f0)))

    rows = [asdict(note) for note in notes]
    if args.json:
        payload = {"audio": str(args.audio), "fminHz": fmin, "fmaxHz": fmax, "sampleRate": SAMPLE_RATE,
                   "hopLength": HOP_LENGTH, "notes": rows}
        args.json.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nĐã ghi JSON: {args.json}")
    if args.csv:
        with args.csv.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(Note.__dataclass_fields__))
            writer.writeheader()
            writer.writerows(rows)
        print(f"Đã ghi CSV : {args.csv}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
