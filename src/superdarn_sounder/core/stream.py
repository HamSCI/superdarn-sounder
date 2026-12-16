"""IQ sources for superdarn-sounder.

``SyntheticIQSource`` synthesises a wideband stream containing a known
multi-pulse sequence — it drives the unit tests and the ``force_synthetic``
operating mode (so the pipeline runs end-to-end with no radiod).

``RadiodIQSource`` is the production path: a wide IQ channel from radiod via
ka9q-python, framed into fixed-length buffers, with each frame's start time
anchored to UTC from the first packet's RTP timestamp via the shared
``hamsci_dsp.timing.acquire_anchor_utc`` helper (radiod's GPSDO-disciplined RTP
counter + hf-timestd's §18 published offset) — never the host clock, except as
a clean fallback when RTP/channel_info are unavailable.  It mirrors the
codar-sounder / hf-tec ``ensure_channel(low_edge,high_edge)`` wideband pattern
and the codar/hf-tec/psk RTP-anchor convention.
"""
from __future__ import annotations

import logging
import queue
import threading
from datetime import datetime, timezone
from typing import Iterator, Optional

import numpy as np

from hamsci_dsp.timing import AnchorUTC

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------
# Synthetic generation (also used directly by tests)
# --------------------------------------------------------------------------

def synth_sequence_frame(
    n_samples: int,
    sample_rate_hz: float,
    *,
    ptab: list[int],
    tau_us: float,
    pulse_width_us: float = 300.0,
    freq_offset_hz: float = 0.0,
    snr_db: float = 20.0,
    start_sample: int = 0,
    rng: Optional[np.random.Generator] = None,
) -> np.ndarray:
    """Build one complex IQ frame containing a single multi-pulse sequence.

    Pulses are tones at ``freq_offset_hz`` of width ``pulse_width_us``, placed at
    ``ptab[i] * tau`` after ``start_sample``; complex Gaussian noise sets the SNR.
    """
    if rng is None:
        rng = np.random.default_rng(0)
    noise = (rng.standard_normal(n_samples) + 1j * rng.standard_normal(n_samples))
    noise = noise.astype(np.complex64) / np.sqrt(2.0)   # unit noise power
    amp = float(np.sqrt(10.0 ** (snr_db / 10.0)))       # pulse amplitude for target SNR

    w = max(1, int(round(pulse_width_us * 1e-6 * sample_rate_hz)))
    tau_n = tau_us * 1e-6 * sample_rate_hz
    t = np.arange(n_samples) / sample_rate_hz
    carrier = np.exp(2j * np.pi * freq_offset_hz * t).astype(np.complex64)

    sig = noise
    for p in ptab:
        s0 = start_sample + int(round(p * tau_n))
        s1 = min(n_samples, s0 + w)
        if s0 >= n_samples or s1 <= 0:
            continue
        s0 = max(0, s0)
        sig[s0:s1] = sig[s0:s1] + amp * carrier[s0:s1]
    return sig.astype(np.complex64)


