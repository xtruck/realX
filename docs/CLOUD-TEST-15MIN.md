# 15-minute rented-GPU test: is the neural render better than the current one, and close to facEvo?

**Status: prepared 2026-12-16, NOT run.** Nothing has been rented, paid or installed. **You** rent the GPU and type the commands; an agent does not
create accounts, pay or log in. Cost: about **$0.50 to $0.75** for 15 minutes on an H100 (prices move; read the provider's page before paying).

**Goal:** answer one question with a measurement: on the same photo and the same camera, does the neural render (PersonaLive, Apache-2.0)
look better than today's photo-on-mesh render, and how does it compare with facEvo seen as a user? No facEvo code is read or used;
facEvo is judged only by looking at its output.

## 0. Pick the engine that fits the licence

- Use **`--engine personalive`** (Apache-2.0, one photo as reference, about 12 GB of video memory).
- **Do not use `editalive`** for anything you show or sell: `docs/H100-CLOUD-GUIDE.md` lists it as "Academic Research" only. The
  `/cloud` page lists it first: pick **PersonaLive** in the engine list before you press Start.
- This guide was verified on an **H100 80 GB**. PersonaLive alone may run on a cheaper 24 GB card, but that is **not verified here**; if you try one, the
  self-test may fail and that is information, not a bug in your setup.

## 1. Before renting (free, 5 minutes)

1. One sharp, front-facing, evenly lit photo of the person who has agreed to be shown. Lips and eyes clearly visible, no filter.
2. The same camera and the same room light for all three recordings below.
3. In facEvo, record 30 seconds of the output (screen recording) with that photo. This is the reference you must reach.
4. In realX today (`realx serve`, mesh render), record 30 seconds with the same photo. This is the baseline you must beat.

## 2. Rent and install (you; about 20 to 30 minutes of mostly waiting)

Follow `docs/H100-CLOUD-GUIDE.md` section 2 (RunPod or Vast.ai), with this one change on the install line:

```bash
cd /workspace
git clone -b photoreal-fullbody-cpu https://github.com/xtruck/realX.git
cd /workspace/realX
bash cloud_gpu/setup_h100.sh --engine personalive
/workspace/start_h100.sh
```

The install ends with a self-test. If it prints a failure, **copy the whole text** and stop; do not rent more hours to debug it.
Never type personal passwords or your GitHub login on the rented machine.

## 3. Connect and record 30 seconds

1. On your PC: `realx serve`, open the link, click **Cloud H100 GPU** (`/cloud`).
2. Paste the pod URL and the access token, click **Check H100 Pod**, choose **PersonaLive**, choose your photo, tick both consent boxes, click **Start**.
3. Click the **Virtual camera** button only if you want to test the picture in Chrome (Meet or WhatsApp Web). For the comparison, a screen recording of the page is enough.
4. Record 30 seconds: face still for 5 s, turn left and right, talk, smile, raise a hand.

## 4. Measurement sheet (fill in; empty on purpose)

| Item | facEvo | realX mesh (today) | realX PersonaLive |
|---|---|---|---|
| Frames per second shown (HUD for realX) | | 23.6 (seen) | |
| Delay between your move and the picture | | 58 ms (seen, HUD) | |
| Face recognisable as the photo (1 to 5) | | | |
| Lips and teeth look natural (1 to 5) | | | |
| Hair edge clean, no halo (1 to 5) | | | |
| Stable when turning the head (1 to 5) | | | |
| Lighting matches the room (1 to 5) | | | |
| Any flicker, melting, wrong colour (note) | | | |

Score each recording without looking at the others first, ideally with someone who does not know which is which.

## 5. Read the result

| Result | Meaning | Next |
|---|---|---|
| PersonaLive beats the mesh render on lips, edges and stability, and is within 1 point of facEvo | The route works | Connect it to the virtual camera, then tune (Real-ESRGAN upscale, prompt, resolution) |
| Better than the mesh but clearly below facEvo | The route is right, the engine is not enough | Compare other Apache-2.0 engines listed in `docs/OWN-REALTIME-ROUTE.md` |
| Not better than the mesh | Stop spending | Keep the mesh render for demos and say so |
| Under about 12 frames per second | Not smooth enough for a call | Try a smaller output size before giving up on the engine |

## 6. Stop paying (even if the test failed)

1. Download what you want to keep (your recordings, the numbers).
2. **Terminate** the pod and its disk from the provider's page. "Stop" or "pause" can keep billing for storage.
3. Check the provider's balance page the next day. Turn off automatic recharge.

## Safety

- Only a photo of a person who has agreed, shown with the visible "Virtual face" label. Never present the output as a real, unedited camera.
- The pod receives your live camera pictures while the stream runs. Close the stream when you finish: **Stop & Wipe GPU**.
- The code is downloaded from the internet: run it only on the rented machine.
