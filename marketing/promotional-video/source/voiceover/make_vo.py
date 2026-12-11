"""Narration with Kokoro (open-weight TTS, kokoro-onnx). Writes one WAV per line plus durations.json.
Usage: python make_vo.py <model.onnx> <voices.bin> <out_dir> [voice] [speed]"""
import json, sys
from pathlib import Path
import soundfile as sf
from kokoro_onnx import Kokoro
model, voices, out = sys.argv[1], sys.argv[2], Path(sys.argv[3])
voice = sys.argv[4] if len(sys.argv) > 4 else "am_michael"
speed = float(sys.argv[5]) if len(sys.argv) > 5 else 1.0
out.mkdir(parents=True, exist_ok=True)
k = Kokoro(model, voices)
durations = {}
for line in json.load(open(Path(__file__).with_name("script.json"))):
    samples, rate = k.create(line["text"], voice=voice, speed=speed, lang="en-us")
    sf.write(out / f"{line['id']}.wav", samples, rate)
    durations[line["id"]] = round(len(samples) / rate, 3)
json.dump(durations, open(out / "durations.json", "w"), indent=1)
print(json.dumps(durations), sum(durations.values()))
