# KAMP-776: WebGL rendering for Now Playing backgrounds

**Decision:** add a WebGL rendering path for Now Playing backgrounds, with a GPU budget per background.

**Prototype:** the "Thalassa" pool-caustics shader on branch `kamp-776-webgl-spike`. It is reference only and is not merged. The branch also carries the dev hooks used below.

**Follow-ups:**
- KAMP-777: cut the GPU cost of Bokeh's blur.
- KAMP-778: repeat these measurements on Windows (ANGLE/D3D11). Done, see "Windows (KAMP-778)" below.
- KAMP-779: keep Bokeh consistently populated. It sometimes read as blank during testing, most visibly with art missing.

## Measurements

All runs used:
- An Intel Mac, integrated GPU only. Chromium stayed on the integrated GPU with `powerPreference: 'low-power'`.
- `sudo powermetrics --samplers cpu_power,gpu_power -i 1000 -n 60`, averaged with `scripts/summarize_powermetrics.py`.
- A 60 Hz display, the same maximized window, and music playing in every run.

**GPU busy is the signal to use.** Its spread is about ±1–3 points. Package power is too noisy to rank variants: the "None" run on battery read 18.7 W ± 12, which is higher than Bokeh's.

| Variant | GPU busy, AC | GPU busy, battery |
|---|---|---|
| None | 1.9% | 2.1% |
| Bokeh without `filter: blur(28px)` | 15.3% | 14.3% |
| Thalassa, ¼ resolution (scale 0.25), 30 fps | 16.3% | (not run) |
| Thalassa, ½ resolution, 15 fps | 27.7% | (not run) |
| Thalassa, ½ resolution, 30 fps | 57.9% | 59.7% |
| Bokeh as shipped | 65.4% | 66.0% |

**Findings:**
- **The shader's cost is linear in pixels × frames, with no measurable fixed overhead.** Net of the 1.9% baseline:
  - A quarter of the pixels cost 14.4 points against 56.0. Linear scaling predicts 14.0.
  - Half the frames cost 25.8 points. Linear scaling predicts 28.0.
  - So WebGL itself isn't expensive. A shader costs exactly what its per-pixel work multiplied by its draw rate costs, which makes it budgetable.
- **Thalassa at quarter resolution looks acceptable.** The user checked it by eye. At that setting it costs about what Bokeh's orbs cost without the blur, and roughly 4× less than Bokeh as shipped.
- **Bokeh's cost is almost all the CSS blur**: about 50 of its 65 points. This is separate from WebGL and is what KAMP-777 targets.

## Windows (KAMP-778)

Measured on 2026-12-09, on a desktop with a Ryzen 9 3950X and a **discrete** Radeon RX 480. WebGL runs on `ANGLE (AMD, Radeon (TM) RX 480 Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)`. Thalassa only exists on the spike branch, so the shipped backgrounds on main stand in for it. Borealis's `scale` and `fps` knobs repeat the linearity check.

Method:
- `scripts/drive_gpu_measure.mjs` drives the app over the DevTools Protocol. Each variant switches the background, applies `__kampGL.tune()`, settles for 8 s, then runs `scripts/sample_gpu_windows.ps1` for 60 × 1 s samples.
- Conditions: the `npm start` production build, 60 Hz, DPR 1, a 1777×1031 window, music playing, art hidden unless noted.
- `total3d` is the busiest 3D engine on Kamp's adapter, which matches Task Manager's 3D graph and is the figure comparable to the Mac's GPU busy. `kamp3d` and `dwm3d` split it between Kamp's processes and the desktop compositor. `kampCpu` is a share of all 32 logical cores.

