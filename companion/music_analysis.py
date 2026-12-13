"""Beat, bar, and phrase estimates for the PMV edit scheduler."""
from __future__ import annotations

import math
import statistics


class BeatGrid(list):
    def __init__(self, beats, bars=(), phrases=(), tempo=0.0, meter=4, confidence=0.0,
                 strengths=(), energy=(), sections=(), bands=(), transients=()):
        super().__init__(beats)
        self.bars = tuple(bars)
        self.phrases = tuple(phrases)
        self.tempo = tempo
        self.meter = meter
        self.confidence = confidence
        self.strengths = tuple(strengths)
        self.energy = tuple(energy)
        self.sections = tuple(sections)
        self.bands = tuple(bands)
        self.transients = tuple(transients)

    def energy_at(self, at):
        if not self.energy:
            return 0.5
        return min(self.energy, key=lambda row: abs(row[0] - at))[1]

    def strength_at(self, at):
        if not self.strengths:
            return 0.5
        return min(self.strengths, key=lambda row: abs(row[0] - at))[1]

    def edit_beats(self, minimum=1.0):
        """Dense high-energy beats, breathing room in quieter passages."""
        last = -minimum
        result = []
        for at in self[1:-1]:
            energy = self.energy_at(at)
            if energy >= 0.62 and at - last >= minimum:
                result.append(at)
                last = at
        return result


