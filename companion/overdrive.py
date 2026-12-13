"""Song-driven edit decisions and frame treatments for the Overdrive style."""
from bisect import bisect_left, bisect_right
from functools import lru_cache
import math
import random
import statistics

import cv2
import numpy as np

from creative_pixels import ease

LOOKS = ("phraseGrades", "bassWarp", "prismEdges", "signalBreak", "echoPanels",
         "inkPrint", "neonContours", "punchSequence", "sliceMirror")
WIPES = ("whipPan", "spinCut", "lumaReveal", "splitShutter", "tunnelCut")
PALETTES = ("petrol", "cherry", "ultraviolet", "amber", "silver", "lagoon")


def active(options, key):
    return options.get("style") == "overdrive" and options.get(key, True) is not False


def nearest(times, t, tolerance):
    index = bisect_left(times, t)
    candidates = times[max(0, index - 1):index + 1]
    match = min(candidates, key=lambda x: abs(x - t), default=None)
    return match if match is not None and abs(match - t) <= tolerance else None


def align_beats(beats):
    """Snap an estimated pulse to its audible attack once, before planning."""
    from music_analysis import BeatGrid
    events = getattr(beats, "transients", ())
    if not events or len(beats) < 3:
        return beats
    times = [row[0] for row in events]
    mapping = {}
    # FFT hops are quantized. A fixed lag of 21 hops instead of 21.53
    # walks almost half a beat off the drums within a short phrase.
    # Estimate the true period from recurring attacks, including quieter bars.
    step = 60 / (beats.tempo or 120)
    # Very regular songs can have a stronger autocorrelation peak at
    # half tempo. Only double it when the intermediate attacks are both
    # consistent and strong. A quiet hat pattern alone should not qualify.
    if step > .82 and len(times) >= 12:
        strong = [t for t, low, mid, high in events if max(low, mid, high * .75) > .64]
        half = step * .5
        if (len(strong) > beats[-1] / half * .75
                and sum(nearest(strong, t + half, .035) is not None for t in strong) > .8 * len(strong)):
            step = half
    intervals = []
    for t in times:
        match = nearest(times, t + step, step * .115)
        if match is not None:
            intervals.append(match - t)
    lock = len(intervals) >= 6 and beats.confidence > .35
    if lock:
        step = statistics.median(intervals)
        bpm = round(60 / step)
        if bpm and abs(60 / step - bpm) < .36:
            step = 60 / bpm
    # On a steady clock, recover missing beats and keep bar counts intact.
    # Require attacks on most predicted beats. A live tempo or breakdown
    # with insufficient evidence falls back to local snapping below.
    clock = []
    if lock:
        # Vote for phase by attack strength. High hats between kicks should
        # add accents without pulling the underlying tempo off the drums.
        bins = max(12, round(step / .012))
        votes = np.zeros(bins)
        for t, low, mid, high in events:
            votes[round(t / step * bins) % bins] += max(low, mid * .87, high * .75)
        smooth = votes + .65 * (np.roll(votes, -1) + np.roll(votes, 1))
        offset = int(smooth.argmax()) * step / bins
        if offset < .025 or step - offset < .025:
            offset = 0.
        predicted = [round(offset + i * step, 6) for i in range(math.ceil(beats[-1] / step))
                     if .025 < offset + i * step < beats[-1] - .025]
        if predicted and sum(nearest(times, t, .039) is not None for t in predicted) >= .72 * len(predicted):
            clock = predicted
    if clock:
        aligned = [0., *clock, beats[-1]]
        # Re-count the meter on the recovered clock. Keep the original bar phase.
        base = beats.bars[0] if beats.bars else clock[0]
        first = min(range(len(clock)), key=lambda i: abs(clock[i] - base)) % beats.meter
        bars = clock[first::beats.meter]
        phrases = bars[4::4]
        strengths = {row[0]: min(1., max(row[1:])) for row in events}
        attacks = [(nearest(aligned, t, .012) or t, l, m, h) for t, l, m, h in events]
        return BeatGrid(aligned, bars, phrases, 60 / step, beats.meter, beats.confidence,
                        [(t, strengths.get(nearest(times, t, .05), 0.)) for t in clock],
                        beats.energy, sorted({nearest(clock, t, step) or t for t in beats.sections}),
                        beats.bands, attacks)
    for i, beat in enumerate(beats[1:-1], 1):
        radius = min(.105, (beats[i+1] - beat) * .46, (beat - beats[i-1]) * .46)
        mapping[beat] = nearest(times, beat, radius) or beat

    def snap(t):
        return mapping.get(t, t)

    tempo = beats.tempo
    aligned = list(map(snap, beats))
    # A kick measured 2 ms before a new shot belongs on its first frame.
    attacks = [(nearest(aligned, t, .012) or t, low, mid, high) for t, low, mid, high in events]
    return BeatGrid(aligned, map(snap, beats.bars), map(snap, beats.phrases),
                    tempo, beats.meter, beats.confidence,
                    [(snap(t), s) for t, s in beats.strengths], beats.energy,
                    map(snap, beats.sections), beats.bands, attacks)