| Variant | total3d | kamp3d | dwm3d | kampCpu |
|---|---|---|---|---|
| None | 1.28% ± 2.38 | 0.55 | 0.49 | 0.79 |
| `__kampGL.reference()` (flat fill, 30 fps) | 2.80% ± 0.12 | 1.20 | 1.59 | 0.37 |
| Bokeh (0.25, 30 fps) | 2.84% ± 0.10 | 1.24 | 1.59 | 0.44 |
| Bokeh, `blur: 0` | 2.83% ± 0.10 | 1.23 | 1.58 | 0.37 |
| Borealis (0.25, 30 fps) | 3.01% ± 0.11 | 1.41 | 1.59 | 0.36 |
| Borealis, art shown | 3.54% ± 0.10 | 1.93 | 1.61 | 0.49 |
| Borealis, scale 0.125 | 2.91% ± 0.09 | 1.30 | 1.60 | 0.38 |
| Borealis, 15 fps | 1.83% ± 0.10 | 0.88 | 0.93 | 0.31 |
| Chapel (0.33, 15 fps) | 1.88% ± 0.36 | 0.88 | 0.91 | 0.32 |
| Halation (0.5, 20 fps) | 2.41% ± 0.38 | 1.15 | 1.21 | 0.55 |
| Tannhäuser (0.33, 20 fps) | 2.42% ± 0.17 | 1.25 | 1.16 | 0.37 |
| Castalia (Canvas 2D, 0.75, 20 fps) | 2.36% ± 0.47 | 1.12 | 1.08 | 0.65 |

**Findings:**
- **Every background costs under 2.5 points over None on this GPU**, far inside the ~20% budget. A discrete GPU can't confirm or refine an integrated-GPU budget, so the Intel Mac stays the binding reference. An Intel-iGPU Windows laptop is still unmeasured.
- **Here the cost is per frame, not per pixel.** The flat reference fill already costs 2.80%. Borealis's real shading adds only about 0.2 points on top. A quarter of its pixels saves 0.1 points, but halving its frame rate saves 1.2, and that saving splits about evenly between Kamp's GPU process and DWM. The total follows the frame cap: about 1.8% at 15 fps, 2.4% at 20 fps and 2.8–3.0% at 30 fps. On the Mac's iGPU, per-pixel work dominated and per-frame overhead didn't show. On a fast GPU it's the other way round.
- **So the frame cap is the lever that works on both platforms.** That is the order TUNING.md already gives (`fps` first, then `scale`), and Windows doesn't need a budget of its own.
- **Showing the art adds about half a point** (3.54% against 3.01%), from compositing the art layer at the background's frame rate.
- Chapel and Castalia drew slightly under their caps (13.9 against 15 fps, 17.2 against 20). Every other variant held its cap.

**Behaviour on Windows (ANGLE/D3D11):**
- `__kampGL.cycle(500)` restored Borealis in place, at a full 30 fps afterwards: **pass**.
- `__kampGL.lose()` swapped to the static gradient after 2056 ms: **pass**.
- With `KAMP_DISABLE_GPU=1`, Borealis and Chapel mounted the static gradient: **pass**. Bokeh is Canvas 2D, so it still draws, rendered in software. It cost about 1% of the machine's CPU (0.3 of a core, 30 fps), so it needs no GPU gate now that its blur is baked (KAMP-777).
- Theme switching (the KAMP-631 seam and black-flash check) is a visual check. See the KAMP-778 ticket for the result.

## Answers to the ticket's questions

**Fit with the engine contract: yes.** `ThalassaEngine` has the same public surface as `BokehEngine` (`setPalette`, `setBg`, `setPointer`, `start`/`stop`, `resize`, `destroy`, `renderStatic`), plus `pushLevel`. Its React wrapper is a hook-for-hook copy of `BokehCanvas`. A WebGL engine needs two things the contract doesn't have yet:
- Construction can fail. There may be no context, the GPU may be blocklisted, the context may be software-only, or the shader may not compile. `create()` returns null for all of these.
- An engine can fail later, when a lost context is never restored. The wrapper needs a way to swap in a fallback.