def analyze_music(song, start, end, run, cancel=None, meter="auto"):
    """Decode bounded mono windows and track onsets without copying the song."""
    import numpy as np

    duration = end - start
    if duration <= 0:
        raise ValueError("Song duration must be positive")
    sample_rate, hop, frame_length = 11025, 256, 1024
    beat_times, accents, energy, bands = [], [], [], []
    transients = []
    cursor = 0.0
    while cursor < duration:
        if cancel is not None and cancel.is_set():
            raise InterruptedError("Beat analysis cancelled")
        span = min(300.0, duration - cursor)
        raw, _ = run(["ffmpeg", "-v", "error", "-ss", str(start + cursor), "-t", str(span),
                      "-i", str(song), "-ac", "1", "-ar", str(sample_rate), "-f", "f32le", "-"], cancel=cancel)
        samples = np.frombuffer(raw, dtype="<f4")
        for first in range(0, len(samples), sample_rate // 2):
            block = samples[first:first + sample_rate // 2]
            if block.size:
                energy.append((cursor + first / sample_rate, float(np.sqrt(np.mean(block * block)))))
        if samples.size >= frame_length * 2:
            # Positive log-spectral flux across bass, midrange, and treble.
            # Chunked FFTs keep a five-minute window below ~50 MB of working data.
            envelope = []
            previous = None
            flux_bands = []
            window = np.hanning(frame_length).astype(np.float32)
            total = 1 + (len(samples) - frame_length) // hop
            for first in range(0, total, 512):
                indices = (np.arange(first, min(first + 512, total))[:, None] * hop
                           + np.arange(frame_length)[None, :])
                spectrum = np.log1p(np.abs(np.fft.rfft(samples[indices] * window, axis=1)))
                if previous is not None:
                    spectrum = np.vstack((previous, spectrum))
                flux = np.maximum(0, np.diff(spectrum, axis=0))
                flux_bands.append(np.stack([flux[:, a:b].mean(axis=1)
                                            for a, b in ((1, 24), (24, 180), (180, 513))], axis=1))
                for offset in range(0, len(flux), 8):
                    bands.append((cursor + (first + offset) * hop / sample_rate,
                                  *[float(flux[offset, a:b].mean()) for a, b in ((1, 24), (24, 180), (180, 513))]))
                envelope.extend((flux[:, 1:24].mean(axis=1) * 1.4 + flux[:, 24:180].mean(axis=1)
                                 + flux[:, 180:].mean(axis=1) * 0.5).tolist())
                previous = spectrum[-1:]
            onset = np.asarray(envelope, dtype=np.float32)
            # Keep off-grid attacks too. The timing of the FFT window start
            # leads the sound, so refine each peak with the local waveform.
            raw_bands = np.concatenate(flux_bands)
            floor = np.median(raw_bands, axis=0)
            spread = np.percentile(raw_bands, 98, axis=0) - floor
            norm = np.clip((raw_bands - floor) / np.maximum(spread, .015), 0, 1.5)
            peaks = np.maximum.reduce(norm, axis=1)
            for j in range(1, len(peaks) - 1):
                if peaks[j] < .42 or peaks[j] < peaks[j-1] or peaks[j] <= peaks[j+1]:
                    continue
                # Find the sharpest increase of RMS near the leading edge.
                pos = (j + 1) * hop
                block = samples[pos:pos + frame_length].reshape(16, -1)
                levels = np.sqrt(np.mean(block * block, axis=1))
                edge = int(np.argmax(np.diff(levels))) + 1
                offset = edge * (frame_length // 16) if levels[edge] - levels[edge-1] > levels.max() * .12 else frame_length // 2
                at = cursor + (pos + offset) / sample_rate
                event = (at, *map(float, norm[j]))
                if at >= duration:
                    continue
                if transients and at - transients[-1][0] < .092:
                    if max(event[1:]) > max(transients[-1][1:]):
                        transients[-1] = event
                else:
                    transients.append(event)
            onset = np.maximum(0, onset - np.median(onset))
            if onset.max(initial=0) > 0:
                onset = onset / onset.max()
                minimum_lag = max(1, round(0.3 * sample_rate / hop))
                maximum_lag = min(len(onset) // 3, round(1.2 * sample_rate / hop))
                lag_scores = [(float(np.dot(onset[:-lag], onset[lag:])), lag)
                              for lag in range(minimum_lag, maximum_lag + 1)]
                if lag_scores:
                    strongest = max(score for score, _ in lag_scores)
                    # Prefer the shorter pulse when a half-time interpretation
                    # scores almost as well as a longer autocorrelation peak.
                    period = min(lag for score, lag in lag_scores if score >= strongest * 0.82)
                    phases = [sum(float(onset[index]) for index in range(phase, len(onset), period))
                              for phase in range(period)]
                    phase = max(range(period), key=lambda index: phases[index])
                    for frame in range(phase, len(onset), period):
                        radius = max(1, round(period * 0.18))
                        lo, hi = max(0, frame - radius), min(len(onset), frame + radius + 1)
                        actual = lo + int(np.argmax(onset[lo:hi]))
                        local = actual * hop / sample_rate
                        if 0 < local < span:
                            beat_times.append(cursor + local)
                            accents.append(float(onset[actual]))
        cursor += span
    paired = sorted((time, strength) for time, strength in zip(beat_times, accents) if 0 < time < duration)
    paired = [(t, s) for index, (t, s) in enumerate(paired)
              if index == 0 or t - paired[index - 1][0] > 0.12]
    beat_times = [t for t, _ in paired]
    accents = [s for _, s in paired]
    intervals = [b - a for a, b in zip(beat_times, beat_times[1:]) if 0.25 <= b - a <= 2.0]
    if len(intervals) < 4 or sum(accents) < 0.8:
        step = max(0.4, min(1.0, duration / 32))
        beat_times = [i * step for i in range(1, math.ceil(duration / step)) if i * step < duration]
        accents = [0.0] * len(beat_times)
        confidence = 0.0
    else:
        median = statistics.median(intervals)
        spread = statistics.median(abs(value - median) for value in intervals)
        confidence = max(0.0, min(1.0, 1 - spread / max(median, 0.001) * 2))
    median_interval = statistics.median(intervals) if intervals else (beat_times[1] - beat_times[0] if len(beat_times) > 1 else 0.5)
    tempo = 60 / max(median_interval, 0.001)
    if str(meter) in ("3", "4", "6"):
        chosen_meter = int(meter)
    else:
        # Prefer the common four-beat meter unless accents strongly support another.
        scores = {}
        for candidate in (3, 4, 6):
            phases = [sum(accents[i] for i in range(phase, len(accents), candidate)) for phase in range(candidate)]
            scores[candidate] = (max(phases) / max(1, sum(accents))) if accents else 0
        chosen_meter = max((3, 4, 6), key=lambda value: scores[value] - (0 if value == 4 else 0.08))
    phases = [sum(accents[i] for i in range(phase, len(accents), chosen_meter)) for phase in range(chosen_meter)]
    phase = max(range(chosen_meter), key=lambda value: phases[value]) if phases else 0
    bars = [beat_times[i] for i in range(phase, len(beat_times), chosen_meter)]
    phrases = [bars[i] for i in range(4, len(bars), 4)]
    peak = max((value for _, value in energy), default=0)
    energy = [(t, min(1.0, value / max(peak, 1e-8))) for t, value in energy]
    # Energy changes are candidate section boundaries, not asserted verse/chorus labels.
    sections = []
    for i in range(4, len(energy) - 4):
        before = sum(v for _, v in energy[i-4:i]) / 4
        after = sum(v for _, v in energy[i:i+4]) / 4
        if abs(after - before) > .22:
            at = min(bars, key=lambda t: abs(t - energy[i][0])) if bars else energy[i][0]
            if not sections or at - sections[-1] >= 4:
                sections.append(at)
    return BeatGrid([0.0, *beat_times, duration], bars, phrases, tempo, chosen_meter, confidence,
                    zip(beat_times, accents), energy, sections, bands, transients)