class Score:
    """One ranked hit list shared by all panes. Times refer to the trimmed song."""
    def __init__(self, beats):
        self.step = min(1, max(.28, 60 / (getattr(beats, "tempo", 0) or 120)))
        self.phrases = sorted(set(getattr(beats, "phrases", ())) | set(getattr(beats, "sections", ())))
        self.bars = sorted(getattr(beats, "bars", ()))
        self.end = beats[-1] if beats else 0
        energy = getattr(beats, "energy", ())
        self.levels = [t for t, _ in energy]
        self.values = [v for _, v in energy]
        self.high = max(.48, statistics.median(self.values) if self.values else .6)
        events = list(getattr(beats, "transients", ()))
        times = [e[0] for e in events]
        for t in beats[1:-1]:
            if nearest(times, t, .11) is None:
                strength = beats.strength_at(t) if hasattr(beats, "strength_at") else .65
                if strength > .14 or (not times and self.level(t) > .1):
                    events.append((t, max(.45, strength), 0., 0.))
        self.hits = []
        for t, low, mid, high in sorted(events):
            if self.level(t) < .035:
                continue
            band = max(range(3), key=(low, mid, high).__getitem__)
            main = nearest(beats, t, .09) is not None
            kind = self.section(t)
            weight = min(1., .39 * max(low, mid, high) + .26 * self.level(t)
                         + .16 * main + .21 * (kind == "drop") + .1 * (kind == "build"))
            self.hits.append((t, weight, band, main, kind))
        self.times = [row[0] for row in self.hits]

    def level(self, t):
        if not self.values:
            return .65
        return self.values[max(0, bisect_right(self.levels, t) - 1)]

    def section(self, at):
        now = self.level(at)
        past = self.level(at - 2 * self.step)
        future = self.level(at + 2 * self.step)
        down = nearest(self.phrases, at, self.step * .55) is not None
        if now >= self.high * .9 and (now - past > .19 or down):
            return "drop"
        if future - now > .16 or (now > .4 and nearest(self.phrases, at + self.step, self.step * .7) is not None):
            return "build"
        if now < self.high * .72:
            return "break"
        return "drive"

    def between(self, start, end):
        return self.hits[bisect_left(self.times, start):bisect_left(self.times, end)]

    def cuts(self, beats, minimum):
        # Leave space before the drop, then land on it. Respect clip bounds.
        last = 0.
        result = []
        for at in beats[1:-1]:
            kind = self.section(at)
            gap = max(minimum, self.step * {"break": 5, "build": 2, "drive": 2, "drop": 1}[kind])
            if self.level(at) >= self.high and kind == "drive":
                gap = minimum
            if at < last + gap or at > self.end - minimum:
                continue
            if any(0 < boundary - at < minimum for boundary in self.phrases):
                continue
            if self.level(at) > .04:
                result.append(at)
                last = at
        return result


def musical_cuts(beats, options, minimum):
    if options.get("style") == "overdrive":
        return Score(beats).cuts(beats, minimum)
    return beats.edit_beats(minimum)


def choose(pool, preferred, recent, rng):
    # Recent choices rotate out, even under repeated kicks with identical levels.
    if not pool:
        return None
    choices = [key for key in pool if key not in recent[-min(3, len(pool) - 1):]] if len(pool) > 1 else pool
    key = rng.choices(choices, [4 if key in preferred else 1 for key in choices])[0]
    recent.append(key)
    return key


