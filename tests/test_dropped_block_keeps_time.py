"""A block dropped on a full queue must not shift the frames after it."""
import queue
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np

from superdarn_sounder.core.stream import RadiodIQSource

T0 = datetime(2026, 12, 16, tzinfo=timezone.utc)


def _frames(monkeypatch, blocks, queue_max, n_frames):
    """Deliver `blocks` at once, then read `n_frames` (value, label) pairs."""
    src = RadiodIQSource(radiod_status_dns="x", center_freq_hz=10e6,
                         sample_rate_hz=1000.0, frame_seconds=0.01)
    src._q = queue.Queue(maxsize=queue_max)
    src._anchor_utc = T0

    class Stream:
        def __init__(self, info, on_samples):
            self.on_samples = on_samples

        def start(self):
            for k in blocks:
                self.on_samples(np.full(10, k, dtype=np.complex64))

        def stop(self):
            pass

    monkeypatch.setattr("ka9q.stream.RadiodStream", Stream)
    monkeypatch.setattr("ka9q.control.RadiodControl", lambda *a, **k: SimpleNamespace(
        ensure_channel=lambda **kw: SimpleNamespace()))
    it, out = iter(src), []
    for _ in range(n_frames):
        frame, utc = next(it)
        out.append((int(frame[0].real), utc))
        if len(out) == 2 and queue_max < len(blocks):      # room again: block 3 follows
            src._on_samples(np.full(10, 3, dtype=np.complex64))
    return src, out


def test_frames_after_a_dropped_block_keep_their_own_time(monkeypatch):
    """Blocks 0, 1 fit, 2 is dropped, 3 arrives.  Frame 3 starts at 30 ms; it
    was labelled 20 ms, and so was every frame after it, until a restart."""
    src, got = _frames(monkeypatch, [0, 1, 2], queue_max=2, n_frames=3)
    assert got == [(0, T0), (1, T0 + timedelta(seconds=0.01)),
                   (3, T0 + timedelta(seconds=0.03))]
    assert src.dropped_samples == 10


def test_a_frame_never_joins_samples_across_a_drop(monkeypatch):
    src = RadiodIQSource(radiod_status_dns="x", center_freq_hz=10e6,
                         sample_rate_hz=1000.0, frame_seconds=0.01)
    half = lambda k: np.full(5, k, dtype=np.complex64)
    src._q = queue.Queue(maxsize=1)
    src._on_samples(half(0))
    src._on_samples(half(1))                # dropped
    first = src._q.get()
    src._on_samples(half(2))
    assert list(src._assemble(*first)) == []
    assert list(src._assemble(*src._q.get())) == []      # samples 10..14: half a frame
    src._on_samples(half(3))
    (frame, start), = src._assemble(*src._q.get())
    assert start == 10 and list(frame.real) == [2] * 5 + [3] * 5
