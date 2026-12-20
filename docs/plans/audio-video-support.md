# Audio and video analysis and production

Bounded local file inspection works on [Debian and CachyOS](../workstations/media-analysis.md)
and on [Windows](../workstations/windows-media.md) with optional Python. Linux
supports short CPU production recipes. CachyOS has a qualified
[Kdenlive linked-media, proxy and title round trip](../workstations/cachyos-media.md)
and CPU and VA-API exports on integrated Intel Arc. Windows also has scoped
[game debugging capture and process-audio evidence](../workstations/windows-evidence.md).

## Remaining work

1. **Discrete GPU production.** Repeat the editable-project and decoded export
   checks on discrete Intel Arc and NVIDIA. Capture tool, driver, codec and
   backend evidence. Verify encode, decode/scaling and effects separately.
   Interactive Movit is unavailable in the tested Kdenlive build; retain the
   CPU timeline fallback and verify GPU use by the actual render process.
2. **Windows lifecycle.** Qualify full workstation refresh and FFmpeg upgrades
   with both existing and missing tools, Unicode/spaced paths, and separate
   readiness and native file-inspection tests.
3. **Physical workflows.** Qualify playback, application capture, audio/input
   devices, OBS and HDR separately when a project needs them. Keep explicit
   capture consent and preserve the user's existing routing.
4. **Optional capabilities.** Resolve requested opt-in bundles under
   [#25](https://github.com/bluehexagons/basaltwater/issues/25). Consider local
   speech recognition only for a concrete need and test timestamps, accuracy
   and resource cost before selecting an engine.

Preserve source data and editable projects. For each new supported workflow,
verify selected streams, decoded frame timing, color/audio interpretation and
bounded cancellation. Use synthetic fixtures and local private evidence.
Local-file restrictions and FFmpeg protocol controls are part of the input
boundary; document the isolation needed for untrusted media. Keep platform
qualifications in the [coverage map](testing-coverage.md).
