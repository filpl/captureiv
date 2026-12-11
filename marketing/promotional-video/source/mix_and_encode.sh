#!/usr/bin/env bash
# Places each narration line at its cue, ducks the music under the voice, and encodes the final 4K MP4.
# usage: mix_and_encode.sh <vo_dir> <music.wav> <frames_dir> <out.mp4>
set -euo pipefail
VO=$1; MUSIC=$2; FRAMES=$3; OUT=$4
TMP=$(mktemp -d)
# cue times (seconds) — keep in step with T in compositor/promo.html
declare -A CUE=([open]=0.7 [dashboard]=8.3 [drone]=16.3 [photos]=23.8 [pano]=28.3 [drawings]=33.3 [model]=39.3 [scan]=45.3 [video]=51.8 [client]=56.3 [end]=65.0)
inputs=(); filters=""; i=0
for id in open dashboard drone photos pano drawings model scan video client end; do
  inputs+=(-i "$VO/$id.wav"); ms=$(python3 -c "print(int(${CUE[$id]}*1000))")
  filters+="[$i]aresample=48000,aformat=channel_layouts=stereo,adelay=${ms}|${ms}[v$i];"; i=$((i+1))
done
mixin=$(for n in $(seq 0 $((i-1))); do printf "[v$n]"; done)
ffmpeg -v error -y "${inputs[@]}" -filter_complex "${filters}${mixin}amix=inputs=$i:normalize=0,apad=whole_dur=73.5,atrim=0:73.5,highpass=f=70,acompressor=threshold=-20dB:ratio=3:attack=5:release=120,loudnorm=I=-16:TP=-2:LRA=7[vo]" -map "[vo]" -ar 48000 "$TMP/vo.wav"
ffmpeg -v error -y -i "$MUSIC" -i "$TMP/vo.wav" -filter_complex \
 "[0]volume=-7dB[m];[1]asplit[vk][vm];[m][vk]sidechaincompress=threshold=0.03:ratio=6:attack=40:release=450:makeup=1[md];[md][vm]amix=inputs=2:normalize=0,loudnorm=I=-14:TP=-1.5:LRA=9[a]" \
 -map "[a]" -ar 48000 "$TMP/mix.wav"
ffmpeg -v error -y -framerate 30 -i "$FRAMES/%05d.jpg" -i "$TMP/mix.wav" \
  -c:v libx264 -preset slow -crf 20 -profile:v high -level 5.1 -pix_fmt yuv420p -tune film -x264-params "keyint=60" \
  -vf "scale=3840:2160:flags=lanczos,format=yuv420p" -color_primaries bt709 -color_trc bt709 -colorspace bt709 \
  -c:a aac -b:a 256k -movflags +faststart -shortest "$OUT"
cp "$TMP/mix.wav" "${OUT%.mp4}-audio.wav"; rm -rf "$TMP"
ffprobe -v error -show_entries format=duration,size:stream=codec_name,width,height,r_frame_rate -of compact "$OUT"