def assign(clips, plans, beats, options):
    """Layer short accents on the song clock, independently of shot length."""
    score = Score(beats)
    rng = random.Random(int(options.get("randomSeed") or 0))
    pool = [key for key in LOOKS[1:] if active(options, key)]
    seed = rng.randrange(len(PALETTES))
    starts = sorted(range(len(clips)), key=lambda i: clips[i].record_start)
    for i in starts:
        clip, plan = clips[i], plans[i]
        plan["events"] = []
        plan["section"] = score.section(clip.record_start)
        if active(options, "phraseGrades") and not clip.underlay:
            phrase = bisect_right(score.phrases, clip.record_start) if score.phrases else int(clip.record_start / (8 * score.step))
            plan["grade"] = PALETTES[(seed + phrase * 5) % len(PALETTES)]
    if not pool:
        return
    last, recent = -1., []
    idx, live = 0, []
    for serial, (at, weight, band, main, kind) in enumerate(score.hits):
        while idx < len(starts) and clips[starts[idx]].record_start <= at:
            live.append(starts[idx])
            idx += 1
        live = [i for i in live if clips[i].record_start + clips[i].duration > at]
        candidates = [i for i in live if not clips[i].underlay and not clips[i].mirrored
                      and at >= clips[i].record_start + clips[i].expansion_duration
                      and clips[i].record_start + clips[i].duration - at >= .075]
        gap = {"drop": .14, "drive": .20, "build": .155, "break": .72}[kind]
        if not candidates or at - last < gap or (not main and weight < .46):
            continue
        if kind == "break" and not main:
            continue
        i = candidates[(serial + seed) % len(candidates)]
        preferred = (("bassWarp", "punchSequence", "echoPanels"), ("inkPrint", "sliceMirror", "neonContours"),
                     ("signalBreak", "prismEdges", "neonContours"))[band]
        key = choose(pool, preferred, recent, rng)
        length = min(score.step * (.94 if key == "punchSequence" else .62), .42)
        if key in ("signalBreak", "prismEdges"):
            length *= .64
        length = min(length, clips[i].record_start + clips[i].duration - at)
        amount = min(1., .34 + weight * .7) * (.65 if kind == "break" else 1)
        plans[i]["events"].append(dict(effect=key, at=at - clips[i].record_start,
            length=length, amount=amount, band=("bass", "mid", "treble")[band],
            direction=rng.choice((-1, 1)), section=kind))
        last = at


@lru_cache(maxsize=64)
def color_curve(name, strength):
    """BGR shadow, midpoint and highlight offsets. Keep black and white neutral."""
    shadow, middle, light = {
        "petrol": ((20, 12, -9), (0, 2, 3), (-15, 2, 13)),
        "cherry": ((6, -11, 22), (-7, -5, 13), (-13, 3, 9)),
        "ultraviolet": ((28, -8, 14), (9, -7, 5), (3, 13, -7)),
        "amber": ((-7, 0, 12), (-16, 4, 15), (-19, 4, 13)),
        "silver": ((11, 3, -6), (3, 1, -1), (5, 4, 0)),
        "lagoon": ((11, 18, -7), (4, 7, -6), (5, 6, -9))
    }[name]
    amount = min(1.2, strength)
    anchors = np.array([0, 52, 127, 203, 255])
    levels = np.array([[0]*3, shadow, middle, light, [0]*3], np.float32)
    contrast = np.array([0, -8, 0, 7, 0])[:, None]
    points = anchors[:, None] + amount * (levels + contrast)
    return np.uint8(np.clip(np.stack([np.interp(np.arange(256), anchors, y)
                                      for y in points.T], axis=1), 0, 255)).reshape(256, 1, 3)


