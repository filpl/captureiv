# Capture IV — promotional video

**Final cut:** `capture-iv-promo-4k.mp4` (plus `capture-iv-promo-720p.mp4`, a light preview for phones and quick review, and `poster.jpg`): 3840×2160, 16:9, 30 fps, H.264 + AAC, about 73 s.

It has narration over an original electronic score. It ends on the Capture IV logo with
"ONE PLATFORM. COMPLETE PROJECT VISIBILITY." and "CAPTURE IV — Capture Every Detail."

## What's on screen is the real product

Every product shot is a capture of the actual Capture IV app (the code on `main`), running locally. It was driven by Playwright at a device scale of 2, so the screens are native 4K.

No interface was mocked up or painted over. Before recording, each feature was checked in the code:

| # | Feature in the video | Where it lives in the app |
|---|---|---|
| 01 | Project dashboard | `/dashboard` (`templates/dashboard.html`) |
| 02 | Drone mapping & aerial imagery | Client viewer **Flight Scans** map: site image, flight routes, flight video dialog, **Compare** dates, **Utilities** layers (`project_view.html`, `project-viewer-map.js`) |
| 03 | Construction progress photos | Site capture → **Photos** coverage map with pinned photos and site areas (`/admin/projects/photo-*`) |
| 04 | 360° documentation | Site walkthrough: immersive 360° viewer with plan minimap and view cone (`walkthrough.py`, `static/walkthrough/viewer.js`, `PanoViewer`) |
| 05 | Interactive 2D drawings | Site walkthrough **2D plan**: drawing sheets (PDF/image), capture routes, timeline, zoom/pan |
| 06 | 3D BIM model viewer | Site walkthrough **3D model**: GLB models with capture points placed in 3D. The app takes **GLB**, so on-screen copy says "Upload GLB models exported from your BIM tools". There is no native IFC/RVT import, and the video doesn't claim one. |
| 07 | Laser scanning & point clouds | `project_scans.py`: LAS / LAZ / E57 upload, converted point cloud, 3D viewer (Measure, Top, Flight paths), map overlay |
| 08 | Video documentation | Media library `/media/`: upload, tag, share, play |
| 09 | Client viewer & sharing | `/share/<token>`: access code, then a read-only viewer (Overview, Flight Scans, Media, Site walkthrough) |

## The sample project ("Harbor Street Offices") is demo data

The recording used a local, throwaway database. It was seeded with a fictional company and project, and nothing touched production or any real customer data.

- `source/assets/gen_assets.py` creates:
  - the A-101 floor-plan drawing;
  - a 4-storey building model under construction (`.glb`);
  - a georeferenced laser scan of that model (`.las`).
- `source/assets/render_pano.html` renders the 360° images from inside the GLB (three.js, equirectangular).
- Photos and B-roll are the licensed photos already used on captureiv.com (`landing-page/web/*.jpg`). The "drone footage" clips are slow camera moves over those photos (`source/sample-data/clip-*.mp4`).
- `source/seed_demo.py` builds the project:
  - It creates the company and flight rows with the app's models, the same way `flask seed-public-demo` does.
  - It uploads every drawing, model, 360° image, scan, pinned photo and library video through the app's real HTTP endpoints, so the uploads go through the normal validation and processing.

## Audio

- **Narration:** `source/voiceover/script.json`, synthesized by `make_vo.py` using the open-weight Kokoro TTS model (voice `am_michael`, speed 0.95). One WAV per line is in `source/voiceover/wav/`.
  - To use a human voice actor, record the same 11 lines.
  - Drop the recordings into that folder with the same names and rerun `mix_and_encode.sh`.
  - Cue times are at the top of the script.
- **Music:** `source/music/make_music.py` synthesizes the whole score in numpy (120 BPM, A minor). It uses no samples or third-party loops, so there are no licences to clear. Output: `source/music/score.wav`.
- **Mix:**
  - the music is ducked under the voice with a side-chain compressor;
  - the narration is normalised to −16 LUFS;
  - the final mix is normalised to −14 LUFS (streaming / social standard).
  - The finished mix is `capture-iv-promo-4k-audio.wav`.

## Rebuilding

The steps below need ffmpeg, Node with Playwright/Chromium, and the app's Python requirements plus `kokoro-onnx soundfile`.

1. Generate assets:
   ```
   python source/assets/gen_assets.py <data>
   ```
   Then render panoramas with `render_pano.html`, served next to `static/vendor/three` and the GLB.
2. Seed the local database. From an app checkout, run:
   ```
   DATABASE_URL=sqlite:///promo.db SECRET_KEY=x ADMIN_PASSWORD=x python seed_demo.py <data> landing-page/web
   ```
   Then run the app:
   ```
   flask --app app run --port 5055
   ```
3. Capture screens:
   ```
   SHARE_TOKEN=<printed by the seed> node source/capture/capture.js <cap>
   node source/capture/capture_media.js <cap>
   ```
   Map tiles and unpkg Leaflet are served locally by `common.js`.
4. Render frames from `source/compositor/promo.html`. The page needs these next to it: `cap/` (captures), `photos/` (= `landing-page/web`) and `fonts/` (= `static/fonts`). Run:
   ```
   node source/compositor/render_frames.js <root> <frames>
   ```
5. Generate the narration and music, then mix and encode:
   ```
   python source/voiceover/make_vo.py kokoro-v1.0.onnx voices-v1.0.bin <vo> am_michael 0.95
   python source/music/make_music.py score.wav 73.5 6.5 64.0
   source/mix_and_encode.sh <vo> score.wav <frames> capture-iv-promo-4k.mp4
   ```

`source/captures/` keeps the 4K stills as JPG and each interaction sequence (360° drag, plan zoom, 3D orbit, point-cloud orbit, media playback) as a lossless-quality H.264 clip. You can recut the video in any editor without re-recording.
