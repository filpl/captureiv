"""Original electronic score for the promo, synthesized from scratch with numpy (no samples, no loops
from elsewhere, so it is free of third-party licences).

    python make_music.py <out.wav> <total_seconds> <groove_start> <outro_start>

120 BPM, A minor (Am - F - C - G). Intro pad + riser until groove_start, four-on-the-floor groove with
side-chained sub bass, plucked arpeggio and hats, then a final impact at outro_start with a long tail.
"""
import sys
import wave

import numpy as np

SR = 48000
OUT, TOTAL, GROOVE, OUTRO = sys.argv[1], float(sys.argv[2]), float(sys.argv[3]), float(sys.argv[4])
BPM = 120.0
BEAT = 60.0 / BPM
N = int(TOTAL * SR)
rng = np.random.default_rng(11)
L = np.zeros(N); R = np.zeros(N)


def note(m):
    return 440.0 * 2 ** ((m - 69) / 12)


def place(buf, sig, t, gain=1.0):
    i = int(t * SR)
    if i >= N:
        return
    end = min(N, i + len(sig))
    buf[i:end] += sig[:end - i] * gain


def env(n, a, d, s=0.0, r=0.0):
    """attack/decay (seconds) to sustain level s for the rest, then release over r."""
    t = np.arange(n) / SR
    e = np.where(t < a, t / max(a, 1e-4), s + (1 - s) * np.exp(-(t - a) / max(d, 1e-4)))
    if r:
        e *= np.clip((n / SR - t) / r, 0, 1)
    return e


def lowpass(x, cutoff):
    """one-pole low-pass, cutoff may be an array (Hz)."""
    cutoff = np.broadcast_to(np.asarray(cutoff, dtype=float), x.shape)
    a = 1 - np.exp(-2 * np.pi * cutoff / SR)
    y = np.empty_like(x); acc = 0.0
    for i in range(len(x)):
        acc += a[i] * (x[i] - acc); y[i] = acc
    return y


def saw(freq, n, detune=0.0, phase=0.0):
    t = np.arange(n) / SR
    return 2 * ((t * freq * (1 + detune) + phase) % 1.0) - 1


def reverb(x, seconds=2.4, mix=0.3, seed=0):
    r = np.random.default_rng(seed)
    n = int(seconds * SR)
    ir = r.standard_normal(n) * np.exp(-np.arange(n) / SR * 6.9 / seconds)
    ir[: int(0.012 * SR)] = 0
    size = 1 << int(np.ceil(np.log2(len(x) + n)))
    wet = np.fft.irfft(np.fft.rfft(x, size) * np.fft.rfft(ir, size), size)[: len(x)]
    wet /= (np.abs(wet).max() + 1e-9)
    return x * (1 - mix) + wet * mix * (np.abs(x).max() + 1e-9)


# ---- harmony: Am F C G, one chord per bar (4 beats)
CHORDS = [(57, [57, 60, 64, 69]), (53, [53, 57, 60, 65]), (48, [55, 60, 64, 67]), (55, [55, 59, 62, 67])]
BAR = 4 * BEAT
end_groove = OUTRO

# ---- pads (whole piece, swell in, darker in the intro)
padL = np.zeros(N); padR = np.zeros(N)
t = 0.0; k = 0
while t < TOTAL:
    root, tones = CHORDS[k % 4]
    n = int(min(BAR + 0.6, TOTAL - t) * SR)
    if n <= 0:
        break
    for m in tones:
        for d, ph, side in ((-0.004, 0.1, 0), (0.0, 0.5, 2), (0.005, 0.8, 1)):
            s = saw(note(m), n, d, ph) * env(n, 0.5, 9, 1.0, 0.6) * 0.05
            if side in (0, 2): padL[int(t * SR):int(t * SR) + n] += s[: N - int(t * SR)][:n]
            if side in (1, 2): padR[int(t * SR):int(t * SR) + n] += s[: N - int(t * SR)][:n]
    t += BAR; k += 1
tt = np.arange(N) / SR
pad_cut = np.where(tt < GROOVE, 500 + 1800 * (tt / GROOVE) ** 2, 2600 + 600 * np.sin(tt / 3))
pad_cut = np.where(tt > OUTRO, 2600 * np.exp(-(tt - OUTRO) / 3) + 300, pad_cut)
padL, padR = lowpass(padL, pad_cut), lowpass(padR, pad_cut)
pad_gain = np.clip(tt / 3.0, 0, 1) * np.where(tt > TOTAL - 3, np.clip((TOTAL - tt) / 3, 0, 1), 1)
L += padL * pad_gain * 0.9; R += padR * pad_gain * 0.9

# ---- riser into the groove + whooshes on bar lines of the groove
def riser(length, up=True):
    n = int(length * SR)
    noise = rng.standard_normal(n)
    cut = np.linspace(300, 9000, n) if up else np.linspace(9000, 300, n)
    e = np.linspace(0, 1, n) ** 2 if up else np.linspace(1, 0, n) ** 2
    return lowpass(noise, cut) * e * 0.35

place(L, riser(3.6), GROOVE - 3.6); place(R, riser(3.6), GROOVE - 3.6, 0.9)
place(L, riser(3.0), OUTRO - 3.0, 0.8); place(R, riser(3.0), OUTRO - 3.0, 0.8)