class SyntheticIQSource:
    """Yields ``(frame, utc_start)`` tuples with an embedded pulse sequence."""

    def __init__(
        self,
        sample_rate_hz: float,
        frame_seconds: float,
        *,
        ptab: list[int],
        tau_us: float = 2400.0,
        pulse_width_us: float = 300.0,
        freq_offset_hz: float = 0.0,
        snr_db: float = 20.0,
        n_frames: Optional[int] = None,
        seed: int = 0,
    ):
        self.sample_rate_hz = float(sample_rate_hz)
        self.n_samples = max(1, int(round(frame_seconds * sample_rate_hz)))
        self.ptab = list(ptab)
        self.tau_us = float(tau_us)
        self.pulse_width_us = float(pulse_width_us)
        self.freq_offset_hz = float(freq_offset_hz)
        self.snr_db = float(snr_db)
        self.n_frames = n_frames
        self._rng = np.random.default_rng(seed)
        self._stop = False

    def __iter__(self) -> Iterator[tuple[np.ndarray, datetime]]:
        count = 0
        while not self._stop and (self.n_frames is None or count < self.n_frames):
            # randomise the sequence start within the first third of the frame
            start = int(self._rng.integers(0, max(1, self.n_samples // 3)))
            frame = synth_sequence_frame(
                self.n_samples, self.sample_rate_hz,
                ptab=self.ptab, tau_us=self.tau_us,
                pulse_width_us=self.pulse_width_us,
                freq_offset_hz=self.freq_offset_hz,
                snr_db=self.snr_db, start_sample=start, rng=self._rng,
            )
            yield frame, datetime.now(timezone.utc)
            count += 1

    @property
    def anchor(self) -> Optional[AnchorUTC]:
        """A synthetic stream labels frames from the host clock; it pins no
        anchor, so it never reports an applied authority."""
        return None

    def stop(self) -> None:
        self._stop = True


# --------------------------------------------------------------------------
# Production radiod source (ka9q-python)
# --------------------------------------------------------------------------

class RadiodIQSource:
    """Wide IQ channel from radiod, framed and UTC-anchored.

    Mirrors codar-sounder/hf-tec: ``ensure_channel`` with explicit
    ``low_edge``/``high_edge`` so the iq preset's ±5 kHz audio filter doesn't
    clip the band, F32LE encoding for numeric stability, and per-frame UTC
    anchored off the first packet's RTP timestamp + the hf-timestd authority
    offset (``hamsci_dsp.timing.acquire_anchor_utc``).
    """

    def __init__(
        self,
        *,
        radiod_status_dns: str,
        center_freq_hz: float,
        sample_rate_hz: float,
        frame_seconds: float,
        filter_guard_hz: float = 1500.0,
        lifetime_frames: Optional[int] = None,
        authority_reader=None,
    ):
        self.radiod_status_dns = radiod_status_dns
        self.center_freq_hz = float(center_freq_hz)
        self.sample_rate_hz = float(sample_rate_hz)
        self.n_samples = max(1, int(round(frame_seconds * sample_rate_hz)))
        self.filter_guard_hz = float(filter_guard_hz)
        # Finite lifetime → the channel self-destructs after we stop polling,
        # so a one-shot scan (or a crash) doesn't leave a stray channel on the
        # live radiod.  None = persistent (long-running daemon refreshes it).
        self.lifetime_frames = lifetime_frames
        self._authority = authority_reader
        # (block, number of its first sample).  A block dropped on a full queue
        # still advances the count, so later frames keep their own times.
        self._q: "queue.Queue" = queue.Queue(maxsize=64)
        self._pos = 0
        self.dropped_samples = 0
        self._buf = np.empty(0, dtype=np.complex64)
        self._buf_start = 0
        self._control = None
        self._stream = None
        self._stop = False
        self._anchor_utc: Optional[datetime] = None
        # The AnchorUTC itself.  Its offset_ns and snapshot say whether the
        # frame labels ride hf-timestd's authority, and that answer feeds the
        # daemon's §3 timing_authority_applied report (core/applied_state.py).
        self._anchor: Optional[AnchorUTC] = None
        # RTP timestamp of the first packet (set once in _on_samples) and the
        # channel_info from ensure_channel — both feed acquire_anchor_utc so the
        # anchor is GPS/RTP-referenced rather than host-clock.
        self._anchor_first_rtp: Optional[int] = None
        self._channel_info = None

    def _on_samples(self, samples, quality=None) -> None:
        # ka9q RadiodStream calls back with (samples, quality).  Capture the
        # first packet's RTP timestamp once for the UTC anchor; StreamQuality
        # exposes .first_rtp_timestamp (a plain object/None is tolerated so the
        # synthetic/test path and a bare callback still work).
        if self._anchor_first_rtp is None:
            first_rtp = getattr(quality, "first_rtp_timestamp", None)
            if first_rtp:
                self._anchor_first_rtp = int(first_rtp)
        arr = np.asarray(samples, dtype=np.complex64)
        arr = np.nan_to_num(arr, copy=False)
        start, self._pos = self._pos, self._pos + arr.size
        try:
            self._q.put_nowait((arr, start))
        except queue.Full:
            self.dropped_samples += arr.size
            logger.warning("sample queue full — dropped %d samples (%d since "
                           "start); later frames keep their times",
                           arr.size, self.dropped_samples)

    def _assemble(self, block: np.ndarray, start: int) -> Iterator[tuple[np.ndarray, int]]:
        """Whole frames and the number of each one's first sample.  A frame
        never joins samples from both sides of a dropped block."""
        if start != self._buf_start + self._buf.size:
            self._buf, self._buf_start = np.empty(0, dtype=np.complex64), start
        self._buf = np.concatenate([self._buf, block])
        while self._buf.size >= self.n_samples:
            frame, first = self._buf[: self.n_samples], self._buf_start
            self._buf = self._buf[self.n_samples:]
            self._buf_start += self.n_samples
            yield frame, first

    def __iter__(self) -> Iterator[tuple[np.ndarray, datetime]]:
        from ka9q.control import RadiodControl
        from ka9q.stream import RadiodStream

        nyq = self.sample_rate_hz / 2.0
        low = -(nyq - self.filter_guard_hz)
        high = +(nyq - self.filter_guard_hz)
        self._control = RadiodControl(self.radiod_status_dns,
                                      client_id="superdarn-sounder")
        info = self._control.ensure_channel(
            frequency_hz=self.center_freq_hz,
            preset="iq",
            sample_rate=int(self.sample_rate_hz),
            encoding=4,                 # F32LE
            agc_enable=0,               # policy 2026-10-23: no per-channel AGC,
            gain=0.0,                   # fixed 0 dB (the iq preset defaults agc=yes)
            low_edge=float(low),
            high_edge=float(high),
            lifetime=self.lifetime_frames,
        )
        self._channel_info = info
        self._stream = RadiodStream(info, on_samples=self._on_samples)
        self._stream.start()

        while not self._stop:
            try:
                block, start = self._q.get(timeout=2.0)
            except queue.Empty:
                continue
            for frame, first in self._assemble(block, start):
                yield frame, self._frame_utc(first)

    def _frame_utc(self, first_sample: int) -> datetime:
        """Anchor sample 0's UTC off the RTP counter, then project by sample
        count.

        The anchor is the first packet's RTP timestamp mapped to UTC via
        ``acquire_anchor_utc`` (radiod's GPSDO-disciplined RTP counter +
        hf-timestd's §18 authority offset) — the RTP-reference invariant,
        matching codar/hf-tec/psk.  It falls back to the host wall clock only
        when the RTP timestamp / channel_info are unavailable."""
        if self._anchor_utc is None:
            from ka9q import rtp_to_utc
            from hamsci_dsp.timing import acquire_anchor_utc, AuthorityReader

            if self._authority is None:
                self._authority = AuthorityReader()
            a = acquire_anchor_utc(
                first_rtp=self._anchor_first_rtp,
                channel_info=self._channel_info,
                rtp_to_utc=rtp_to_utc,
                authority_reader=self._authority,
                # The anchor names the first delivered sample, and the
                # projection below counts from it — no back-offset.
                samples_behind=0,
                sample_rate=int(self.sample_rate_hz),
            )
            self._anchor_utc = a.datetime
            self._anchor = a
            logger.info(
                "frame UTC anchor: source=%s offset=%.9fs rtp_referenced=%s",
                a.source, a.offset_seconds, a.rtp_referenced,
            )
        from datetime import timedelta
        return self._anchor_utc + timedelta(seconds=first_sample / self.sample_rate_hz)

    @property
    def anchor(self) -> Optional[AnchorUTC]:
        """The anchor the frame labels project from; None until the first
        frame.  Its ``timing_authority_applied()`` describes this source's
        labels honestly."""
        return self._anchor

    def stop(self) -> None:
        self._stop = True
        if self._stream is not None:
            try:
                self._stream.stop()
            except Exception:
                pass


def make_iq_source(
    *,
    radiod_status_dns: str,
    center_freq_hz: float,
    sample_rate_hz: float,
    frame_seconds: float,
    force_synthetic: bool = False,
    synthetic_ptab: Optional[list[int]] = None,
    synthetic_tau_us: float = 2400.0,
    lifetime_frames: Optional[int] = None,
    authority_reader=None,
):
    """Construct a radiod source, or a synthetic one for testing / dev."""
    if force_synthetic:
        return SyntheticIQSource(
            sample_rate_hz, frame_seconds,
            ptab=synthetic_ptab or [0, 14, 22, 24, 27, 31, 42, 43],
            tau_us=synthetic_tau_us,
        )
    return RadiodIQSource(
        radiod_status_dns=radiod_status_dns,
        center_freq_hz=center_freq_hz,
        sample_rate_hz=sample_rate_hz,
        frame_seconds=frame_seconds,
        lifetime_frames=lifetime_frames,
        authority_reader=authority_reader,
    )