@lru_cache(maxsize=4)
def poster_palette(direction):
    stops = ([[23, 9, 22], [92, 24, 75], [115, 38, 225], [46, 185, 255], [202, 245, 255]]
             if direction > 0 else
             [[21, 12, 5], [89, 50, 28], [193, 158, 5], [166, 251, 147], [249, 255, 245]])
    return np.array(stops, np.uint8)[np.clip(np.arange(256) // 51, 0, 4)]


def apply_grade(frame, grade, strength):
    if grade == "silver":
        neutral = cv2.cvtColor(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), cv2.COLOR_GRAY2BGR)
        mix = min(.9, .70 * strength)
        frame = cv2.addWeighted(frame, 1 - mix, neutral, mix, 0)
    return cv2.LUT(frame, color_curve(grade, strength))


def accent_frame(frame, event, phase, strength, center=.5, previous=None):
    key, side = event["effect"], event["direction"]
    h, w = frame.shape[:2]
    drive = strength * event["amount"]
    power = drive * (1 - ease(phase))
    alpha = min(1., power)
    cx = min(.85, max(.15, center)) * w
    if key == "punchSequence":
        # A three-step jump cut inside the shot followed by a snap back.
        step = min(2, int(phase * 3))
        kick = (.16, .32, .49)[step] * drive * (1 - ease((phase - .74) / .26))
        m = cv2.getRotationMatrix2D((cx, h * .5), side * (1, -1, 1)[step] * kick * 5, 1 + kick)
        return cv2.warpAffine(frame, m, (w, h), borderMode=cv2.BORDER_REFLECT_101)
    if alpha < .01:
        return frame
    if key == "bassWarp":
        # Expand a pressure wave outward, anchored at the tracked horizontal center.
        sh, sw = min(h, 128), min(w, 192)
        y, x = np.indices((sh, sw), dtype=np.float32)
        dx, dy = x / (sw - 1) - cx / w, y / (sh - 1) - .5
        r = np.sqrt(dx * dx + dy * dy)
        wave = np.exp(-((r - (.13 + phase * .63)) / .112) ** 2)
        factor = 1 - (.075 + .19 * wave) * power
        # Use displacement, not a resized absolute map, to keep edges aligned.
        mx = cv2.resize(dx * (factor - 1), (w, h)) * w + np.arange(w, dtype=np.float32)
        my = cv2.resize(dy * (factor - 1), (w, h)) * h + np.arange(h, dtype=np.float32)[:, None]
        return cv2.remap(frame, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT_101)
    if key == "prismEdges":
        # Divergent glass-like channel refraction with a sharp center.
        out = frame.copy()
        for channel, scale, angle in ((2, .07, .95), (0, -.055, -.85)):
            m = cv2.getRotationMatrix2D((cx, h * .5), side * angle * power, 1 + scale * power)
            out[..., channel] = cv2.warpAffine(frame[..., channel], m, (w, h),
                                                borderMode=cv2.BORDER_REFLECT_101)
        return out
    if key == "signalBreak":
        out = frame.copy()
        for j in range(9):
            start = int(((j * .38197 + phase * side * .14) % 1) * h)
            end = min(h, start + max(1, round(h * (.025 + (j % 3) * .018))))
            shift = round(w * power * (.03 + .028 * (j % 4))) * side * (-1 if j % 2 else 1)
            src = previous if j % 3 == 0 and previous is not None else frame
            out[start:end] = np.roll(src[start:end], shift, axis=1)
        return cv2.addWeighted(frame, 1 - alpha, out, alpha, 0)
    if key == "sliceMirror":
        # Fold only the outer wings, keeping the middle of the shot readable.
        edge = round(w * min(.32, .29 * power))
        if edge < 2:
            return frame
        out = frame.copy()
        out[:, :edge] = frame[:, edge:2*edge][:, ::-1]
        out[:, -edge:] = frame[:, -2*edge:-edge][:, ::-1]
        return out
    if key == "echoPanels":
        ref = previous if previous is not None else frame
        out = frame.copy()
        edge = max(2, round(w * min(.3, power * .29)))
        # Offset the outer panels in opposite directions using a delayed frame.
        for sign in (-1, 1):
            x = 0 if sign < 0 else w - edge
            left = min(w - edge, max(0, round(cx - edge / 2 + w * .09 * sign)))
            strip = ref[:, left:left+edge]
            out[:, x:x+edge] = np.roll(strip, round(h * .07 * side * sign * power), axis=0)
            line = edge if sign < 0 else x
            cv2.line(out, (line, 0), (line, h), (217, 204, 184), max(1, w // 700))
        return cv2.addWeighted(frame, 1 - alpha, out, alpha, 0)
    if key in ("inkPrint", "neonContours"):
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        edges = cv2.Canny(gray, 55, 125)
        if key == "inkPrint":
            ink = poster_palette(side)[gray]
            ink[edges > 0] = (18, 10, 13)
            mix = .79 * alpha
        else:
            # Neon rim with a secondary, displaced contour.
            ink = cv2.convertScaleAbs(frame, alpha=.68)
            edges = cv2.dilate(edges, np.ones((3, 3), np.uint8))
            ink[np.roll(edges, round(w * side * .019 * power), axis=1) > 0] = (184, 42, 236)
            ink[edges > 0] = (250, 239, 53)
            mix = .88 * alpha
        return cv2.addWeighted(frame, 1 - mix, ink, mix, 0)
    raise ValueError("Unknown Overdrive effect " + key)


def finish_frame(frame, plan, at, center, previous):
    if plan.get("grade"):
        frame = apply_grade(frame, plan["grade"], plan["strength"])
    for event in plan.get("events", ()):
        phase = (at - event["at"]) / event["length"]
        if 0 <= phase < 1:
            frame = accent_frame(frame, event, phase, plan["strength"], center, previous)
    return frame


def transition_choice(score, cut, families, recent, rng):
    hits = score.between(cut - .11, cut + .11)
    event = max(hits, key=lambda hit: hit[1], default=None)
    section = score.section(cut)
    if section == "break" and not nearest(score.bars, cut, .1):
        return None
    if section == "drop":
        preferred = ("tunnelCut", "spinCut", "zoomTransitions")
    elif not event or section == "break":
        preferred = ("lumaReveal", "smoothMorph", "slideTransitions")
    else:
        preferred = (("whipPan", "zoomTransitions", "tunnelCut"),
                     ("splitShutter", "spinCut", "slideTransitions"),
                     ("lumaReveal", "shakeTransitions", "whipPan"))[event[2]]
    return choose(families, preferred, recent, rng)


def wipe(a, b, t, plan):
    h, w = a.shape[:2]
    key, sign, strength = plan["family"], plan["direction"], plan["strength"]
    p = ease(t)
    peak = math.sin(math.pi * t) ** 2
    if key == "whipPan":
        # Horizontal two-shot pan with a shutter that opens at peak velocity.
        offset = int(round(w * p))
        if sign < 0:
            offset = w - offset
            a, b = b, a
        moved = np.concatenate((a[:, offset:], b[:, :offset]), axis=1)
        width = 2 * int(round(w * .038 * peak * strength)) + 1
        return cv2.blur(moved, (width, 1)) if width > 1 else moved
    if key == "splitShutter":
        result = np.empty_like(a)
        for i in range(5):
            left, right = round(w * i / 5), round(w * (i + 1) / 5)
            lag = abs(i - 2) * .10 * min(1., strength)
            n = round(h * ease((t - lag) / (1 - 2 * lag)))
            first, second = a[:, left:right], b[:, left:right]
            if (i % 2 == 0) == (sign > 0):
                moving = np.concatenate((first[n:], second[:n]), axis=0)
            else:
                moving = np.concatenate((second[h-n:], first[:h-n]), axis=0)
            result[:, left:right] = moving
        return result
    if key == "lumaReveal":
        # Sweep light-to-dark with a soft leading edge shaped by the outgoing shot.
        gray = cv2.cvtColor(a, cv2.COLOR_BGR2GRAY)
        luminance = cv2.blur(gray, (9, 9)).astype(np.float32) / 255
        ramp = np.linspace(0, 1, w, dtype=np.float32)[::sign]
        amount = min(.82, .63 * strength)
        field = (1 - luminance) * amount + ramp * (1 - amount)
        mask = np.clip((p * 1.22 - field) / .22, 0, 1)
        mask = (mask * mask * (3 - 2 * mask))[..., None]
        return np.uint8(a * (1 - mask) + b * mask)
    if key == "spinCut":
        spin = (1 if t < .5 else -1) * sign
        frame = a if t < .5 else b
        angle = spin * peak * (19 + strength * 24)
        scale = 1 + peak * (1.1 + strength * .4)
        acc = np.zeros_like(a, np.float32)
        for dt in (-1, 0, 1):
            m = cv2.getRotationMatrix2D((w * .5, h * .5), angle + dt * 3 * peak, scale)
            acc += cv2.warpAffine(frame, m, (w, h), borderMode=cv2.BORDER_REFLECT_101)
        return np.uint8(acc / 3)
    if key == "tunnelCut":
        # A stack of nested frames flies past the camera. The incoming shot
        # fills the canvas as the last border travels off screen.
        result = a.copy()
        for j in range(3):
            size = ease(min(1., p * 1.48 - j * .16))
            if size <= 0:
                continue
            x = round((1 - size) * w * .5)
            y = round((1 - size) * h * .5)
            if 2 * x >= w or 2 * y >= h:
                continue
            inset = cv2.resize(b if j != 1 else a, (w - 2*x, h - 2*y))
            if min(x, y) > 0:
                cv2.rectangle(inset, (0, 0), (inset.shape[1]-1, inset.shape[0]-1),
                              (225, 213, 197), max(1, round(w * strength / 600)))
            result[y:h-y, x:w-x] = inset
        return result
    raise ValueError("Unknown Overdrive transition " + key)
