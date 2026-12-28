# hotfrog — notes for bug fixers

Roblox (Luau, `--!strict`) port of HotFrog, a Unity 2D physics climber. Rojo syncs `src/` into
Studio one-way (`rojo serve --port 34873`, this project's pinned `servePort`); edit files on disk
only. If `python ~/.claude/skills/bugloop/scripts/bugloop.py rojo-check` fails, start hotfrog's own
supervised serve, detached, from PowerShell (the inner quotes matter):
`Start-Process powershell -WindowStyle Hidden -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File','"H:\Roblox Projects\hotfrog\tools\rojo_serve_watchdog.ps1"'`
(log `%TEMP%\hotfrog_rojo_serve_watchdog.log`). Only port 34873; never touch other projects' serves
or kill other rojo.exe. To connect/reconnect the Studio plugin (Hot Frog window, Edit mode):
`python tools/rojo_reconnect.py status`; on exit 1 run `request send`, execute_luau its first
snippet in the Hot Frog Edit DM, ~5 s later its second, and pass the value to `request result
--value "..."` (exit 6 `confirming` after a fresh Studio: `request send --accept` once, repeat).
No keys or focus: scare's patched Rojo plugin (`python "H:/Roblox Projects/scare/tools/patch_rojo_plugin.py"
--check`) watches ServerStorage.RojoReconnectRequest. `connect` (hotkey chord) is only a fallback;
`fingerprint <file>` or `script_grep` proves sync. Root-level `Core/ Player/ Entities/ Spawning/ Input/ ...` are the **read-only Unity C#
original**: Luau files cite the C# file they port — read it for "how should this behave".
`CLAUDE.md` has the full architecture map; read it first.

## Verification
- No unit-test suite. Headless static checks (all must pass on touched files):
  `stylua --check <files>`, `selene src/`, `bash tools/luau_check.sh <file>`,
  `rojo build default.project.json --output build.rbxl`.
- Live game: the `Roblox_Studio` MCP: `get_studio_state`, `start_stop_play`,
  `get_console_output`, `execute_luau`, `inspect_instance`, `search_game_tree`, `screen_capture`
  (use it for anything visual). Sequence: check state, start play, wait 5 to 10 s, read console
  or run Luau, capture if visual, stop play. Never edit files while a playtest runs. If a play
  session is already live, the user is playing: inspect only, do not start/stop it. If the MCP is
  not attached, report `verified: not run: Studio only`; never claim a pass.
- Studio-only playtest tools (execute_luau gets its own module copies, so these are Instances):
  Server: `return game.ServerStorage.StudioSkipTo:Invoke("Kitchen", 3)` -- lane jumps to 3
  grabs before Country (Pot: steps before the rim; Tutorial: trees left; Space: its start;
  from Menu it starts a Normal run; skipped runs never bank a best). Client:
  `local b = game.Players.LocalPlayer.StudioBot; return b:Invoke("start", {steps = 5})`,
  then `return game.Players.LocalPlayer.StudioBot:Invoke("wait", 40)` (blocks <= 45 s) until
  it reads STOPPED: grabs, rejects, deaths, levels passed, score. Also `"status"`, `"stop"`.
  Server: `return game.ServerStorage.StudioSpawnKind:Invoke("Castle")` -- places one step of
  that StepKinds name in the lane with its grip point near the origin (normal spawn path), returns
  `{name, kind, position, grip}`; then fire the real `GrabStep` remote from the client on it.
- Headless Luau in the published place: `python tools/luau_exec.py --script "..."`.
- Publish: when the owner asks, follow `AGENTS.md` > Publishing end to end, never owe it; is the live
  game current: `python tools/publish_place.py --check-live` (0 yes, 3 no, 4 old servers left).
- Owed "open Studio" / "switch rojo serve" steps use `bash tools/studio_ready.sh` as the
  done-check, never a `MainWindowTitle -match` window-title match. Once a Play check passes in
  the owner's Studio, accept (`bugloop.py owe <o-id> --accept "<why>"`) or re-owe with
  `studio_ready.sh` every older step still closed on a title-match check.

## Entry points
- Server: `src/server/GameServer.server.luau` (frog sim, steps, grab validation, pull, score;
  remote list at the top). Per-lane logic: `src/server/Lane.luau`.
- Client: `src/client/GameClient.client.luau` (input, snap-assist grab picking, camera, HUD),
  `MenuClient` (run-state UI), `World*.client.luau` cosmetics (must not move server parts).
- Shared config: `src/shared/Config.luau` (tuning), `Levels.luau`, `StepKinds.luau`,
  `StepBehaviors.luau`, `PullMath.luau`, `WorldConfig.luau`.

## Area -> files
- Grabbing / reach / hit detection: `GameClient` (nearest step to cursor), `GameServer` (GrabStep
  validation), `Config.luau` reach constants, `src/client/world/GrabTarget.luau`.
- Step kinds, sizes, sprites: `src/shared/StepKinds.luau`, `src/assets/StepTemplate.model.json`.
- Frog rig, limbs, fall/death: `GameServer` + `src/assets/FrogModel.model.json`,
  `WorldFrogCosmetics.client.luau`; Unity: `Player/Frog.cs`, `Player/Limb.cs`.
- Level flow/spawning: `Lane.luau`, `Levels.luau`; Unity `Spawning/`.
- Art binding: `src/shared/SpriteSkin.luau`, `SkinAssets.luau` (Ids table generated; don't hand-edit ids).
- Sound: `SoundFX.luau`, `SoundAssets.luau`, `SfxEvents.client.luau`.
- Bugs (flies): `src/server/BugService.server.luau`.
- Persistence: `src/server/Profiles.luau`.

## Tests to extend
None exist; verify with the static checks plus an MCP playtest.

## Automatic entries
Entries whose note starts with `AUTO error` / `AUTO warning` were filed by the capture
module from runtime output, not by a person. `context.auto.message` and
`context.auto.trace` hold the full text and stack; `context.log` is the output around it.
Fix errors. Never add a global mute.

## Design rulings
`docs/roblox-port/17-status-and-known-gaps.md` lists every deliberate deviation from Unity;
also docs 11–13 (prefab dumps = source of truth for values). A report that contradicts a
recorded deviation is `needs-decision`, not a fix. Update doc 17 when you add a deviation.
The working tree may carry the user's uncommitted edits (PullMath, SkinAssets, SkinCatalog,
WorldConfig) — build on them, never revert them.