# ---- drums
def kick():
    n = int(0.45 * SR); t = np.arange(n) / SR
    f = 48 + 110 * np.exp(-t * 28)
    ph = 2 * np.pi * np.cumsum(f) / SR
    click = rng.standard_normal(n) * np.exp(-t * 400) * 0.25
    return (np.sin(ph) * np.exp(-t * 7.5) + click) * 0.95


def hat(open_=False):
    n = int((0.22 if open_ else 0.05) * SR)
    x = rng.standard_normal(n)
    x = x - lowpass(x, 7000)
    return x * env(n, 0.001, 0.08 if open_ else 0.012) * (0.22 if open_ else 0.14)


def clap():
    n = int(0.3 * SR); x = rng.standard_normal(n)
    x = lowpass(x - lowpass(x, 900), 6000)
    e = np.zeros(n)
    for off in (0, 0.011, 0.022):
        i = int(off * SR); e[i:] += np.exp(-np.arange(n - i) / SR * 30) * 0.6
    return x * e * 0.4


K, CH, OH, CL = kick(), hat(), hat(True), clap()
duck = np.ones(N)  # side-chain envelope from the kick
beat_t = GROOVE
i = 0
while beat_t < end_groove - 1e-6:
    place(L, K, beat_t); place(R, K, beat_t)
    d0 = int(beat_t * SR); dn = int(0.3 * SR)
    seg = 1 - 0.75 * np.exp(-np.arange(dn) / SR * 14)
    duck[d0:d0 + dn] = np.minimum(duck[d0:d0 + dn], seg[: max(0, min(dn, N - d0))])
    place(L, OH, beat_t + BEAT / 2, 0.8); place(R, OH, beat_t + BEAT / 2, 1.0)
    for s in range(4):
        g = 0.6 if s % 2 else 1.0
        place(L if s % 2 else R, CH, beat_t + s * BEAT / 4, g)
    if i % 4 in (1, 3):
        cl = CL
        place(L, cl, beat_t); place(R, cl, beat_t, 0.9)
    beat_t += BEAT; i += 1

# ---- sub bass: eighth-note pulses on the chord root, side-chained
bass = np.zeros(N)
t = GROOVE; k = 0
while t < end_groove - 1e-6:
    root = CHORDS[k % 4][0] - 24
    for e8 in range(8):
        n = int(BEAT / 2 * SR)
        tt8 = np.arange(n) / SR
        s = (np.sin(2 * np.pi * note(root) * tt8) + 0.3 * saw(note(root), n)) * env(n, 0.004, 0.18, 0.55)
        place(bass, s * 0.42, t + e8 * BEAT / 2)
    t += BAR; k += 1
bass = lowpass(bass, 420) * duck
L += bass; R += bass

# ---- plucked arpeggio (16ths), ping-pong, enters one bar into the groove
arp = np.zeros(N); arpR = np.zeros(N)
t = GROOVE + BAR; k = 1
pattern = [0, 1, 2, 3, 2, 1, 3, 2, 0, 2, 1, 3, 2, 3, 1, 2]
while t < end_groove - 1e-6:
    tones = CHORDS[k % 4][1]
    for s in range(16):
        m = tones[pattern[s] % 4] + 12
        n = int(0.32 * SR)
        x = (saw(note(m), n) + saw(note(m), n, 0.006)) * env(n, 0.002, 0.11)
        x = lowpass(x, 3200)
        place(arp if s % 2 == 0 else arpR, x * 0.075, t + s * BEAT / 4)
    t += BAR; k += 1
L += reverb(arp, 1.2, 0.35, 1) + arpR * 0.35
R += reverb(arpR, 1.2, 0.35, 2) + arp * 0.35

# ---- impacts: groove downbeat and logo hit
def impact(length=4.5):
    n = int(length * SR); t = np.arange(n) / SR
    boom = np.sin(2 * np.pi * (38 + 60 * np.exp(-t * 9)) * t) * np.exp(-t * 1.6)
    hiss = lowpass(rng.standard_normal(n), 2500) * np.exp(-t * 2.2) * 0.4
    return (boom + hiss) * 0.8

for when, g in ((GROOVE, 0.7), (OUTRO, 1.0)):
    imp = reverb(impact(), 3.0, 0.4, 5)
    place(L, imp, when, g); place(R, imp, when, g)
# final chord tail over the end card
n = int((TOTAL - OUTRO) * SR)
tail = np.zeros(n)
for m in (45, 57, 60, 64, 69, 76):
    tail += np.sin(2 * np.pi * note(m) * np.arange(n) / SR) * env(n, 0.02, 2.6, 0.0) * 0.07
tail = reverb(tail, 3.5, 0.5, 9)
place(L, tail, OUTRO); place(R, tail, OUTRO)

# ---- master: gentle glue, fade, normalise to -1 dBFS
mix = np.stack([L, R], 1)
mix = np.tanh(mix * 1.15) / np.tanh(1.15)
fade = np.clip((TOTAL - tt) / 1.5, 0, 1)[:, None]
mix *= fade
mix /= np.abs(mix).max() / 0.89
with wave.open(OUT, "wb") as w:
    w.setnchannels(2); w.setsampwidth(2); w.setframerate(SR)
    w.writeframes((mix * 32767).astype("<i2").tobytes())
print("music", OUT, TOTAL)
