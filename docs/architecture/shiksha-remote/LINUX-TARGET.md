# Linux as the CONTROLLED computer (Windows → Linux) — findings, 2026-12-09

Owner asked for a Wayland/COSMIC companion (RC-025/026). Probed on the
developer laptop (Pop!_OS 24.04, COSMIC on Wayland) before writing code.

## What COSMIC offers today

`busctl --user introspect org.freedesktop.portal.Desktop /org/freedesktop/portal/desktop`
and `/usr/share/xdg-desktop-portal/portals/cosmic.portal`:

| Portal | COSMIC (`xdg-desktop-portal-cosmic` 0.1.0pop1) | Needed for |
| --- | --- | --- |
| `ScreenCast` v5 | ✅ | showing the screen (with the user's permission) |
| `RemoteDesktop` | ❌ not implemented | moving the pointer, typing — the ONLY sanctioned Wayland route |
| `GlobalShortcuts` | ❌ | the emergency Stop chord |
| `InputCapture` | ❌ | — |

So **RC-026 cannot be certified today**: on COSMIC a companion can be
view-only, not controllable, through the permissioned path. GNOME and KDE do
implement `RemoteDesktop`; RC-025 (portal adapter) would work there.

## The non-portal route, and why it is a decision, not a default

`/dev/uinput` (kernel virtual keyboard/mouse) works on any compositor. On this
laptop the logged-in user already has it (`getfacl /dev/uinput` →
`user:hruaia:rw-`, a seat ACL Pop!_OS grants); stock Ubuntu keeps it root-only.
It bypasses the compositor's own consent prompt, so the companion's native
dialog would be the only gate, and the provenance needed for "pause when the
person touches their own mouse" cannot be established (spec: then disable the
automatic pause and rely on Stop). Needs an owner decision; not built.

## Already true

Linux **controlling** Windows works: the controller is a browser on any OS.
libwebrtc's Linux build already reaches `xdg-desktop-portal` for capture
(`.cargo/config.toml` note), which is the likely starting point for view-only.

## Options put to the owner

1. View-only on COSMIC now; full control on GNOME/KDE via `RemoteDesktop`
   (needs a GNOME session to test; not installed here).
2. `uinput`-based control (works here; weaker consent; not portable).
3. Wait for COSMIC to implement `RemoteDesktop`.

## DECIDED 2026-12-09 (owner): option 1, view-only on COSMIC

No Linux companion was built for it: the room's own **Share screen** already
goes through COSMIC's ScreenCast portal, which is exactly what a view-only
companion would have used. The change was the wording: `AssistanceMenu`
(canonical in `shared/`, commit `9f00840`; app PRs frontend#93 / teacher#69 /
student#107) no longer offers "Set up remote assistance" on Linux, Mac or
phones; it says remote control is Windows-only for now and points at Share
screen. Linux users can still request control of a Windows host. Platform
detection is wording only; "unknown" keeps the setup button.

Verified in a real browser on this laptop (note shown, setup hidden, Share
screen present). **Not driven:** an actual capture through the COSMIC
picker (needs a person to choose the screen). Full control on GNOME/KDE via
`RemoteDesktop` (RC-025) remains future work.
