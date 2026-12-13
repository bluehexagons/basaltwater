---
name: basaltwater-desktop
description: Launch and control native applications or a configured browser in the shared Debian XRDP desktop.
metadata:
  managed-by: basaltwater
---

# Shared desktop

Check `basaltw desktop status` as the setup account. XRDP shares one persistent
Xorg session with the human. For readiness alone use status or doctor.

- **Enabled** control permits authorized work without a lease. With
  `human-override` or `disabled`, stop mutations. Only the human UI, a
  previously approved timer or explicit human approval can change control.
- Keep one worker in control. Use managed commands for display and bus
  access. Never guess a display, copy authority cookies or start a second
  server for this session.
- Check identity and geometry before input. Target the intended application
  with narrow filters. Use `--save-output` for large observations. Verify the
  result and leave unrelated windows and the session running unless asked
  to log out.

| Task | Procedure |
| --- | --- |
| Launch, wait, hand off or log out | [Session lifecycle](references/session.md) |
| Inspect or act on a control | [Accessibility](references/interaction.md#find-and-use-a-control) · [Capture and input](references/interaction.md#map-a-capture-to-input) |
| Position windows or run a short sequence | [Window controls](references/windows.md) |
| Find an application or check rendering | [Applications](references/applications.md) |
| Edit, save and reopen an asset | [Blender](references/blender.md) · [Images, sound, scores and video](references/media.md) |
| Isolate an Electron test from XRDP | [Electron and Xvfb](https://github.com/bluehexagons/basaltwater/blob/main/common/agent_skills/basaltwater-project-development/references/electron-testing.md) |

Use project scripts for repeatable edits and exports. Verify the saved artifact
and relevant UI. Follow the session's browser policy. A configured desktop
browser has its own profile and trust settings. Pixel evidence alone leaves
DOM and network assertions unverified.