**Robustness:**
- **Context loss:** call `preventDefault()` on `webglcontextlost`, otherwise Chromium never fires `webglcontextrestored`. Every GL object dies with the context, so restore rebuilds them all. If no restore arrives within 2 s, swap to the fallback, because Chromium can block WebGL for good after repeated GPU crashes. Verified with `WEBGL_lose_context` via `__kampGL.cycle()` and `__kampGL.lose()`.
- **Hardware acceleration off or GPU blocklisted:** request the context with `failIfMajorPerformanceCaveat: true`, which refuses SwiftShader. The fallback is a **static CSS gradient, not Bokeh**: with hardware acceleration off, Bokeh's CSS blur is composited in software, which is likely the most expensive option of all. Verified by launching with `KAMP_DISABLE_GPU=1`.
- **KAMP-631 seam:** an opaque context (`alpha: false`) cannot show the compositor base-color seam. But it covers `.now-playing-backdrop`'s themed background, so:
  - The shader paints `--bg` itself. The engine receives it through the same `selectedTheme` effect Bokeh uses.
  - Any path that clears the buffer must redraw immediately. Assigning `canvas.width` clears it to opaque **black**, and a context restore or the reduced-motion still frame does the same. Verified on several non-default themes.

**Architecture:**
- **One context per engine.** `NowPlayingBackground` mounts one engine at a time, keyed by id, so sharing a context buys nothing.
- **No library.** `glQuad.ts` is about 80 lines (compile and link, one fullscreen triangle, a cache of uniform locations) and covers everything a fullscreen background needs. regl or twgl would only earn their place with multi-pass effects, such as feedback buffers for fluid.
- **Don't call `loseContext()` in `destroy()`.** React StrictMode re-runs the mount effect on the same `<canvas>`, and `getContext` would then return the context that was just lost.

**Palette:** upload the 5 `palette.ts` colors as a `uniform vec3[5]`. Crossfade them on the CPU, as Bokeh does. `padPalette` returns `[]` when a cover yields no colors, so packing falls back to the accent palette and then to grey. Otherwise the shader receives NaN.

**Audio: yes.**
- Feed the `leftDb`/`rightDb` samples into a follower from `useStore.subscribe`, timestamped on arrival. Don't poll them from the render tick.
- The follower delays the level by 300 ms, eases it with a 150 ms time constant, and decays to zero when samples stop (pause or stop).
- The swell lagged the music rather than leading it.
- The meter runs about `audio-buffer` (0.2 s) plus the output device's latency ahead of the speakers. Bluetooth will need more, so a per-output setting is a likely future need.
- Audio reactivity is a product choice per background. Bokeh is deliberately calm.

## Recommendation

1. **Adopt WebGL for per-pixel backgrounds**: Solaris, Thalassa, Arrakis, Ubik, and Borealis as a shader.
2. **Make the budget part of the contract.** Each shader background states its resolution scale and frame cap, and is measured with the method above against a GPU-busy target on the Intel integrated GPU. Start at ≤ ~20% (the quarter-resolution Thalassa result). KAMP-778 found no reason to change it for Windows: on a discrete GPU every background is under 4% total, and the cost there is per frame, not per pixel.
   - Because cost is linear, the budget can be reached with resolution, frame rate or shader complexity.
   - Slow, soft backgrounds should default to ¼ resolution.
3. **Extract the spike's pieces into a shared WebGL engine base**: `glQuad`, context-loss handling with a timed fallback, the opaque-bg repaint rules, palette packing and the level follower. Each background then supplies only a shader and its uniforms.

## Other findings

- **Bokeh's reduced-motion still frame shows the previous track's colors.**
  - `setPalette` sets `paletteT = 0` and then calls `renderStatic()`.
  - While stopped there is no loop to advance the crossfade.
  - So the still frame paints the `from` palette, always one track behind.
  - Fix: land directly on the new colors when the loop isn't running, as `ThalassaEngine.setPalette` does. Noted on KAMP-779.
- **Spike selections carry over into the installed app.** The preview build (`npm start`) shares localStorage with the installed app. An id the installed build doesn't know falls back through the legacy toggle to **Bokeh**, even if you had chosen None. Reset the animation after testing a spike build.
- **`npm run build` strips `kamp_ui/node_modules`.** Run `npm install` afterwards, before any typecheck or test.
