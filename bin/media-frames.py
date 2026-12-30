#!/usr/bin/env python3
"""Frame extraction for inbound animation/video/video_note/sticker-webm.

ffmpeg is invoked with an argv list (no shell), a hard timeout, at most
3 frames scaled to <=1280px wide, written as 0600 JPEGs under
media/frames/. Input must live under the bridge media root; nothing is
executed from the media itself. Returns JSON {ok, frames:[paths]}.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys

DEFAULT_MEDIA_DIR = os.path.expanduser("~/workspace/telegram-bridge/media")
VIDEO_EXTS = {".mp4", ".mov", ".webm", ".mkv", ".gif"}
MAX_FRAMES = 3
MAX_WIDTH = 1280
FFMPEG_TIMEOUT = 30
MAX_PIXELS = 50_000_000
MAX_DIMENSION = 16384


def _under_root(path, root):
    real = os.path.realpath(path)
    root_real = os.path.realpath(root)
    return real.startswith(root_real + os.sep)


def probe_duration(path, runner=subprocess.run):
    try:
        proc = runner(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file",
             "-show_entries", "format=duration",
             "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=15)
        dur = float((proc.stdout or "").strip())
        return dur if dur > 0 else None
    except (ValueError, subprocess.TimeoutExpired, OSError):
        return None


def frame_timestamps(duration, count):
    if not duration or duration <= 0.2:
        return [0.0]
    fracs = {1: [0.5], 2: [0.25, 0.75], 3: [0.1, 0.5, 0.9]}[count]
    return [round(duration * f, 3) for f in fracs]


def extract_frames(path, media_dir=DEFAULT_MEDIA_DIR, count=3,
                   out_dir=None, runner=subprocess.run):
    count = min(max(int(count), 1), MAX_FRAMES)
    if os.path.islink(path) or not os.path.isfile(path):
        raise ValueError("not a regular file")
    real = os.path.realpath(path)
    if not _under_root(real, media_dir):
        raise ValueError("path outside media root")
    ext = os.path.splitext(real)[1].lower()
    if ext not in VIDEO_EXTS:
        raise ValueError(f"not a video/animation file: {ext or '(none)'}")
    if out_dir is None:
        digest = hashlib.sha256(real.encode()).hexdigest()[:12]
        stem = re.sub(r"[^A-Za-z0-9._-]+", "_",
                      os.path.splitext(os.path.basename(real))[0])[:60]
        out_dir = os.path.join(media_dir, "frames", f"{stem}-{digest}")
    os.makedirs(out_dir, exist_ok=True)
    try:
        os.chmod(out_dir, 0o700)
    except OSError:
        pass
    # Reject absurd dimensions before decoding (decompression bombs).
    try:
        proc = runner(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file",
             "-select_streams", "v:0", "-show_entries",
             "stream=width,height", "-of", "csv=p=0", real],
            capture_output=True, text=True, timeout=15)
        dims = (proc.stdout or "").strip().split(",")
        if len(dims) == 2:
            w, h = int(dims[0]), int(dims[1])
            if w <= 0 or h <= 0 or w > MAX_DIMENSION or h > MAX_DIMENSION \
                    or w * h > MAX_PIXELS:
                raise ValueError(f"video dimensions too large: {w}x{h}")
    except ValueError:
        raise
    except (OSError, subprocess.SubprocessError):
        pass
    duration = probe_duration(real, runner=runner)
    frames = []
    for idx, ts in enumerate(frame_timestamps(duration, count)):
        out_path = os.path.join(out_dir, f"frame{idx + 1}.jpg")
        if os.path.islink(out_path):
            raise ValueError("frame output target is a symlink")
        argv = ["ffmpeg", "-nostdin", "-v", "error", "-y",
                "-protocol_whitelist", "file",
                "-ss", str(ts), "-i", real, "-frames:v", "1",
                "-sn", "-dn",
                "-vf", f"scale='min({MAX_WIDTH},iw)':-2",
                "-q:v", "3", out_path]
        try:
            proc = runner(argv, capture_output=True, timeout=FFMPEG_TIMEOUT)
        except subprocess.TimeoutExpired:
            try:
                os.unlink(out_path)
            except OSError:
                pass
            raise ValueError("ffmpeg timed out")
        if proc.returncode != 0 or not os.path.isfile(out_path):
            try:
                if os.path.isfile(out_path) and not os.path.islink(out_path):
                    os.unlink(out_path)
            except OSError:
                pass
            if frames:
                break
            err = (proc.stderr or b"").decode("utf-8", "replace")[:200]
            raise ValueError(f"ffmpeg failed: {err}")
        with open(out_path, "rb") as fh:
            if fh.read(3) != b"\xff\xd8\xff":
                os.remove(out_path)
                raise ValueError("ffmpeg output is not a JPEG")
        os.chmod(out_path, 0o600)
        frames.append(out_path)
    if not frames:
        raise ValueError("no frames extracted")
    return {"ok": True, "frames": frames, "duration": duration,
            "count": len(frames)}


def main(argv=None):
    ap = argparse.ArgumentParser(description="Extract <=3 frames from inbound video/gif")
    ap.add_argument("--path", required=True)
    ap.add_argument("--media-dir", default=DEFAULT_MEDIA_DIR)
    ap.add_argument("--count", type=int, default=3)
    ap.add_argument("--out-dir", default=None)
    args = ap.parse_args(argv)
    try:
        out = extract_frames(args.path, media_dir=args.media_dir,
                             count=args.count, out_dir=args.out_dir)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)[:300]},
                         ensure_ascii=False))
        return 2
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
